"""Pont Copilot : les hooks de Copilot font voir sa session dans le bureau.

Copilot (VS Code ou Copilot CLI) lance ce script à chaque événement de sa
session. Le script garde l'événement dans un dossier privé, sans texte de
conversation, et un veilleur par session en tire la fiche publique
vue/sessions/copilot-<id>.js, rafraîchie toutes les 10 s (le battement).

Copilot ne donne aux hooks ni son modèle, ni ses jetons, ni ses limites : la
maison n'a pas de jauges.

    python outils/pont_copilot.py --installer     # écrit ~/.copilot/hooks/bureau-agents.json
    python outils/pont_copilot.py --retirer       # l'enlève
    python outils/pont_copilot.py --arreter-tout  # ferme ses maisons, arrête ses veilleurs

Une session Copilot déjà ouverte ne lit pas les hooks installés après elle :
en ouvrir une nouvelle.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import uuid

RACINE = Path(__file__).resolve().parent.parent
PRIVE = Path(tempfile.gettempdir()) / ('bureau-copilot-' + hashlib.sha256(str(RACINE).encode()).hexdigest()[:12])
CONFIGURATION = Path(os.environ.get('COPILOT_HOME') or Path.home() / '.copilot') / 'hooks' / 'bureau-agents.json'

# Les événements écoutés. En PascalCase, Copilot écrit ses champs en snake_case
# (session_id, tool_name, agent_id) ; subagentStart n'est documenté qu'en
# camelCase (sessionId, agentName). Le nom de l'événement passe en argument :
# le script n'a pas à le deviner.
EVENEMENTS = ('SessionStart', 'SessionEnd', 'UserPromptSubmit', 'PreToolUse', 'PostToolUse',
              'PostToolUseFailure', 'Stop', 'subagentStart', 'SubagentStop')

BATTEMENT = 10_000  # ms ; la page oublie une session muette depuis 60 s
MUET = 30 * 60  # s sans événement : un tour « en cours » est tenu pour fini
ABANDON = 4 * 3600  # s sans événement, au repos : la maison ferme et le veilleur part
DEPART = 15_000  # ms : un agent fini reste ce temps dans la fiche, le temps que la page le voie
JOURNAL_MAX = 50

# Les mêmes pictogrammes que le mod de Claude. En PascalCase, Copilot donne des
# noms d'outils à la Claude (Bash, Read, Write, Edit, Grep, Glob, Agent).
LIRE = {'read', 'view', 'grep', 'glob', 'webfetch', 'web_fetch', 'websearch', 'web_search'}
ECRIRE = {'edit', 'write', 'create', 'notebookedit'}
COMMANDE = {'bash', 'powershell', 'run_program'}
LANCER = {'agent', 'task'}

BILLET_DESCRIPTION = re.compile(r'^\s*(\d{3,5})\s*·')
BILLET_CHEMIN = re.compile(r'billets[/\\](?:[^/\\\s]+[/\\])*?(\d{3,5})-[^/\\\s]*\.md')
NOTEBOOK = re.compile(r'([\w-]+)\.Notebook|\b(NBK_\w+)')


def maintenant() -> int:
    return time.time_ns() // 1_000_000


def atomique(chemin: Path, texte: str) -> None:
    chemin.parent.mkdir(parents=True, exist_ok=True)
    fd, nom = tempfile.mkstemp(dir=chemin.parent, prefix=chemin.name + '.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(texte)
        os.replace(nom, chemin)
    finally:
        if os.path.exists(nom):
            os.unlink(nom)


def definition() -> dict:
    commande = f'python "{Path(__file__).resolve()}" --recevoir'
    return {'version': 1, 'hooks': {
        e: [{'type': 'command', 'command': f'{commande} {e}', 'timeoutSec': 5}] for e in EVENEMENTS}}


def detacher(arguments: list[str]) -> None:
    python = Path(sys.executable).with_name('pythonw.exe')
    if not python.exists():
        python = Path(sys.executable)
    drapeaux = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    for options in (drapeaux | subprocess.CREATE_BREAKAWAY_FROM_JOB, drapeaux):
        try:
            subprocess.Popen([str(python), *arguments], cwd=RACINE, stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=options)
            return
        except OSError:
            continue


def champ(entree: dict, *cles: str):
    for cle in cles:
        if isinstance(entree.get(cle), (str, bool)):
            return entree[cle]
    return None


def conclusion_de(reponse: str) -> str:
    """La dernière ligne « Bilan » d'un relecteur, comme conclure() dans register.tsx."""
    bilans = [l for l in reponse.splitlines() if 'bilan' in l.lower()]
    if not bilans:
        return 'ok'
    return 'erreurs' if '⛔' in bilans[-1] else 'remarques' if '⚠' in bilans[-1] else 'ok'


def recevoir(cle: str, entree: dict) -> None:
    """Appelé par Copilot. Rien n'est écrit sur la sortie : le hook reste muet."""
    if cle not in EVENEMENTS:
        return
    sid = champ(entree, 'session_id', 'sessionId')
    if not isinstance(sid, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,150}', sid):
        return
    # Liste fermée : aucun prompt, commande, résultat ou réponse n'est gardé.
    evenement = {'cle': cle, 'recu': maintenant()}
    for nom, cles in {'cwd': ('cwd',), 'outil': ('tool_name', 'toolName'),
                      'agent': ('agent_id', 'agentId'), 'type': ('agent_type', 'agentType'),
                      'nom': ('agent_name', 'agentName')}.items():
        valeur = champ(entree, *cles)
        if isinstance(valeur, str):
            evenement[nom] = valeur
    arguments = entree.get('tool_input') or entree.get('toolArgs')
    if isinstance(arguments, dict):
        # Un fichier : son nom seul. Un motif ou une adresse : ses 50 premiers caractères.
        fichier = next((arguments[k] for k in ('file_path', 'path', 'notebook_path') if isinstance(arguments.get(k), str)), None)
        motif = next((arguments[k] for k in ('pattern', 'url', 'query') if isinstance(arguments.get(k), str)), None)
        if fichier:
            evenement['cible'] = Path(fichier).name
        elif motif:
            evenement['cible'] = motif[:50]
        if (evenement.get('outil') or '').lower() in LANCER:
            description = next((arguments[k] for k in ('description', 'name') if isinstance(arguments.get(k), str)), '')
            mandat = next((arguments[k] for k in ('prompt',) if isinstance(arguments.get(k), str)), '')
            sorte = next((arguments[k] for k in ('subagent_type', 'agent_type', 'agent')
                          if isinstance(arguments.get(k), str)), None)
            # Du mandat, on ne garde que le numéro du billet et le notebook.
            billet = BILLET_DESCRIPTION.match(description) or BILLET_CHEMIN.search(mandat)
            notebook = NOTEBOOK.search(f'{description} {mandat}')
            evenement['lancement'] = {
                'description': description[:80], 'sorte': sorte,
                'billet': billet.group(1) if billet else None,
                'notebook': (notebook.group(1) or notebook.group(2)) if notebook else None}
    reponse = entree.get('last_assistant_message') or entree.get('response')
    if cle == 'SubagentStop' and isinstance(reponse, str):
        evenement['conclusion'] = conclusion_de(reponse)
    dossier = PRIVE / sid
    dossier.mkdir(parents=True, exist_ok=True)
    if cle == 'SessionStart':
        (dossier / 'arreter').unlink(missing_ok=True)
    atomique(dossier / f'{evenement["recu"]:016d}-{uuid.uuid4().hex}.json', json.dumps(evenement))
    # Le veilleur touche « vivant » à chaque passage : s'il est muet, on le relance.
    # Son verrou empêche les doublons.
    try:
        vivant = time.time() - (dossier / 'vivant').stat().st_mtime < 15
    except OSError:
        vivant = False
    if not vivant:
        detacher([str(Path(__file__).resolve()), '--veiller', sid])


def personnages() -> dict:
    try:
        return json.loads((RACINE / 'bureau.json').read_text(encoding='utf-8')).get('personnages', {})
    except (OSError, ValueError):
        return {}


def pictogramme(outil: str) -> str:
    o = outil.lower()
    return '?' if o in LIRE else '$' if o in ECRIRE else '>' if o in COMMANDE else '+' if o in LANCER else '*'


class Session:
    def __init__(self, etat: dict):
        self.etat = etat
        self.persos = personnages()
        self.lancements: list[dict] = []  # Agent demandés par le gestionnaire, pas encore entrés
        self.numero = 0

    def noter(self, texte: str) -> None:
        journal = self.etat.setdefault('journal', [])
        journal.append({'t': maintenant(), 'texte': texte})
        del journal[:-JOURNAL_MAX]

    def perso(self, sorte: str) -> str:
        return self.persos.get(sorte) or self.persos.get('*') or 'generique'

    def entrer(self, sorte: str, ident: str | None) -> dict:
        """Un agent entre. Il prend la fiche du lancement de sa sorte, s'il y en a une."""
        lancement = next((l for l in self.lancements if l.get('sorte') in (sorte, None)), None)
        if lancement:
            self.lancements.remove(lancement)
        self.numero += 1
        agent = {'id': ident or f'attente-{self.numero}', 'lie': ident is not None, 'type': sorte,
                 'description': (lancement or {}).get('description') or sorte, 'desk': -1,
                 'enteredAt': maintenant(), 'personnage': self.perso(sorte), 'fini': False}
        for cle in ('billet', 'notebook'):
            if (lancement or {}).get(cle):
                agent[cle] = lancement[cle]
        self.etat['agents'].append(agent)
        self.noter(f'→ {sorte} · {agent["description"]}')
        return agent

    def agent(self, ident: str, sorte: str | None, isCreer: bool = True) -> dict | None:
        """L'agent qui porte cet identifiant. Copilot ne le donne pas à subagentStart :
        il se lie au premier agent entré de sa sorte qui n'en a pas encore."""
        presents = [a for a in self.etat['agents'] if not a['fini']]
        trouve = next((a for a in presents if a['id'] == ident), None)
        if trouve:
            return trouve
        libre = next((a for a in presents if not a['lie'] and a['type'] == (sorte or a['type'])), None)
        if libre:
            libre.update(id=ident, lie=True)
            return libre
        return self.entrer(sorte or 'agent', ident) if isCreer else None

    def appliquer(self, e: dict) -> None:
        c = self.etat['claude']
        cle = e['cle']
        if e.get('cwd'):
            self.etat['projet'] = Path(e['cwd']).name or 'Copilot'
        if e.get('agent') and cle != 'SubagentStop':
            # Un outil, ou une fin de tour, à l'intérieur d'un sous-agent.
            a = self.agent(e['agent'], e.get('type'))
            if cle == 'PreToolUse' and e.get('outil'):
                a.update(activity=f'{e["outil"]} {e.get("cible", "")}'.strip(), glyph=pictogramme(e['outil']))
            return
        if cle == 'SessionStart':
            self.etat['fermee'] = False
        elif cle == 'SessionEnd':
            self.etat['fermee'] = True
            c.update(isWorking=False, permission=False, attente=0, activity=None, glyph=None)
        elif cle == 'UserPromptSubmit':
            c.update(isWorking=True, activity='réfléchit', glyph='*')
        elif cle == 'Stop':
            c.update(isWorking=False, attente=0, activity=None, glyph=None)
            for a in self.etat['agents']:
                if not a['fini']:
                    a.update(fini=True, leftAt=maintenant())
            self.lancements.clear()
        elif cle == 'PreToolUse' and e.get('outil'):
            c.update(isWorking=True, activity=f'{e["outil"]} {e.get("cible", "")}'.strip(), glyph=pictogramme(e['outil']))
            if e.get('lancement'):
                c['attente'] = (c.get('attente') or 0) + 1
                self.lancements.append(e['lancement'])
        elif cle in ('PostToolUse', 'PostToolUseFailure') and e.get('outil'):
            if e['outil'].lower() in LANCER:
                c['attente'] = max(0, (c.get('attente') or 0) - 1)
            if cle == 'PostToolUseFailure':
                self.noter(f'✗ {e["outil"]}')
        elif cle == 'subagentStart':
            self.entrer(e.get('nom') or 'agent', None)
        elif cle == 'SubagentStop':
            sorte = e.get('type') or e.get('nom')
            a = self.agent(e['agent'], sorte, isCreer=False) if e.get('agent') else \
                next((x for x in self.etat['agents'] if not x['fini'] and x['type'] == sorte), None)
            if a:
                conclusion = e.get('conclusion', 'ok')
                a.update(fini=True, leftAt=maintenant(), conclusion=conclusion, activity=None, glyph=None)
                suite = ' · erreurs' if conclusion == 'erreurs' else ' · remarques' if conclusion == 'remarques' else ''
                self.noter(f'✓ {a["type"]} fini{suite}')

    def ranger(self) -> None:
        """Les agents partis depuis DEPART quittent la fiche."""
        t = maintenant()
        self.etat['agents'] = [a for a in self.etat['agents'] if not a['fini'] or t - a.get('leftAt', t) < DEPART]


def publier(sid: str, etat: dict) -> None:
    etat['battement'] = maintenant()
    identifiant = 'copilot-' + sid
    public = {**etat, 'agents': [{k: v for k, v in a.items() if k != 'lie'} for a in etat['agents']]}
    texte = ('(window.BUREAU_SESSIONS = window.BUREAU_SESSIONS || {})['
             + json.dumps(identifiant) + '] = ' + json.dumps(public, ensure_ascii=False) + ';\n')
    atomique(RACINE / 'vue' / 'sessions' / (identifiant + '.js'), texte)


def veiller(sid: str) -> None:
    import msvcrt
    dossier = PRIVE / sid
    dossier.mkdir(parents=True, exist_ok=True)
    with (dossier / 'verrou').open('a+b') as verrou:
        verrou.seek(0)
        verrou.write(b'0')
        verrou.flush()
        verrou.seek(0)
        try:
            msvcrt.locking(verrou.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return  # un autre veilleur tient déjà cette session
        session = Session({'assistant': 'copilot', 'projet': 'Copilot', 'fermee': False, 'agents': [],
                           'journal': [], 'claude': {'personnage': 'gestionnaire', 'isWorking': False}})
        session.etat['claude']['personnage'] = session.perso('claude')
        detacher([str(RACINE / 'outils' / 'bureau.py'), '--demarrer'])
        dernier = 0
        vu = time.monotonic()
        while True:
            (dossier / 'vivant').touch()
            changement = False
            for chemin in sorted(dossier.glob('*.json')):
                try:
                    session.appliquer(json.loads(chemin.read_text(encoding='utf-8')))
                    chemin.unlink()
                    changement = True
                except (OSError, ValueError, KeyError):
                    continue
            c = session.etat['claude']
            if changement:
                vu = time.monotonic()
            muet = time.monotonic() - vu
            # Copilot fermé d'un coup : aucun hook ne dit la fin.
            if c.get('isWorking') and muet > MUET:
                c.update(isWorking=False, attente=0, activity=None, glyph=None)
                changement = True
            if (dossier / 'arreter').exists() or (not c.get('isWorking') and muet > ABANDON):
                session.etat['fermee'] = True
            avant = len(session.etat['agents'])
            session.ranger()
            changement = changement or avant != len(session.etat['agents'])
            if changement or maintenant() - dernier >= BATTEMENT or session.etat['fermee']:
                try:
                    publier(sid, session.etat)
                    dernier = maintenant()
                    if session.etat['fermee']:
                        return
                except OSError:
                    pass  # Windows peut tenir brièvement le fichier ouvert
            time.sleep(0.5)


def installer() -> None:
    actuelle = json.loads(CONFIGURATION.read_text(encoding='utf-8')) if CONFIGURATION.exists() else None
    if actuelle == definition():
        print('Pont déjà installé.')
        return
    if actuelle is not None:
        raise SystemExit(f'{CONFIGURATION} existe et diffère : installation refusée pour ne rien écraser.')
    atomique(CONFIGURATION, json.dumps(definition(), ensure_ascii=False, indent=2))
    print(f'Pont installé : {CONFIGURATION}')
    print('Ouvrir une nouvelle session Copilot : celles déjà ouvertes ne le verront pas.')


def retirer() -> None:
    if CONFIGURATION.exists():
        if json.loads(CONFIGURATION.read_text(encoding='utf-8')) != definition():
            raise SystemExit('Configuration modifiée depuis l\'installation : retrait refusé.')
        CONFIGURATION.unlink()
    print('Pont retiré. --arreter-tout ferme les maisons encore ouvertes.')


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument('--recevoir', metavar='EVENEMENT')
    g.add_argument('--veiller', metavar='SESSION')
    for option in ('installer', 'retirer', 'arreter-tout'):
        g.add_argument('--' + option, action='store_true')
    a = p.parse_args()
    if a.recevoir:
        try:
            # En octets puis UTF-8 : sous Windows, sys.stdin lirait la page de code
            # du poste, et « · », les accents et ⚠️ arriveraient abîmés.
            recevoir(a.recevoir, json.loads(sys.stdin.buffer.read().decode('utf-8-sig')))
        except Exception:
            pass  # un hook ne doit jamais gêner Copilot
    elif a.veiller:
        veiller(a.veiller)
    elif a.installer:
        installer()
    elif a.retirer:
        retirer()
    elif a.arreter_tout:
        for dossier in PRIVE.glob('*'):
            if dossier.is_dir():
                (dossier / 'arreter').touch()


if __name__ == '__main__':
    main()
