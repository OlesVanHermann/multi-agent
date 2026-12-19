# Moteurs Claude Code et Codex CLI

Depuis la version 3.1.0, le modèle est l’unique sélecteur de moteur :

- `claude-*` lance Claude Code ;
- `gpt-*` lance OpenAI Codex CLI.

Le dashboard ne demande donc aucun choix de CLI. Un changement de modèle ne
change ni le répertoire de prompts, ni les fichiers de mémoire, ni
`.history`, ni l’identité Redis de l’agent.

## Profils

Les huit slots visibles sont neutres : `login1a` à `login4b`. Selon le modèle,
`login2b` devient automatiquement `claude2b` ou `codex2b`. Chaque répertoire
Codex doit être connecté séparément :

```bash
source setup/login_create.sh codex1a codex1b codex2a codex2b \
  codex3a codex3b codex4a codex4b
```

Après authentification, sécuriser et auditer la persistance :

```bash
python3 scripts/audit-codex-sessions.py --apply --all-profiles
```

Chaque compte conserve un `CODEX_HOME` distinct. L'outil impose la méthode
ChatGPT et le stockage fichier, applique les permissions `700/600/600`,
contrôle le statut et détecte les `auth.json` identiques sans afficher leur
contenu ni leur hash. Un doublon exige une réauthentification humaine avec
`codex login --device-auth`; aucun logout, login ou redémarrage n'est
automatique.

Choisir **Sign in with ChatGPT**. Le démarrage refuse une authentification par
clé API, supprime `OPENAI_API_KEY` et `CODEX_API_KEY` de l’environnement et
force `forced_login_method=chatgpt`.

## Cycle interactif commun

Pour les deux moteurs, `agent.sh` crée le tmux, attend que le TUI soit prêt,
applique explicitement le modèle demandé, démarre le même bridge puis injecte
le même prompt `deviens agent` (ou la même liste de fichiers x45/z21). Claude
accepte `/model <identifiant>` ; Codex est piloté par son picker uniquement lors
du démarrage ou d'un changement demandé.
Codex est lancé avec `--dangerously-bypass-approvals-and-sandbox`; aucun
`codex exec`, JSONL ou appel API n’est utilisé.

Codex est aussi lancé avec `--no-alt-screen` (mode ligne, comme Claude Code).
En écran alternatif, il redessinait tout le pane — 2000 lignes
(`prompts/tmux.height`) — à chaque rafraîchissement : sur les longues
conversations, son thread d'affichage `codex-main` saturait un cœur et la
saisie arrivait au compte-gouttes (relevé mx81, codex-cli 0.170.0,
2026-11-22). En mode ligne, seul le bas est redessiné et l'historique part
dans le scrollback tmux. L'option s'applique au prochain lancement du CLI :
pour un agent déjà démarré, `./scripts/agent.sh update <id>` (bouton
« update harness ») relance Codex sur la même conversation.

Les états web sont dérivés de `markers.claude.yaml` ou
`markers.codex.yaml`. La saisie web continue d’utiliser les mêmes opérations
tmux `send-keys` et la communication inter-agent conserve les mêmes streams
Redis.

## Observation du modèle sans blocage

Le bridge n'envoie jamais `/model` ou `/effort` sans argument pour consulter
l'état. Dans Claude Code, ces commandes ouvrent des pickers interactifs : les
utiliser comme sondes laisse le menu ouvert et bloque l'agent.

L'état runtime est donc relevé passivement :

- Codex expose modèle et effort dans son footer ;
- Claude est observé uniquement à partir des confirmations déjà rendues après
  un changement explicite ;
- si Claude n'expose aucune confirmation récente, la valeur runtime reste
  inconnue et la valeur configurée reste affichée séparément.

Une information inconnue ne déclenche jamais une commande TUI. `/model` et
`/effort` ne sont envoyés qu'avec l'intention de modifier la configuration.

Le sweep d'usage réutilise la vue `/status` qu'il ouvre déjà pour relever aussi
le champ `Model:`. Le même parseur couvre Claude Code et Codex, et enregistre
le modèle avec les informations du profil. Il ne faut jamais ajouter une
seconde sonde `/model` pour cette donnée.

Un `/model` refusé par le compte est signalé à l'envoi, pas par cette
observation passive. `engine_apply_model_effort` compte, avant et après, les
lignes « … isn't available for your account yet » (relevé Claude Code 2.1.334,
mx9, 2026-12-05, sur `claude-mythos-5-2` et `claude-mythos-5-1`), applique
quand même l'effort, puis rend 1 avec un message sur stderr : avertissement au
démarrage, changement non appliqué dans le dashboard. C'est la seule forme de
refus relevée. Le bridge ne la lit pas : l'agent ne passe pas en
`model_mismatch`.

## Effort et reasoning

Les fichiers `.effort` portent cinq niveaux dont les lettres suivent les noms
réels des CLI (décision opérateur, 2026-10-09) :

| Interface (bouton) | Fichier | Claude Code | Codex |
|---|---|---|---|
| `L` | `L` | `/effort low` | `1. Low` |
| `M` | `M` | `/effort medium` | `2. Medium` |
| `H` | `H` | `/effort high` | `3. High` |
| `X` | `X` | `/effort xhigh` | `4. Extra high` |
| `M` (max, bulle « max ») | `MAX` | `/effort max` | `5. More reasoning…` → `1. Max` |
| `A` (auto, claude uniquement) | `AUTO` | `/effort auto` | — (vaut `H` : `3. High`) |

`AUTO` rend le niveau au CLI (« Use the default level ») ; la confirmation est
« Effort level set to auto » et le footer montre le niveau retenu (`◐ medium`
sur Opus 5.5). Codex n'a pas de niveau automatique : le bouton n'y est pas
proposé et un `AUTO` hérité du défaut global y est appliqué comme `H`.
[Relevé : Claude Code 2.1.337, TUI réel, 2026-12-06]

`Ultra` (codex) n'est jamais proposé. **Ultracode** n'est plus un niveau : c'est
un interrupteur séparé, propre aux modèles Claude 5 (`prompts/<id>.ultracode`
= `on` | `off` ; plus de bouton `U` dans le panneau depuis le 2026-12-06,
réglage par fichier ou `POST /api/config/ultracode`). Il n'est jamais persisté. Le framework
envoie donc `/effort ultracode on|off` à chaud et le renvoie à chaque démarrage
quand il vaut `on` (`engine_apply_ultracode`). Depuis Claude Code 2.1.337,
`/effort <niveau>` et `/effort auto` l'éteignent (« · Ultracode off ») : le
backend le renvoie après tout changement d'effort à chaud, et le démarrage
l'applique après l'effort. Le bridge lit son état réel sur la bordure du
composer (`runtime_ultracode_pattern`).

### Autocompact

`prompts/<id>.autocompact` choisit la taille de contexte à laquelle Claude Code
résume la conversation (`/autocompact`). Le panneau Login/Model l'expose dans
la colonne **Autocompact**, un menu déroulant : `auto`, puis `100k`, `200k` …
`900k`, `1m` — les choix du picker du CLI (`engines.AUTOCOMPACT_CHOICES`).
Sans aucun fichier `.autocompact`, la valeur est `1m` (décision opérateur,
2026-12-06 : `engines.AUTOCOMPACT_DEFAULT` / `engine_autocompact_default`). Une valeur supérieure à la
fenêtre du modèle est plafonnée par le CLI. Même cascade que `.effort` :
agent, groupe parent, `default.autocompact`. Claude uniquement.

Le CLI enregistre ce réglage **par modèle dans le `settings.json` du profil**
(`modelSettings.<modèle>.autoCompactWindow`), comme l'effort. Deux agents sur le
même login et le même modèle partagent donc la valeur en vigueur : le dernier
envoyé l'emporte. Le framework envoie `/autocompact <valeur>` à chaque
démarrage (après `/model`), après un changement de modèle à chaud, et à chaud
depuis le panneau (`engine_apply_autocompact`).
[Relevé : Claude Code 2.1.337, TUI réel, 2026-12-06 — « Auto-compact window
for Opus 5.5 set to 200k tokens », « … set to auto », picker `auto (400k
tokens)  100k … 1m`]

Jusqu'au 2026-10-09, les lettres valaient `L`=medium, `M`=high, `H`=xhigh,
`X`=max, `U`=ultracode. `patch/migrate-effort-letters.py` (appelé par
`upgrade.sh`, idempotent, témoin `prompts/.effort-letters-v2`, originaux dans
`removed/`) convertit `L→M`, `M→H`, `H→X`, `X→MAX` et `U→MAX` + `.ultracode on`,
sans changer le niveau réel d'aucun agent.

Ces cheminements sont des relevés de TUI réels (Claude : hub mx9, 2026-07-28,
Claude Code 2.1.295 sur mx3, 2026-10-09 ; Codex : mx6, codex-cli 0.144.x,
2026-07-28, 0.160.1 sur mx3, 2026-10-09), consignés dans `scripts/engines.sh`.
Comme tout marqueur, ils se contre-relèvent à chaque montée de version du CLI
et ne se devinent jamais. La liste des modèles à efforts étendus (`X`/`MAX`)
et à Ultracode vit dans la couche moteur : `engines.effort_levels_for_model()`
et `engines.ultracode_supported()` (`scripts/agent-bridge/engines.py`).
`claude-mythos-5-2` et `claude-mythos-5-1` sont au catalogue sans y figurer :
leurs niveaux `X`/`MAX` et Ultracode n'ont pas pu être relevés (compte du hub
sans accès à Mythos, Claude Code 2.1.334, 2026-12-05).

L'absence de `prompts/default.effort` est interprétée comme `H` (high) par
l'interface et le moteur.

Avant le chargement du prompt agent, Claude reçoit `/model <identifiant>` puis
`/effort <niveau>`. Codex CLI 0.144.4 est piloté par le picker `/model`, qui
sélectionne successivement le modèle puis le niveau de raisonnement : les
arguments directs de `/model` seraient interprétés comme un prompt. Le même
fichier `.effort` est donc réutilisé lors d'un changement de modèle.

Le chiffre du modèle est lu dans le picker (`engine_codex_model_digit`,
`scripts/engines.sh`) : nom d'affichage, casse indifférente, espace ou tiret
entre les parties du nom (codex-cli 0.170.0 affiche « 3. GPT-6.1 Terra » pour
`gpt-6.1-terra`). Depuis codex-cli 0.170.0 le picker liste 10 modèles mais
n'en affiche que 8 (« ↓ » / « ↑ ») ; la fenêtre suit le curseur, posé à
l'ouverture sur le modèle courant, et la liste boucle aux bords. Une ligne
non affichée est donc cherchée en faisant défiler le picker (vers le bas,
puis vers le haut), sans rien valider. Un chiffre sélectionne et confirme les
lignes 1 à 9, même hors de la fenêtre ; à partir de la ligne 10 (« 10 »
serait tapé 1 puis 0), les flèches amènent le curseur sur la ligne, Enter
n'est envoyé que si l'entrée surlignée porte le nom du modèle. Depuis
codex-cli 0.171.0, les lignes à partir de 10 n'ont plus de numéro
(« ›     GPT-5.6-Luna ») : leur numéro vaut celui de l'entrée juste au-dessus
+ 1, et les numéros ne sont lus qu'en tête d'entrée, entre le titre du picker
et son aide (`_engine_codex_picker_entries`) — jamais dans un nom comme
« GPT-5.6-Luna (current) », où l'ancienne lecture trouvait 5 et choisissait
GPT-6-Astra sans erreur. Sans entrée numérotée au-dessus, la position n'est
pas devinée. Un modèle vraiment absent est signalé « introuvable »
et l'agent garde son modèle courant. Le footer affiche aussi le nom
d'affichage (« GPT-6.1 Terra max · … ») : le bridge le ramène à l'identifiant
configuré (minuscules, espace → tiret), en lisant une seule ligne, pour ne
pas signaler de faux `model_mismatch`.

| Fichier | Identifiant | Ligne du picker (0.170.0 et 0.171.0) |
|---|---|---|
| `gpt-6-2-sol.model` | `gpt-6.2-sol` | 1. GPT-6.2-Sol |
| `gpt-6-2-astra.model` | `gpt-6.2-astra` | 2. GPT-6.2-Astra |
| `gpt-6-1-terra.model` | `gpt-6.1-terra` | 3. GPT-6.1 Terra |
| `gpt-6-1-sol.model` | `gpt-6.1-sol` | 4. GPT-6.1-Sol |
| `gpt-6-astra.model` | `gpt-6-astra` | 5. GPT-6-Astra |
| `gpt-6-sol.model` | `gpt-6-sol` | 6. GPT-6-Sol |
| `gpt-6-luna.model` | `gpt-6-luna` | 7. GPT-6-Luna |
| `gpt-5-6-sol.model` | `gpt-5.6-sol` | 8. GPT-5.6-Sol |
| `gpt-5-6-terra.model` | `gpt-5.6-terra` | 9. GPT-5.6-Terra |
| `gpt-5-6-luna.model` | `gpt-5.6-luna` | 10. GPT-5.6-Luna (0.171.0 : sans numéro) |

[Relevé: picker /model codex-cli 0.170.0, mx81 et mx9, 2026-11-18 —
`engine_apply_model_effort` appliqué sur TUI réel pour gpt-5.6-luna (ligne
10), gpt-6.2-sol depuis gpt-5.6-luna (ligne cachée au-dessus), gpt-5.6-terra
en MAX (ligne 9 cachée), gpt-6.1-terra, le modèle courant et gpt-6.2-astra.]
[Relevé: picker /model codex-cli 0.171.0, mx9, 2026-11-23, sans écran
alternatif — appliqué sur TUI réel : gpt-5.6-luna depuis la ligne 1, effort
seul avec gpt-5.6-luna courante, gpt-5.6-terra puis gpt-6.2-sol depuis
gpt-5.6-terra, gpt-6.2-sol depuis gpt-5.6-luna, gpt-5.6-luna et
gpt-6.2-astra en MAX ; chaque fois « Model changed to … » et le footer
attendu.]
`tests/test_codex_picker.py` refuse un `.model` GPT absent du picker relevé :
un nouveau modèle se relève avant d'ajouter son fichier.

#### GPT-6.3-Astra (2026-12-12)

| Fichier | Identifiant | Ligne du picker (0.177.4) |
|---|---|---|
| `gpt-6-3-astra.model` | `gpt-6.3-astra` | 1. GPT-6.3-Astra |

[Relevé: codex-cli 0.177.4, Codex jetable `codex1a`, tmux isolé 110x54, mx9,
2026-12-12 — picker : 1. GPT-6.3-Astra, 2. GPT-6.2-Sol, 3. GPT-6.2-Astra,
4. GPT-6.1 Terra … ; « • Model changed to gpt-6.3-astra persistent » puis
footer « GPT-6.3-Astra persistent · … ».]

- **Version de Codex.** GPT-6.3-Astra est **absent** du picker de codex-cli
  0.172.0 (relevé le même jour sur mx9) : l'agent reste alors sur son modèle
  précédent avec l'erreur « modèle 'gpt-6.3-astra' introuvable dans le
  picker ». La version minimale n'a pas été cherchée ; 0.177.4 le propose.
- **Écran d'effort propre au modèle.** « Select Reasoning Level for
  GPT-6.3-Astra » : 1. Low, 2. Medium (default), 3. High, 4. Extra high,
  **5. Persistent**, 6. More reasoning… Pour GPT-6.2-Astra et GPT-6.2-Sol
  (même version) : 5. More reasoning…, sans Persistent. Le chiffre du niveau
  est donc **lu dans l'écran par son libellé** (`engine_codex_effort_row`) ;
  libellé absent : rien n'est tapé, les écrans sont refermés, code 1. Avec
  l'ancien chiffre fixe, `MAX` tapait 5 et laissait l'agent en « persistent ».
- **Persistent** n'est pas un niveau du framework et n'est jamais choisi.
- **Non vérifié** : `engine_apply_model_effort … MAX` sur un TUI réel avec
  GPT-6.3-Astra (l'écran Advanced Reasoning, 1. Max 2. Ultra, a été relevé ;
  le choix « 1 » puis Enter n'y a pas été fait, il réécrit le profil).

Les erreurs TUI qui rendent un agent rouge, leur source et leur traitement sont
documentés dans [ENGINE-ERRORS.md](ENGINE-ERRORS.md).

## Ce qui s'applique à chaud, ce qui exige un redémarrage

C'est le **moteur** qui décide, pas le modèle.

| Changement | Effet |
|---|---|
| Modèle à moteur constant (`claude-*`→`claude-*`, `gpt-*`→`gpt-*`) | appliqué à chaud, automatiquement |
| Effort / raisonnement (`L`…`U`) | appliqué à chaud, automatiquement |
| Moteur (`claude-*` ↔ `gpt-*`) | enregistré seulement — **redémarrage requis** |
| Profil de login | enregistré seulement — **redémarrage requis** |

À moteur constant, le CLI déjà lancé sait changer de modèle et de niveau par
ses propres commandes : la session, la mémoire et l'historique de l'agent sont
préservés, et l'opérateur n'a rien à faire.

Un changement de moteur ou de profil ne peut pas s'appliquer à chaud : le
binaire et la variable d'authentification (`CLAUDE_CONFIG_DIR` / `CODEX_HOME`)
sont fixés au lancement. La nouvelle valeur est écrite dans `.model`/`.login`
et prendra effet au prochain démarrage. **Le framework ne redémarre jamais un
agent de lui-même** : la réponse porte `restart_required: true` et la commande
reste à la main de l'opérateur.

```bash
./scripts/agent.sh restart <id>
```

Dans tous les cas, l'application à chaud n'a lieu que si la session tourne et
que l'agent est libre ; sinon la valeur est conservée et la réponse l'annonce
comme différée (`deferred`) avec sa raison.

## Mettre à jour le CLI sans perdre la session (`update`)

Une nouvelle version de Claude Code ou de Codex ne sert qu'au prochain
lancement du binaire. `restart` le relance, mais dans une **nouvelle**
conversation. `update` relance le même CLI **sur sa conversation** :

```bash
./scripts/agent.sh update 300-300          # bouton « update harness » du terminal
```

**Avant de toucher au CLI** (sinon refus sans effet, HTTP 409, jamais forcé) :

| Contrôle | Refus si | Code |
|---|---|---|
| Au repos | bridge `busy`/`retrying`, ou pane : tour en cours, question ou menu (`waiting_select`, `approval`), plan mode, commande en fond, compaction, messages en file, login expiré, erreur | 3 `not_idle` |
| Bridge | n'annonce pas `cli_hold` dans `bridge_caps` → `reload-bridge` d'abord | 4 `bridge_reload` |
| Profil | le process tourne sur un autre profil (ou moteur) que la configuration → `restart` | 5 `restart_required` |

« Au repos » est la même lecture du pane que la couleur du dashboard
(`engines.build_pane_scan`) ; elle est refaite 2 s après la pose du verrou.
Le profil en cours est lu dans l'environnement du process au premier plan
(`CLAUDE_CONFIG_DIR` / `CODEX_HOME`) : la session vit dans CE répertoire.

**Commandes, par moteur** (tmux `send-keys` sur `agent-<id>:0`) :

| Étape | Claude Code | Codex |
|---|---|---|
| Sortie | `C-u`, `/exit`, Entrée | `C-u`, `/exit`, Entrée |
| Ligne imprimée | `claude … --resume <id>` | `codex resume <id>` |
| Reprise | `CLAUDE_CONFIG_DIR=<base>/login/claudeXY claude --dangerously-skip-permissions --resume <id>` | `env -u OPENAI_API_KEY -u CODEX_API_KEY TMPDIR=/tmp/codex-<agent> CODEX_HOME=<base>/login/codexXY sh -c 'mkdir -p "$TMPDIR" && exec "$0" "$@"' codex resume <id> --dangerously-bypass-approvals-and-sandbox -c forced_login_method=chatgpt` |
| Prêt | `❯` ou `Try "` | `OpenAI Codex (v` ou `› `, sans « Resuming session » |

Puis `/model`, effort, advisor et ultracode, comme au démarrage.

1. Le bridge reçoit un verrou `agent:<id>:cli_hold` (TTL 600 s) et retient ses
   livraisons : pendant la relance, le pane 0 est un shell, et un prompt collé
   là serait exécuté comme une commande.
2. Sortie par la commande du CLI (`exit_command` des marqueurs, `/exit`),
   une seule frappe ; sans sortie en 10 s, échec et CLI intact. Jamais
   Ctrl-C : la double frappe ne quittait pas Claude Code 2.1.296 / 2.1.322
   (mx6, 2026-11-13).
3. Le CLI imprime sa commande de reprise. L'identifiant est lu avec
   `resume_hint_pattern` (marqueurs du moteur), sur une capture `-J`.
4. Relance du même profil avec reprise : `claude … --resume <id>`,
   `codex resume <id> …`. Puis modèle, effort, advisor et ultracode, comme au
   démarrage. La fenêtre bridge n'est pas relancée : pas de nouvel auto-init.

Si la sortie n'imprime aucun identifiant **nouveau** (session sans message,
libellé du CLI changé) ou si la reprise ne démarre pas, `update` se replie sur
un redémarrage complet et le signale (`UPDATE_RESULT … mode=restarted`).
Un identifiant déjà présent dans le scrollback n'est jamais réutilisé.
Après une reprise réussie, `update` réécrit aussi `<id>.session` (section
suivante).

## Repartir sur une nouvelle session (`new`)

Le contraire d'`update` : on **abandonne** la conversation en cours.

```bash
./scripts/agent.sh new 300-300     # bouton « new session » du terminal (alias : new-session)
```

Mêmes gardes qu'`update` : refus sans effet si l'agent n'est pas au repos
(code 3) ou si son bridge ne sait pas patienter (code 4). Puis `/exit` du CLI
qui tourne, arrêt sans sauvegarde et démarrage `--fresh` : l'ancien
`<id>.session` part dans `removed/`, la nouvelle session reçoit modèle, effort,
advisor et ultracode, son identifiant est relevé au démarrage (`/status`) et le
bridge relancé envoie « deviens agent ». Le moteur quitté est celui qui tourne,
le nouveau suit la configuration. Résultat : `UPDATE_RESULT … mode=new
session=<uuid>`. `000` est refusé (code 6) : `infra.sh start --fresh`.
L'identifiant complet (`322-222`) ne renouvelle que cet agent ; un identifiant
de triangle nu (`322`) renouvelle chacun de ses membres.

## Retrouver sa session après un arrêt (`stop` → `start`)

`stop` sauvegarde la session du CLI ; `start` la reprend. Même mécanique que
`update` (sortie par la commande du CLI, identifiant imprimé, reprise), mais
séparée dans le temps par un fichier d'état :

```text
prompts/<dir-agent>/<id>.session      # mode 600, ignoré par git, jamais envoyé au hub
claude3a                              # profil EFFECTIF du process
claude                                # moteur
2c2302bd-c230-428d-acaf-6395c68188e2  # identifiant de session
```

Le fichier vit dans le répertoire de l'agent (celui de son `.md` /
`.history`), sinon dans `prompts/` pour un agent à plat. Il est lu à ce chemin
exact, **jamais en cascade** comme `.model` / `.login` : un satellite `300-100`
ne reprend jamais la session de `300`.

**Arrêt** (`stop <id>`, `stop all` en parallèle, bouton stop, `infra.sh stop`
pour 000) — jamais bloquant :

| Situation | Effet |
|---|---|
| Au repos (même contrôle que `update`) | bridge arrêté, `/exit`, identifiant lu, fichier écrit, session tmux fermée |
| Occupé, question, menu, profil illisible, CLI qui ne quitte pas, aucun identifiant | arrêt comme avant, **sans** sauvegarde ; un fichier existant n'est pas touché |

Le profil écrit est celui du process (`CLAUDE_CONFIG_DIR` / `CODEX_HOME`), pas
celui de la configuration : la conversation vit dans CE profil.

**Relevé au démarrage**

`start`, `start all`, `restart` et `infra.sh start` relèvent l'identifiant de
session avec la commande de statut du CLI (`status_command`,
`status_session_pattern`, `status_dismiss_key`). Le lanceur écrit
`<id>.session` avant de lancer le bridge. Le prochain démarrage peut ainsi
reprendre la conversation même si l'arrêt n'a pas permis de la sauvegarder.
Si l'identifiant est illisible, le lanceur le signale et conserve le fichier
existant.

| Moteur | Commande | Ligne lue | Fermeture |
|---|---|---|---|
| claude | `/status` (panneau Settings/Status) | `Session ID:        <uuid>` | Échap |
| codex, fiche dans le transcript | `/status` | `Session:             <uuid>` | Aucune touche |
| codex, panneau à onglets | `/status` puis ← depuis Overview | `Session:             <uuid>` dans l'onglet Session | Échap puis attente du retour de la saisie |

Le lanceur reconnaît le panneau Codex à son titre et à la dernière ligne
visible (`status_panel_title`, `status_panel_footer`). Il utilise
`status_session_key` pour atteindre l'onglet Session et ignore les identifiants
de l'historique et du workspace. Même sans identifiant, il ferme le panneau.
Si la saisie ne revient pas, le lanceur laisse le CLI dans tmux et signale
« bridge non démarré » pour éviter de perdre l'auto-init. Ce comportement
couvre le panneau observé sur mx30 avec codex-cli 0.177.4.

Relevés sur TUI réels (mx81, 2026-11-16 : Claude Code 2.1.325, codex-cli
0.169.0) : même identifiant que celui imprimé par `/exit`, et après reprise.
Une session Codex sans aucun échange n'est pas persistée : sa reprise échoue
et retombe sur une nouvelle session. Banc d'essai sur CLI réels, en tmux
isolé : `MA_REAL_CLI_BENCH=1 python3 -m pytest tests/test_session_id_real_cli.py`.

**Démarrage** (`start <id>`, `start all`, `restart`, watchdog, `infra.sh start`
pour 000) :

| Situation | Effet |
|---|---|
| Profil et moteur configurés = ceux du fichier, UUID valide | `claude … --resume <id>` / `codex resume <id> …`, puis modèle, effort, advisor, ultracode ; bridge lancé avec `AGENT_RESUMED=1` : **« deviens agent » rejoué, sans « Continue. »** (qui ferait refaire la dernière tâche) — l'agent recharge son identité et un prompt modifié, même si la conversation reprise n'avait jamais été amorcée |
| Profil ou moteur changé, fichier illisible | nouvelle session, fichier archivé dans `removed/` |
| `--fresh` (`start`, `restart`, `infra.sh start`) | nouvelle session, fichier archivé dans `removed/` |
| La reprise ne démarre pas (CLI sorti : session introuvable dans le profil) | nouvelle session, fichier archivé dans `removed/` |

Une reprise garde l'identifiant (vérifié sur TUI réels mx5, 2026-11-13 :
Claude Code et codex-cli impriment le même identifiant à la sortie suivante, et
la session reprise se souvient de l'échange précédent). Le fichier gardé après
une reprise pointe donc toujours la session en cours : un arrêt sans
sauvegarde (agent occupé, crash relancé par le watchdog) la reprend quand même.
Sur un identifiant inconnu, les deux CLI sortent en 1 à 2 s (`No conversation
found with session ID` / `No saved session found with ID`) : le repli est
immédiat.

Dans tous les cas, nouvelle session comme session reprise, le démarrage rejoue
le réglage du CLI (modèle, effort, advisor, ultracode) puis « deviens agent ».
Constat mx81 (2026-11-14) : le watchdog relançait un agent pendant sa
configuration, avant tout auto-init ; la conversation sauvegardée par cet arrêt
était reprise sans « deviens agent », et l'agent tournait sans son rôle.

**Watchdog pendant le démarrage** : `start` (et `infra.sh start` pour 000)
pose `desired_state=starting` + `starting_at` sur `agent:<id>`. Le bridge — et
donc `/health` — n'existe qu'en fin de lancement : tant que le marqueur est en
place, le watchdog ne compte aucun échec, dans la limite de
`WATCHDOG_STARTUP_GRACE_S` (180 s par défaut), puis le lève au premier
`/health` sain (jamais s'il est devenu `stopped` entre-temps).
