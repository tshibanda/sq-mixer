#!/usr/bin/env python3
"""
SQ Mixer - surface de mixage pour Allen & Heath SQ sur Windows.

Lit les 32 canaux du driver ASIO de la SQ, applique une matrice de mixage
(gain / mute / pan / PFL), et renvoie :
  - un bus PRINCIPAL vers un peripherique virtuel (VB-Cable) que OBS capte
  - un bus CASQUE optionnel, avec ecoute PFL, sur la carte son du PC

Le PFL (solo) n'affecte JAMAIS le bus principal : on ne casse pas un direct
parce qu'on veut ecouter un micro.

Usage :
    python sq_mixer.py --list-devices
    python sq_mixer.py
    python sq_mixer.py --config ma_config.json --port 8770
"""

import argparse
import asyncio
import json
import math
import msvcrt
import os
import socket
import sys
import threading
import time
import traceback
from pathlib import Path

import numpy as np

# sounddevice livre deux DLL PortAudio : une avec ASIO, une sans. Celle sans
# ASIO est chargee par defaut. Sans cette ligne, la SQ n'apparait qu'en paires
# stereo MME/WASAPI et les 32 canaux restent inaccessibles.
# Doit imperativement etre defini AVANT l'import de sounddevice.
if os.environ.get("SD_DISABLE_ASIO") != "1":
    os.environ["SD_ENABLE_ASIO"] = "1"

import sounddevice as sd

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
import uvicorn
import webbrowser

import pystray
from PIL import Image

# Une fois compile par PyInstaller, les ressources embarquees (ui.html) vivent
# dans un dossier temporaire, alors que la config et les presets doivent rester
# a cote de l'executable pour survivre aux mises a jour.
if getattr(sys, "frozen", False):
    RES_DIR = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    DATA_DIR = Path(sys.executable).resolve().parent
else:
    RES_DIR = Path(__file__).resolve().parent
    DATA_DIR = RES_DIR

BASE_DIR = RES_DIR
PRESET_DIR = DATA_DIR / "presets"
DEFAULT_CONFIG = DATA_DIR / "config.json"
JOURNAL_PATH = DATA_DIR / "journal.log"


def log(msg):
    """Affiche et archive un message. Au demarrage automatique de Windows,
    personne n'est devant l'ecran pour voir la console : le journal permet
    de diagnostiquer apres coup."""
    print(msg)
    try:
        with JOURNAL_PATH.open("a", encoding="utf-8") as f:
            horodatage = time.strftime("%Y-%m-%d %H:%M:%S")
            for ligne in str(msg).splitlines() or [""]:
                f.write(f"[{horodatage}] {ligne}\n")
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

DEFAULT_CHANNEL_NAMES = [
    # Patch USB B de la regie ICC (I/O > USB B, sockets 1 a 8)
    "Pasteur", "Lead", "Mode 0", "Mode",
    "Tyrios", "M1", "M2", "M3",
]

# VB-Cable a deja change le nom qu'il expose a Windows d'une mise a jour a
# l'autre. "CABLE Input" reste le candidat prefere (c'est le sens attendu
# par OBS, qui capte "CABLE Output"), mais on retombe sur des noms plus
# generiques si ce nom precis n'est plus present.
VB_CABLE_NAMES = ["CABLE Input", "VB-Audio Virtual Cable", "VB-Cable"]


def default_config():
    return {
        # Noms de peripheriques, pas des index : les index changent
        # d'une session a l'autre. Une sous-chaine suffit.
        "input_device": None,       # ex: "SQ ASIO Driver"
        "main_device": None,        # ex: "CABLE Input"
        "monitor_device": None,     # ex: "Casque", optionnel
        "samplerate": 48000,
        "blocksize": 512,
        "input_channels": 32,
        "master_gain_db": 0.0,
        "master_mute": False,
        "monitor_gain_db": -6.0,
        "limiter_ceiling_db": -1.0,
        # Charge automatiquement ce preset au demarrage, au lieu de partir
        # tout MUTE. Laisser vide ("") pour revenir au comportement prudent.
        "default_preset": "Culte dimanche",
        "channels": [
            {
                "name": DEFAULT_CHANNEL_NAMES[i] if i < len(DEFAULT_CHANNEL_NAMES) else f"Canal {i + 1}",
                "gain_db": -120.0,
                "mute": True,
                "pfl": False,
                # Centre par defaut : une source mono doit sortir des deux
                # cotes. Ne panoramiquez que les vraies paires stereo.
                "pan": 0.0,
                "link": False,
            }
            for i in range(32)
        ],
    }


def load_config(path):
    cfg = default_config()
    if path.exists():
        try:
            user = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            print(f"config.json illisible ({exc}). Configuration par defaut utilisee.")
            return cfg
        for key, value in user.items():
            if key == "channels" and isinstance(value, list):
                for i, ch in enumerate(value[: len(cfg["channels"])]):
                    cfg["channels"][i].update(ch)
            else:
                cfg[key] = value
    return cfg


def save_config(cfg, path):
    path.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")


# ---------------------------------------------------------------------------
# Utilitaires audio
# ---------------------------------------------------------------------------

def db_to_lin(db):
    if db <= -119.0:
        return 0.0
    return float(10.0 ** (db / 20.0))


def lin_to_db(lin):
    if lin <= 1e-7:
        return -120.0
    return float(20.0 * math.log10(lin))


class RingBuffer:
    """Tampon circulaire stereo entre le callback d'entree et celui de sortie.

    L'horloge de la SQ et celle du peripherique virtuel derivent lentement.
    On absorbe la derive en laissant le remplissage flotter autour d'une cible,
    et en jetant un bloc si on deborde.
    """

    def __init__(self, capacity_frames):
        self.capacity = int(capacity_frames)
        self.buf = np.zeros((self.capacity, 2), dtype=np.float32)
        self.write = 0
        self.read = 0
        self.lock = threading.Lock()
        self.underruns = 0
        self.overruns = 0

    @property
    def fill(self):
        with self.lock:
            return (self.write - self.read) % self.capacity

    def push(self, block):
        n = len(block)
        with self.lock:
            free = self.capacity - ((self.write - self.read) % self.capacity) - 1
            if n > free:
                # On avance la lecture : on prefere perdre du vieux son
                # qu'accumuler de la latence.
                self.read = (self.read + (n - free)) % self.capacity
                self.overruns += 1
            end = self.write + n
            if end <= self.capacity:
                self.buf[self.write:end] = block
            else:
                cut = self.capacity - self.write
                self.buf[self.write:] = block[:cut]
                self.buf[: end - self.capacity] = block[cut:]
            self.write = end % self.capacity

    def pop(self, n, out):
        with self.lock:
            avail = (self.write - self.read) % self.capacity
            take = min(n, avail)
            if take < n:
                self.underruns += 1
            end = self.read + take
            if end <= self.capacity:
                out[:take] = self.buf[self.read:end]
            else:
                cut = self.capacity - self.read
                out[:cut] = self.buf[self.read:]
                out[cut:take] = self.buf[: end - self.capacity]
            if take < n:
                out[take:] = 0.0
            self.read = end % self.capacity


# ---------------------------------------------------------------------------
# Moteur
# ---------------------------------------------------------------------------

class MixerEngine:
    def __init__(self, cfg):
        self.cfg = cfg
        self.n_in = int(cfg["input_channels"])
        self.samplerate = int(cfg["samplerate"])
        self.blocksize = int(cfg["blocksize"])

        self.main_matrix = np.zeros((self.n_in, 2), dtype=np.float32)
        self.mon_matrix = np.zeros((self.n_in, 2), dtype=np.float32)
        self._main_prev = self.main_matrix
        self._mon_prev = self.mon_matrix

        self.master_lin = np.float32(0.0)
        self.monitor_lin = np.float32(0.0)
        self.ceiling = np.float32(db_to_lin(cfg.get("limiter_ceiling_db", -1.0)))

        self.peaks = np.zeros(self.n_in, dtype=np.float32)
        self.main_peak = np.zeros(2, dtype=np.float32)
        self.limiter_active = False

        # ~500 ms de marge : la latence n'a aucune importance en streaming,
        # la stabilite si.
        cap = max(8192, self.samplerate // 2)
        self.main_ring = RingBuffer(cap)
        self.mon_ring = RingBuffer(cap)

        self._ramp = np.linspace(0.0, 1.0, 4096, dtype=np.float32)
        self.in_stream = None
        self.main_stream = None
        self.mon_stream = None
        self.running = False
        self.last_error = None
        self.tone = False
        self.in_status = 0
        self.in_callbacks = 0
        self.callback_errors = 0
        self.write_errors = 0
        self._threads = []

        self.rebuild_matrices()

    # -- matrices -----------------------------------------------------------

    def rebuild_matrices(self):
        """Recalcule les matrices de gain. Appele depuis le thread web.

        On construit un nouveau tableau puis on remplace la reference : les
        callbacks audio lisent toujours une matrice coherente, sans verrou.
        """
        cfg = self.cfg
        main = np.zeros((self.n_in, 2), dtype=np.float32)
        mon = np.zeros((self.n_in, 2), dtype=np.float32)
        any_pfl = any(ch.get("pfl") for ch in cfg["channels"][: self.n_in])

        for i, ch in enumerate(cfg["channels"][: self.n_in]):
            gain = db_to_lin(float(ch.get("gain_db", -120.0)))
            pan = float(np.clip(ch.get("pan", 0.0), -1.0, 1.0))
            # Loi de panoramique a puissance constante (-3 dB au centre)
            angle = (pan + 1.0) * math.pi / 4.0
            gl, gr = math.cos(angle), math.sin(angle)

            if not ch.get("mute", False):
                main[i, 0] = gain * gl
                main[i, 1] = gain * gr

            if any_pfl:
                # PFL : ecoute pre-fader, pre-mute, mono centre
                if ch.get("pfl"):
                    mon[i, 0] = 0.7071
                    mon[i, 1] = 0.7071
            else:
                mon[i] = main[i]

        self.main_matrix = main
        self.mon_matrix = mon
        self.master_lin = np.float32(
            0.0 if cfg.get("master_mute") else db_to_lin(float(cfg.get("master_gain_db", 0.0)))
        )
        self.monitor_lin = np.float32(db_to_lin(float(cfg.get("monitor_gain_db", -6.0))))
        self.ceiling = np.float32(db_to_lin(float(cfg.get("limiter_ceiling_db", -1.0))))

    def _mix(self, indata, matrix, prev, frames):
        out = indata @ matrix
        if prev is not matrix:
            old = indata @ prev
            if frames > len(self._ramp):
                self._ramp = np.linspace(0.0, 1.0, frames, dtype=np.float32)
            r = self._ramp[:frames]
            if len(r) != frames:
                r = np.linspace(0.0, 1.0, frames, dtype=np.float32)
            r = r[:, None]
            out = old * (1.0 - r) + out * r
        return out

    # -- callbacks ----------------------------------------------------------

    def _input_callback(self, indata, frames, time_info, status):
        # Incremente avant tout : certains pilotes ASIO acceptent l'ouverture
        # du flux sans jamais declencher ce callback (voir _detect_and_start,
        # c'est ce compteur qui permet de detecter ce faux-demarrage).
        self.in_callbacks += 1
        try:
            if status:
                self.in_status += 1

            data = indata[:, : self.n_in]
            self.peaks = np.max(np.abs(data), axis=0)

            main_m, mon_m = self.main_matrix, self.mon_matrix
            main = self._mix(data, main_m, self._main_prev, frames)
            mon = self._mix(data, mon_m, self._mon_prev, frames)
            self._main_prev, self._mon_prev = main_m, mon_m

            main *= self.master_lin
            peak = float(np.max(np.abs(main))) if main.size else 0.0
            if peak > self.ceiling:
                main *= self.ceiling / peak
                self.limiter_active = True
            else:
                self.limiter_active = False
            self.main_peak = np.max(np.abs(main), axis=0)

            mon *= self.monitor_lin
            np.clip(mon, -1.0, 1.0, out=mon)

            self.main_ring.push(np.ascontiguousarray(main, dtype=np.float32))
            if self.mon_stream is not None:
                self.mon_ring.push(np.ascontiguousarray(mon, dtype=np.float32))
        except Exception as exc:
            # Une exception non capturee ici tuerait le flux en silence.
            self.last_error = f"callback entree : {exc}"
            self.callback_errors += 1

    def _writer(self, stream, ring, name):
        """Ecriture bloquante vers la sortie, dans un thread dedie.

        Plus robuste qu'un callback : si un bloc met trop de temps a arriver,
        on ecrit du silence au lieu de laisser le flux mourir.
        """
        block = np.zeros((self.blocksize, 2), dtype=np.float32)
        phase = 0
        while self.running:
            try:
                if self.tone and name == "principale":
                    # Court-circuite tout le mixage : si OBS entend ceci,
                    # le chemin de sortie est bon et le probleme est ailleurs.
                    n = np.arange(self.blocksize, dtype=np.float32) + phase
                    sig = 0.2 * np.sin(2 * np.pi * 1000.0 * n / self.samplerate)
                    block[:, 0] = sig
                    block[:, 1] = sig
                    phase += self.blocksize
                else:
                    ring.pop(self.blocksize, block)
                stream.write(block)
            except Exception as exc:
                self.last_error = f"sortie {name} : {exc}"
                self.write_errors += 1
                time.sleep(0.05)

    # -- cycle de vie -------------------------------------------------------

    def start(self):
        cfg = self.cfg
        extra = None
        try:
            dev_info = sd.query_devices(cfg["input_device"], "input")
            api = sd.query_hostapis(dev_info["hostapi"])["name"]
            if "ASIO" in api.upper():
                extra = sd.AsioSettings(channel_selectors=list(range(self.n_in)))
        except Exception:
            pass

        self.in_stream = sd.InputStream(
            device=cfg["input_device"],
            channels=self.n_in,
            samplerate=self.samplerate,
            blocksize=self.blocksize,
            dtype="float32",
            latency="low",
            extra_settings=extra,
            callback=self._input_callback,
        )

        self.main_stream = sd.OutputStream(
            device=cfg["main_device"],
            channels=2,
            samplerate=self.samplerate,
            blocksize=self.blocksize,
            dtype="float32",
        )

        if cfg.get("monitor_device") is not None:
            self.mon_stream = sd.OutputStream(
                device=cfg["monitor_device"],
                channels=2,
                samplerate=self.samplerate,
                blocksize=self.blocksize,
                dtype="float32",
            )

        self.in_stream.start()
        self.main_stream.start()
        if self.mon_stream is not None:
            self.mon_stream.start()
        self.running = True

        self._threads = [
            threading.Thread(
                target=self._writer, args=(self.main_stream, self.main_ring, "principale"),
                daemon=True, name="sq-writer-main",
            )
        ]
        if self.mon_stream is not None:
            self._threads.append(
                threading.Thread(
                    target=self._writer, args=(self.mon_stream, self.mon_ring, "casque"),
                    daemon=True, name="sq-writer-mon",
                )
            )
        for t in self._threads:
            t.start()

    def stop(self):
        self.running = False
        time.sleep(0.1)
        for stream in (self.in_stream, self.main_stream, self.mon_stream):
            if stream is not None:
                try:
                    stream.stop()
                    stream.close()
                except Exception:
                    pass
        self.running = False

    def meters(self):
        return {
            "channels": [round(lin_to_db(v), 1) for v in self.peaks],
            "main": [round(lin_to_db(v), 1) for v in self.main_peak],
            "limiter": self.limiter_active,
            "underruns": self.main_ring.underruns,
            "overruns": self.main_ring.overruns,
            "fill_ms": round(self.main_ring.fill / self.samplerate * 1000.0, 1),
        }


# ---------------------------------------------------------------------------
# Peripheriques
# ---------------------------------------------------------------------------

def list_devices():
    apis = sd.query_hostapis()
    print("\nPeripheriques audio detectes\n" + "=" * 70)
    for idx, dev in enumerate(sd.query_devices()):
        api = apis[dev["hostapi"]]["name"]
        io = []
        if dev["max_input_channels"]:
            io.append(f"in:{dev['max_input_channels']}")
        if dev["max_output_channels"]:
            io.append(f"out:{dev['max_output_channels']}")
        flag = "  <-- SQ" if "SQ" in dev["name"].upper() else ""
        print(f"[{idx:3d}] {api:<12} {dev['name'][:42]:<42} {' '.join(io)}{flag}")
    print("=" * 70)
    print("Pour la SQ, choisissez la ligne ASIO (32 entrees).")
    print("Pour la sortie vers OBS, choisissez CABLE Input (VB-Audio Virtual Cable).\n")


def resolve_device(spec, kind, label):
    """Convertit un nom de peripherique en index, au moment du demarrage.

    Les index PortAudio changent d'une session a l'autre selon les
    peripheriques presents. Les enregistrer dans config.json revient a
    envoyer l'audio au hasard : on resout donc par nom a chaque lancement.

    `spec` peut etre une liste de noms candidats (essayes dans l'ordre) :
    VB-Cable a deja change le nom qu'il expose a Windows d'une mise a jour
    a l'autre (ex: "CABLE Input" -> juste "VB-Audio Virtual Cable"), et un
    seul nom fige finissait par ne plus jamais se resoudre.
    """
    devices = sd.query_devices()
    apis = sd.query_hostapis()
    key = "max_input_channels" if kind == "input" else "max_output_channels"

    if isinstance(spec, int):
        if not 0 <= spec < len(devices):
            print(f"{label} : index {spec} hors plage.")
            return None, None
        dev = devices[spec]
        if dev[key] < 1:
            print(f"{label} : [{spec}] {dev['name']} n'a pas d'{kind}.")
            return None, None
        return spec, None

    noms = [spec] if isinstance(spec, str) else list(spec) if spec else []
    noms = [n for n in noms if isinstance(n, str)]
    if not noms:
        return None, None

    for nom in noms:
        needle = nom.upper()
        cands = []
        for idx, dev in enumerate(devices):
            if dev[key] < 1 or needle not in dev["name"].upper():
                continue
            api = apis[dev["hostapi"]]["name"].upper()
            if kind == "input":
                # Le plus de canaux possible : entre plusieurs ASIO, c'est
                # la vraie interface 32 canaux qu'on veut, pas un sous-jeu.
                rank = 0 if "ASIO" in api else 3
                tie = -dev[key]
            else:
                # 2 canaux pile : le bus principal est stereo. Un nom de
                # VB-Cable generique peut aussi matcher une variante
                # multicanal (ex: "CABLE In 16 Ch") installee a cote —
                # ce n'est pas elle qu'OBS capte en "CABLE Output".
                rank = 0 if "WASAPI" in api else (1 if "DIRECTSOUND" in api else 2)
                tie = abs(dev[key] - 2)
            cands.append((rank, tie, idx))

        if cands:
            cands.sort()
            idx = cands[0][2]
            dev = devices[idx]
            api = apis[dev["hostapi"]]["name"]
            print(f"{label} : [{idx}] {dev['name']} ({api})")
            # Le nom trouve (eventuellement different du 1er candidat) est
            # remonte pour que l'appelant puisse corriger config.json.
            return idx, (dev["name"] if nom != dev["name"] else None)

    liste = " / ".join(f'"{n}"' for n in noms)
    print(f"{label} : aucun peripherique nomme {liste} n'est present.")
    return None, None


def autodetect(cfg):
    """Renseigne les NOMS des peripheriques si la config est vide."""
    apis = sd.query_hostapis()
    devices = sd.query_devices()

    if not any("ASIO" in a["name"].upper() for a in apis):
        print("Aucune API ASIO chargee par PortAudio.")
        print("Verifiez que sounddevice est en version 0.5.1 ou superieure :")
        print("    pip install --upgrade sounddevice")
        return cfg

    if cfg.get("input_device") is None:
        best = None
        for idx, dev in enumerate(devices):
            api = apis[dev["hostapi"]]["name"].upper()
            if "ASIO" in api and dev["max_input_channels"] >= 8:
                name = dev["name"].upper()
                score = 0 if ("SQ" in name or "ALLEN" in name) else 1
                cand = (score, -dev["max_input_channels"], idx, dev)
                if best is None or cand < best:
                    best = cand
        if best is not None:
            dev = best[3]
            cfg["input_device"] = dev["name"]
            cfg["input_channels"] = min(cfg["input_channels"], dev["max_input_channels"])
            print(f"Entree detectee : {dev['name']} ({cfg['input_channels']} canaux)")

    if cfg.get("main_device") is None:
        for dev in devices:
            name = dev["name"].upper()
            if dev["max_output_channels"] >= 2 and any(n.upper() in name for n in VB_CABLE_NAMES):
                cfg["main_device"] = dev["name"]
                print(f"Sortie OBS detectee : {dev['name']}")
                break

    return cfg


# ---------------------------------------------------------------------------
# Presets
# ---------------------------------------------------------------------------

def apply_preset(engine, name):
    """Charge le preset `name` dans engine.cfg. Renvoie False s'il n'existe pas."""
    path = PRESET_DIR / f"{name}.json"
    if not path.exists():
        return False
    data = json.loads(path.read_text(encoding="utf-8"))
    for i, ch in enumerate(data.get("channels", [])[: engine.n_in]):
        engine.cfg["channels"][i].update(ch)
    engine.cfg["master_gain_db"] = data.get("master_gain_db", 0.0)
    engine.cfg["monitor_gain_db"] = data.get("monitor_gain_db", -6.0)
    engine.rebuild_matrices()
    return True


# ---------------------------------------------------------------------------
# Serveur
# ---------------------------------------------------------------------------

def build_app(engine, config_path):
    app = FastAPI(title="SQ Mixer")
    PRESET_DIR.mkdir(exist_ok=True)

    @app.get("/")
    def index():
        return FileResponse(RES_DIR / "ui.html")

    @app.get("/api/state")
    def state():
        return {
            "channels": engine.cfg["channels"][: engine.n_in],
            "master_gain_db": engine.cfg["master_gain_db"],
            "master_mute": engine.cfg["master_mute"],
            "monitor_gain_db": engine.cfg["monitor_gain_db"],
            "n_in": engine.n_in,
            "running": engine.running,
            "samplerate": engine.samplerate,
            "monitor": engine.mon_stream is not None,
            "presets": sorted(p.stem for p in PRESET_DIR.glob("*.json")),
        }

    @app.post("/api/channel/{index}")
    async def set_channel(index: int, payload: dict):
        if not 0 <= index < engine.n_in:
            return JSONResponse({"error": "canal hors plage"}, status_code=400)
        ch = engine.cfg["channels"][index]
        for key in ("name", "gain_db", "mute", "pfl", "pan", "link"):
            if key in payload:
                ch[key] = payload[key]
        if ch.get("link") and index % 2 == 0 and index + 1 < engine.n_in:
            partner = engine.cfg["channels"][index + 1]
            partner["gain_db"] = ch["gain_db"]
            partner["mute"] = ch["mute"]
            partner["link"] = True
        engine.rebuild_matrices()
        return {"ok": True, "channel": ch}

    @app.post("/api/master")
    async def set_master(payload: dict):
        for key in ("master_gain_db", "master_mute", "monitor_gain_db"):
            if key in payload:
                engine.cfg[key] = payload[key]
        engine.rebuild_matrices()
        return {"ok": True}

    @app.post("/api/clear-pfl")
    async def clear_pfl():
        for ch in engine.cfg["channels"]:
            ch["pfl"] = False
        engine.rebuild_matrices()
        return {"ok": True}

    @app.post("/api/preset/{name}")
    async def save_preset(name: str):
        safe = "".join(c for c in name if c.isalnum() or c in " -_").strip()
        if not safe:
            return JSONResponse({"error": "nom de preset vide"}, status_code=400)
        data = {
            "channels": engine.cfg["channels"][: engine.n_in],
            "master_gain_db": engine.cfg["master_gain_db"],
            "monitor_gain_db": engine.cfg["monitor_gain_db"],
        }
        (PRESET_DIR / f"{safe}.json").write_text(
            json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        return {"ok": True, "name": safe}

    @app.post("/api/preset/{name}/load")
    async def load_preset(name: str):
        if not apply_preset(engine, name):
            return JSONResponse({"error": "preset introuvable"}, status_code=404)
        return {"ok": True}

    @app.websocket("/ws")
    async def meters_ws(ws: WebSocket):
        await ws.accept()
        try:
            while True:
                await ws.send_json(engine.meters())
                await asyncio.sleep(0.05)
        except (WebSocketDisconnect, RuntimeError):
            return

    return app


# ---------------------------------------------------------------------------
# Demarrage
# ---------------------------------------------------------------------------

LOCK_PATH = DATA_DIR / "sq_mixer.lock"
_lock_handle = None  # garde une reference globale : le verrou tient tant
                      # que le processus vit, et Windows le libere tout
                      # seul si le processus meurt brutalement (pas de
                      # fichier-fantome a nettoyer a la main).


def _acquire_single_instance_lock():
    """Verrou exclusif pris AVANT toute autre chose (meme avant de
    verifier le port). Constate en usage reel : deux instances pouvaient
    demarrer a quelques minutes d'ecart (tache planifiee ET entree de
    registre actives en meme temps, ou simplement un double declenchement)
    et se battre pour le meme peripherique ASIO, mono-client — chacune
    arrachant l'autre de l'appareil tour a tour, d'ou des series
    d'echecs "peripherique introuvable" qui duraient bien au-dela des 2
    minutes de reessai normales. Le controle de port seul ne suffisait
    pas : il y a un long trou entre "le port est libre" (teste tot) et
    "le port est reellement pris" (uvicorn.run(), tout a la fin, apres
    toute la detection audio) - largement le temps pour une seconde
    instance de demarrer et de rentrer en collision sur l'ASIO plutot
    que sur le port. Un verrou pris en tout premier, et garde pendant
    toute la duree de vie du processus, ferme ce trou."""
    global _lock_handle
    try:
        _lock_handle = open(LOCK_PATH, "a+")
        msvcrt.locking(_lock_handle.fileno(), msvcrt.LK_NBLCK, 1)
        return True
    except OSError:
        if _lock_handle is not None:
            _lock_handle.close()
            _lock_handle = None
        return False


def _port_in_use(host, port):
    """Teste si le port est deja occupe (probablement une instance de
    SQ Mixer deja lancee, la tache planifiee se declenchant a chaque
    ouverture de session). Un `bind` echoue immediatement si c'est le cas,
    sans avoir a toucher l'audio."""
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind((host if host != "0.0.0.0" else "", port))
        return False
    except OSError:
        return True
    finally:
        probe.close()


def _detect_and_start(config_path):
    """Detecte les peripheriques, construit le moteur et demarre l'audio.
    Leve une exception (avec un message clair) a la moindre etape manquante.

    Regroupe les 4 points d'echec possibles pour que l'appelant puisse tout
    reessayer en bloc : au demarrage automatique de Windows, l'ASIO de la SQ
    et VB-Cable peuvent mettre quelques dizaines de secondes a s'enumerer,
    et rien ne garantit qu'ils soient prets au premier essai.
    """
    cfg = autodetect(load_config(config_path))

    if cfg.get("input_device") is None:
        raise RuntimeError("aucune entree ASIO SQ trouvee")
    if cfg.get("main_device") is None:
        raise RuntimeError("aucune sortie virtuelle trouvee (VB-Cable ?)")

    save_config(cfg, config_path)

    # Resolution nom -> index, a chaque essai : l'index peut changer d'une
    # enumeration a l'autre.
    runtime = dict(cfg)
    runtime["input_device"], _ = resolve_device(cfg["input_device"], "input", "Entree ")

    # Le nom enregistre est essaye en premier (il reste le bon dans la
    # grande majorite des cas) ; les autres noms connus de VB-Cable servent
    # de secours s'il a change entre deux mises a jour du pilote.
    candidats_sortie = [cfg["main_device"]] + [
        n for n in VB_CABLE_NAMES if n.upper() != str(cfg["main_device"]).upper()
    ]
    runtime["main_device"], nom_corrige = resolve_device(candidats_sortie, "output", "Sortie ")
    if nom_corrige:
        log(f"Sortie VB-Cable renommee par Windows : \"{cfg['main_device']}\" -> "
            f"\"{nom_corrige}\". config.json mis a jour.")
        cfg["main_device"] = nom_corrige
        save_config(cfg, config_path)

    if runtime["input_device"] is None or runtime["main_device"] is None:
        raise RuntimeError("peripherique introuvable parmi les entrees/sorties disponibles")

    engine = MixerEngine(runtime)
    try:
        default_preset = cfg.get("default_preset")
        if default_preset:
            if apply_preset(engine, default_preset):
                log(f"Preset charge au demarrage : {default_preset}")
            else:
                log(f"Preset par defaut introuvable : presets/{default_preset}.json (demarrage a MUTE)")
        engine.start()

        # sd.InputStream().start() peut reussir sans lever d'exception alors
        # que le pilote ASIO ne declenche jamais vraiment le callback — vu en
        # usage reel au demarrage automatique de Windows : le journal disait
        # "Moteur audio demarre" mais les VU-metres restaient a zero. Sans
        # cette verification, ce faux-demarrage n'etait jamais detecte ni
        # reessaye.
        time.sleep(1.0)
        if engine.in_callbacks == 0:
            raise RuntimeError("le flux ASIO ne declenche aucun callback (pilote pas reellement pret)")
        if engine.main_ring.fill > engine.samplerate * 0.3:
            raise RuntimeError("la sortie ne consomme pas les donnees (verifiez main_device)")
    except Exception:
        # Sans ca, le flux ASIO partiellement ouvert reste accroche et
        # bloque tous les essais suivants (l'ASIO est mono-client).
        engine.stop()
        raise

    return engine, runtime, cfg


def _start_tray_icon(server, port):
    """Icone dans la zone de notification (pres de l'horloge), pour rester
    discret : pas de fenetre ni de bouton dans la barre des taches, juste
    une icone qu'on ouvre ou qu'on arrete au clic droit.

    `server` est le uvicorn.Server (API bas niveau, pas uvicorn.run()) :
    "Quitter" ne fait que poser server.should_exit = True, que la boucle
    de service verifie toute seule a chaque tour — c'est ce qui permet un
    arret propre (engine.stop() dans le finally de main()) plutot qu'un
    kill brutal. Arret propre = code de sortie 0 = demarrer.bat ne le
    reinterprete pas comme un plantage a relancer.

    Tout (chargement de l'image, construction de l'icone, boucle de
    messages Win32) se passe DANS le thread, y compris la construction :
    si quoi que ce soit ici se bloque sur une machine donnee (interaction
    Win32/pystray), ca ne doit jamais empecher le thread principal
    d'atteindre server.run() - l'icone est un confort, jamais une
    condition pour que le serveur web demarre.
    """
    def ouvrir(icon=None, item=None):
        webbrowser.open(f"http://localhost:{port}")

    def quitter(icon, item):
        server.should_exit = True
        icon.stop()

    def _run_tray():
        try:
            image = Image.open(str(RES_DIR / "icone.ico"))
            menu = pystray.Menu(
                pystray.MenuItem("Ouvrir SQ Mixer", ouvrir, default=True),
                pystray.MenuItem("Quitter", quitter),
            )
            pystray.Icon("SQ Mixer", image, "SQ Mixer", menu).run()
        except Exception:
            log("Icone de zone de notification indisponible (sans gravite) :")
            log(traceback.format_exc())

    threading.Thread(target=_run_tray, daemon=True).start()


def main():
    parser = argparse.ArgumentParser(description="Surface de mixage pour Allen & Heath SQ")
    parser.add_argument("--list-devices", action="store_true", help="Lister les peripheriques audio")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG), help="Fichier de configuration")
    parser.add_argument("--port", type=int, default=8770, help="Port du serveur de controle")
    parser.add_argument("--host", default="0.0.0.0", help="Adresse d'ecoute")
    parser.add_argument("--tone", action="store_true",
                        help="Envoie une tonalite 1 kHz a la place du mix (diagnostic)")
    args = parser.parse_args()

    if args.list_devices:
        list_devices()
        return 0

    # Verrou en tout premier, avant meme le controle de port : deux
    # instances demarrees a quelques minutes d'ecart (tache planifiee et
    # entree de registre actives en meme temps, ou double declenchement)
    # se battaient sinon pour le meme peripherique ASIO, mono-client.
    if not _acquire_single_instance_lock():
        log("SQ Mixer tourne deja (verrou pris). Fermeture de cette instance "
            "pour ne pas entrer en collision sur l'ASIO.")
        return 0

    # Au cas ou un AUTRE programme (pas une seconde instance de SQ Mixer)
    # occupe deja le port de controle.
    if _port_in_use(args.host, args.port):
        log(f"SQ Mixer tourne deja sur le port {args.port} (ou un autre programme "
            "l'occupe). Fermeture de cette instance pour ne pas entrer en collision.")
        return 0

    config_path = Path(args.config)

    # Au demarrage automatique de Windows, l'ASIO de la SQ et VB-Cable
    # peuvent mettre jusqu'a une minute ou deux a s'enumerer (USB, pilotes,
    # antivirus qui scanne). Avant, un seul echec ici arretait tout
    # silencieusement (personne devant l'ecran pour le relancer a la main).
    MAX_WAIT = 120
    INTERVAL = 5
    deadline = time.time() + MAX_WAIT
    attempt = 0
    while True:
        attempt += 1
        try:
            engine, runtime, cfg = _detect_and_start(config_path)
            break
        except Exception as exc:
            if time.time() >= deadline:
                log(f"\nDemarrage audio impossible apres {attempt} essai(s) sur {MAX_WAIT}s : {exc}")
                log("Verifiez que : la SQ est allumee et branchee en USB-B,")
                log("que la console et config.json sont sur la meme frequence,")
                log("et qu'aucune autre application ne tient le driver ASIO.")
                return 1
            if attempt == 1:
                log(f"Moteur audio pas encore pret ({exc}).")
                log(f"Nouvel essai toutes les {INTERVAL}s (jusqu'a {MAX_WAIT}s)...")
            time.sleep(INTERVAL)

    engine.tone = args.tone

    out_name = sd.query_devices(runtime["main_device"])["name"].upper()
    if "CABLE" not in out_name and "VB-AUDIO" not in out_name:
        log("\n*** ATTENTION : la sortie n'est pas un cable virtuel. ***")
        log(f"*** Le son ira vers \"{sd.query_devices(runtime['main_device'])['name']}\" ***")
        log("*** et non vers OBS. Corrigez main_device dans config.json. ***\n")

    in_dev = sd.query_devices(runtime["input_device"])
    out_dev = sd.query_devices(runtime["main_device"])
    log(f"\nMoteur audio demarre  -  {engine.samplerate} Hz, {engine.n_in} canaux"
        + (f" (essai {attempt})" if attempt > 1 else ""))
    log(f"  entree  : [{runtime['input_device']}] {in_dev['name']}")
    log(f"  sortie  : [{runtime['main_device']}] {out_dev['name']}")
    if args.tone:
        print("\n  *** MODE TONALITE : 1 kHz envoye a la place du mix. ***")
        print("  *** Si OBS ne bouge pas, le probleme n'est pas dans le mixage. ***")

    try:
        import websockets  # noqa: F401
    except ImportError:
        print("\n*** ATTENTION : le paquet 'websockets' est absent. ***")
        print("Les VU-metres resteront figes. Corrigez avec :")
        print("    pip install websockets\n")

    def monitor_loop():
        while True:
            time.sleep(2.0)
            m = engine.meters()
            loud = max(range(engine.n_in), key=lambda i: engine.peaks[i])
            line = (
                f"\rtampon {m['fill_ms']:6.1f} ms | "
                f"sous-alim {m['underruns']:5d} | debord {m['overruns']:5d} | "
                f"max canal {loud + 1:2d} {m['channels'][loud]:6.1f} dB | "
                f"sortie {m['main'][0]:6.1f} dB"
            )
            if engine.callback_errors or engine.write_errors:
                line += f" | ERREURS {engine.callback_errors}/{engine.write_errors}"
            sys.stdout.write(line)
            sys.stdout.flush()
            if engine.last_error:
                print(f"\n    {engine.last_error}")
                engine.last_error = None

    threading.Thread(target=monitor_loop, daemon=True).start()

    print(f"Surface de controle   ->  http://localhost:{args.port}")
    print("Depuis une tablette sur le meme reseau, utilisez l'IP de ce PC.\n")

    app = build_app(engine, config_path)
    config = uvicorn.Config(app, host=args.host, port=args.port, log_level="warning")
    server = uvicorn.Server(config)
    _start_tray_icon(server, args.port)
    log("Serveur web : demarrage...")
    try:
        server.run()
    except Exception as exc:
        # Sans ce log, un echec ici (port deja pris malgre le controle plus
        # haut, droits reseau, etc.) ne laissait aucune trace : le moteur
        # audio avait deja journalise son succes, et plus rien ensuite.
        log(f"\nServeur web : impossible de demarrer sur le port {args.port} : {exc}")
        return 1
    finally:
        engine.stop()
    return 0


def _run():
    try:
        code = main()
    except Exception:
        # Filet de securite : sans ca, une erreur non prevue ailleurs dans
        # le code plantait le processus avec une trace Python brute,
        # invisible au lancement automatique (fenetre cachee) et sans
        # retour dans journal.log. demarrer.bat relance tout le processus
        # quand main() renvoie un code non nul, donc ne jamais planter ici
        # est ce qui permet au reessai automatique de s'enclencher.
        log("\n*** Erreur inattendue, SQ Mixer s'arrete. ***")
        log(traceback.format_exc())
        code = 1
    if getattr(sys, "frozen", False) and code != 0:
        input("\nUne erreur est survenue. Appuyez sur Entree pour fermer.")
    return code


if __name__ == "__main__":
    sys.exit(_run())
