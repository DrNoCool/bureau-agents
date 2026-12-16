import { atom, read, update } from 'claude-code'
import type { Register } from 'claude-code'

import type { Agent, Etape, Etapes, Jetons, Limit } from '../types'

// La ville des agents. Le mod écoute la session (agents qui démarrent, outils
// lancés, fin de travail) et écrit son état dans vue/sessions/<id>.js ; la page
// vue/bureau.html dessine la ville et les bureaux à partir de ces fichiers.
// Le panneau de Claude Code (/bureau) n'affiche que le texte.

const PANE = 'bureau'
const PORT = 8765
// Qui tient cette session : la page l'écrit sur le bureau du gestionnaire.
const ASSISTANT = 'claude'
const ADRESSE = `http://127.0.0.1:${PORT}/bureau.html`

const agents = atom({ plugin: 'bureau-agents', key: 'agents' } as const, [])
const main = atom({ plugin: 'bureau-agents', key: 'main' } as const, { isWorking: false })
const limits = atom({ plugin: 'bureau-agents', key: 'limits' } as const, [])
const etapes = atom({ plugin: 'bureau-agents', key: 'etapes' } as const, { etapes: [] })
const journal = atom({ plugin: 'bureau-agents', key: 'journal' } as const, [])

// L'outil que Claude appelle pour remplacer la liste d'étapes. Elle est gardée
// par projet ($.store), pour la retrouver dans une session suivante.
const OUTIL_ETAPES = 'etapes'
const NOM_OUTIL_ETAPES = 'mcp__bureau-agents__etapes'
const ETATS: Etape['etat'][] = ['fait', 'en_cours', 'a_faire']
const cleEtapes = () => `etapes:${racine ?? projet}`

// Ce qui garde la liste à jour sans que la personne ait à le demander : une
// consigne dans le prompt système, et un rappel en fin de tour. Le rappel ne
// vient que si le tour a changé quelque chose (fichier modifié, agent lancé,
// commit) sans passer par l'outil, qu'il reste des étapes ouvertes, et qu'aucun
// agent ne travaille encore : un tour d'attente ne change pas la liste.
const CONSIGNE_ETAPES =
  "Liste d'étapes du bureau : dès qu'un travail compte plusieurs étapes, crée la liste avec l'outil etapes avant de commencer. " +
  "Tiens-la à jour au fil du travail : en_cours quand tu entames une étape, fait dès qu'elle est finie, et ajoute ou retire les étapes qui changent. " +
  "Ne l'utilise pas pour un petit changement ou une simple question."
const RAPPEL_ETAPES =
  "Tu as travaillé pendant ce tour, mais la liste d'étapes n'a pas bougé et il lui reste des étapes ouvertes. " +
  "Si elle n'est plus juste, mets-la à jour avec l'outil etapes (liste complète). Si elle l'est, ou si ce tour n'y touchait pas, laisse-la. " +
  'Dans les deux cas, ne reprends pas ta réponse : conclus en une ligne.'
let aTravaille = false

function lireEtapes(brut: unknown): Etapes | string {
  const e = brut as { titre?: unknown; etapes?: unknown; notes?: unknown }
  if (!Array.isArray(e?.etapes)) return 'etapes doit être une liste'
  const liste: Etape[] = []
  for (const [i, x] of (e.etapes as unknown[]).entries()) {
    const t = x as { texte?: unknown; etat?: unknown; details?: unknown; code?: unknown }
    if (typeof t?.texte !== 'string' || !ETATS.includes(t.etat as Etape['etat'])) {
      return `étape ${i + 1} : texte (texte) et etat (fait, en_cours ou a_faire) obligatoires`
    }
    const details = Array.isArray(t.details) ? t.details.filter((d): d is string => typeof d === 'string') : undefined
    const code = typeof t.code === 'string' && t.code.trim() ? t.code : undefined
    liste.push({ texte: t.texte, etat: t.etat as Etape['etat'], ...(details?.length ? { details } : {}), ...(code ? { code } : {}) })
  }
  const notes = Array.isArray(e.notes) ? e.notes.filter((n): n is string => typeof n === 'string') : undefined
  return { ...(typeof e.titre === 'string' ? { titre: e.titre } : {}), etapes: liste, ...(notes?.length ? { notes } : {}) }
}

// Ce que le mod lit de bureau.json : le nombre de postes et qui est qui.
type Plan = {
  postes: unknown[]
  personnages: Record<string, string>
  // Le nom affiché d'un type d'agent (« Explore » → « explorateur ») ; sans nom, le type.
  noms?: Record<string, string>
}
type Moteur = Parameters<typeof read>[0] & {
  fs: { read: (chemin: string) => Promise<string>; write: (chemin: string, texte: string) => Promise<void> }
  plugin: { root: string }
  session: { id: () => Promise<string> }
  clock: { now: () => Promise<number>; after: (ms: number, fn: () => void) => { cancel: () => void } }
  process: {
    run: (argv: readonly string[], init?: { cwd?: string; timeoutMs?: number }) => Promise<{ exitCode: number; stdout: string }>
  }
}

// Relus au démarrage et à chaque /bureau. Le mod vit dans mod/ ; les images,
// le plan et la page vivent dans le dossier du projet, nommé par
// mod/projet.json : écrire dans le dossier du mod le ferait se recharger.
let dossier: string | undefined
let sessionId: string | undefined
// Après un /clear ou une reprise, le programme continue sous un autre
// identifiant, sans nouveau session.start. On retient celui qui vient de finir,
// jusqu'à ce que $.session.id() en donne un autre.
let idFini: string | undefined
let projet = '?'
let plan: Plan | undefined
let probleme: string | undefined

async function charger($: Moteur): Promise<void> {
  try {
    dossier = (JSON.parse(await $.fs.read(`${$.plugin.root}/projet.json`)) as { dossier: string }).dossier
    plan = JSON.parse(await $.fs.read(`${dossier}/bureau.json`)) as Plan
    probleme = undefined
  } catch (err) {
    probleme = `Lecture de projet.json ou bureau.json impossible : ${String(err)}`
  }
}

// L'état git du dossier de la session, relu au démarrage, à chaque fin de tour
// du gestionnaire et après ses commandes git qui le changent : commit, push,
// changement de branche, fusion… Rien n'est tiré du serveur (pas de fetch) : « à
// tirer » date du dernier fetch ou pull.
const RELEVE = 15 * 60000
type Depot =
  | { isGit: false }
  | { isGit: true; branche: string; isSuivie: boolean; aPousser: number; aTirer: number; modifies: number }
// Quand l'utilisation a été mesurée pour la dernière fois. Les limites sont
// celles du compte : la page prend la mesure la plus fraîche de toutes les sessions.
let mesure: number | undefined
let racine: string | undefined
let depot: Depot | undefined
let prochainReleve: { cancel: () => void } | undefined

// Claude fait les commits ; seul le push peut venir d'ailleurs (de toi, dans
// VS Code). Tant qu'il reste des commits à pousser, un relevé 15 minutes
// après le dernier, quelle qu'en soit la cause. Rien à pousser, ou pas un
// dépôt git : plus de relevé minuté, seulement ceux de fin de tour.
async function relever($: Moteur): Promise<void> {
  prochainReleve?.cancel()
  prochainReleve = undefined
  await lireDepot($)
  await publier($)
  const isEnAttente = depot?.isGit === true && (depot.aPousser > 0 || !depot.isSuivie)
  if (isEnAttente) prochainReleve = $.clock.after(RELEVE, () => void relever($))
}

async function lireDepot($: Moteur): Promise<void> {
  if (!racine) return
  try {
    const r = await $.process.run(['git', 'status', '--porcelain=v2', '--branch'], { cwd: racine, timeoutMs: 10000 })
    if (r.exitCode !== 0) {
      depot = { isGit: false }
      return
    }
    const lignes = r.stdout.split('\n').filter(Boolean)
    const entete = (cle: string) => lignes.find(l => l.startsWith(`# branch.${cle} `))?.split(' ').slice(2)
    const ecart = entete('ab') // [« +2 », « -0 »] : en avance, en retard sur la branche suivie
    depot = {
      isGit: true,
      branche: entete('head')?.[0] ?? '?',
      isSuivie: ecart !== undefined,
      aPousser: Number(ecart?.[0]?.slice(1) ?? 0),
      aTirer: Number(ecart?.[1]?.slice(1) ?? 0),
      modifies: lignes.filter(l => !l.startsWith('#')).length,
    }
  } catch {
    // git absent : on garde le dernier état connu.
  }
}

// Claude est le gestionnaire ; chaque type de subagent a son personnage.
const nomDe = (type: string): string => plan?.noms?.[type] ?? type

function personnageDe(type: string): string {
  return plan?.personnages[type] ?? plan?.personnages['*'] ?? 'employe'
}

// La page montre une ville : une maison par session ouverte. Chaque session
// écrit son propre fichier, vue/sessions/<id>.js, que la page relit toutes les
// demi-secondes. Il ne contient que les agents présents : c'est la page qui
// décide, à son horloge, quand un nouveau venu entre et quand un absent va
// remettre son travail puis sort. Le battement dit à la page que la session vit.
// Le reste vit dans outils/bureau.py, un programme à part : il sert la page, tient
// le registre et l'anti-veille à partir de ces fichiers. Le mod vérifie seulement
// qu'il tourne ; le bureau n'en a plus besoin une fois lancé, et il survit au mod.
async function lancerBureau($: Moteur): Promise<void> {
  if (!dossier) return
  try {
    await $.process.run(['python', `${dossier}/outils/bureau.py`, '--demarrer'], { cwd: dossier, timeoutMs: 15000 })
  } catch {
    // Python absent : le prochain essai dira la même chose, sans déranger.
  }
}

async function publier($: Moteur, isFermee = false): Promise<void> {
  if (!dossier || !sessionId) return
  try {
    const [liste, m, lim, et, jo, maintenant] = await Promise.all([
      read($, agents),
      read($, main),
      read($, limits),
      read($, etapes),
      read($, journal),
      $.clock.now(),
    ])
    // Un agent qui vient de finir reste dix secondes dans le fichier, marqué
    // « fini » : la page y lit sa conclusion avant de le faire partir. Un
    // rédacteur en attente reste tant que son billet est ouvert (pas de leftAt).
    const etat = {
      projet,
      assistant: ASSISTANT,
      fermee: isFermee,
      claude: { personnage: personnageDe('claude'), ...m },
      agents: liste
        .filter(a => a.leftAt === undefined || maintenant - a.leftAt < 10000
          || liste.some(b => isAuTravail(b) && b.parent === a.id))
        .map(a => ({ ...a, personnage: personnageDe(a.type), fini: a.leftAt !== undefined })),
      limites: ligneLimites(lim, maintenant),
      mesure: lim.length ? mesure : undefined,
      depot,
      etapes: et.etapes.length ? et : undefined,
      journal: jo.slice(-15),
      battement: maintenant,
    }
    await $.fs.write(
      `${dossier}/vue/sessions/${sessionId}.js`,
      `(window.BUREAU_SESSIONS = window.BUREAU_SESSIONS || {})[${JSON.stringify(sessionId)}] = ${JSON.stringify(etat)};\n`,
    )
  } catch {
    // La page garde le dernier état.
  }
}

// Une nouvelle conversation dans le même programme : une maison neuve, sans
// les agents ni le journal de l'ancienne. La liste d'étapes reste : elle est
// gardée par projet, pas par conversation.
// Le battement et le premier message peuvent arriver ensemble : ils partagent
// alors la même reprise. Le message attend qu'elle finisse, sinon la remise à
// zéro effacerait son « Claude travaille ».
let reprise: Promise<void> | undefined

async function reprendre($: Moteur): Promise<void> {
  if (idFini && !reprise) reprise = ouvrirMaison($).finally(() => { reprise = undefined })
  await reprise
}

async function ouvrirMaison($: Moteur): Promise<void> {
  try {
    const id = await $.session.id()
    if (id === idFini) return
    idFini = undefined
    sessionId = id
    await update($, agents, () => [])
    await update($, journal, () => [])
    await update($, main, () => ({ isWorking: false }))
    await publier($)
  } catch {
    // Le prochain battement réessaiera.
  }
}

// Le notebook d'un agent, deviné dans son mandat (« … NBK_X.Notebook … »),
// pour l'étiquette de son bureau. Rien de plus : le mod ne suit pas les
// fichiers que l'agent ouvre.
const GUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i

function devinerNotebook(texte: string): string | undefined {
  const m = texte.match(/([\w-]+)\.Notebook/) ?? texte.match(/\b(NBK_\w+)/)
  return m && !GUID.test(m[1]) ? m[1] : undefined
}

// Un bureau par billet. Le numéro se lit en tête de la description du lancement
// (« 1605 · rédaction », « 1605 · relecture fond »), sinon dans le chemin du
// billet cité par le mandat : billets/<chantier>/1605-abrege.md, ou
// billets/1605-abrege.md, en / comme en \. La clé est le numéro seul : une
// session ne sert qu'un projet.
const BILLET_DESCRIPTION = /^\s*(\d{3,5})\s*·/
const BILLET_CHEMIN = /billets[\/\\](?:[^\/\\\s]+[\/\\])*?(\d{3,5})-[^\/\\\s]*\.md/
// Le fichier même d'un billet : le gestionnaire le modifie pour le fermer.
const BILLET_FICHIER = /billets[\/\\](?:[^\/\\]+[\/\\])*?(\d{3,5})-[^\/\\]*\.md$/

function lireBillet(description: string, mandat: string): string | undefined {
  return description.match(BILLET_DESCRIPTION)?.[1] ?? mandat.match(BILLET_CHEMIN)?.[1]
}

// Le rédacteur d'un billet reste à son bureau entre son rapport et sa relance.
// Les autres agents du billet (les relecteurs) partent quand ils ont fini.
const isRedacteur = (a: Agent): boolean => a.billet !== undefined && /r[ée]dact/i.test(`${a.type} ${a.description}`)
// Au travail pour vrai : présent, et pas en attente.
const isAuTravail = (a: Agent): boolean => a.leftAt === undefined && !a.enAttente
// Un rédacteur qui a rendu son travail : assis, sans outil en main.
const mettreEnAttente = (a: Agent): Agent => ({ ...a, enAttente: true, activity: undefined, glyph: undefined, permission: false })

// Ce que fait un outil, en quelques mots, et son pictogramme dans la bulle.
const LIRE = ['Read', 'Grep', 'Glob', 'WebFetch', 'WebSearch', 'ToolSearch']
const ECRIRE = ['Edit', 'Write', 'NotebookEdit']
const COMMANDE = ['Bash', 'PowerShell']
// Les commandes d'essai d'un rédacteur : tests automatiques, vérification de
// l'app, ou scripts de contrôle (ils terminent avec le code 1 s'il y a des écarts).
const ESSAI = /\b(npm|pnpm|yarn)\s+(run\s+)?test\b|\bpytest\b|\bnode\s+--check\b|\bpython\s+-m\s+unittest\b|\bvitest\b|\bjest\b|\bcontrole_(gabarit|pipeline)\b/

function decrire(e: { tool: string }): { texte: string; glyph: string } {
  const a = e as unknown as Record<string, unknown>
  const cible = a.file_path ?? a.notebook_path ?? a.pattern ?? a.command ?? a.url ?? a.query ?? a.description ?? a.path
  let detail = typeof cible === 'string' ? cible : ''
  if (detail && (a.file_path || a.notebook_path)) detail = detail.split(/[\\/]/).pop() ?? detail
  if (detail.length > 50) detail = `${detail.slice(0, 47)}...`
  const glyph = LIRE.includes(e.tool)
    ? '?'
    : ECRIRE.includes(e.tool)
      ? '$'
      : COMMANDE.includes(e.tool)
        ? '>'
        : e.tool === 'Agent'
          ? '+'
          : '*'
  return { texte: detail ? `${e.tool} ${detail}` : e.tool, glyph }
}

const NOMS: Record<string, string> = { five_hour: '5h', seven_day: '7j' }
// La longueur de chaque fenêtre, en minutes.
const DUREES: Record<string, number> = { five_hour: 300, seven_day: 10080 }

// « 5h 80 % 1h15m /75  ·  7j 11 % 3j /57 » : la page en tire une jauge par
// fenêtre, avec le temps qui reste avant que chacune reparte. Le nombre après
// la barre est la part de la fenêtre déjà passée, en % : la couleur de la jauge
// compare l'utilisation à ce rythme. Avant la première mesure : « 5h ?  ·  7j ? ».
// Dès 24 h, des jours et des heures (« 1j12h ») ; en deçà, des heures (« 23h »),
// avec leurs minutes sous 10 h (« 1h15m », « 56m »). Une seconde unité à zéro
// tombe (« 1j », « 1h »). La jauge tient alors dans sa colonne.
function tempsRestant(min: number): string {
  const [j, h, m] = [Math.floor(min / 1440), Math.floor((min % 1440) / 60), min % 60]
  if (j) return h ? `${j}j${h}h` : `${j}j`
  if (h >= 10 || (h && !m)) return `${h}h`
  return h ? `${h}h${m}m` : `${m}m`
}

function ligneLimites(liste: Limit[], maintenant: number): string {
  if (liste.length === 0) return '5h ?  ·  7j ?'
  return liste
    .map(l => {
      const base = `${NOMS[l.kind] ?? l.kind} ${l.percentUsed} %`
      if (!l.resetsAt) return base
      const min = Math.max(0, Math.round((new Date(l.resetsAt).getTime() - maintenant) / 60000))
      const duree = DUREES[l.kind]
      const passe = duree ? ` /${Math.max(0, Math.round((1 - min / duree) * 100))}` : ''
      return `${base} ${tempsRestant(min)}${passe}`
    })
    .join('  ·  ')
}

const EN_COURS = ['pending', 'running', 'waiting']

// Les jetons d'une requête, ajoutés au compte d'un acteur. L'entrée d'une
// requête se partage en trois : lue au plein prix, relue du cache, mise en cache.
// L'écriture au cache a deux tarifs : cache d'une heure, ou de cinq minutes.
// Si la requête n'en donne pas le partage, celui d'usage : une heure pour le
// gestionnaire, cinq minutes pour un agent.
type Usage = {
  input_tokens?: number
  cache_read_input_tokens?: number
  cache_creation_input_tokens?: number
  cache_creation?: { ephemeral_1h_input_tokens?: number }
  output_tokens?: number
}
function ajouter(j: Jetons | undefined, u: Usage | undefined, isAgent: boolean): Jetons {
  const ecrit = u?.cache_creation_input_tokens ?? 0
  const uneHeure = u?.cache_creation?.ephemeral_1h_input_tokens
  return {
    neuf: (j?.neuf ?? 0) + (u?.input_tokens ?? 0),
    relu: (j?.relu ?? 0) + (u?.cache_read_input_tokens ?? 0),
    ecrit: (j?.ecrit ?? 0) + ecrit,
    ecrit1h: (j?.ecrit1h ?? 0) + (typeof uneHeure === 'number' ? uneHeure : isAgent ? 0 : ecrit),
    sortie: (j?.sortie ?? 0) + (u?.output_tokens ?? 0),
  }
}
// Le compte de tous les acteurs de la session, par modèle.
const parModele = (m: { parModele?: Record<string, Jetons> }, modele: string, u: Usage | undefined, isAgent: boolean) => ({
  ...m.parModele,
  [modele]: ajouter(m.parModele?.[modele], u, isAgent),
})

// Le journal : une ligne par agent lancé ou fini, fichier modifié, erreur
// d'outil, demande de permission et commit. Les lectures n'y vont pas : elles
// noieraient le reste. On en garde 50 ; la page montre les 15 dernières.
const JOURNAL_MAX = 50
async function noter($: Moteur, texte: string): Promise<void> {
  const t = await $.clock.now()
  await update($, journal, l => [...l, { t, texte }].slice(-JOURNAL_MAX))
}
// Lève la marque « t'attend » de Claude (agentId absent) ou d'un agent.
async function lever($: Moteur, agentId?: string): Promise<void> {
  if (agentId === undefined) {
    if ((await read($, main)).permission) await update($, main, m => ({ ...m, permission: false }))
  } else if ((await read($, agents)).some(a => a.id === agentId && a.permission)) {
    await update($, agents, l => l.map(a => (a.id === agentId ? { ...a, permission: false } : a)))
  }
}

// Qui a fait le geste : Claude, ou le type de l'agent.
const qui = (agentId?: string) => {
  const type = agentId === undefined ? undefined : connus.get(agentId)?.type
  return agentId === undefined ? 'Claude' : type ? nomDe(type) : 'agent'
}

// Un relecteur termine par « Bilan : 1 ⛔, 3 ⚠️ » ou « Bilan : rien ». Des ⛔,
// il sacre ; des ⚠️ seulement, il a des remarques ; sinon, il coche en vert.
// Seul le dernier bilan compte : un ⛔ cité ailleurs dans le texte ne dit rien.
function conclure(texte: string): Agent['conclusion'] {
  const bilan = [...texte.matchAll(/Bilan\s*:([^\n]*)/g)].pop()?.[1] ?? ''
  const compte = (motif: RegExp) => Number(bilan.match(motif)?.[1] ?? 0)
  if (compte(/(\d+)\s*⛔/) > 0) return 'erreurs'
  if (compte(/(\d+)\s*⚠/) > 0) return 'remarques'
  return 'ok'
}

// La fiche de chaque agent vu dans la session, gardée après son départ : un
// agent relancé (SendMessage) revient sans nouveau lancement.
const connus = new Map<string, Agent>()

// Met un agent dans la liste : au bureau de son billet s'il en a déjà un, sinon
// à un poste libre, qui devient celui du billet. Une seule ligne par agent : la
// page ne dessine qu'un avatar par identifiant, mais son panneau lit la liste
// ligne par ligne, et y montrerait un doublon. (La page refait ce choix à sa
// façon : c'est elle qui place les gens.)
function placer(liste: Agent[], fiche: Agent): Agent[] {
  const autres = liste.filter(a => a.id !== fiche.id)
  const presents = autres.filter(a => a.leftAt === undefined)
  const duBillet = fiche.billet === undefined ? undefined : presents.find(a => a.billet === fiche.billet && a.desk >= 0)
  if (duBillet) return [...autres, { ...fiche, desk: duBillet.desk }]
  const pris = new Set(presents.map(a => a.desk))
  const libre = Array.from({ length: plan?.postes.length ?? 0 }, (_, i) => i).find(i => !pris.has(i))
  return [...autres, { ...fiche, desk: libre ?? -1 }]
}

// Un agent qui reprend après être parti revient dans la liste, au bureau de son
// billet ou à un poste libre, comme un nouveau venu. Un rédacteur en attente
// est encore assis : il se remet simplement au travail. Rend vrai s'il a bougé.
async function revenir($: Moteur, id: string): Promise<boolean> {
  const fiche = connus.get(id)
  if (!fiche) return false
  const liste = await read($, agents)
  if (liste.some(a => a.id === id && a.leftAt === undefined && a.enAttente)) {
    await update($, agents, l => l.map(a => (a.id === id ? { ...a, enAttente: undefined } : a)))
    return true
  }
  if (liste.some(a => a.id === id && a.leftAt === undefined)) return false
  const maintenant = await $.clock.now()
  await update($, agents, l => placer(l, { ...fiche, enteredAt: maintenant }))
  return true
}

// Le dernier signe de vie de chaque agent (début de tour, requête au modèle,
// outil), et combien de ses requêtes et outils sont encore en cours. Le ménage
// s'en sert : un agent muet part de lui-même, même si Claude Code le dit encore
// au travail (un agent fini puis réveillé par une tâche d'arrière-plan).
const REPOS = 5 * 60000 // muet, sans rien en cours
const PLAFOND = 60 * 60000 // muet, avec un outil ou une requête en cours
const signes = new Map<string, { vu: number; enVol: number }>()

async function signe($: Moteur, id: string, delta = 0): Promise<void> {
  const s = signes.get(id) ?? { vu: 0, enVol: 0 }
  signes.set(id, { vu: await $.clock.now(), enVol: Math.max(0, s.enVol + delta) })
}

// Ni celui qui attend ta permission, ni celui dont un agent travaille encore.
function isEndormi(a: Agent, liste: Agent[], maintenant: number): boolean {
  if (a.permission || liste.some(b => isAuTravail(b) && b.parent === a.id)) return false
  const s = signes.get(a.id)
  return maintenant - (s?.vu ?? a.enteredAt) > ((s?.enVol ?? 0) > 0 ? PLAFOND : REPOS)
}

// La fin d'un billet : ses rédacteurs en attente quittent leur bureau, qui se
// libère. Sans numéro, tous les billets (le gestionnaire finit son tour).
// Rend vrai si quelqu'un est parti.
async function liberer($: Moteur, billet?: string): Promise<boolean> {
  const maintenant = await $.clock.now()
  const isVise = (a: Agent) => a.enAttente === true && a.leftAt === undefined && (billet === undefined || a.billet === billet)
  if (!(await read($, agents)).some(isVise)) return false
  await update($, agents, l => l.map(a => (isVise(a) ? { ...a, enAttente: undefined, leftAt: maintenant } : a)))
  if (billet !== undefined) await noter($, `▣ billet ${billet} fermé`)
  return true
}

export const register: Register = on => {
  let menage: { cancel: () => void } | undefined
  let battement: { cancel: () => void } | undefined
  let tours = 0

  on('session.start', async ($, e, next) => {
    await charger($)
    sessionId = await $.session.id()
    // La racine du projet, pas le dossier courant : un « cd » dans le
    // terminal de Claude déplace le second, jamais la première.
    racine = await $.session.root().catch(() => e.cwd)
    projet = racine.split(/[\\/]/).filter(Boolean).pop() ?? racine
    try {
      const garde = await $.store.get(cleEtapes())
      if (garde && typeof garde === 'object') await update($, etapes, () => garde as Etapes)
    } catch {
      // Rien de gardé pour ce projet : la liste attend le premier appel de l'outil.
    }
    await $.tool.register({
      name: OUTIL_ETAPES,
      isDeferred: false,
      description:
        "Remplace la liste d'étapes affichée à la personne dans le panneau de droite du bureau (bouton « Étapes »). " +
        "Appelle-la chaque fois qu'une liste d'étapes de travail change (étape confirmée, ajoutée ou retirée), avec la liste complète. " +
        'Chaque étape : texte, etat (fait, en_cours ou a_faire), details (lignes facultatives), ' +
        'code (facultatif : bloc à copier tel quel, comme des paramètres ou une requête, affiché en police fixe avec un bouton Copier). ' +
        'notes : points en attente, hors des étapes. La liste est gardée par projet.',
      inputSchema: {
        type: 'object',
        properties: {
          titre: { type: 'string', description: 'Le titre de la liste' },
          etapes: {
            type: 'array',
            items: {
              type: 'object',
              properties: {
                texte: { type: 'string' },
                etat: { type: 'string', enum: ETATS },
                details: { type: 'array', items: { type: 'string' } },
                code: { type: 'string', description: 'Bloc à copier tel quel, sauts de ligne compris' },
              },
              required: ['texte', 'etat'],
            },
          },
          notes: { type: 'array', items: { type: 'string' } },
        },
        required: ['etapes'],
      },
    })
    await relever($)

    void lancerBureau($)
    battement?.cancel()
    battement = $.clock.every(10000, () => {
      void reprendre($)
      void publier($)
      // Une fois par minute : relance le bureau s'il a été arrêté.
      if (++tours % 6 === 0) void lancerBureau($)
    })
    await $.command.register({
      name: 'bureau',
      description: 'Reconvertit les images du bureau et ouvre le résumé des agents',
    })
    // Pas d'ouverture automatique du panneau : la ville vit dans la page web,
    // et le panneau s'ouvre sur demande seulement (/bureau).
    try {
      const usage = await $.session.usage()
      await update($, limits, () => usage.rateLimits)
      mesure = await $.clock.now()
      await update($, main, m => ({ ...m, contexte: usage.context, cout: usage.cost?.usd }))
    } catch {
      // Pas encore de mesure : la ligne d'utilisation attendra session.measure.
    }
    // Le modèle se lit dès le départ ; l'effort et le cache attendent la
    // première requête.
    try {
      const modele = await $.session.model()
      await update($, main, m => ({ ...m, modele: m.modele ?? modele }))
    } catch {
      // Pas de modèle encore : la première requête le dira.
    }
    await publier($)

    // Filet de sécurité : un agent qui a fini sans qu'on l'entende, ou muet
    // depuis trop longtemps, part quand même, et ceux qui sont partis depuis
    // longtemps quittent la liste. Le ménage ne ramène personne : la liste de
    // Claude Code peut garder « au travail » un agent qui a fini. Celui qui
    // reprend pour vrai revient par son tour, sa requête ou son outil.
    // Un rédacteur en attente ne part qu'à la fermeture de son billet ; un
    // rédacteur fini sans qu'on l'entende (ou réveillé, puis rendormi) se remet
    // en attente au lieu de partir : son billet garde son bureau.
    menage?.cancel()
    menage = $.clock.every(3000, () => {
      void (async () => {
        const [liste, vivants, maintenant] = await Promise.all([
          read($, agents),
          $.agent.list(),
          $.clock.now(),
        ])
        const actifs = new Set(vivants.filter(v => EN_COURS.includes(v.status)).map(v => v.id))
        const suite = liste
          .filter(a => a.leftAt === undefined || maintenant - a.leftAt < 15000)
          .map(a => {
            if (!isAuTravail(a) || (actifs.has(a.id) && !isEndormi(a, liste, maintenant))) return a
            return isRedacteur(a) ? mettreEnAttente(a) : { ...a, leftAt: maintenant }
          })
        if (JSON.stringify(suite) !== JSON.stringify(liste)) {
          await update($, agents, () => suite)
          await publier($)
        }
      })()
    })

    return next(e)
  })

  // La maison disparaît de la ville tout de suite, sans attendre que son
  // battement s'éteigne. Après un /clear ou une reprise, le programme continue :
  // le battement reste, et reprendre() ouvre la maison de la nouvelle conversation.
  on('session.end', async ($, e, next) => {
    const isContinue = e.reason === 'clear' || e.reason === 'resume'
    if (!isContinue) {
      battement?.cancel()
      prochainReleve?.cancel()
    }
    await publier($, true)
    if (isContinue) {
      idFini = e.sessionId
      sessionId = undefined
    }

    return next(e)
  })

  // /bureau : reconvertit les PNG (outils/construire.py), relit, et ouvre.
  on('command.run', { command: 'bureau' }, async $ => {
    let rapport = 'Images reconverties.'
    try {
      if (!dossier) await charger($)
      const r = await $.process.run(['python', `${dossier}/outils/construire.py`], {
        cwd: dossier,
        timeoutMs: 120000,
      })
      if (r.exitCode !== 0) rapport = `La conversion a échoué ; la ville garde ses images d'avant.\n${r.stderr}`
    } catch (err) {
      rapport = `Python introuvable ; la ville garde ses images d'avant. (${String(err)})`
    }
    await charger($)
    await lancerBureau($)
    await publier($)
    $.ui.invalidate('ui.render')
    await $.ui.open({ id: PANE, title: 'Bureau' })

    return {
      text:
        probleme ??
        `${rapport} Recharge la page pour voir les nouvelles images.\nDans VS Code : Ctrl+Maj+P, « Open Integrated Browser », puis ${ADRESSE}\nDans Edge : ouvre ${dossier}/vue/bureau.html, puis F11.`,
    }
  })

  on('session.measure', async ($, e, next) => {
    await update($, limits, () => e.rateLimits)
    mesure = await $.clock.now()
    await update($, main, m => ({ ...m, contexte: e.context, cout: e.cost?.usd ?? m.cout }))
    await publier($)

    return next(e)
  })

  // Chaque requête au modèle. Pour le gestionnaire : quel modèle, quel effort,
  // et quand la réponse a fini (le cache du contexte court à partir de là).
  // Pour un agent : la fiche de sa carte (modèle, effort, requêtes, contexte,
  // jetons écrits).
  on('turn.step', async function* ($, e, next) {
    if (e.agentId !== undefined) {
      await signe($, e.agentId, 1)
      if (await revenir($, e.agentId)) await publier($)
    }
    let r
    try {
      r = yield* next(e)
    } finally {
      if (e.agentId !== undefined) await signe($, e.agentId, -1)
    }
    if (e.agentId === undefined) {
      const maintenant = await $.clock.now()
      const effort = e.effort === undefined ? undefined : String(e.effort)
      const out = r.usage?.output_tokens ?? 0
      await update($, main, m => ({ ...m, modele: e.model, effort, reponse: maintenant, req: (m.req ?? 0) + 1, out: (m.out ?? 0) + out, jetons: ajouter(m.jetons, r.usage, false), parModele: parModele(m, e.model, r.usage, false) }))
      await publier($)
    } else {
      const u = r.usage
      // Le total des agents vit chez le gestionnaire : il survit à leur départ.
      await update($, main, m => ({ ...m, jetonsAgents: ajouter(m.jetonsAgents, u, true), parModele: parModele(m, e.model, u, true) }))
      const effort = e.effort === undefined ? undefined : String(e.effort)
      const ctx = u ? u.input_tokens + u.cache_read_input_tokens + u.cache_creation_input_tokens : undefined
      await update($, agents, liste =>
        liste.map(a =>
          a.id === e.agentId
            ? { ...a, modele: e.model, effort, req: (a.req ?? 0) + 1, ctx: ctx ?? a.ctx, out: (a.out ?? 0) + (u?.output_tokens ?? 0), jetons: ajouter(a.jetons, u, true) }
            : a,
        ),
      )
    }

    return r
  })

  on('agent.spawn', async ($, e, next) => {
    const r = await next(e)
    const id = 'agentId' in r ? r.agentId : undefined
    if (id) {
      const maintenant = await $.clock.now()
      // Une reprise (SendMessage) repasse ici, avec le même identifiant, et son
      // événement ne redit pas forcément le type ni le billet : la fiche connue
      // reste la bonne.
      const billet = lireBillet(e.description ?? '', e.prompt ?? '')
      const connu = connus.get(id)
      const fiche: Agent = connu ? { ...connu, billet: connu.billet ?? billet } : {
        id,
        type: e.subagentType,
        description: e.description,
        desk: -1,
        enteredAt: maintenant,
        notebook: devinerNotebook(`${e.description} ${e.prompt}`),
        parent: e.parentAgentId,
        billet,
      }
      connus.set(id, fiche)
      await signe($, id)
      await noter($, `→ ${nomDe(fiche.type)} · ${e.description || fiche.description}`)
      // L'agent tourne déjà : sa première action a pu le remettre dans la liste
      // (revenir). Il garde alors sa place. Un rédacteur relancé est souvent
      // encore assis, en attente : il se remet au travail sur place.
      await update($, agents, liste =>
        liste.some(a => a.id === id && a.leftAt === undefined)
          ? liste.map(a => (a.id === id ? { ...a, billet: a.billet ?? fiche.billet, enAttente: undefined } : a))
          : placer(liste, { ...fiche, enteredAt: maintenant }),
      )
      await publier($)
    }

    return r
  })

  on('turn.start', async ($, e, next) => {
    if (e.agentId === undefined) {
      await reprendre($)
      aTravaille = false
      await update($, main, m => ({ ...m, isWorking: true }))
      await publier($)
    } else {
      await signe($, e.agentId)
      if (await revenir($, e.agentId)) await publier($)
    }

    return next(e)
  })

  on('turn.complete', async ($, e, next) => {
    const r = await next(e)
    if (e.agentId === undefined) {
      // Le tour fini efface ce qu'il faisait, pas sa fiche (modèle, effort, contexte, cache).
      await update($, main, ({ modele, effort, reponse, contexte, req, cout, out, jetons, jetonsAgents, parModele }) => ({ isWorking: false, modele, effort, reponse, contexte, req, cout, out, jetons, jetonsAgents, parModele, permission: false }))
      // Filet : ce qui a été fait à la main dans VS Code se voit au tour suivant.
      await relever($)
    } else {
      // Sa conclusion décide s'il sacre, s'il a des remarques ou s'il coche en vert.
      const conclusion = conclure(r.text ?? '')
      const maintenant = await $.clock.now()
      const conclu = conclusion === 'erreurs' ? ' · erreurs' : conclusion === 'remarques' ? ' · remarques' : ''
      await noter($, `✓ ${qui(e.agentId)} fini${conclu}`)
      // Le rédacteur d'un billet reste assis à son bureau jusqu'à sa relance ou
      // la fermeture du billet ; les autres partent.
      await update($, agents, liste =>
        liste.map(a =>
          a.id === e.agentId && a.leftAt === undefined
            ? isRedacteur(a) ? { ...mettreEnAttente(a), conclusion } : { ...a, leftAt: maintenant, conclusion }
            : a,
        ),
      )
    }
    await publier($)

    return r
  })

  on('tool.call', async ($, e, next) => {
    const { texte, glyph } = decrire(e)
    const isPrincipal = e.agentId === undefined
    const commande = (e as unknown as { command?: unknown }).command
    const isShell = isPrincipal && COMMANDE.includes(e.tool) && typeof commande === 'string'
    const isCommit = isShell && /\bgit\b[^|;&]*\b(commit|push)\b/.test(commande)
    const isGit = isCommit || (isShell && /\bgit\b[^|;&]*\b(switch|checkout|merge|rebase|pull|fetch|reset|revert|cherry-pick|stash|restore)\b/.test(commande))
    if (ECRIRE.includes(e.tool) || isCommit || (isPrincipal && e.tool === 'Agent')) aTravaille = true
    // Le journal : les fichiers modifiés et les erreurs d'outil, une fois l'outil fini.
    const journaliser = async <R extends { isError?: boolean }>(r: R): Promise<R> => {
      await lever($, e.agentId)
      if (r.isError) await noter($, `✗ ${qui(e.agentId)} · ${texte}`)
      else if (ECRIRE.includes(e.tool)) await noter($, `✎ ${qui(e.agentId)} · ${texte}`)
      if (r.isError || ECRIRE.includes(e.tool)) await publier($)

      return r
    }
    // L'outil d'un agent compte comme « en cours » jusqu'à son retour.
    const agentId = e.agentId
    const suivre: typeof next =
      agentId === undefined
        ? next
        : async ev => {
            await signe($, agentId, 1)
            try {
              return await next(ev)
            } finally {
              await signe($, agentId, -1)
            }
          }
    if (isPrincipal) {
      await update($, main, m => ({ ...m, activity: texte, glyph }))
    } else if ((await revenir($, e.agentId)) || (await read($, agents)).some(a => a.id === e.agentId)) {
      await update($, agents, liste =>
        liste.map(a => (a.id === e.agentId ? { ...a, activity: texte, glyph } : a)),
      )
    }
    await publier($)

    // L'essai du rédacteur (tests, vérification de l'app) : la page envoie
    // l'employé à la photocopieuse, et le verdict allume le voyant vert ou rouge.
    if (!isPrincipal && COMMANDE.includes(e.tool) && typeof commande === 'string' && ESSAI.test(commande)) {
      await update($, agents, liste =>
        liste.map(a => (a.id === e.agentId ? { ...a, controles: (a.controles ?? 0) + 1 } : a)),
      )
      const r = await suivre(e)
      // Chaque passage garde son verdict : la page fait un aller-retour par passage.
      const verdict = r.isError ? 'ecarts' : 'ok'
      await update($, agents, liste =>
        liste.map(a => (a.id === e.agentId ? { ...a, verdicts: [...(a.verdicts ?? []), verdict] } : a)),
      )
      await publier($)

      return journaliser(r)
    }
    // Une commande git du gestionnaire : git est relu une fois la commande
    // terminée (next rend la main après), donc son effet est déjà écrit.
    if (isGit) {
      const r = await next(e)
      if (isCommit && !r.isError) await noter($, /\bpush\b/.test(String(commande)) ? '● push' : '● commit')
      await relever($)

      return journaliser(r)
    }
    // Le gestionnaire modifie le fichier d'un billet : il le ferme (ou en ferme
    // une section). Le bureau du billet se libère une fois l'écriture faite.
    const fichier = (e as unknown as { file_path?: unknown }).file_path
    const ferme = isPrincipal && (e.tool === 'Edit' || e.tool === 'Write') && typeof fichier === 'string'
      ? fichier.match(BILLET_FICHIER)?.[1]
      : undefined
    if (ferme !== undefined) {
      const r = await next(e)
      if (!r.isError && (await liberer($, ferme))) await publier($)

      return journaliser(r)
    }
    if (!isPrincipal || e.tool !== 'Agent') return journaliser(await suivre(e))

    // Le gestionnaire attend (et fume) pendant qu'un agent qu'il a lancé travaille.
    await update($, main, m => ({ ...m, attente: (m.attente ?? 0) + 1 }))
    await publier($)
    try {
      return await next(e)
    } finally {
      await update($, main, m => ({ ...m, attente: Math.max(0, (m.attente ?? 1) - 1) }))
      await publier($)
    }
  })

  // Une demande de permission, de Claude ou d'un agent : au journal, et la page
  // marque celui qui attend (✋) jusqu'à la fin de l'outil demandé.
  on('classic.PermissionRequest', async ($, e, next) => {
    await noter($, `? ${qui(e.agent_id)} demande ${e.tool_name}`)
    if (e.agent_id === undefined) await update($, main, m => ({ ...m, permission: true }))
    else await update($, agents, l => l.map(a => (a.id === e.agent_id ? { ...a, permission: true } : a)))
    await publier($)

    return next(e)
  })

  on('tool.call', { tool: NOM_OUTIL_ETAPES }, async ($, e) => {
    const lu = lireEtapes(e)
    if (typeof lu === 'string') return { deny: lu }
    aTravaille = false
    const liste = { ...lu, maj: await $.clock.now() }
    await update($, etapes, () => liste)
    await $.store.set(cleEtapes(), liste)
    await publier($)
    const reste = liste.etapes.filter(x => x.etat !== 'fait').length

    return { result: `Liste affichée : ${liste.etapes.length} étapes, ${reste} à faire ou en cours.` }
  })

  // La consigne, là où l'outil est offert. Un texte fixe : il ne brise pas le cache.
  on('prompt.compose', async ($, e, next) => {
    const r = await next(e)
    if (!e.tools.includes(NOM_OUTIL_ETAPES)) return r

    return { sections: [...r.sections, { id: 'bureau-agents:etapes', text: CONSIGNE_ETAPES, scope: 'session' }] }
  })

  // Claude veut finir son tour. Une seule relance : stop_hook_active dit que
  // cette fin vient déjà d'une relance, et Claude rend alors la main pour de bon.
  // Sa fin de tour ferme aussi les billets : les rédacteurs encore en attente
  // partent, et leurs bureaux se libèrent. Ils ne comptent pas comme des agents
  // au travail : le rappel d'étapes vient quand même.
  on('classic.Stop', async ($, e, next) => {
    if ((e as unknown as { agent_id?: string }).agent_id === undefined && (await liberer($))) await publier($)
    const isAttente = (await read($, agents)).some(isAuTravail)
    const isRappel = aTravaille && !isAttente && !e.stop_hook_active && (await read($, etapes)).etapes.some(x => x.etat !== 'fait')
    aTravaille = false
    const r = await next(e)

    return isRappel ? { block: RAPPEL_ETAPES, ...r } : r
  })

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const { Box, Text } = $.ui.resolve(e)
    const [liste, m, lim, maintenant] = await Promise.all([read($, agents), read($, main), read($, limits), $.clock.now()])
    const presents = liste.filter(a => a.leftAt === undefined)

    return (
      <Box flexDirection="column">
        {probleme ? <Text color="red">{probleme}</Text> : null}
        <Text>{ligneLimites(lim, maintenant)}</Text>
        <Text>
          Gestionnaire (Claude) :{' '}
          {(m.attente ?? 0) > 0 ? 'attend ses agents' : m.isWorking ? (m.activity ?? 'réfléchit') : 'au repos'}
        </Text>
        {presents.map(a => (
          <Text>
            {personnageDe(a.type)} · {a.type}
            {a.notebook ? ` · ${a.notebook}` : ''} ({a.description}) : {a.enAttente ? 'attend sa relance' : (a.activity ?? 'arrive')}
          </Text>
        ))}
        <Text dimColor>La ville : {ADRESSE}</Text>
      </Box>
    )
  })
}
