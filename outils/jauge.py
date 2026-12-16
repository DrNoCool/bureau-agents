# -*- coding: utf-8 -*-
"""La jauge de l'autopilote : lit les limites d'utilisation que le mod du bureau écrit.

Le mod écrit, pour chaque session, vue/sessions/<id>.js, avec une ligne
"limites":"5h 92 % 1h26m /71  ·  7j 49 % 4j13h /35" et "mesure":<ms>.
La mesure la plus récente, toutes sessions confondues, fait foi.

Usage : python -I -X utf8 jauge.py [seuil_5h=85] [seuil_7j=90] [age_max_minutes=15]

Sortie, une ligne : 5h=92 remise_5h=86 7j=49 remise_7j=6540 age=0.3 etat=arret
  remise_* en minutes ; age = âge de la mesure, en minutes.
Code de sortie : 0 = on continue ; 1 = une fenêtre est au seuil ou plus ; 2 = jauge illisible.
Illisible (pas de fichier, format changé, mesure trop vieille) : on s'arrête, par prudence.
"""
import glob, os, re, sys, time

SESSIONS = r"C:\Users\safe5550\repos\Projets-Locaux\bureau_agents\vue\sessions"
seuil = int(sys.argv[1]) if len(sys.argv) > 1 else 85
seuil7 = int(sys.argv[2]) if len(sys.argv) > 2 else 90
age_max = float(sys.argv[3]) if len(sys.argv) > 3 else 15.0

def minutes(t):
    """« 2j5h », « 1h26m », « 56m », « 23h » -> minutes."""
    total, vu = 0, False
    for n, u in re.findall(r"(\d+)([jhm])", t):
        total += int(n) * {"j": 1440, "h": 60, "m": 1}[u]; vu = True
    return total if vu else None

meilleure = None
for f in glob.glob(os.path.join(SESSIONS, "*.js")):
    if os.path.basename(f) == "demo.js":
        continue
    try:
        txt = open(f, encoding="utf-8").read()
    except OSError:
        continue
    m = re.search(r'"limites":"5h (\d+) % (\S+).*?7j (\d+) % (\S+)[^"]*","mesure":(\d+)', txt)
    if m and (meilleure is None or int(m.group(5)) > meilleure[4]):
        meilleure = (int(m.group(1)), m.group(2), int(m.group(3)), m.group(4), int(m.group(5)))

if meilleure is None:
    print("etat=illisible raison=aucune mesure lisible dans", SESSIONS)
    sys.exit(2)

p5, r5, p7, r7, mesure = meilleure
age = (time.time() * 1000 - mesure) / 60000
r5m, r7m = minutes(r5), minutes(r7)
if age > age_max:
    etat, code = "illisible", 2
elif p7 >= seuil7:
    etat, code = "arret_semaine", 1
elif p5 >= seuil:
    etat, code = "arret", 1
else:
    etat, code = "continue", 0
print("5h=%d remise_5h=%s 7j=%d remise_7j=%s age=%.1f seuil_5h=%d seuil_7j=%d etat=%s" % (p5, r5m, p7, r7m, age, seuil, seuil7, etat))
sys.exit(code)
