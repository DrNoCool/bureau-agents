"""Sonde temporaire des événements Codex. Aucune écriture dans vue/.

Installer : python outils/sonde_codex.py --installer
Retirer : python outils/sonde_codex.py --retirer
Les données reçues restent dans le dossier temporaire du poste.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
import time


EVENEMENTS = (
    "SessionStart", "SessionEnd", "UserPromptSubmit", "PermissionRequest",
    "PreToolUse", "PostToolUse", "Stop", "Interrupt",
)
JOURNAL = Path(tempfile.gettempdir()) / "bureau-codex-sonde"


def definition(ancienne: bool = False) -> dict:
    # Les chemins du poste ne sont écrits que dans la configuration locale.
    executable = f'"{sys.executable}"' if ancienne else 'python'
    commande = f'{executable} "{Path(__file__).resolve()}" --recevoir'
    return {"hooks": {
        evenement: [{"hooks": [{"type": "command", "command": commande, "timeout": 3}]}]
        for evenement in EVENEMENTS
    }}


def recevoir(dossier: Path = JOURNAL) -> Path:
    brut = sys.stdin.read()
    try:
        entree = json.loads(brut)
    except ValueError:
        entree = {"entree_non_json": brut}
    dossier.mkdir(parents=True, exist_ok=True)
    # Un fichier par appel : deux événements simultanés ne se mélangent pas.
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", prefix="evenement-", suffix=".json",
        dir=dossier, delete=False,
    ) as fichier:
        json.dump({"recu_ms": time.time_ns() // 1_000_000,
                   "pid_sonde": os.getpid(), "pid_parent": os.getppid(),
                   "entree": entree}, fichier, ensure_ascii=False)
        return Path(fichier.name)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    choix = parser.add_mutually_exclusive_group(required=True)
    choix.add_argument("--installer", action="store_true")
    choix.add_argument("--retirer", action="store_true")
    choix.add_argument("--recevoir", action="store_true")
    choix.add_argument("--corriger", action="store_true")
    args = parser.parse_args()
    if args.recevoir:
        recevoir()  # Aucun texte renvoyé à l'assistant.
        return
    configuration = Path.home() / ".codex" / "hooks.json"
    if args.corriger:
        actuelle = json.loads(configuration.read_text(encoding="utf-8"))
        if actuelle != definition(ancienne=True):
            raise SystemExit("Configuration différente de la sonde initiale : correction refusée.")
        sauvegarde = configuration.with_name("hooks.json.avant-correction-sonde")
        with sauvegarde.open("xb") as fichier:
            fichier.write(configuration.read_bytes())
        brouillon = configuration.with_name("hooks.json.sonde.tmp")
        with brouillon.open("x", encoding="utf-8") as fichier:
            json.dump(definition(), fichier, ensure_ascii=False, indent=2)
        os.replace(brouillon, configuration)
        print("Commande corrigée. Configuration initiale sauvegardée.")
    elif args.installer:
        # Refuse d'écraser une configuration existante, même vide.
        with configuration.open("x", encoding="utf-8") as fichier:
            json.dump(definition(), fichier, ensure_ascii=False, indent=2)
        print(f"Sonde installée : {configuration}")
        print(f"Résultats : {JOURNAL}")
    elif configuration.exists():
        if json.loads(configuration.read_text(encoding="utf-8")) != definition():
            raise SystemExit("Configuration modifiée depuis l'installation : retrait refusé.")
        configuration.unlink()
        print("Sonde retirée. Les résultats temporaires sont conservés.")


if __name__ == "__main__":
    main()
