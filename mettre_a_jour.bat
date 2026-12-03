@echo off
REM Met a jour ce dossier depuis GitHub (tshibanda/sq-mixer).
REM Ne touche jamais config.json ni presets\*.json : ils sont ignores par
REM git (etat propre a cette machine de regie).
setlocal
cd /d "%~dp0"

git --version >nul 2>&1
if errorlevel 1 (
    echo [ERREUR] git est introuvable. Installez-le depuis git-scm.com
    pause
    exit /b 1
)

if not exist ".git" (
    echo Premiere mise a jour : rattachement au depot GitHub...
    git init
    git remote add origin https://github.com/tshibanda/sq-mixer.git
) else (
    echo Depot deja rattache.
)

echo Recuperation des dernieres modifications...
git fetch origin main
if errorlevel 1 (
    echo.
    echo [ERREUR] Impossible de contacter GitHub. Verifiez la connexion internet.
    goto :fin
)

git checkout -f -B main origin/main
git branch --set-upstream-to=origin/main main >nul 2>&1

REM Si l'auto-demarrage est deja active (tache planifiee ou entree de
REM registre), on le reecrit avec la commande actuelle : sinon, un
REM changement du mecanisme de lancement ne s'applique qu'apres avoir
REM repense a relancer demarrage_auto.bat a la main. Fait ICI, jamais
REM depuis demarrer.bat : reecrire une tache planifiee pendant qu'une de
REM ses instances tourne (le cas depuis la tache elle-meme) peut bloquer
REM le Planificateur de taches. mettre_a_jour.bat, lui, ne tourne jamais
REM depuis la tache. Si rien n'est configure (jamais active, ou
REM desactive expres), on ne touche a rien.
REM
REM IMPORTANT : une seule methode a la fois. Les deux en meme temps (vu en
REM usage reel) font demarrer DEUX instances a chaque ouverture de
REM session, qui se battent pour le meme peripherique ASIO, mono-client -
REM cause confirmee de series d'echecs "peripherique introuvable" qui
REM duraient bien plus longtemps que les 2 minutes de reessai normales.
if exist "demarrer_cache.vbs" (
    schtasks /query /tn "SQ Mixer" >nul 2>&1
    if not errorlevel 1 (
        schtasks /create /tn "SQ Mixer" /tr "wscript.exe \"%~dp0demarrer_cache.vbs\"" /sc onlogon /rl limited /f >nul 2>&1
        reg delete "HKCU\Software\Microsoft\Windows\CurrentVersion\Run" /v "SQ Mixer" /f >nul 2>&1
    ) else (
        reg query "HKCU\Software\Microsoft\Windows\CurrentVersion\Run" /v "SQ Mixer" >nul 2>&1
        if not errorlevel 1 (
            reg add "HKCU\Software\Microsoft\Windows\CurrentVersion\Run" /v "SQ Mixer" /t REG_SZ /d "wscript.exe \"%~dp0demarrer_cache.vbs\"" /f >nul 2>&1
        )
    )
)

echo.
echo Mise a jour terminee. Relancez demarrer.bat.

:fin
echo.
pause
endlocal
