#!/usr/bin/env python3
"""Recharge les tarifs des modèles Claude depuis la page officielle d'Anthropic.

Écrit vue/tarifs.js : les tarifs, en dollars US par million de jetons, et la
date où on est allé les chercher. La page s'en sert pour le coût de chaque
agent. Rien n'est comparé : le fichier est réécrit au complet.

bureau.py le relance quand le fichier a plus d'une semaine.

    python outils/tarifs.py
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.request
from pathlib import Path

RACINE = Path(__file__).resolve().parent.parent
FICHIER = RACINE / "vue" / "tarifs.js"
# La même page que le site, en texte : son tableau se lit ligne par ligne.
SOURCE = "https://platform.claude.com/docs/en/about-claude/pricing.md"
# Sous ce nombre de modèles, la page a changé de forme : on garde l'ancien fichier.
MINIMUM = 4

LIGNE = re.compile(r"^\|\s*Claude (\w+) (\d+(?:\.\d+)?)\b")
PRIX = re.compile(r"\$(\d+(?:\.\d+)?)")


def lire(texte: str) -> dict[str, dict[str, float]]:
    """Les rangées « | Claude Fable 5.2 | $8 | $10 | $16 | $0.20 | $40 | » :
    entrée, écriture au cache de cinq minutes, d'une heure, relecture, sortie.
    Les autres tableaux de la page (lots, mode rapide) ont moins de prix par
    rangée. La clé est celle du nom du modèle : « fable-5-2 »."""
    tarifs: dict[str, dict[str, float]] = {}
    for ligne in texte.splitlines():
        trouve = LIGNE.match(ligne)
        if not trouve:
            continue
        cellules = [PRIX.search(c) for c in ligne.split("|")[2:]]
        prix = [float(p.group(1)) for p in cellules if p]
        if len(prix) != 5:
            continue
        cle = f"{trouve.group(1).lower()}-{trouve.group(2).replace('.', '-')}"
        # Haiku 5.5 a deux rangées : la première est le tarif courant
        # (requêtes de 100 000 jetons ou moins).
        tarifs.setdefault(cle, dict(zip(("entree", "ecrit5m", "ecrit1h", "relu", "sortie"), prix)))
    return tarifs


def recharger() -> bool:
    """Va chercher la page et réécrit vue/tarifs.js. Faux si rien n'a été écrit."""
    try:
        demande = urllib.request.Request(SOURCE, headers={"User-Agent": "Mozilla/5.0 (compatible)"})
        with urllib.request.urlopen(demande, timeout=20) as reponse:
            tarifs = lire(reponse.read().decode("utf-8", errors="replace"))
    except (OSError, ValueError):
        return False  # pas de réseau : l'ancien fichier reste
    if len(tarifs) < MINIMUM:
        return False
    etat = {"date": time.strftime("%Y-%m-%d"), "source": SOURCE, "tarifs": tarifs}
    brouillon = FICHIER.with_suffix(".js.tmp")
    try:
        brouillon.write_text(f"window.BUREAU_TARIFS = {json.dumps(etat, ensure_ascii=False)};\n", encoding="utf-8")
        os.replace(brouillon, FICHIER)
    except OSError:
        return False
    return True


if __name__ == "__main__":
    if recharger():
        print(f"Tarifs rechargés : {FICHIER}")
        sys.exit(0)
    print("Tarifs non rechargés : page injoignable, ou tableau introuvable.", file=sys.stderr)
    sys.exit(1)
