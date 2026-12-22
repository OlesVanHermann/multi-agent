# FIRST_HERE — Installation locale de multi-agent

Tu es l'agent chargé d'installer multi-agent sur cette machine.
Lis et exécute chaque étape dans l'ordre.

Les étapes marquées **[HUMAIN]** requièrent une interaction utilisateur — arrête-toi, explique ce qu'il faut faire, et attends confirmation avant de continuer.

---

## Statistiques d'installation obligatoires

Chronométrer chaque étape avec une horloge monotone et annoncer sa durée dès
qu'elle se termine. Séparer le temps actif du temps d'attente humaine
(authentification, mot de passe, téléchargement externe).

Conserver le bilan dans `logs/action-timings.tsv` :

```text
timestamp	action	phase	duration_seconds	status	details
2026-07-26T12:00:00Z	install	prerequisites	8	OK	6 commandes vérifiées
```

Conserver également une copie immuable de chaque installation sous
`logs/action-timings/<YYYYMMDDTHHMMSSffffffZ>-install.tsv`. Le préfixe est en
UTC et comporte six chiffres de fraction de seconde ; une exécution ne réécrit
jamais la copie d'une précédente. Cette convention s'applique aux logs et aux
plans d'installation archivés, jamais aux fichiers de prompts.

Les plans métier créés après l'installation suivent
`docs/PLAN-LIFECYCLE.md` : préfixe UTC attribué une seule fois à la création,
nom stable dans TODO/DOING/DONE et journal des transitions. Aucun prompt n'est
renommé.

Le compte rendu final contient au minimum : prérequis, dépendances,
infrastructure, profils/authentification, création ou migration des agents,
checks, attente externe et total. Toute durée oubliée est marquée
`NON MESURÉ`, jamais estimée après coup.

---

## Persistance des sessions Codex multi-profils

Après l'authentification séparée des comptes Codex, exécuter :

```bash
python3 scripts/audit-codex-sessions.py --apply --all-profiles
```

L'installation corrige les huit slots `codex1a…codex4b`, même ceux qui ne sont
pas encore authentifiés. Elle conserve les autres paramètres et impose uniquement
`forced_login_method = "chatgpt"` et
`cli_auth_credentials_store = "file"`. Il applique `700` au répertoire et
`600` à `config.toml`/`auth.json`, puis vérifie chaque `CODEX_HOME`.

Le rapport n'expose que le mode d'authentification, la présence booléenne du
refresh token et `last_refresh`, jamais un token, hash ou identifiant de
compte. Un doublon produit seulement les commandes `codex login --device-auth`
à exécuter humainement. Aucun logout/login ou service n'est lancé.

---

## Contrat de communication à installer

Avant de créer ou démarrer les agents, lire
`docs/AGENT-COMMUNICATION.md`, `prompts/AGENT.md`, `prompts/RULES.md` et
`prompts/PATHS.md`. Tout agent créé doit utiliser `scripts/send.sh` pour les
événements non terminaux et `scripts/done.sh` pour son unique terminal corrélé.
Ne recopier aucun ancien exemple contenant `FROM:` dans le texte ou un appel
direct à Redis.

Tout agent de triangle autre que son `1XX` doit aussi exécuter
`scripts/report-master.sh` après chaque travail réel, même lorsque le tour a
été déclenché directement par l'utilisateur. Les rapports, terminaux reçus,
doublons et contrôles sont stockés sans réveil modèle et n'exigent aucun
rapport en retour. Vérifier avant le premier
démarrage que le loader canonique et les agents créés contiennent « Rapport
obligatoire au coordinateur du triangle ». Cette supervision utilise l'état
Redis et les hooks existants ; elle ne démarre aucun agent supplémentaire.

Pour chaque topologie mono/x45/z21, vérifier aussi le Contradictor `NNN-2XX`
selon `docs/CONTRADICTOR.md`. Son prompt doit contenir
`Audit de l'exécution de la demande utilisateur — v3.2.7` et sa méthodologie
`Méthode d'audit utilisateur — v3.2.7`. Il distingue demande utilisateur,
instructions d'agents, échanges internes et preuves physiques.

L'installation initiale peut ensuite suivre les étapes de démarrage décrites
ci-dessous. Cette autorisation ne s'applique pas à une mise à jour d'un système
déjà actif : après upgrade, ne lancer automatiquement ni `infra.sh start` ni
`agent.sh start all`.

---

## Étape 0 — Vérifier les prérequis

```bash
git --version        # ≥ 2.30
python3 --version    # ≥ 3.10
docker --version     # Docker Desktop ou docker.io
node --version       # ≥ 20.19 ou ≥ 22.12 (build du dashboard, Vite 8)
tmux -V              # ≥ 3.0
claude --version     # Claude Code CLI
```

Installer les manquants :

```bash
# Claude Code (si absent) — installeur officiel
curl -fsSL https://claude.ai/install.sh | bash

# Docker sur Linux (si absent)
sudo apt-get install -y docker.io && sudo systemctl start docker && sudo usermod -aG docker $USER

# tmux sur Linux
sudo apt-get install -y tmux

# Node sur Linux : le paquet Ubuntu 24.04 (Node 18, fin de vie) est trop ancien
# pour Vite 8. Dépôt NodeSource, LTS courante (inclut npm ; remplace les
# paquets Ubuntu nodejs/npm) — vérifier l'empreinte de la clé :
# 6F71F525282841EEDAF851B42F59B5F99B1BE0B4
sudo install -d -m 0755 /etc/apt/keyrings
curl -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key \
    | sudo gpg --dearmor -o /etc/apt/keyrings/nodesource.gpg
printf 'Types: deb\nURIs: https://deb.nodesource.com/node_26.x\nSuites: nodistro\nComponents: main\nSigned-By: /etc/apt/keyrings/nodesource.gpg\n' \
    | sudo tee /etc/apt/sources.list.d/nodesource.sources > /dev/null
sudo apt-get update && sudo apt-get install -y nodejs
```

---

## Étape 1 — Cloner le dépôt

```bash
# Choisir l'emplacement — ~/multi-agent est la convention
git clone https://github.com/OlesVanHermann/multi-agent.git ~/multi-agent
cd ~/multi-agent
```

---

## Étape 2 — Installer les dépendances Python

```bash
cd ~/multi-agent
pip install -r requirements.txt
```

---

## Étape 3 — Configurer les secrets

```bash
cp setup/secrets.cfg.template setup/secrets.cfg
```

Le fichier `setup/secrets.cfg` à remplir (c'est LE chemin sourcé par tous
les scripts — `infra.sh` refuse de démarrer Keycloak avec les valeurs par
défaut) :

```bash
KEYCLOAK_ADMIN_PASSWORD=changeme   # ← changer (mot de passe Keycloak admin)
HEALTH_TOKEN=changeme              # ← changer (token inter-services)
REDIS_HOST=localhost
REDIS_PORT=6379
REDIS_PASSWORD=                    # ← obligatoire : openssl rand -hex 24
```

`REDIS_PASSWORD` est obligatoire : écrire dans l'inbox d'un agent, c'est lui
faire exécuter des commandes. `infra.sh` refuse de créer un Redis sans mot de
passe (sauf `MA_ALLOW_REDIS_NOAUTH=1`) et signale une instance qui accepte les
commandes anonymes. Sur un Redis natif, poser le même mot de passe dans
`/etc/redis/redis.conf` (`requirepass …`).

**[HUMAIN]** Édite le fichier avec tes valeurs :

```bash
nano ~/multi-agent/setup/secrets.cfg
```

---

## Étape 4 — Identité git

```bash
git config --global user.name  "TonNom"
git config --global user.email "ton@email.com"
```

Les agents commitent avec un trailer `Co-Authored-By: Claude …` mais l'auteur reste ton identité.

---

## Étape 5 — Installer les alias Claude Code (.bashrc_claude)

```bash
cd ~/multi-agent
./setup/install_bashrc_claude.sh
source ~/.bashrc_claude
```

Ce script crée `~/.bashrc_claude` avec les alias multi-profils :

```bash
alias claude1a='CLAUDE_CONFIG_DIR=~/multi-agent/login/claude1a claude --dangerously-skip-permissions'
alias claude1b='CLAUDE_CONFIG_DIR=~/multi-agent/login/claude1b claude --dangerously-skip-permissions'
# ... claude2a claude2b claude3a claude3b claude4a claude4b
```

Et ajoute automatiquement dans `~/.bashrc` :
```bash
[ -f ~/.bashrc_claude ] && source ~/.bashrc_claude
```

Vérifier :
```bash
type claude1a   # → alias claude1a='...'
```

---

## Étape 6 — Créer les profils Claude Code

**[HUMAIN]** Cette étape ouvre Claude Code en mode interactif pour chaque profil.
Lance la commande, authentifie-toi, puis tape `/exit` pour chaque profil.

```bash
cd ~/multi-agent
source setup/login_create.sh claude1a claude1b
```

Le script crée :
- `login/claude1a/` et `login/claude1b/` (répertoires CLAUDE_CONFIG_DIR)
- les profils physiques `login/claude1a`, `login/codex1a`, etc. ; les agents
  sélectionnent les slots neutres `prompts/login1a.login` à `login4b.login`

Avec un seul profil, les deux agents 1a et 1b partagent la même authentification.
Avec deux profils distincts (recommandé), chaque paire d'agents a son propre compte.

---

## Étape 7 — Configurer login et modèle par défaut

```bash
cd ~/multi-agent/prompts

# Profil par défaut (remplacer claude1a par ton profil principal)
ln -sf login1a.login default.login
```

Le dépôt inclut déjà `default.model -> opus-5-6.model` (Claude Opus 5.6 par
défaut), comme `000.model` pour l'Architect. Pour utiliser un autre modèle,
mettre à jour le symlink :

```bash
# Modèles disponibles (2026-12-22) : opus-5-6, sonnet-5-6 (Claude Code
# ≥ 2.1.355 relevé ; 2.1.337 ne les connaît pas), opus-5-5, sonnet-5-5, fable-5-2,
# mythos-5-2, mythos-5-1, haiku-4-5, gpt-6-2-sol, gpt-6-2-astra, gpt-6-3-astra
# (gpt-6-3-astra : codex-cli récent, voir patch/HOW_TO_UPGRADE.md
#  § GPT-6.3-Astra au catalogue)
# (mythos-* : comptes approuvés par Anthropic seulement, voir
#  patch/HOW_TO_UPGRADE.md § Mythos 5.2 et 5.1)
ln -sf opus-5-6.model default.model     # → claude-opus-5-6
```

Matrice x45/z21 des nouveaux agents : Master, Contradictor et Developer sur
`gpt-6-2-astra`, Observer sur `gpt-6-2-sol`, Curator, Coach et Architect sur
`opus-5-6` (`scripts/configure-x45-models.py`).
L'effort livré est `MAX` (max ; `X`=xhigh pour le Contradictor), et le Coach utilise
désormais `login1a`. Lettres d'effort : voir docs/ENGINES.md (2026-10-09) ;
`AUTO` (`/effort auto`) est aussi proposé pour les modèles claude.

Autocompact (`/autocompact`, claude) : `1m` par défaut, sans fichier à créer.
Pour une autre valeur, choisir dans la colonne Autocompact du panneau Login/Model
ou écrire `prompts/default.autocompact` (`auto`, `100k`…`900k`, `1m`).

Vérifier :

```bash
ls -la prompts/default.login prompts/default.model
cat prompts/default.model    # → claude-opus-5 (ou le modèle choisi)
```

---

## Étape 8 — Créer project-config.md

```bash
cp setup/project-config.md.template project-config.md
```

Éditer au minimum :

```bash
# project-config.md
PROJECT_NAME=mon-projet
```

**[HUMAIN]** Si tu veux personnaliser davantage :

```bash
nano ~/multi-agent/project-config.md
```

---

## Étape 9 — Démarrer l'infrastructure

```bash
cd ~/multi-agent
./scripts/infra.sh start
```

Ce script démarre dans l'ordre :
1. **Redis** — container Docker `ma-redis` (port 6379)
2. **Keycloak** — container Docker `ma-keycloak` (port 8080)
3. **Dashboard web** — `http://localhost:8050`
4. **Agent 000** — dans la session tmux `agent-000`

Durée : ~30 secondes (Keycloak met du temps à démarrer).

Le realm importé ne contient **aucun compte** (les comptes `dev1` / `dev2` /
`viewer` aux mots de passe publiés ne sont plus livrés). Une fois Keycloak
prêt, créer le premier compte du dashboard — mot de passe lu sur stdin, sans
écho :

```bash
./setup/keycloak_user_create.sh <compte> - admin
```

Détail (rôles, changement de mot de passe, installation existante) :
[`setup/KEYCLOAK.md`](KEYCLOAK.md).

---

## Étape 10 — Démarrer les agents

```bash
cd ~/multi-agent
./scripts/agent.sh start all
```

---

## Étape 11 — Vérifier

```bash
# Sessions tmux actives
tmux ls

# Redis répond
./scripts/redis.sh PING                # → PONG (authentifié par setup/secrets.cfg)

# Backend du dashboard : l'API répond. Ne pas tester « / » ni « /health » :
# le frontend y renvoie sa page HTML en 200 même quand l'API ne répond pas.
curl -s -o /dev/null -w '%{http_code} %{content_type}\n' http://localhost:8050/api/health
# → 401 application/json (API joignable, authentification active)

# Relais Keycloak du backend : affiche l'émetteur du realm (backend + Keycloak)
curl -s http://localhost:8050/auth/realms/multi-agent/.well-known/openid-configuration \
  | python3 -c 'import json, sys; print(json.load(sys.stdin)["issuer"])'

# Keycloak prêt (peut prendre 1-2 min)
curl -s http://localhost:9000/health/ready
```

Attacher l'agent 000 pour voir l'activité :

```bash
tmux attach -t agent-000
# Détacher : Ctrl+B D
```

---

## Ports

| Port | Service | Notes |
|------|---------|-------|
| 6379 | Redis | Streams inter-agents |
| 8050 | Dashboard web | Interface de monitoring |
| 8080 | Keycloak | Auth (console : `admin` + `KEYCLOAK_ADMIN_PASSWORD` de `setup/secrets.cfg`) |
| 9222 | CDP Bridge | Chrome DevTools, optionnel |

---

## Commandes utiles

```bash
# Arrêter tout
./scripts/infra.sh stop

# Démarrer/arrêter un agent spécifique
./scripts/agent.sh start 300
./scripts/agent.sh stop 300

# Envoyer un message à un agent
./scripts/send.sh 000 "go"

# Voir les logs d'un agent (stream temps réel)
./scripts/watch.sh 300

# Statut de tous les agents
./scripts/status.sh
```

---

## En cas de problème

| Symptôme | Vérification |
|----------|-------------|
| Redis ne démarre pas | `docker ps -a` — voir logs `ma-redis` |
| Agent 000 absent de `tmux ls` | Vérifier `prompts/default.login` pointe vers un profil existant |
| Dashboard 404 | Voir `web/backend/` — `pip install -r requirements.txt` fait ? |
| Keycloak 503 | Attendre 2 min — image lente au premier démarrage |
| `claude: command not found` | Refaire l'étape 0 — Claude Code pas dans le PATH |
| Pas de scroll dans les panes du dashboard | Vérifier qu'aucun `login/claude*/settings.json` ne contient `"tui": "fullscreen"` (l'écran alternatif vide l'historique tmux) et que `env.CLAUDE_CODE_DISABLE_MOUSE=1` y est présent, puis redémarrer les agents |
| Re-login demandé plusieurs fois par jour | Realm importé avant v3.0.7 — appliquer les durées via kcadm, voir `docs/AUTH.md` § Durées de session |

---

*Installation terminée. Envoyer `./scripts/send.sh 000 "go"` pour démarrer le pipeline.*

---

## Documentation détaillée

| Sujet | Fichier |
|-------|---------|
| Redis — Docker, ports, clés, commandes | [`setup/REDIS.md`](setup/REDIS.md) |
| Keycloak — Docker, users, realm, tokens | [`setup/KEYCLOAK.md`](setup/KEYCLOAK.md) |
| Aliases Claude Code (.bashrc_claude) | [`setup/install_bashrc_claude.sh`](setup/install_bashrc_claude.sh) |
