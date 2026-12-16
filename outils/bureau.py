#!/usr/bin/env python3
"""Le bureau, indépendant de tout assistant.

Un assistant n'a qu'une chose à faire : déposer sa fiche dans
vue/sessions/<id>.js et la rafraîchir (son « battement »). Ce programme fait
le reste, peu importe qui a déposé la fiche :

  - il sert la page sur http://127.0.0.1:8765/bureau.html ;
  - il écrit vue/registre.js, la liste des sessions ouvertes, à partir des fiches ;
  - il garde l'anti-veille en marche tant qu'une session travaille.

Il n'en tourne qu'un à la fois.

    python outils/bureau.py              # dans cette fenêtre, jusqu'à Ctrl+C
    python outils/bureau.py --demarrer   # en arrière-plan ; ne fait rien s'il tourne déjà
    python outils/bureau.py --arreter
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import threading
import time
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

RACINE = Path(__file__).resolve().parent.parent
VUE = RACINE / "vue"
SESSIONS = VUE / "sessions"
ANTI_VEILLE = RACINE / "outils" / "rester_eveille.ps1"

HOTE = "127.0.0.1"  # ce poste seulement
PORT = 8765
PORT_VERROU = 8766  # tenu par le programme en marche : un deuxième s'arrête là
ORDRE_ARRET = b"arreter"

TOUR = 1  # secondes entre deux lectures des fiches
SILENCE = 60_000  # ms ; comme SILENCE dans vue/bureau.html
OUBLI = 120_000  # ms sans battement : la session quitte le registre
MENAGE = 60  # tours entre deux ménages des fiches
DELAI_FERMEE = 120  # secondes : la fiche d'une session fermée est effacée
DELAI_ABANDON = 3600  # secondes : une fiche que plus personne ne réécrit aussi
IMMOBILE = 3_600_000  # ms sans rien de neuf dans une fiche : elle ne retient plus la veille
AGE_TARIFS = 7 * 86400  # secondes : passé cet âge, vue/tarifs.js est rechargé
ESSAI_TARIFS = 3600  # secondes entre deux essais (sans réseau, on n'insiste pas)


class Page(SimpleHTTPRequestHandler):
    def log_message(self, *_args) -> None:
        pass  # chaque requête serait notée, deux fois par seconde


class Serveur(ThreadingHTTPServer):
    # Sinon, Windows laisserait deux serveurs partager le port, sans erreur.
    allow_reuse_address = False
    daemon_threads = True


def servir(arret: threading.Event) -> None:
    """Sert la page. Si le port est pris, réessaie : on prend le relais quand il se libère."""
    page = partial(Page, directory=str(VUE))
    while not arret.is_set():
        try:
            with Serveur((HOTE, PORT), page) as serveur:
                serveur.serve_forever()
        except OSError:
            arret.wait(10)


class AntiVeille:
    """Lance rester_eveille.ps1 quand une session travaille, l'arrête au repos."""

    def __init__(self) -> None:
        self.enfant: subprocess.Popen | None = None

    def regler(self, isActif: bool) -> None:
        if self.enfant and self.enfant.poll() is not None:
            self.enfant = None
        if isActif and not self.enfant:
            try:
                self.enfant = subprocess.Popen(
                    [
                        "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                        "-File", str(ANTI_VEILLE), "-Surveille", str(os.getpid()),
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
            except OSError:
                pass  # PowerShell absent : la page dira « inactif »
        elif not isActif and self.enfant:
            # Windows rétablit la veille à la mort du script.
            self.enfant.terminate()
            self.enfant = None


def lire_fiche(chemin: Path) -> dict | None:
    """Une fiche qui s'écrit en ce moment se lit mal : None, on garde la précédente."""
    try:
        brut = chemin.read_text(encoding="utf-8")
        etat = json.loads(brut[brut.index("] = ") + 4 : brut.rindex(";")])
    except (OSError, ValueError):
        return None
    return etat if isinstance(etat, dict) else None


def travaille(etat: dict) -> bool:
    """Un rédacteur en attente (enAttente) est assis, mais il ne travaille pas :
    il ne retient pas la veille."""
    gestionnaire = etat.get("claude") or {}
    return (
        bool(gestionnaire.get("isWorking"))
        or (gestionnaire.get("attente") or 0) > 0
        or any(not agent.get("fini") and not agent.get("enAttente") for agent in etat.get("agents") or [])
    )


def empreinte(etat: dict) -> str:
    """Ce qui bouge quand une session travaille pour vrai : le gestionnaire, ses
    agents, le journal. Pas le battement ni les jauges, qui changent avec l'heure."""
    return json.dumps([etat.get("claude"), etat.get("agents"), etat.get("journal")], sort_keys=True)


def lire_sessions(connues: dict[str, dict]) -> dict[str, dict]:
    fiches = {}
    for chemin in SESSIONS.glob("*.js"):
        etat = lire_fiche(chemin) or connues.get(chemin.stem)
        if etat:
            fiches[chemin.stem] = etat
    return fiches


def faire_menage() -> None:
    """Efface les fiches qui ne servent plus : celles d'une session fermée, et
    celles que plus personne ne réécrit (VS Code fermé d'un coup, plantage).
    L'âge est celui du fichier. demo.js reste."""
    maintenant = time.time()
    for chemin in SESSIONS.glob("*.js"):
        if chemin.name == "demo.js":
            continue
        try:
            age = maintenant - chemin.stat().st_mtime
            if age <= DELAI_FERMEE:
                continue
            etat = lire_fiche(chemin)
            if age > DELAI_ABANDON or (etat and etat.get("fermee")):
                chemin.unlink()
        except OSError:
            continue  # lue ou réécrite en ce moment : au prochain passage


dernier_essai_tarifs = 0.0


def rafraichir_tarifs() -> None:
    """Recharge les tarifs d'Anthropic s'ils ont plus d'une semaine, ou s'ils
    manquent. Dans un fil à part : le réseau ne retarde ni le registre ni la veille."""
    global dernier_essai_tarifs
    import tarifs  # outils/tarifs.py, à côté de ce fichier

    try:
        age = time.time() - tarifs.FICHIER.stat().st_mtime
    except OSError:
        age = AGE_TARIFS + 1
    if age <= AGE_TARIFS or time.time() - dernier_essai_tarifs < ESSAI_TARIFS:
        return
    dernier_essai_tarifs = time.time()
    threading.Thread(target=tarifs.recharger, daemon=True).start()


def ecrire_registre(texte: str) -> bool:
    """Écrit d'un seul coup : la page ne lit jamais un registre à moitié écrit."""
    chemin = VUE / "registre.js"
    brouillon = VUE / "registre.js.tmp"
    try:
        brouillon.write_text(texte, encoding="utf-8")
        os.replace(brouillon, chemin)
    except OSError:
        return False  # la page le lit peut-être : on réessaie au prochain tour
    return True


def tourner(arret: threading.Event, anti_veille: AntiVeille) -> None:
    fiches: dict[str, dict] = {}
    dernier = ""
    tours = 0
    # Par session : son empreinte, et quand elle a changé pour la dernière fois.
    # Une session « au travail » dont plus rien ne bouge depuis une heure (un
    # outil pendu, une fin de tour jamais entendue) ne retient plus la veille.
    bouge: dict[str, tuple[str, int]] = {}
    while not arret.wait(TOUR):
        try:
            if tours % MENAGE == 0:
                faire_menage()
                rafraichir_tarifs()
            tours += 1
            maintenant = int(time.time() * 1000)
            fiches = lire_sessions(fiches)
            registre = {}
            isActif = False
            for identifiant, etat in fiches.items():
                battement = etat.get("battement", 0)
                age = maintenant - battement
                if etat.get("fermee") or age > OUBLI:
                    continue
                registre[identifiant] = {"projet": etat.get("projet"), "battement": battement}
                trace = empreinte(etat)
                if bouge.get(identifiant, ("", 0))[0] != trace:
                    bouge[identifiant] = (trace, maintenant)
                isImmobile = maintenant - bouge[identifiant][1] > IMMOBILE
                isActif = isActif or (age <= SILENCE and travaille(etat) and not isImmobile)
            bouge = {i: b for i, b in bouge.items() if i in registre}
            anti_veille.regler(isActif)
            texte = f"window.BUREAU_REGISTRE = {json.dumps(registre, ensure_ascii=False)};\n"
            if texte != dernier and ecrire_registre(texte):
                dernier = texte
        except Exception:  # une fiche étrange ne doit pas éteindre le bureau
            continue


def attendre_ordres(verrou: socket.socket, arret: threading.Event) -> None:
    while True:
        connexion, _ = verrou.accept()
        with connexion:
            connexion.settimeout(1)
            try:
                if connexion.recv(16) == ORDRE_ARRET:
                    arret.set()
            except OSError:
                pass


def vit() -> bool:
    try:
        socket.create_connection((HOTE, PORT_VERROU), timeout=1).close()
    except OSError:
        return False
    return True


def lancer() -> int:
    verrou = socket.socket()
    try:
        verrou.bind((HOTE, PORT_VERROU))
    except OSError:
        print("Le bureau tourne déjà.")
        return 0
    verrou.listen()

    arret = threading.Event()
    anti_veille = AntiVeille()
    SESSIONS.mkdir(parents=True, exist_ok=True)
    threading.Thread(target=attendre_ordres, args=(verrou, arret), daemon=True).start()
    threading.Thread(target=servir, args=(arret,), daemon=True).start()
    print(f"Bureau ouvert : http://{HOTE}:{PORT}/bureau.html")
    try:
        tourner(arret, anti_veille)
    except KeyboardInterrupt:
        pass
    finally:
        anti_veille.regler(False)
    return 0


def demarrer() -> int:
    if vit():
        print("Le bureau tourne déjà.")
        return 0
    # pythonw : sans fenêtre. Détaché : il survit à ce qui l'a lancé, Claude Code compris.
    sans_fenetre = Path(sys.executable).with_name("pythonw.exe")
    python = sans_fenetre if sans_fenetre.exists() else Path(sys.executable)
    detache = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    for options in (detache | subprocess.CREATE_BREAKAWAY_FROM_JOB, detache):
        try:
            subprocess.Popen(
                [str(python), str(Path(__file__).resolve())],
                cwd=RACINE,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=options,
                close_fds=True,
            )
        except OSError:
            continue  # certains parents interdisent de quitter leur groupe
        print(f"Bureau ouvert : http://{HOTE}:{PORT}/bureau.html")
        return 0
    print("Le bureau n'a pas pu démarrer.", file=sys.stderr)
    return 1


def arreter() -> int:
    try:
        with socket.create_connection((HOTE, PORT_VERROU), timeout=1) as connexion:
            connexion.sendall(ORDRE_ARRET)
    except OSError:
        print("Le bureau ne tournait pas.")
        return 0
    print("Bureau arrêté.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Sert le bureau et surveille les sessions.")
    groupe = parser.add_mutually_exclusive_group()
    groupe.add_argument("--demarrer", action="store_true", help="en arrière-plan")
    groupe.add_argument("--arreter", action="store_true", help="arrête celui qui tourne")
    args = parser.parse_args()
    if args.arreter:
        return arreter()
    if args.demarrer:
        return demarrer()
    return lancer()


if __name__ == "__main__":
    sys.exit(main())
