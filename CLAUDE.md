# SQ Mixer

Surface de mixage pour console Allen & Heath SQ-5 sous Windows. Prend les
32 canaux ASIO de la console, applique un mixage pilotable depuis un
navigateur, et renvoie un bus stéréo vers OBS via un câble audio virtuel.

Usage réel : régie de culte à l'ICC (Impact Centre Chrétien). Le mixage se
fait en direct, pendant le service. Une panne pendant un direct n'est pas
rattrapable — la robustesse prime sur la latence ou l'élégance.

```
SQ-5 (USB-B) ──ASIO 32 ch──▶ sq_mixer.py ──stéréo──▶ VB-Cable ──▶ OBS
                                  │
                                  └──stéréo (PFL)──▶ casque du PC
```

## Pourquoi ce projet existe

Sous Windows, le pilote Allen & Heath n'expose que **4 paires stéréo en WDM**
(SQ 1&2, 3&4, 5&6, 7&8), alors que la couche ASIO donne accès aux 32 canaux.
OBS ne sait pas lire l'ASIO nativement, et le plugin `obs-asio` n'est plus
maintenu depuis OBS 30. Cette application fait le pont.

Sur macOS le problème ne se pose pas : la SQ est class-compliant Core Audio.

## Structure

| Fichier | Rôle |
|---|---|
| `sq_mixer.py` | Moteur audio + serveur FastAPI + icône de zone de notification. Tout le back-end. |
| `ui.html` | Surface de contrôle, servie sur `/`. HTML/CSS/JS sans dépendance. |
| `config.json` | Périphériques et réglages globaux. **Noms**, pas d'index. |
| `presets/` | Presets de niveaux, un JSON par preset. |
| `journal.log` | Généré par `log()` : trace des démarrages/erreurs, utile quand personne n'est devant la console (lancement automatique). |
| `test_asio.py` | Diagnostic entrée : affiche les niveaux des 32 canaux en console. |
| `test_sortie.py` | Diagnostic sortie : envoie une tonalité 1 kHz vers VB-Cable. |
| `demarrer.bat` | Lancement : venv, dépendances, moteur, navigateur. Relance le moteur automatiquement (30s) s'il s'arrête de façon inattendue. |
| `demarrage_auto.bat` | Pose/retire l'auto-lancement de `demarrer.bat` via `demarrer_cache.vbs` (sans fenetre) : tâche planifiée (`schtasks`, déclencheur `onlogon`), avec repli sur `HKCU\...\Run` si refusée. |
| `demarrer_cache.vbs` | `WScript.Shell.Run ..., 0, False` : lance `demarrer.bat` sans fenêtre ni icône dans la barre des tâches. |
| `mettre_a_jour.bat` | Recale le dossier sur `origin/main` (GitHub) sans toucher `config.json`/`presets/`. |
| `construire_exe.bat` | Compile un exécutable autonome via PyInstaller. |
| `creer_raccourci.bat` | Crée le raccourci bureau (via `demarrer_cache.vbs`, sans console visible). |

## Architecture du moteur

**Entrée** : `sd.InputStream` en callback sur le driver ASIO de la SQ.
Le callback calcule les crêtes par canal, applique deux matrices de gain
`(32, 2)` — une pour le bus principal, une pour le casque — puis pousse le
résultat dans un tampon circulaire.

**Sortie** : un thread dédié lit le tampon et écrit dans `sd.OutputStream`
en **mode bloquant**, sans callback.

**Matrices** : `rebuild_matrices()` construit un nouveau tableau puis remplace
la référence. Les callbacks lisent toujours une matrice cohérente, sans
verrou. Un fondu linéaire sur un bloc évite les clics au changement.

**PFL** : l'écoute casque est pré-fader et pré-mute, et n'affecte **jamais**
le bus envoyé à OBS. Comportement de console, volontaire.

## Pièges déjà rencontrés — ne pas les réintroduire

Ces points ont coûté plusieurs heures de débogage. Ils sont tous commentés
dans le code, mais les voici rassemblés.

**`SD_ENABLE_ASIO` avant l'import.** sounddevice livre deux DLL PortAudio ;
celle **sans** ASIO est chargée par défaut. Sans
`os.environ["SD_ENABLE_ASIO"] = "1"` placé avant `import sounddevice`,
aucune API ASIO n'apparaît et les 32 canaux sont invisibles.

**Jamais d'index de périphérique en configuration.** Les index PortAudio
changent d'une session à l'autre selon les périphériques présents. Un
`main_device: 42` qui désignait CABLE Input a fini par pointer sur
`SQ 7&8`, renvoyant tout l'audio dans la console. `config.json` stocke des
**noms**, résolus en index au démarrage par `resolve_device()`.

**Sortie en écriture bloquante, pas en callback.** Avec un callback de
sortie, toute exception tuait le flux silencieusement : le tampon saturait
à 500 ms et plus rien ne sortait, sans le moindre message. Le thread en
écriture bloquante est tolérant et diagnosticable.

**Le paquet `websockets` est requis.** FastAPI et uvicorn seuls ne gèrent
pas les WebSockets. Sans lui, les VU-mètres restent figés alors que les
faders fonctionnent — symptôme trompeur.

**L'ASIO est mono-client.** Si Reaper, FL Studio ou `test_asio.py` tient le
driver, le mixeur ne démarrera pas. ASIO4ALL et FL Studio ASIO sont installés
sur la machine de régie.

**Panoramique au centre par défaut.** Un premier jet plaçait les canaux
impairs à gauche et les pairs à droite pour préserver les paires stéréo.
Résultat : chaque source mono ne sortait que d'un côté, et une jauge sur
deux restait vide. Les sources sont mono par défaut.

**Toute exception dans un callback audio doit être capturée.** PortAudio
arrête le flux sans rien dire.

**Preset charge automatiquement au demarrage.** `main()` applique
`cfg["default_preset"]` (via `apply_preset()`) juste apres avoir construit
`MixerEngine`, avant `engine.start()` : le mix part directement sur les
niveaux du dernier preset enregistre, plutot que tout MUTE. Ce n'est plus
la demarche "rien ne part par surprise" du depart — choix explicite de
l'utilisateur pour ne plus recaler les niveaux a chaque lancement. Pour
revenir au demarrage prudent, vider `default_preset` dans `config.json`.

**Pas de raccourci dans le dossier Demarrage pour l'auto-lancement.**
Premiere version de `demarrage_auto.bat` : Windows (ou un antivirus) peut
desactiver silencieusement un raccourci du dossier Demarrage — aucune
erreur, aucun message, ca ne se voit meme pas au double-clic manuel du
script qui l'a cree. Ca s'est reproduit malgre un raccourci confirme
present. `demarrage_auto.bat` utilise desormais `schtasks` (declencheur
`onlogon`, `/rl limited`) : la tache a un historique consultable dans le
Planificateur de taches, contrairement a un raccourci.

**`schtasks` peut aussi etre refuse.** Constate en usage reel (PC de
regie gere) : `schtasks /create` echoue avec "Erreur : Acces refuse",
meme avec `/rl limited` et sans avoir besoin d'admin habituellement —
politique locale ou antivirus qui bloque la creation de taches
planifiees specifiquement. `demarrage_auto.bat` detecte l'echec et se
rabat automatiquement sur une entree `HKCU\Software\Microsoft\Windows\
CurrentVersion\Run`, qui n'a jamais besoin de droits admin et est
rarement bloquee (mecanisme utilise par la plupart des applications
grand public pour se lancer au demarrage).

**`start /min` ne suffit pas a empecher une fermeture accidentelle.**
Premiere version : `cmd /c start "" /min "demarrer.bat"` (le premier
`""` est le titre vide attendu par `start` avant la commande — sans
lui, `start` prend le chemin cible pour un titre). Ca reduit bien la
fenetre, mais elle reste une icone cliquable dans la barre des taches,
fermable par megarde pendant un direct. Pour une fenetre vraiment
invisible (aucune icone), il faut `WScript.Shell.Run commande, 0,
False` depuis un `.vbs` (`demarrer_cache.vbs`) : `schtasks`/`reg`
pointent sur `wscript.exe "demarrer_cache.vbs"`, qui lance lui-meme
`demarrer.bat` cache. Le navigateur n'est pas concerne (commande
separee lancee par `demarrer.bat`) : il reste la seule interface
visible, et la fermer ne tue pas le moteur audio — contrairement a la
console, d'ou l'interet de la rendre impossible a atteindre par erreur.
Ecrit inline dans la commande `schtasks`/`reg`, jamais via une variable
`set` intermediaire : la chaine contient des guillemets echappes
(`\"`) qui ne survivent pas franchement a un aller-retour par une
variable d'environnement batch.

**Le moteur audio doit reessayer, pas echouer une seule fois.** Constate
en usage reel : au lancement automatique de Windows, l'ASIO de la SQ et
VB-Cable ne sont pas toujours enumeres a temps (course avec l'USB, les
pilotes, un antivirus qui scanne au demarrage) — et ca a pu se degrader
"depuis quelques jours" sans rien changer au code, juste a cause du
timing de boot qui a derive. Avant, `main()` echouait une seule fois et
s'arretait : personne devant l'ecran au demarrage automatique pour
relancer a la main, donc le serveur HTTP ne demarre jamais et le
navigateur voit `ERR_CONNECTION_REFUSED` indefiniment, meme en
rechargeant. `_detect_and_start()` regroupe la detection + construction
+ demarrage, et `main()` la reessaie toutes les 5s pendant 2 minutes
avant d'abandonner. Sur echec, `engine.stop()` est appele avant de
reessayer : sans ca, un flux ASIO partiellement ouvert reste accroche
et bloque tous les essais suivants (l'ASIO est mono-client). Tout est
aussi journalise dans `journal.log` (voir `log()`), puisque personne
ne voit la console au demarrage automatique.

**"Demarre" ne veut pas dire "recoit du son".** Suite directe du piege
precedent : meme avec les reessais, `journal.log` a montre un demarrage
"reussi" (aucune exception, peripheriques trouves) alors que les
VU-metres restaient a zero — intermittent, certains demarrages
seulement. `sd.InputStream().start()` peut reussir sans jamais
declencher le callback audio si le pilote ASIO n'est pas *reellement*
pret, meme s'il repond deja a l'enumeration (`resolve_device()` le
trouve, mais ca ne verifie que la presence dans la liste, pas l'etat
interne du pilote). `MixerEngine.in_callbacks` compte les appels reels
a `_input_callback` ; `_detect_and_start()` attend 1s apres
`engine.start()` et leve une exception si ce compteur est encore a
zero (ou si `main_ring` ne se vide pas), ce qui declenche un reessai
au lieu de se declarer faussement demarre. Le meme compteur permettrait
de detecter un decrochage en cours de route (pas encore fait : seul le
demarrage est verifie aujourd'hui).

**Une instance fantome bloque la suivante, en silence.** La tache
planifiee (`demarrage_auto.bat`) relance l'appli a *chaque ouverture de
session*, pas seulement au premier demarrage de Windows. Si une
instance precedente tourne encore (fenetre jamais fermee, session
jamais vraiment close), la nouvelle demarrait quand meme tout le
moteur audio — `journal.log` montrait un demarrage audio reussi — puis
`uvicorn.run()` echouait au moment de prendre le port 8770 (deja
occupe par l'ancienne instance), sans que ca soit jamais journalise
(cette ligne n'utilisait que `print()`) : plantage silencieux, aucune
trace, symptome qui ressemblait a tort a un echec de demarrage audio.
`main()` teste maintenant le port AVANT de toucher a l'audio
(`_port_in_use()`) : si une instance tourne deja, la nouvelle se
retire proprement (`return 0`, pas une erreur) au lieu de se battre
pour le port et pour l'ASIO (mono-client). `uvicorn.run()` est aussi
desormais dans un `try/except` qui journalise, pour ne plus jamais
perdre la trace d'un echec a ce niveau.

**VB-Cable change le nom qu'il expose a Windows.** Constate en usage
reel : apres une mise a jour du pilote, le peripherique que Windows
affichait comme "CABLE Input" est redevenu un "Haut-parleurs" generique
(le nom technique que PortAudio lit n'est pas force le nom "convivial"
affiche dans Parametres > Son), et un second peripherique est apparu a
cote ("CABLE In 16 Ch", une variante multicanal du meme pilote). Un nom
fige dans `config.json` ne se resout alors plus JAMAIS, quel que soit
le nombre de reessais (`resolve_device()` cherche un nom exact, pas un
etat transitoire). `resolve_device()` accepte maintenant une LISTE de
noms candidats (`VB_CABLE_NAMES`), essayes dans l'ordre ; si le nom
enregistre echoue mais qu'un nom de secours marche, `config.json` est
corrige automatiquement (log explicite : "Sortie VB-Cable renommee par
Windows"). Piege au passage : classer les candidats de sortie par
"le plus de canaux" (comme pour l'entree ASIO, ou on veut les 32 canaux
complets) aurait fait choisir a tort le "CABLE In 16 Ch" plutot que le
vrai cable stereo — le tri de sortie privilegie desormais le peripherique
le plus proche de 2 canaux, pas le plus gros.

**Deux couches de reessai : le process Python, puis le `.bat`.**
`_detect_and_start()` couvre les echecs connus (peripherique pas pret,
port deja pris) pendant 2 minutes a l'INTERIEUR du process Python. Mais
si `main()` renvoie quand meme un code d'erreur — bug non prevu,
peripherique debranche en cours de route, n'importe quoi d'autre —
`demarrer.bat` relance desormais tout le process indefiniment (30s
entre chaque essai), au lieu de s'arreter sur un `pause` qui ne sert a
rien en lancement cache (personne pour l'appuyer). Cote Python,
`_run()` entoure `main()` d'un `try/except Exception` qui journalise
toute erreur imprevue avant de renvoyer 1 : sans ca, une exception non
geee plantait le process avec une trace brute, invisible en fenetre
cachee et absente de `journal.log` — `demarrer.bat` n'aurait meme pas
su qu'il fallait reessayer. Les deux couches sont necessaires : l'une
sans l'autre laisse un trou (le `.bat` ne peut pas reessayer une
exception Python qu'il ne voit jamais sous forme de code de sortie
non nul propre).

**Une tache/entree de demarrage deja posee ne se met pas a jour toute
seule — mais ne jamais la reecrire depuis elle-meme.** Constate en usage
reel : apres le passage de `start /min` a `demarrer_cache.vbs` (fenetre
vraiment cachee), la console continuait de s'afficher au demarrage
automatique — la tache planifiee deja enregistree pointait encore sur
l'ancienne commande ; modifier le code ne la reecrit pas, il faut
relancer `demarrage_auto.bat` a la main, ce qui a ete oublie.

Premier correctif (revenu dessus) : faire reecrire la tache par
`demarrer.bat` lui-meme a chaque lancement. Ca a cause une regression
pire que le probleme d'origine (localhost injoignable, demarrage qui
semblait plante) : `demarrer.bat` est invoque PAR cette tache planifiee
quand elle se declenche automatiquement, donc ce correctif la faisait
se reecrire elle-meme pendant qu'une de ses propres instances tournait
(`uvicorn.run()` ne rend jamais la main) — cas limite connu pour bloquer
ou ralentir le Planificateur de taches.

La resynchronisation vit desormais dans `mettre_a_jour.bat`, qui ne
tourne jamais depuis la tache elle-meme (invoque seulement a la main) :
meme comportement souhaite (reecrire la tache/l'entree de registre si
l'une des deux existe deja, jamais d'activation depuis zero), sans le
risque de self-modification. Retenir pour la prochaine idee du genre :
une tache planifiee ne doit jamais modifier sa propre definition depuis
l'interieur d'une instance qu'elle a elle-meme declenchee.

**Deux instances qui se battent pour l'ASIO ressemblent a un
peripherique introuvable, pas a une collision.** Constate en usage
reel, grace a `journal.log` sur plusieurs semaines : des series de
"peripherique introuvable" qui duraient 30+ minutes (bien plus que les
2 minutes de reessai normales), et au moins une fois le message de
collision de port attendu, deux demarrages a ~2 minutes d'ecart. Cause
racine probable : tache planifiee ET entree de registre actives EN
MEME TEMPS (la synchronisation dans `mettre_a_jour.bat` reecrivait
chacune des deux si elle existait deja, sans jamais forcer l'exclusion
mutuelle) — deux instances demarraient a chaque ouverture de session,
et se disputaient le meme flux ASIO (mono-client), chacune arrachant
l'autre de l'appareil tour a tour. `_port_in_use()` seul ne protegeait
pas contre ca : il y a un long trou entre "le port est libre" (teste
tot, avant l'audio) et "le port est reellement pris" (`uvicorn.run()`,
tout a la fin) — largement le temps pour une seconde instance de
demarrer et de rentrer en collision sur l'ASIO plutot que sur le port.
Deux corrections complementaires : `_acquire_single_instance_lock()`
(verrou `msvcrt.locking`, pris en tout premier dans `main()`, tenu
pendant toute la vie du processus, libere automatiquement par Windows
meme en cas de plantage brutal — pas de fichier-fantome a nettoyer) ;
et `mettre_a_jour.bat` qui ne garde desormais plus qu'UNE methode
d'auto-demarrage a la fois (si la tache planifiee existe, l'entree de
registre est supprimee, jamais les deux en parallele).

**Icone de zone de notification, pas la barre des taches.** Demande
explicite de l'utilisateur apres le passage en fenetre cachee : il veut
un signe de vie discret, mais PAS absent (contrairement au choix
precedent). `_start_tray_icon()` (pystray + Pillow, seule exception a
"pas de framework au-dela de...") tourne dans un thread daemon, avec un
menu "Ouvrir" (navigateur) et "Quitter". Le point important :
`uvicorn.run()` a ete remplace par l'API bas niveau
(`uvicorn.Config`/`uvicorn.Server`) pour que "Quitter" puisse poser
`server.should_exit = True` et laisser le serveur s'arreter proprement
(donc `engine.stop()` dans le `finally`, donc code de sortie 0) — un
`uvicorn.run()` classique ne donne aucune prise pour l'arreter depuis
un thread externe. Code de sortie 0 est essentiel : sinon
`demarrer.bat` interprete un "Quitter" volontaire comme un plantage et
relance l'appli 30s plus tard, rendant le bouton Quitter inutile.

**La construction de l'icone doit aussi se faire DANS le thread, pas
seulement `.run()`.** Vu en usage reel : `journal.log` montrait
"Moteur audio demarre" (succes complet, verifie) puis plus rien — pas
d'erreur, pas de plantage, le processus restait visiblement vivant
(fichiers du dossier verrouilles) mais `localhost:8770` ne repondait
jamais. Premiere version de `_start_tray_icon()` : seul `icon.run()`
tournait dans le thread, mais `Image.open()` et la construction de
`pystray.Icon(...)` restaient dans le thread PRINCIPAL, juste avant
`server.run()` — un blocage ou une lenteur Win32/pystray a cet endroit,
sur cette machine precise, aurait empeche le serveur web de demarrer
sans jamais rien journaliser ni planter. Tout (chargement d'image,
construction, boucle de messages) doit etre dans le thread pour que
l'icone soit strictement un confort, jamais une condition de demarrage
du serveur. Un `log("Serveur web : demarrage...")` juste avant
`server.run()` permettrait, si ca se reproduisait ailleurs, de voir
immediatement si le blocage est avant ou apres ce point.

## Réglages côté console (hors code, mais bloquants)

Ces réglages SQ conditionnent la présence de signal sur l'USB :

- `Setup` > `Audio` > `Digital I/O` : **USB Sample Rate = 48 kHz**, doit
  correspondre à `samplerate` dans `config.json`
- `Routing` > `Direct Out` : **Follow Mute**, **Follow DCA Mute** et
  **Follow Mute Group** sur **Off**, sinon rien ne part vers l'USB quand un
  canal est coupé en salle
- `I/O` > `USB B` : patch des canaux vers les sends USB. L'ordre défini ici
  est celui des tranches 1 à 32 de l'interface.

Patch actuel : 1 Pasteur, 2 Lead, 3 Mode 0, 4 Mode, 5 Tyrios, 6 M1, 7 M2,
8 M3. Les canaux 9 à 32 ne sont pas patchés.

## Conventions

- Python 3.10+, pas de framework au-delà de
  FastAPI/uvicorn/sounddevice/numpy/pystray/Pillow (ces deux derniers
  uniquement pour l'icône de zone de notification)
- Commentaires et messages utilisateur **en français, sans accents** dans les
  sorties console (l'encodage `cmd.exe` de Windows les mange)
- `ui.html` reste un fichier unique sans CDN : la régie doit fonctionner sans
  réseau le dimanche matin
- Pas de `localStorage` pour l'état partagé — le serveur est la source de vérité
- Aucun EQ ni compresseur dans l'application : la SQ le fait mieux

## Commandes

```bash
python sq_mixer.py                  # lancement normal
python sq_mixer.py --list-devices   # lister les périphériques
python sq_mixer.py --tone           # tonalité 1 kHz à la place du mix
python test_asio.py                 # diagnostic entrée
python test_sortie.py               # diagnostic sortie
```

La ligne d'état affichée toutes les deux secondes donne tampon, coupures,
canal le plus fort et niveau de sortie. Un tampon stable entre 10 et 40 ms
avec des compteurs à zéro signifie que le moteur est sain.

## Pistes non traitées

- Sauvegarde automatique de l'état à chaque modification (aujourd'hui il faut
  enregistrer un preset à la main, et un redémarrage remet tout sur MUTE/OFF)
- Réécriture du cœur audio en C++/JUCE si le Python montre ses limites sur
  une machine chargée
- Groupes de mute et DCA
- Verrouillage de l'interface pendant un direct, pour éviter les fausses
  manœuvres
