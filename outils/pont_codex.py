"""Pont Codex : événements privés, une fiche publique sans texte de conversation.

--installer remplace seulement la sonde connue ; --retirer retire le pont.
--arreter-tout ferme ses maisons et arrête ses veilleurs.
"""
from __future__ import annotations

import argparse
from datetime import datetime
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
PRIVE = Path(tempfile.gettempdir()) / ('bureau-codex-' + hashlib.sha256(str(RACINE).encode()).hexdigest()[:12])
EVENEMENTS = ('SessionStart', 'SessionEnd', 'UserPromptSubmit', 'PermissionRequest',
              'PreToolUse', 'PostToolUse', 'Stop', 'Interrupt')
MUET = 30 * 60  # secondes sans signe de vie : un tour « en cours » est tenu pour fini


def maintenant():
    return time.time_ns() // 1_000_000


def atomique(chemin, texte):
    chemin.parent.mkdir(parents=True, exist_ok=True)
    fd, nom = tempfile.mkstemp(dir=chemin.parent, prefix=chemin.name + '.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(texte)
        os.replace(nom, chemin)
    finally:
        if os.path.exists(nom):
            os.unlink(nom)


def definition():
    commande = f'python "{Path(__file__).resolve()}" --recevoir'
    return {'hooks': {e: [{'hooks': [{'type': 'command', 'command': commande, 'timeout': 3}]}]
                      for e in EVENEMENTS}}


def detacher(arguments):
    python = Path(sys.executable).with_name('pythonw.exe')
    if not python.exists():
        python = Path(sys.executable)
    flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    for options in (flags | subprocess.CREATE_BREAKAWAY_FROM_JOB, flags):
        try:
            subprocess.Popen([str(python), *arguments], cwd=RACINE,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, creationflags=options)
            return
        except OSError:
            continue
    raise OSError('Impossible de lancer le veilleur Codex')


def recevoir(entree):
    sid = entree.get('session_id', '')
    if not isinstance(sid, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{1,150}', sid):
        raise ValueError('Identifiant de session invalide')
    if entree.get('hook_event_name') not in EVENEMENTS:
        return
    # Liste fermée : aucun prompt, commande, résultat ou réponse n'est conservé.
    evenement = {k: entree[k] for k in ('session_id', 'hook_event_name', 'cwd',
                 'transcript_path', 'model', 'tool_name') if isinstance(entree.get(k), str)}
    evenement['recu'] = maintenant()
    dossier = PRIVE / sid
    dossier.mkdir(parents=True, exist_ok=True)
    if evenement['hook_event_name'] == 'SessionStart':
        (dossier / 'arreter').unlink(missing_ok=True)
    if evenement.get('transcript_path'):
        atomique(dossier / 'journal', evenement['transcript_path'])
    atomique(dossier / f'{evenement["recu"]:016d}-{uuid.uuid4().hex}.json', json.dumps(evenement))
    # Chaque appel peut réparer un veilleur mort. Son verrou empêche les doublons.
    detacher([str(Path(__file__).resolve()), '--veiller', sid])


def appliquer(etat, evenement):
    c = etat['claude']
    e = evenement['hook_event_name']
    if e == 'SessionStart':
        etat['fermee'] = False
    elif e == 'SessionEnd':
        etat['fermee'] = True
        c.update(isWorking=False, permission=False, activity='au repos', glyph='*')
    elif e in ('Stop', 'Interrupt'):
        c.update(isWorking=False, permission=False, activity='au repos', glyph='*')
    elif e == 'PermissionRequest':
        c.update(isWorking=True, permission=True, activity='attend ta permission', glyph='✋')
    elif e in ('UserPromptSubmit', 'PreToolUse', 'PostToolUse'):
        c.update(isWorking=True, permission=False, activity='réfléchit', glyph='*')
        if e == 'PreToolUse':
            outil = evenement.get('tool_name', '').lower()
            if outil == 'bash':
                c.update(activity='exécute une commande', glyph='>')
            elif any(x in outil for x in ('read', 'search', 'find')):
                c.update(activity='lit', glyph='?')
            elif any(x in outil for x in ('patch', 'write', 'edit')):
                c.update(activity='écrit', glyph='$')
    if evenement.get('model'):
        c['modele'] = evenement['model']
    if evenement.get('cwd'):
        etat['projet'] = Path(evenement['cwd']).name or 'Codex'


def lire_depot(dossier):
    """Lecture locale seulement : aucun fetch, commit ou push."""
    try:
        r = subprocess.run(['git', '--no-optional-locks', 'status', '--porcelain=v2',
                            '--branch', '-z'], cwd=dossier, capture_output=True,
                           timeout=8, creationflags=subprocess.CREATE_NO_WINDOW)
        if r.returncode:
            return {'isGit': False}
        depot = {'isGit': True, 'branche': '?', 'isSuivie': False,
                 'aPousser': 0, 'aTirer': 0, 'modifies': 0}
        morceaux = iter(r.stdout.decode('utf-8', errors='replace').split('\0'))
        for ligne in morceaux:
            if ligne.startswith('# branch.head '):
                depot['branche'] = ligne[len('# branch.head '):]
            elif ligne.startswith('# branch.upstream '):
                depot['isSuivie'] = True
            elif ligne.startswith('# branch.ab '):
                plus, moins = ligne.split()[-2:]
                depot.update(aPousser=int(plus[1:]), aTirer=int(moins[1:]))
            elif ligne.startswith(('1 ', '2 ', 'u ', '? ')):
                depot['modifies'] += 1
                if ligne.startswith('2 '):
                    next(morceaux, None)  # Ancien nom d'un fichier renommé.
        return depot
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


class Journal:
    """Lecture incrémentale du format interne, limitée aux mesures utiles.

    Les hooks restent seuls responsables de l'ouverture, du travail et de la fin.
    """
    def __init__(self):
        self.chemin = None
        self.position = 0
        self.hook_ms = 0
        self.limites = None
        self.modele = None
        self.total_precedent = {}
        self.cout = 0.0
        self.cout_incomplet = False

    def mesurer_cout(self, info, c):
        total = info.get('total_token_usage') or {}
        if not total:
            return
        cles = ('input_tokens', 'cached_input_tokens', 'cache_write_input_tokens', 'output_tokens')
        delta = {k: max(0, total.get(k, 0) - self.total_precedent.get(k, 0)) for k in cles}
        self.total_precedent = total.copy()
        # Les mêmes quatre compteurs que Claude. Chez Codex, l'entrée comprend
        # déjà ce qui est relu du cache et ce qui y est écrit : on les en retire.
        relu, ecrit = total.get('cached_input_tokens', 0), total.get('cache_write_input_tokens', 0)
        c['jetons'] = {'neuf': max(0, total.get('input_tokens', 0) - relu - ecrit), 'relu': relu,
                       'ecrit': ecrit, 'sortie': total.get('output_tokens', 0)}
        if not any(delta.values()):
            return  # Le journal peut répéter la même mesure.
        if self.modele != 'gpt-6.1-sol':
            self.cout_incomplet = True
        else:
            # Tarif standard USD / million, vérifié le 2026-11-06.
            # https://developers.openai.com/api/docs/models/gpt-6.1-sol
            usage = info.get('last_token_usage') or {}
            long = usage.get('input_tokens', 0) > 272000
            entree = max(0, delta['input_tokens'] - delta['cached_input_tokens'] - delta['cache_write_input_tokens'])
            self.cout += ((entree * 2 + delta['cached_input_tokens'] * .1
                           + delta['cache_write_input_tokens'] * 2.5) * (2 if long else 1)
                          + delta['output_tokens'] * 10 * (1.5 if long else 1)) / 1_000_000
        c.update(cout=round(self.cout, 6), coutEstime=True,
                 coutIncomplet=self.cout_incomplet, coutMode='standard')

    def evenement(self, p, horodatage, c):
        try:
            date = int(datetime.fromisoformat(horodatage.replace('Z', '+00:00')).timestamp() * 1000)
        except (ValueError, TypeError, AttributeError):
            return
        # Une ancienne fin de tour ne doit pas effacer un hook récent,
        # notamment une permission en attente.
        if date < self.hook_ms:
            return
        if p.get('type') == 'task_started':
            c.update(isWorking=True, permission=False, activity='réfléchit', glyph='*')
        elif p.get('type') in ('task_complete', 'turn_aborted'):
            c.update(isWorking=False, permission=False, activity='au repos', glyph='*')

    def lire(self, c):
        if not self.chemin:
            return
        try:
            with Path(self.chemin).open('rb') as f:
                if os.fstat(f.fileno()).st_size < self.position:
                    self.position = 0
                f.seek(self.position)
                for _ in range(10000):
                    debut = f.tell()
                    ligne = f.readline()
                    if not ligne or not ligne.endswith(b'\n'):
                        f.seek(debut)
                        break
                    try:
                        d = json.loads(ligne)
                        p = d.get('payload', {})
                        if d.get('type') == 'event_msg':
                            self.evenement(p, d.get('timestamp'), c)
                        if d.get('type') == 'turn_context':
                            self.modele = p.get('model', self.modele)
                            for source, cible in [('model', 'modele'), ('effort', 'effort')]:
                                if isinstance(p.get(source), str):
                                    c[cible] = p[source]
                        if d.get('type') == 'event_msg' and p.get('type') == 'token_count':
                            limites = p.get('rate_limits')
                            if isinstance(limites, dict) and limites.get('limit_id') == 'codex':
                                propres = {}
                                for nom in ('primary', 'secondary'):
                                    source = limites.get(nom)
                                    if isinstance(source, dict) and isinstance(source.get('used_percent'), (int, float)):
                                        propres[nom] = {k: source[k] for k in ('used_percent', 'window_minutes', 'resets_at')
                                                        if isinstance(source.get(k), (int, float))}
                                if propres:
                                    self.limites = {'fenetres': propres, 'date': d.get('timestamp')}
                            info = p.get('info') or {}
                            self.mesurer_cout(info, c)
                            usage = info.get('last_token_usage') or {}
                            entree = usage.get('input_tokens', 0)
                            cache = usage.get('cached_input_tokens', 0)
                            if isinstance(entree, (int, float)) and isinstance(cache, (int, float)) and entree > 0:
                                c['cache'] = {'tokens': cache, 'entree': entree,
                                              'percent': round(cache * 100 / entree, 1)}
                            tokens = usage.get('total_tokens')
                            fenetre = info.get('model_context_window')
                            if isinstance(tokens, (int, float)) and isinstance(fenetre, (int, float)) and fenetre > 0:
                                c['contexte'] = {'tokens': tokens, 'window': fenetre,
                                                'percent': round(tokens * 100 / fenetre, 1)}
                            if isinstance(usage.get('output_tokens'), (int, float)):
                                c['out'] = usage['output_tokens']
                    except (ValueError, TypeError, AttributeError):
                        pass
                self.position = f.tell()
        except OSError:
            pass


def publier(sid, etat):
    etat['battement'] = maintenant()
    identifiant = 'codex-' + sid
    texte = ('(window.BUREAU_SESSIONS = window.BUREAU_SESSIONS || {})['
             + json.dumps(identifiant) + '] = ' + json.dumps(etat, ensure_ascii=False) + ';\n')
    atomique(RACINE / 'vue' / 'sessions' / (identifiant + '.js'), texte)


def veiller(sid):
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
            return
        etat = {'assistant': 'codex', 'projet': 'Codex', 'fermee': False, 'agents': [],
                'claude': {'personnage': 'gestionnaire', 'isWorking': False,
                           'activity': 'au repos', 'glyph': '*'}}
        fiche = RACINE / 'vue' / 'sessions' / ('codex-' + sid + '.js')
        if fiche.exists():
            try:
                brut = fiche.read_text(encoding='utf-8')
                etat = json.loads(brut.split('] = ', 1)[1].rstrip(';\n'))
            except (OSError, ValueError, IndexError):
                pass
        journal = Journal()
        reference = dossier / 'journal'
        if reference.exists():
            journal.chemin = reference.read_text(encoding='utf-8')
        else:
            # Migration du premier veilleur : retrouve uniquement son journal.
            candidats = list((Path.home() / '.codex' / 'sessions').glob(f'**/*-{sid}.jsonl'))
            if candidats:
                journal.chemin = str(candidats[0])
                atomique(reference, journal.chemin)
        dernier = 0
        vu = time.monotonic()
        prochain_depot = 0
        dossier_projet = None
        if journal.chemin:
            try:
                with Path(journal.chemin).open(encoding='utf-8') as f:
                    meta = json.loads(f.readline())
                    if meta.get('type') == 'session_meta':
                        dossier_projet = meta['payload'].get('cwd')
            except (OSError, ValueError):
                pass
        detacher([str(RACINE / 'outils' / 'bureau.py'), '--demarrer'])
        while True:
            if (dossier / 'recharger').exists():
                return  # Recharge du code, sans fermer la maison.
            changement = False
            for chemin in sorted(dossier.glob('*.json')):
                try:
                    evenement = json.loads(chemin.read_text(encoding='utf-8'))
                    appliquer(etat, evenement)
                    dossier_projet = evenement.get('cwd', dossier_projet)
                    journal.hook_ms = max(journal.hook_ms, evenement.get('recu', 0))
                    if evenement.get('transcript_path'):
                        if journal.chemin != evenement['transcript_path']:
                            journal.position = 0
                        journal.chemin = evenement['transcript_path']
                    chemin.unlink()
                    changement = True
                except (OSError, ValueError):
                    continue
            if (dossier / 'arreter').exists():
                etat['fermee'] = True
                etat['claude'].update(isWorking=False, permission=False)
            avant = (etat['claude'].get('isWorking'), etat['claude'].get('permission'))
            position = journal.position
            journal.lire(etat['claude'])
            # Codex fermé d'un coup en plein tour : aucun hook ne dit la fin, et ce
            # veilleur continue de battre. Sans hook ni ligne au journal depuis
            # MUET, le tour est tenu pour fini ; sinon l'anti-veille ne s'éteindrait
            # jamais. Une permission en attente ne compte pas : c'est toi qu'on attend.
            if changement or journal.position != position:
                vu = time.monotonic()
            c = etat['claude']
            if c.get('isWorking') and not c.get('permission') and time.monotonic() - vu > MUET:
                c.update(isWorking=False, activity='au repos', glyph='*')
            changement = changement or avant != (etat['claude'].get('isWorking'), etat['claude'].get('permission'))
            if journal.limites:
                etat['codexLimites'] = journal.limites
            if dossier_projet and time.monotonic() >= prochain_depot:
                depot = lire_depot(dossier_projet)
                if depot is not None:
                    etat['depot'] = depot
                prochain_depot = time.monotonic() + 15
            if changement or maintenant() - dernier >= 10000 or etat['fermee']:
                try:
                    publier(sid, etat)
                    dernier = maintenant()
                    if etat['fermee']:
                        return
                except OSError:
                    pass  # Windows peut tenir brièvement le fichier ouvert.
            time.sleep(0.5)


def installer():
    from sonde_codex import definition as sonde
    configuration = Path.home() / '.codex' / 'hooks.json'
    actuelle = json.loads(configuration.read_text(encoding='utf-8')) if configuration.exists() else None
    if actuelle == definition():
        print('Pont déjà installé.')
        return
    if actuelle is not None and actuelle not in (sonde(), sonde(ancienne=True)):
        raise SystemExit('Autres hooks présents : installation refusée pour les conserver.')
    sauvegarde = configuration.with_name('hooks.json.avant-pont-bureau')
    if actuelle is not None:
        with sauvegarde.open('xb') as f:
            f.write(configuration.read_bytes())
    atomique(configuration, json.dumps(definition(), ensure_ascii=False, indent=2))
    print('Pont installé. Valider les nouvelles commandes dans Codex.')


def main():
    p = argparse.ArgumentParser(description=__doc__)
    g = p.add_mutually_exclusive_group(required=True)
    for option in ('recevoir', 'installer', 'retirer', 'arreter-tout', 'recharger-tout'):
        g.add_argument('--' + option, action='store_true')
    g.add_argument('--veiller')
    a = p.parse_args()
    if a.recevoir:
        recevoir(json.load(sys.stdin))
    elif a.veiller:
        veiller(a.veiller)
    elif a.installer:
        installer()
    elif a.recharger_tout:
        import msvcrt
        for dossier in PRIVE.glob('*'):
            if not dossier.is_dir() or (dossier / 'arreter').exists():
                continue
            (dossier / 'recharger').touch()
            # Les anciens veilleurs ne connaissent pas encore ce message.
            # Seuls les nouveaux peuvent être rechargés sans arrêt manuel.
            limite = time.monotonic() + 5
            while time.monotonic() < limite:
                with (dossier / 'verrou').open('r+b') as verrou:
                    try:
                        msvcrt.locking(verrou.fileno(), msvcrt.LK_NBLCK, 1)
                    except OSError:
                        time.sleep(.2)
                        continue
                    msvcrt.locking(verrou.fileno(), msvcrt.LK_UNLCK, 1)
                    break
            else:
                raise SystemExit('Ancien veilleur : arrêter son processus avant la première recharge.')
            (dossier / 'recharger').unlink(missing_ok=True)
            detacher([str(Path(__file__).resolve()), '--veiller', dossier.name])
    elif a.arreter_tout:
        for dossier in PRIVE.glob('*'):
            if dossier.is_dir():
                (dossier / 'arreter').touch()
    elif a.retirer:
        configuration = Path.home() / '.codex' / 'hooks.json'
        if configuration.exists():
            if json.loads(configuration.read_text(encoding='utf-8')) != definition():
                raise SystemExit('Configuration modifiée : retrait refusé.')
            configuration.unlink()
        print('Hooks retirés. Utiliser --arreter-tout pour arrêter les veilleurs.')


if __name__ == '__main__':
    main()
