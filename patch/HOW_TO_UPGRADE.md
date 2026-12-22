# Guide de Mise à Jour

Ce guide explique comment mettre à jour votre déploiement multi-agent vers une nouvelle version.

---

## Guides par version

Le script de mise à jour est dans `patch/upgrade.sh`. Il préserve automatiquement les fichiers projet et met à jour uniquement le framework.

---

## Statistiques de mise à jour

`upgrade.sh` chronomètre et affiche les phases téléchargement, intégrité,
inventaire/dry-run, sauvegarde, synchronisation, migrations, dépendances et
total. Lors d'une application réelle, il ajoute le bilan à
`logs/action-timings.tsv`; un dry-run affiche les durées sans écrire ce journal.
Il crée aussi une copie immuable
`logs/action-timings/<YYYYMMDDTHHMMSSffffffZ>-upgrade.tsv`, comparable aux
copies `sent/<horodatage>-conclusion.md` des Contradictors.
Cette convention concerne les logs, rapports d'exécution et plans archivés.
Les prompts conservent toujours leurs noms canoniques sans horodatage.

Les nouveaux plans suivent `docs/PLAN-LIFECYCLE.md`. L'upgrade ne renomme pas
les plans existants : cela casserait leurs corrélations. Un ancien plan conserve
son nom et reçoit `started_at` ou `completed_at` lors de sa prochaine
transition ; seuls les plans nouvellement créés reçoivent le préfixe UTC.

L'agent chargé de l'upgrade communique les durées après chaque phase et dans son
compte rendu final. Il sépare temps actif, checks et attente externe. Une phase
non mesurée est signalée `NON MESURÉ`, jamais estimée.

---

## Persistance Codex pendant l'upgrade

Après synchronisation, `upgrade.sh` exécute
`scripts/audit-codex-sessions.py --apply --all-profiles`. Les huit slots Codex
sont traités. Les autres paramètres TOML sont conservés, aucun token n'est affiché
ou copié, aucun profil Claude n'est touché et aucun service n'est redémarré.

Contrôle manuel équivalent :

```bash
python3 scripts/audit-codex-sessions.py
python3 scripts/audit-codex-sessions.py --apply --all-profiles
```

Un doublon est seulement signalé avec les commandes `--device-auth` ;
la réauthentification reste humaine.

---

## Migration du contrat de communication

L'upgrade synchronise les scripts puis exécute
`patch/rebalance-agent-prompts.py`. Cette migration idempotente ajoute aux
prompts existants le contrat décrit dans `docs/AGENT-COMMUNICATION.md` :
enveloppe autoritaire, corrélation héritée, terminal unique, états
`DELIVERED`/`ORPHANED`, preuves durables et hard gates. Les originaux modifiés
sont sauvegardés sous `removed/rebalance-prompts/<horodatage>/`.

La migration ajoute également l'obligation de rapport après tout travail réel
aux agents de triangle existants : réponse corrélée au demandeur lorsqu'elle
est due, puis `MASTER_REPORT` vers le `NNN-1ZZ` calculé. Cette obligation
couvre les prompts utilisateur directs. Elle exclut explicitement contrôles,
terminaux reçus, doublons et rapports de supervision.
Les créateurs `150/160/170`, loaders et templates sont synchronisés avant la
migration.

Les publications utilisent le schéma `ma.bus.v1`. Un rapport non bloquant
reste silencieux ; `BLOCKED` et `INFO_REQUIRED` peuvent produire un unique
`DECISION_REQUIRED` si le même tour n'a pas déjà livré sa décision. Les scripts
shell prennent cette logique en compte immédiatement après l'upgrade. Le
filtrage consumer par `decision_id` et la suppression des copies annexées ne
prennent effet qu'après le redémarrage manuel du bridge concerné.

`merge-communication-hooks.py` fusionne aussi le hook Stop dans chaque
`login/claude*/settings.json` sans remplacer les autres hooks, paramètres ou
credentials. Les profils Codex restent inchangés ; leur garde est assuré par
le bridge.

Le runtime classe les événements avant toute injection : rapports dans
`agent:<master>:reports`, contrôles dans `agent:<id>:control` et terminaux dans
`agent:<id>:terminals`. Après upgrade, les bridges doivent être redémarrés
manuellement pour charger ce routeur (`./scripts/agent.sh restart <triangle>`,
par triangle, à la fenêtre choisie par l'opérateur). L'upgrade ne les
redémarre pas. Le watchdog seul se recharge sans toucher aux services ni aux
agents :

```bash
./scripts/infra.sh restart-watchdog
```

La commande vérifie que le PID de `logs/watchdog.pid` appartient bien à
`healthcheck.py --watchdog` avant tout kill, est idempotente et affiche sa
durée.

Après l'upgrade :

```bash
python3 patch/rebalance-agent-prompts.py --check
```

Le résultat attendu est `updated=0`. Inspecter et corriger manuellement les
instructions locales qui utilisent encore `FROM:` dans le texte, Redis
directement ou un score comme gate de livraison.

Vérifier aussi le publisher sans toucher au bus de production :

```bash
bash -n scripts/report-master.sh scripts/done.sh scripts/send.sh
python3 -m pytest tests/test_master_report.py tests/test_event_router.py \
  tests/test_no_silent_parking.py -q
```

Vérifier aussi :

```bash
rg -l "Rapport obligatoire au coordinateur du triangle" prompts/AGENT.md \
  templates/x45/prompts/AGENT.md
rg -l "report-master.sh" prompts/*/*-system.md
```

**Ne pas exécuter automatiquement** `./scripts/infra.sh start` ni
`./scripts/agent.sh start all`. L'opérateur choisit quand relancer, après avoir
vérifié les profils, les sessions et les migrations.

### Contradictors v3.2.7

La même migration met à jour les `NNN-2XX-system.md` et
`NNN-2XX-methodology.md` existants. Elle remplace l'ancien scope générique par
un audit commençant par la demande utilisateur reçue par le `NNN-1XX`, puis
sépare prompts d'agent, échanges internes et preuves physiques. Les contenus
locaux restent présents et les originaux sont sauvegardés.

Après l'upgrade, vérifier :

```bash
python3 patch/rebalance-agent-prompts.py --check
# updated=0
rg -l "Audit de l'exécution de la demande utilisateur — v3.2.7" \
  prompts/*/*-2??-system.md
rg -l "Méthode d'audit utilisateur — v3.2.7" \
  prompts/*/*-2??-methodology.md
```

Ne démarrer aucun service pendant cette vérification.

---

## Structure des fichiers

### Fichiers FRAMEWORK (mis à jour automatiquement)

Ces fichiers viennent du repo officiel et ne doivent **pas** être modifiés localement :

```
scripts/agent-bridge/     # Bridge Python du framework

scripts/                  # Scripts d'orchestration
├── *.sh
└── *.py

patch/                    # Scripts de patch/upgrade
├── upgrade.sh
├── hub-release.sh
├── HOW_TO_UPGRADE.md     # Ce fichier
└── ...

docs/                     # Documentation framework
requirements.txt          # Dépendances Python
```

### Fichiers PROJET (à conserver lors des mises à jour)

Ces fichiers sont spécifiques à votre projet :

```
prompts/                  # Vos prompts personnalisés (répertoires d'agents,
                          # *.model, *.login) — SEULS les 5 .md canoniques
                          # (RULES, CONVENTIONS, PATHS, AGENT, CHROME) sont
                          # synchronisés. Depuis v3.2.X, une migration
                          # sémantique idempotente ajoute aussi le contrat
                          # résultat-first aux system.md existants, avec backup.
pool-requests/           # Données runtime
├── knowledge/           # Vos inventaires
project/                 # Votre code source
project-config.md        # Votre configuration
login/                   # Credentials des profils Claude — jamais synchronisé
                          # (seules les règles permissions.deny sont fusionnées)
bench/results/           # Résultats de banc locaux — jamais touchés
bench/heldout.txt        # Split held-out du site — préservé s'il existe
logs/                    # Logs (peuvent être supprimés)
sessions/                # Sessions (peuvent être supprimés)
```

`bench/` est un cas hybride : le squelette (run.sh, collect.py, oracles des
tâches synthétiques…) est mis à jour en **fusion, jamais de suppression** —
les tâches importées depuis votre historique et vos résultats survivent.

---

## Processus de mise à jour

> **ARRÊT OBLIGATOIRE APRÈS UPGRADE** — La procédure d'upgrade ne doit jamais
> lancer `./scripts/infra.sh start` ni `./scripts/agent.sh start all`. Après les
> contrôles hors ligne, laisser l'infrastructure et les agents arrêtés. Leur
> démarrage relève d'une opération distincte décidée explicitement par
> l'opérateur.

### Durcissement sécurité : audit du 2026-12-05 (release suivant v3.3.2)

Correctifs de sécurité qui **changent des comportements par défaut**. À lire
avant de relancer `infra.sh start`, `agent.sh start` ou `web.sh` : plusieurs
démarrages refusent maintenant une configuration qu'ils acceptaient en
silence. Détail des règles : `docs/AUTH.md`, `docs/V3.md`, `docs/BRIDGE.md`,
`setup/REDIS.md`, `setup/KEYCLOAK.md`.

**Actions opérateur, dans l'ordre**

0. **Comptes par défaut : à traiter AVANT de relancer le dashboard.** Jusqu'à
   v3.3.2 le realm importé créait `dev1` (rôle `admin`), `dev2` et `viewer`
   avec un mot de passe écrit dans le dépôt public, et la console Keycloak se
   créait en `admin`/`admin`. Un realm déjà importé n'est jamais réimporté :
   **ces comptes existent toujours sur une installation existante**, et
   `KEYCLOAK_ADMIN_PASSWORD` ne s'applique qu'à la création du conteneur
   (changer `secrets.cfg` ne change pas le mot de passe de Keycloak).
   - `infra.sh start` les détecte maintenant (un essai par compte sur le
     Keycloak local, lignes rouges en fin de démarrage). Contrôle à la main,
     Keycloak démarré :
     `python3 web/backend/multi_agent/default_credentials.py --keycloak-url http://127.0.0.1:8080`
     (une ligne par compte encore ouvert, rien si tout est sain) ;
   - compte du dashboard : `./setup/keycloak_passwd_modify.sh <compte> -` ou
     `./setup/keycloak_user_delete.sh <compte>` ;
   - admin de Keycloak (realm `master`) : `setup/KEYCLOAK.md`, « Mot de passe
     admin de Keycloak », puis la même valeur dans `setup/secrets.cfg` ;
   - le relais de login du dashboard **refuse** désormais ces mots de passe
     (`changeme`, `viewer123`, `admin`), quel que soit le compte : un compte
     légitime qui en utilise un doit en changer pour se reconnecter ;
   - le client `multi-agent-web` d'un realm déjà importé garde
     `redirectUris: ["*"]` et le flux navigateur : à corriger une fois à la
     main — `setup/KEYCLOAK.md`, « Installation existante — l'import n'est pas
     rejoué ».
1. **Redis : mot de passe obligatoire.** Écrire dans l'inbox d'un agent, c'est
   lui faire exécuter des commandes ; un Redis sans mot de passe donne ce
   pouvoir à tout process local.
   - `setup/secrets.cfg` : `REDIS_PASSWORD=<openssl rand -hex 24>` (ni espace,
     ni `"`, ni `\`) ;
   - Redis natif : `requirepass <même valeur>` dans `/etc/redis/redis.conf`,
     puis `sudo systemctl restart redis-server` ;
   - conteneur `ma-redis` créé sans mot de passe : `docker stop ma-redis &&
     docker rename ma-redis ma-redis-sans-auth`, le prochain `infra.sh start`
     le recrée avec authentification (les données de l'ancien conteneur
     restent dans `ma-redis-sans-auth`) ;
   - vérifier : `./scripts/redis.sh PING` répond `PONG`, et un `redis-cli
     PING` sans mot de passe répond `NOAUTH`.

   `infra.sh start` et `setup/install_redis.sh` **refusent de créer** un Redis
   sans mot de passe. Si `REDIS_PASSWORD` est défini mais que l'instance
   accepte encore les commandes anonymes, `infra.sh start` **s'arrête** avec la
   marche à suivre. Sans mot de passe configuré et instance déjà ouverte :
   avertissement à chaque démarrage. Assumer un Redis ouvert :
   `MA_ALLOW_REDIS_NOAUTH=1` dans `setup/secrets.cfg`.
2. **Boucle verify (V3) : `VERIFY_ENABLE=1`.** Un `verify_cmd` reçu par
   l'inbox est une commande shell exécutée par le bridge. Il n'est plus exécuté
   que si le bridge a été lancé avec `VERIFY_ENABLE=1` (environnement de
   `agent.sh` / `infra.sh`, ou ligne `VERIFY_ENABLE=1` dans
   `setup/secrets.cfg`). Sinon la tâche revient en
   `[VERIFY_FAILED] BLOCKED|…|raison=verify_disabled`, sans exécution et sans
   retry. Le banc (`bench/start-sealed-agent.sh`) pose la variable lui-même.
3. **Dashboard : reconstruire et redémarrer** quand l'opérateur le décide
   (`./scripts/web.sh rebuild`) — les correctifs du frontend et du backend ne
   sont pas actifs avant. Les bridges prennent les leurs au prochain
   `./scripts/agent.sh reload-bridge <id>` (moteur intact).
4. **Rôles.** Le backend applique maintenant les rôles du realm (`viewer` :
   lecture ; `operator` : + écriture ; `admin` : + `/api/config/*` et cycle de
   vie des agents). Un compte **sans rôle** reçoit `MA_DEFAULT_ROLE`, `admin`
   par défaut pour ne casser aucune installation. Pour rendre les rôles
   effectifs : donner un rôle à chaque compte, puis `MA_DEFAULT_ROLE=viewer`
   (ou `none`) dans `setup/secrets.cfg`.
5. **Origines.** CORS et WebSockets n'acceptent plus que l'origine du
   dashboard (l'ancien défaut était `*` avec cookies). Un autre front
   légitime se déclare : `ALLOWED_ORIGINS=https://a.example,https://b.example`
   dans `setup/secrets.cfg`. Derrière un reverse proxy, celui-ci doit
   transmettre `Host` (ou `X-Forwarded-Host`) et **écraser** `X-Real-IP`.
6. **Secrets déjà partis sur le hub.** `sync-to-git.sh` exclut maintenant
   `secrets.cfg`, `.env*`, `.credentials.json`, `auth.json`, clés privées, et
   lance `patch/check-secrets.sh` avant tout commit. Cela ne retire pas ce qui
   a déjà été poussé : révoquer et régénérer les secrets concernés, puis
   supprimer les branches `hub/patch/*` qui les contiennent.
7. **Bridge Chrome (CDP, port 9222) : jeton sur chaque requête.** Le native
   host pilote le vrai Chrome de l'opérateur ; il répondait à tout process
   local et à toute page web capable de joindre `127.0.0.1:9222`.
   - relancer une fois `framework/cdp-bridge/install.sh <extension-id>` : le
     lanceur propre à la machine s'écrit maintenant dans
     `~/.config/cdp-bridge/` (plus dans le dépôt), et le manifest doit
     pointer dessus ;
   - le host crée son jeton au premier démarrage
     (`~/.config/cdp-bridge/token`, `600`) : recharger l'extension ou rouvrir
     Chrome **quand l'opérateur le décide** — jamais un agent ;
   - `chrome-bridge.py`, `crawl3.py` et `infra.sh` lisent ce fichier seuls.
     Un outil maison qui appelle le bridge en HTTP doit envoyer
     `Authorization: Bearer <jeton>` (sinon `401`) et passer en `POST`/`PUT`
     pour toute action (`/json/new`, `/json/close/<id>`, `/json/activate/<id>`,
     `/navigate`, `/eval`, `/screenshot`, `/pdf`, `/command`) ;
   - ancien outil impossible à adapter : `CDP_BRIDGE_ALLOW_NO_TOKEN=1` dans
     l'environnement du native host (déconseillé). Détail :
     `framework/CHROME-BRIDGE.md`, « Jeton d'accès ».
8. **Comptes Keycloak : mot de passe sur stdin.** Les scripts
   `setup/keycloak_*.sh` acceptent `-` à la place du mot de passe (lu sur
   stdin, saisie masquée) ; donné en argument il marche encore, avec un
   avertissement (visible dans `ps` et l'historique). Mots de passe refusés :
   moins de 8 caractères, `changeme`, `password`, `admin`, `viewer123`, le nom
   du compte. Une **nouvelle** installation n'a plus aucun compte de
   dashboard : créer le premier avec
   `./setup/keycloak_user_create.sh <compte> - admin`.
   Sur un realm importé par Keycloak ≥ 24, ce script (comme
   `keycloak_passwd_modify.sh`) désactive une fois l'action requise
   `VERIFY_PROFILE` du realm et l'annonce (`[WARN] … disabled in the realm`) :
   sans cela Keycloak refuse tout compte fait d'un nom et d'un mot de passe —
   `setup/KEYCLOAK.md`, « Account is not fully set up ».
9. **Machine mise à jour par git** (pas par `upgrade.sh`, qui ne touche jamais
   à `login/` : rien à faire dans ce cas). Cette release retire du suivi git
   les fichiers que les CLI réécrivent : `login/*/history.jsonl`,
   `mcp-needs-auth-cache.json`, `plugins/blocklist.json`,
   `plugins/known_marketplaces.json`. Tant qu'ils sont modifiés localement,
   git refuse la mise à jour (« Your local changes to the following files
   would be overwritten »). Une fois, avant la mise à jour : retirer leur
   suivi **et le committer localement** (sans le commit, git refuse encore :
   « untracked working tree files would be removed »). Les fichiers restent
   sur le disque.

   ```bash
   git rm -q --cached --ignore-unmatch -- 'login/*/history.jsonl' 'login/*/mcp-needs-auth-cache.json' 'login/*/plugins/blocklist.json' 'login/*/plugins/known_marketplaces.json'
   git -c user.name=local -c user.email=local@localhost commit -q -m "local: fichiers de profil retirés du suivi git"
   # dépôt qui a l'historique (hub) — le commit local disparaît au passage :
   git -c user.name=local -c user.email=local@localhost pull --rebase --autostash <remote> main
   # clone de GitHub (chaque release y est un commit sans parent : « git pull »
   # n'y fonctionne pas) — abandonne les commits locaux de la branche :
   git fetch origin main && git reset --keep FETCH_HEAD
   ```

**Ce qui change sans action**

| Zone | Avant | Maintenant | Réglage |
|------|-------|------------|---------|
| `setup/secrets.cfg` | évalué par le shell (`eval`, `source` — scripts de lancement, scripts Keycloak, scheduler lancé par le backend) | lu littéralement partout : `$VAR`, `$(…)`, backticks ne sont plus interprétés ; valeur entre guillemets ou premier mot | — |
| Lancement des bridges | `REDIS_PASSWORD` / `HEALTH_TOKEN` tapés dans la fenêtre tmux (visibles dans `ps`, l'historique, le pane) | le bridge lit `setup/secrets.cfg` lui-même ; une valeur d'environnement explicite garde la priorité | — |
| Environnement des agents | toutes les clés de `secrets.cfg` exportées : serveur tmux, panes, CLI et outils des agents héritaient du mot de passe admin de Keycloak | `KEYCLOAK_ADMIN_PASSWORD` et `KEYCLOAK_DB_PASSWORD` ne sont plus exportés par `agent.sh` / `infra.sh` / `web.sh`, ni gardés par le backend ; retirés aussi de l'environnement global d'un serveur tmux déjà lancé (nouvelles sessions seulement — un agent en cours garde le sien jusqu'à son redémarrage). `REDIS_PASSWORD` et `HEALTH_TOKEN` restent hérités | — |
| Conteneurs Redis et Keycloak | mot de passe dans l'argv de `docker run` (et de `redis-server`) | passé par l'environnement du client docker ; Redis l'écrit dans un fichier de conf interne. Un échec de création de `ma-keycloak` est maintenant signalé | — |
| `/health` d'un bridge | jeton accepté en `?token=` | en-tête `Authorization: Bearer <HEALTH_TOKEN>` seulement | — |
| Livraison d'un prompt | collé dans le pane quel que soit le process au premier plan | **retenue** tant que le pane 0 est un shell (CLI mort ou pas encore lancé) : le texte y serait exécuté. Reprise automatique ; journal `PASTE HELD` | `BRIDGE_PASTE_INTO_SHELL=1` (wrapper qui reste un shell) |
| Dialogue de permission | réponse automatique selon les marqueurs | pas de livraison tant qu'un dialogue **actif** propose une action irréversible (`rm -rf`, `git push -f`, `curl … \| sh`, `FLUSHALL`…) : décision opérateur | — |
| Prompt entrant | collé tel quel | caractères de contrôle retirés (séquences d'échappement, fin de collage simulée) | — |
| Checkpoint V3 | `git add -A` + commit dans le dépôt englobant | seulement si le répertoire du projet est la racine de son propre dépôt git | — |
| `verify_cmd` | hérite de tout l'environnement | sans `REDIS_PASSWORD`, `HEALTH_TOKEN`, `KEYCLOAK_ADMIN_PASSWORD` ; refusé s'il est vide, > 4096 caractères ou contient un caractère de contrôle | — |
| `TMPDIR` Codex (`/tmp/codex-*`) | créé s'il manque | forcé en `0700`, refusé s'il appartient à un autre compte ou est un lien | — |
| `.advisor`, `remote.ssh`, `.remote` | contenu tapé / exécuté tel quel | forme validée (`.advisor` : 64 caractères `[A-Za-z0-9._:-]` ; `remote.ssh` : une ligne `ssh …` sans `ProxyCommand`/`LocalCommand`/`KnownHostsCommand`) ; sinon refus explicite | — |
| Identifiants d'agent | préfixe accepté par endroits | correspondance entière (`NNN` ou `NNN-NNN`) partout ; cibles tmux exactes (`=session`) | — |
| Relais `/auth` | toute méthode, tout grant | `POST` token/logout, `GET` discovery ; grants `password` et `refresh_token` du client dashboard ; seuls les jetons d'**accès** sont acceptés sur l'API | — |
| En-têtes HTTP | — | `Content-Security-Policy` stricte, HSTS sur HTTPS, `no-store` sur `/api/*` et `/auth/*` | `MA_CSP`, `MA_HSTS_MAX_AGE` |
| Limites de débit | par IP sur l'API | + `/auth/*` 300/60 s, tentatives de mot de passe 30/60 s par IP (429) | — |
| Frontend | indice « Default: admin / changeme », `VITE_SKIP_AUTH` | retirés ; logout confirmé par le serveur | — |
| `patch/upgrade.sh` | un clone en échec passait inaperçu | arrêt explicite, rien n'est modifié ; `MA_UPGRADE_STRICT=1` exige un **tag** (une branche n'a pas de signature) | — |
| `patch/hub-receive.sh`, `hub-cherry-pick.sh` | nom de branche et sujet de commit interprétés | noms hors format `hub/patch/[A-Za-z0-9._-]+/…` listés et ignorés ; sujets affichés sans caractères de contrôle | — |
| `.gitignore` | `login/claude*/**` ré-inclus | liste blanche : seuls `login/*/settings.json` et les `.gitkeep` déjà suivis sont versionnés ; `secrets.cfg` et `.env*` ignorés partout | — |
| Bridge Chrome : requêtes | toute requête locale acceptée, actions en `GET` | jeton `Bearer` exigé (lectures comprises) ; `Origin` / `Sec-Fetch-Site` d'une page web et `Host` autre que `127.0.0.1:9222` / `localhost:9222` refusés (`403`) ; actions en `POST`/`PUT` seulement ; fermer un onglet exige son identifiant entier (plus de repli sur l'onglet actif) | `CDP_BRIDGE_TOKEN`, `CDP_BRIDGE_TOKEN_FILE`, `CDP_BRIDGE_ALLOW_NO_TOKEN=1` |
| Bridge Chrome : lanceur | `native-host/cdp-bridge-launcher.sh` réécrit par `install.sh` avec les chemins de la machine (fichier versionné) | lanceur versionné statique ; chemin de `node` dans `~/.config/cdp-bridge/native-host-launcher.sh` | `CDP_BRIDGE_NODE` |
| `chrome.sh` (Chrome CDP direct) | `--remote-allow-origins=http://127.0.0.1` (toute appli du port 80 local) | origine limitée à l'endpoint de debug lui-même, port compris | — |
| `download-images` (`chrome-bridge.py`, `cdp-direct.py`) | nom de fichier et extension tirés de la page ; redirections suivies sans contrôle | nom fixe `<genre>_<n>.<ext>`, extension d'après le type MIME (liste blanche, sinon ignoré) ; chaque redirection repasse le filtre d'URL ; pas d'écriture à travers un lien symbolique | — |
| `crawl2.py`, `crawl3.py` | schémas filtrés par liste noire sensible à la casse | `http` / `https` seulement, recontrôlé au moment de naviguer | — |
| Outils Chrome et Redis | Redis sans mot de passe (`chrome-bridge.py`, `crawl2.py`) | `REDIS_PASSWORD` de l'environnement transmis au client | — |
| `scripts/proxy.sh` | en-têtes `X-Real-IP` / `X-Forwarded-*` du client transmis au backend ; tunnel brut sur simple `Upgrade` ; python lancé sous `sudo` avec le répertoire du script dans son chemin d'import | en-têtes d'adresse du client retirés, le proxy écrit les siens ; une requête par connexion ; `Transfer-Encoding` refusé (`400`) ; tunnel WebSocket seulement après le `101` du backend ; `python3 -I` et abandon de root après l'ouverture du port ; `stop` ne signale qu'un proxy lancé par ce script | — |
| `scripts/status.sh all` | « ✓ dev1/changeme → token OK » | un login par défaut accepté est une **erreur** ; comptes encore ouverts listés (même audit que `infra.sh`) | `MA_SKIP_DEFAULT_CREDENTIALS_AUDIT=1` |
| `scripts/clean_up_removed.py` | `--hours 0` vidait `removed/` ; âge compté depuis la date de modification d'origine | `--hours` ≥ 1 ; âge compté depuis l'arrivée dans `removed/` ; aucun lien symbolique suivi | — |
| `scripts/debug-color.py` | identifiant interpolé dans un script shell | identifiant validé, passé en paramètre positionnel | — |
| Scripts `setup/keycloak_*.sh`, `install_keycloak.sh` | `secrets.cfg` évalué (`eval`) ; mots de passe et jeton admin dans l'argv de `curl` / `docker` ; JSON et URL par concaténation | fichier lu littéralement, seules ses clés `KEYCLOAK_*` sont prises (un `DOCKER_HOST=` n'y agit plus) ; secrets par stdin ou descripteur ; formulaires, JSON et URL encodés ; nom de compte limité à `[A-Za-z0-9._@-]` (63 caractères — au-delà : console Keycloak) ; rôle créé avant le compte, compte retiré si l'attribution échoue | — |
| Realm importé (nouvelles installations) | comptes `dev1` / `dev2` / `viewer` aux mots de passe publiés ; `redirectUris: ["*"]`, `sslRequired: none` | aucun compte ; flux navigateur désactivé (`standardFlowEnabled: false`, pas de `redirectUris`) ; `sslRequired: external` ; verrouillage après 10 échecs. **Un realm déjà importé n'est pas modifié** : `setup/KEYCLOAK.md`, « Installation existante » | — |
| `patch/hub-release.sh` | worktree de release dans `/tmp/ma-release-<pid>` (nom devinable) | `mktemp -d` | — |
| Suite de tests (`pytest tests/`, lancée par `hub-release.sh`) | `test_correlation_id.py` et `test_rate_limit_redis.py` visaient le Redis **en service** (`localhost:6379`) : le premier supprimait `agent:300:inbox`/`outbox` et `agent:301:inbox`/`outbox`, puis écrivait une requête dans ces inbox, à chaque release — les flux réels de ces agents étaient effacés s'ils existaient, et un bridge en marche pouvait livrer la requête à son agent | serveur Redis privé et éphémère (fixture `redis_client`) ; un test refuse tout client Redis visant `localhost:6379` | — |
| Nom de compte lu dans le jeton (favoris, chat, agent-chat) | vérification à part : ni audience, ni type de jeton, émetteur comparé par suffixe (sans effet tant que le middleware passait avant) | même fonction que le middleware (`_verified_claims`) : une seule politique | — |

Après mise à jour, contrôle hors ligne (aucun service démarré) :

```bash
python3 -m pytest tests/test_bridge_hardening.py tests/test_scripts_hardening.py \
    tests/test_backend_hardening.py tests/test_role_enforcement.py \
    tests/test_origin_policy.py tests/test_auth_relay_hardening.py \
    tests/test_auth_path_confusion.py tests/test_default_credentials.py \
    tests/test_hub_scripts_hardening.py tests/test_framework_hardening.py \
    tests/test_proxy_and_tools_hardening.py tests/test_keycloak_setup_hardening.py -q
```

### v3.3.0 : release depuis le hub, build visible, suite rapide

Trois changements d'outillage. Aucune migration, aucun changement du pont, du
backend, du frontend, des prompts ni des dépendances : rien à redémarrer.

- **`hub-release.sh --worktree --no-push`** (hub uniquement). Sur le hub, les
  CLI en cours réécrivent `login/claude*/settings.json` et `history.jsonl` :
  l'arbre n'est jamais propre. `--worktree` construit la release dans un
  worktree propre de `HEAD` (seul `login/` peut être modifié ; tout autre
  changement non commité est refusé). `--no-push` s'arrête avant le push et
  affiche la commande, avec le SHA du commit orphelin. `main` publie la ligne
  3.3 ; la ligne 3.2 se publie depuis la branche `v3.2`.
- **`web.sh` ne cache plus un build en échec.** Le frontend est construit dans
  `web/frontend/dist.build` ; `dist/` n'est remplacé qu'en cas de succès
  (l'ancien part dans `removed/`). En cas d'échec : erreur affichée, sortie
  complète dans `logs/000/frontend-build.log`, `rebuild` sort en erreur sans
  arrêter le dashboard, `start` démarre sur l'ancien build.
- **Suite rapide.** Cinq fichiers de test (tmux et CLI factices, ~500 s sur
  ~620 s) portent le marqueur `slow` (`tests/conftest.py`, `SLOW_TEST_FILES`) :

  ```bash
  python3 -m pytest tests/ -m "not slow"   # ~100 s — intégration d'un patch
  python3 -m pytest tests/                 # ~620 s — tout (fait par hub-release.sh)
  ```

#### Retour en v3.2.38

La v3.3.0 ne modifie ni la liste du manifest (`MANIFEST_PATHS`) ni les
migrations : l'`upgrade.sh` de la v3.3.0 accepte la v3.2.38 (essai à blanc
fait sur mx9 avant publication). Sur chaque machine passée en v3.3.0 :

```bash
./patch/upgrade.sh --dry-run v3.2.38   # contrôle : « Intégrité vérifiée »
./patch/upgrade.sh v3.2.38
grep -m1 'Multi-Agent System' CLAUDE.md   # attendu : v3.2.38
```

L'état v3.3.0 remplacé est archivé dans `removed/<horodatage>_upgrade_backup/`.
Comme pour toute passe d'upgrade, aucun service n'est relancé.

Sans retour arrière, un `./patch/upgrade.sh` sans argument installe la branche
`main` de GitHub. Pour que `main` redevienne la v3.2.38 (opérateur du hub,
passphrase SSH) :

```bash
cd ~/multi-agent && git push --force origin a56bc644bdb5db60d6b9e0fd64a767040295f77a:refs/heads/main
```

Le tag `v3.3.0` peut rester publié : il n'est installé que si on le demande.
Sur le hub, les correctifs de la ligne 3.2 partent de la branche `v3.2`
(`git checkout v3.2`, puis `./patch/hub-release.sh --worktree --no-push`).

### Opus 5.6 et Sonnet 5.6 (v3.3.10)

`opus-5-6` (`claude-opus-5-6`) et `sonnet-5-6` (`claude-sonnet-5-6`)
s'ajoutent au catalogue, modèle et advisor (consigne opérateur, 2026-12-22).
`opus-5-5` et `sonnet-5-5` **restent** au catalogue, sélectionnables à la main.

- **Affectations repointées.** `upgrade.sh` (`patch/retire-models.py`)
  repointe vers 5.6 tous les liens et overrides `.model` / `.advisor` qui
  visaient `opus-5-5` ou `sonnet-5-5`, `default.model` et `000.model`
  compris ; les originaux sont sauvegardés sous `replaced/` dans la sauvegarde
  de l'upgrade. Les fichiers 5.5 ne sont pas retirés. Le repointage n'est
  fait qu'**une fois** par installation (témoin `prompts/.models-repointed`) :
  un agent remis ensuite en 5.5, par le dashboard ou par
  `ln -sfn ../opus-5-5.model prompts/<dir>/<id>.model`, y reste aux upgrades
  suivants.
- **Claude Code à mettre à jour d'abord.** Relevés mx9, 2026-12-22 : Claude
  Code 2.1.337 affiche « Model "claude-sonnet-5-6" isn't recognized » ;
  2.1.355 reconnaît les deux modèles, avec `xhigh`, `max` et Ultracode.
  Contrôle : `claude --version`. Un agent en cours prend le nouveau CLI par
  `./scripts/agent.sh update <id>` et son nouveau modèle à son prochain
  démarrage ; aucun redémarrage n'est automatique.
- **Mise à jour bloquée en 403.** Sur mx9, `claude update` échouait
  (« Failed to fetch version … status code 403 ») : le serveur de
  téléchargement refusait l'IPv6 de la machine et répondait en IPv4.
  Contournement utilisé : `sudo sysctl -w net.ipv6.conf.all.disable_ipv6=1`,
  `claude update`, puis remettre `=0`.
- **Advisor.** `/advisor claude-opus-5-6` → « Advisor set to Opus 5.6 » ;
  `/advisor claude-sonnet-5-6` → « Advisor set to Sonnet 5.6 », avec la note
  « less capable than the current main model … the advisor will not
  activate » quand le modèle principal est Opus 5.6. Claude Code 2.1.355
  affiche aussi « Advisor is deprecated and turns off on January 5 ».
- **Deux passes.** Une installation en v3.3.9 ou antérieure exécute son
  ancien `upgrade.sh`, qui ne distribue pas les fichiers 5.6 et ne repointe
  rien : relancer l'upgrade une seconde fois.

### GPT-6.3-Astra au catalogue (v3.3.8)

`gpt-6-3-astra` (`gpt-6.3-astra`) s'ajoute au catalogue des modèles (consigne
opérateur, 2026-12-12). Aucune affectation existante ne change :
`gpt-6-2-astra` reste, la matrice des créateurs 150/160/170 aussi.

- **Codex à mettre à jour d'abord.** Le modèle est absent du picker de
  codex-cli 0.172.0 et présent en 0.177.4 (relevés mx9, 2026-12-12). Sur un
  Codex trop ancien, l'agent garde son modèle précédent et le démarrage
  affiche « modèle 'gpt-6.3-astra' introuvable dans le picker ». Contrôle :
  `codex --version`. Un agent en cours prend le nouveau CLI par
  `./scripts/agent.sh update <id>`.
- **Effort `MAX` corrigé.** Sur GPT-6.3-Astra, la ligne 5 de l'écran d'effort
  est « Persistent » et « More reasoning… » passe en 6. Jusqu'à v3.3.7, `MAX`
  tapait 5 : l'agent passait en « persistent » et l'application échouait
  (« écran Advanced Reasoning non atteint »). Le chiffre est maintenant lu
  dans l'écran. Pris en compte dès l'upgrade par `agent.sh`, `infra.sh` et le
  dashboard (chacun relit `scripts/engines.sh` à chaque appel). « Persistent »
  n'est pas proposé.
- **Non vérifié** sur TUI réel : l'application complète de `MAX` à
  GPT-6.3-Astra (`docs/ENGINES.md`, § GPT-6.3-Astra).
- **Deux passes.** Une installation en v3.3.7 ou antérieure exécute son
  ancien `upgrade.sh`, qui ne distribue pas ce fichier : relancer l'upgrade
  une seconde fois, ou le créer après la première passe :

  ```bash
  printf 'gpt-6.3-astra\n' > prompts/gpt-6-3-astra.model
  ```

### Mythos 5.2 et 5.1 au catalogue (v3.3.2)

`mythos-5-2` (`claude-mythos-5-2`) et `mythos-5-1` (`claude-mythos-5-1`)
s'ajoutent au catalogue des modèles (consigne opérateur, 2026-12-05). Aucune
affectation existante ne change et aucun advisor n'est ajouté.

- **Accès.** Mythos est réservé aux comptes approuvés par Anthropic. Sur un
  compte sans accès, le TUI refuse et l'agent garde son modèle précédent :
  « Mythos 5.2 isn't available for your account yet. Run /model to pick
  another model. » (relevé Claude Code 2.1.334, mx9, 2026-12-05 ; même texte
  pour Mythos 5.1). `engine_apply_model_effort` signale ce refus au lieu de le
  laisser passer : avertissement « application modèle/effort incomplète » au
  démarrage (`agent.sh`, `infra.sh`), changement non appliqué dans le
  dashboard. Seule cette forme de refus est détectée, et le bridge ne la lit
  pas : la tuile de l'agent ne passe pas en `model_mismatch`.
- **Effort.** Le dashboard accepte `L`, `M` et `H`. `X`, `MAX` et Ultracode ne
  sont pas déclarés pour ces deux modèles tant qu'ils n'ont pas été relevés sur
  un compte qui a l'accès (`EXTENDED_EFFORT_MODELS`,
  `scripts/agent-bridge/engines.py`). Un agent déjà réglé sur `X` ou `MAX` le
  reste : son niveau est envoyé tel quel au démarrage et au changement de
  modèle.
- **Non vérifié.** Le compte du hub n'a pas l'accès : la confirmation
  « Set model to … » et une réponse réelle du modèle n'ont été vues sur aucun
  compte.
- **Deux passes.** Une installation en v3.3.1 ou antérieure exécute son ancien
  `upgrade.sh`, qui ne distribue pas ces deux fichiers : relancer l'upgrade une
  seconde fois, ou les créer après la première passe :

  ```bash
  printf 'claude-mythos-5-2\n' > prompts/mythos-5-2.model
  printf 'claude-mythos-5-1\n' > prompts/mythos-5-1.model
  ```

Le retour en v3.2.38 reste possible depuis la v3.3.2 (essai à blanc fait sur
mx9 : « Intégrité vérifiée »). Les deux fichiers `mythos-*.model` restent alors
dans `prompts/` : les déplacer dans `removed/` s'ils ne doivent plus être
proposés.

### Migration v3.2.3 → v3.2.4 : Opus 5, modèles et effort M

La v3.2.4 ajoute `prompts/opus-5.model`, dont la valeur TUI est
`claude-opus-5`. Elle applique la translation depuis la configuration
**antérieure** :

| Avant | Après |
|---|---|
| `fable-5.model` | `gpt-5-6-sol.model` |
| `gpt-5-6-sol.model` | `opus-5.model` |
| effort `H` | effort `M` |
| `login2a.login` | `login1a.login` |

Après l'upgrade, laisser l'infrastructure et les agents arrêtés. Pour migrer
les liens existants sans remplacement en cascade, capturer d'abord les deux
ensembles, puis modifier leurs cibles :

```bash
./scripts/infra.sh stop 2>/dev/null || true
# Bootstrap requis par l'ancien upgrade.sh : le nouveau configurateur utilise
# ce catalogue pendant la première passe, avant que v3.2.4 ne le synchronise.
printf 'claude-opus-5\n' > prompts/opus-5.model
./patch/upgrade.sh v3.2.4

mapfile -t from_fable < <(find prompts -type l -name '*.model' -lname '*fable-5.model' -print)
mapfile -t from_sol < <(find prompts -type l -name '*.model' -lname '*gpt-5-6-sol.model' -print)

for link in "${from_fable[@]}"; do
  target=$(readlink "$link")
  prefix="${target%fable-5.model}"
  ln -sfn "${prefix}gpt-5-6-sol.model" "$link"
done
for link in "${from_sol[@]}"; do
  target=$(readlink "$link")
  prefix="${target%gpt-5-6-sol.model}"
  ln -sfn "${prefix}opus-5.model" "$link"
done

while IFS= read -r link; do
  target=$(readlink "$link")
  prefix="${target%login2a.login}"
  ln -sfn "${prefix}login1a.login" "$link"
done < <(find prompts -type l -name '*.login' -lname '*login2a.login' -print)

find prompts -type f -name '*.effort' -exec sed -i 's/^H$/M/' {} +
python3 scripts/configure-x45-models.py --all --check
```

La dernière commande doit afficher `updated=0` si les pipelines x45/z21
correspondent déjà à la matrice v3.2.4. Sinon, appliquer la matrice hors ligne :

```bash
python3 scripts/configure-x45-models.py --all
python3 scripts/configure-x45-models.py --all --check
```

Ne pas exécuter `./scripts/infra.sh start` ni
`./scripts/agent.sh start all` dans cette procédure d'upgrade.

### Modèles retirés du catalogue (v3.2.28)

Ces modèles ne sont plus proposés dans le dashboard et ne sont plus livrés :

```text
fable-5  gpt-5-5  gpt-5-4  gpt-5-4-mini  gpt-5-3-codex-spark
opus-4-5  opus-4-6  opus-4-7  opus-4-8  sonnet-4-5  sonnet-4-6
```

`upgrade.sh` les retire de `prompts/` avec `patch/retire-models.py` (liste
`RETIRED_MODELS`) : chaque fichier est **déplacé** dans
`removed/<horodatage>_upgrade_backup/prompts-retired/`, jamais supprimé. Un
modèle encore référencé par un lien de `prompts/` (override d'agent,
`default.model`, `000.model`…) est conservé et signalé `[MANUAL]` : le retirer
ferait démarrer l'agent, sans erreur visible, sur le modèle par défaut du CLI.
Repointer d'abord ces liens vers un modèle conservé, par exemple :

```bash
ln -sfn ./opus-5-5.model prompts/default.model
```

Le dry-run affiche le plan (`[RETIRE]` / `[MANUAL]`). Une installation en
v3.2.27 ou antérieure exécute encore son ancien `upgrade.sh`, qui ne connaît
pas ce retrait : relancer l'upgrade une seconde fois, ou appliquer directement
après la première passe :

```bash
python3 patch/retire-models.py --check prompts
python3 patch/retire-models.py --backup "removed/$(date +%Y%m%d_%H%M%S)_retired-models" prompts
```

La commande est idempotente (`retired=0` à la passe suivante).

### Fable 5.1 remplacé par Fable 5.2 (v3.2.30)

`fable-5-2` (`claude-fable-5-2`) remplace `fable-5-1` dans le catalogue des
modèles et des advisors (décision opérateur, 2026-11-10). Contrairement à un
simple retrait, les affectations existantes **suivent** : `retire-models.py`
(table `REPLACED_MODELS`) repointe tout lien de `prompts/` vers
`fable-5-1.model` ou `fable-5-1.advisor` (agents, `default.advisor`…) vers
`fable-5-2.*`, réécrit les anciens fichiers texte (`.advisor` contenant
`fable-5-1`, `.model` contenant `claude-fable-5-1`), puis retire
`fable-5-1.advisor` et `fable-5-1.model`. Originaux dans
`removed/<horodatage>_upgrade_backup/prompts-retired/` (liens et fichiers
réécrits sous `replaced/`). Le dry-run affiche `[REPLACE]` / `[RETIRE]`.

`[MANUAL]` : `fable-5-2.*` absent de `prompts/` au moment de l'application ;
rien n'est repointé et `fable-5-1` reste en place.

Une installation en v3.2.29 ou antérieure exécute son ancien script :
relancer l'upgrade une seconde fois, ou après la première passe :

```bash
python3 patch/retire-models.py --check prompts
python3 patch/retire-models.py --backup "removed/$(date +%Y%m%d_%H%M%S)_fable-5-1" prompts
```

L'advisor `fable-5-2` exige **Claude Code ≥ 2.1.322** (2.1.319 le refuse :
« claude-fable-5-2 cannot be used as an advisor ») ; le modèle lui-même
fonctionne dès 2.1.319. Un agent en cours garde Fable 5.1 jusqu'à son
redémarrage.

### Bouton « update » : relancer le CLI sur sa session (v3.2.30)

`./scripts/agent.sh update <id>` (bouton « update » du terminal) quitte le CLI,
le relance avec reprise de la même conversation (`claude --resume` /
`codex resume`) et sans redémarrer le bridge : c'est ainsi qu'un agent prend
une nouvelle version de Claude Code ou de Codex. Le bridge d'un agent lancé
avant v3.2.30 n'annonce pas `cli_hold` : update refuse (code 4) tant qu'il
n'a pas été rechargé par `./scripts/agent.sh reload-bridge <id>`. Refus sans
effet aussi si l'agent n'est pas au repos (code 3) ou si son profil a changé
depuis le lancement (code 5, utiliser `restart`). Détails : `docs/ENGINES.md`.

En ligne de commande, les deux boutons du terminal sont :

```bash
./scripts/agent.sh update <id>   # « update harness » : même conversation
./scripts/agent.sh new <id>      # « new session » : nouvelle conversation (alias new-session)
```

### Relais `/auth` : realm `multi-agent` seulement (v3.2.37)

Jusqu'à v3.2.36, le relais `/auth/*` du dashboard laissait passer
`…/openid-connect/../../../master/…` (ou `%2e%2e`) : realm `master`, son
endpoint token et la console d'administration étaient joignables derrière
tout proxy qui transmet le chemin brut — `scripts/proxy.sh`, ou nginx avec
`proxy_pass http://127.0.0.1:8050;` sans URI. En mode Docker,
`web/nginx/nginx.conf` publiait directement le realm `master`. Le relais
n'accepte plus que token, logout et discovery du realm `multi-agent`
(`docs/AUTH.md`) ; les autres chemins du realm (certs, userinfo…) ne passent
plus, rien dans le repo ne les appelle.

- Le correctif est pris au prochain démarrage du dashboard ; l'upgrade ne le
  relance pas. En attendant, sur une machine exposée : arrêter
  `scripts/proxy.sh`, ou écrire `proxy_pass http://127.0.0.1:8050/;` (barre
  finale : nginx transmet alors le chemin normalisé).
- Docker : recréer le conteneur nginx pour charger le nouveau fichier
  (`docker compose up -d --force-recreate nginx`, dans `web/`).

### Codex sans écran alternatif (2026-11-22)

Codex est désormais lancé avec `--no-alt-screen`. En écran alternatif, il
redessinait tout le pane (2000 lignes, `prompts/tmux.height`) à chaque
rafraîchissement : sur les longues conversations, `codex-main` saturait un
cœur et la saisie devenait très lente (mx81, codex-cli 0.170.0). L'option est
prise au prochain lancement du CLI ; l'upgrade ne relance aucun agent. Pour un
agent Codex déjà démarré et au repos :

```bash
./scripts/agent.sh update <id>   # relance Codex seul, même conversation
tmux display -p -t agent-<id>:0 '#{alternate_on}'   # attendu : 0
```

Retour arrière : retirer l'option de `engine_launch_cmd` (`scripts/engines.sh`)
puis relancer `update` sur les agents concernés.

### TMPDIR privé par agent Codex (v3.2.30)

Chaque agent Codex démarre avec `TMPDIR=/tmp/codex-<id>` (sessions keepalive :
`/tmp/codex-keepalive-<profil>`) : au démarrage, Codex supprime sous
`$TMPDIR/arg0` les répertoires d'outils qu'il croit abandonnés, et avec un
`/tmp` partagé plusieurs Codex se retiraient `apply_patch` et le wrapper
sandbox (mx81, 2026-10-10). Pris en compte au prochain démarrage de l'agent
(`restart` ou `update`). Claude Code est inchangé.

Par machine, hors dépôt (sudo) : exclure ces répertoires du nettoyage de
`/tmp`, sinon ils peuvent être purgés sous un Codex en cours.

```bash
grep -qxF 'x /tmp/codex-*' /etc/tmpfiles.d/multi-agent.conf 2>/dev/null \
    || echo 'x /tmp/codex-*' | sudo tee -a /etc/tmpfiles.d/multi-agent.conf
```

### Dépendances de sécurité : Vite 8, FastAPI, PyJWT, Keycloak (v3.2.32)

Mise à jour des dépendances signalées par OSV / `npm audit` (audit mx9,
2026-11-13) :

- **Frontend** : Vite 8 et `@vitejs/plugin-react` 6 (0 vulnérabilité npm,
  React reste en 18). Vite 8 exige **Node ≥ 20.19 ou ≥ 22.12** : le Node 18
  des paquets Ubuntu 24.04 ne compile plus le dashboard (jusqu'à v3.2.38, `web.sh` masquait
  l'erreur ; depuis v3.3.0 elle est affichée). Installer Node depuis NodeSource
  (`setup/HOW_TO_SETUP.md`) **avant** `./scripts/web.sh rebuild`.
- **Python** : versions minimales relevées (`requirements.txt`,
  `web/backend/requirements.txt`) — FastAPI (Starlette corrigée),
  python-multipart, PyJWT, paramiko, python-dotenv, pytest. `upgrade.sh` les
  installe ; un PyJWT fourni par le système (`python3-jwt`) est dépassé et
  doit être remplacé par la version PyPI dans le compte utilisateur.
- **Keycloak** : image épinglée sur la dernière version (correctifs de
  sécurité 26.8.1 et 26.8.2). Un conteneur en cours garde l'ancienne image :
  arrêter le conteneur, copier le volume de données, puis relancer
  `setup/install_keycloak.sh` avec `KEYCLOAK_DATA_VOLUME=<copie>` (le volume
  par défaut n'est pas forcément celui utilisé). La copie migrée par la
  nouvelle version ne doit plus jamais être ouverte par l'ancienne image ;
  le retour arrière se fait sur le volume d'origine, resté intact.

### Session CLI sauvegardée à l'arrêt, reprise au démarrage (v3.2.33)

`agent.sh stop` (aussi `stop all`, et `infra.sh stop` pour 000) quitte un
agent au repos par la commande de sortie de son CLI et écrit l'identifiant de
session dans `prompts/<dir>/<id>.session` (profil, moteur, identifiant ;
mode 600, ignoré par git). Le `start` suivant reprend cette conversation si le
profil et le moteur configurés n'ont pas changé ; sinon nouvelle session,
fichier archivé dans `removed/`. Dans les deux cas, le démarrage rejoue
modèle/effort puis « deviens agent » (sans « Continue. » sur une reprise). Agent occupé ou CLI
qui ne quitte pas : arrêt sans sauvegarde. `--fresh` force une nouvelle
session : `agent.sh start|restart <id> --fresh`, `infra.sh start --fresh`.

Conséquence pour les mises à jour : l'arrêt qui les précède sauvegarde les
sessions, et au redémarrage les agents reprennent leur conversation puis
relisent leur prompt (« deviens agent » rejoué). `--fresh` reste utile pour
repartir d'une conversation vierge. Les répertoires créateurs 150/160/170 étant remplacés
par `upgrade.sh`, leur `.session` part avec la sauvegarde de l'upgrade : ces
agents redémarrent sur une nouvelle session. Détails : `docs/ENGINES.md`.

### Bus Redis 8 (mx81, 2026-11-13)

Le bus `ma-redis` utilise l'image officielle `redis:8-alpine` (`infra.sh`,
`setup/install_redis.sh`). Un conteneur existant garde son image : `infra.sh
start` le réutilise. Pour migrer : `BGSAVE`, copie du volume `ma-redis-data`,
puis recréer `ma-redis` avec les mêmes options (`--appendonly yes`,
`--requirepass`, `127.0.0.1:6379`, `unless-stopped`) et la nouvelle image.

**Pas de retour en Redis 7 sur un volume écrit par Redis 8.** Les données de
Redis 8.10 sont au format RDB 15 ; Redis 7.4 refuse de démarrer dessus
(`Can't handle RDB format version 15`, relevé sur mx81). Le retour arrière
se fait sur la copie du volume prise avant la migration.

### Lettres d'effort et Ultracode (2026-10-09)

Les lettres des fichiers `.effort` suivent désormais les noms réels des CLI :
`L`=low, `M`=medium, `H`=high, `X`=xhigh, `MAX`=max (avant : `L`=medium,
`M`=high, `H`=xhigh, `X`=max, `U`=ultracode). Ultracode devient un
interrupteur séparé (`prompts/<id>.ultracode` = `on` | `off`, Claude 5
uniquement). Détail : [docs/ENGINES.md](../docs/ENGINES.md).

`upgrade.sh` lance `patch/migrate-effort-letters.py --apply` en 6b.0, AVANT
la recopie des créateurs et la création des 2XX : `L→M`, `M→H`, `H→X`,
`X→MAX`, `U→MAX` + `.ultracode on`. Le niveau réel de chaque agent est
inchangé. Idempotent (témoin `prompts/.effort-letters-v2`), originaux dans
`removed/<horodatage>_effort-letters/`.

Machine qui reçoit ce changement par cherry-pick (hub) : lancer la migration
UNE fois juste après, avant tout démarrage d'agent, puis committer les
`.effort` convertis et le témoin avec la release :

```bash
python3 patch/migrate-effort-letters.py --base "$PWD" --check
python3 patch/migrate-effort-letters.py --base "$PWD" --apply
```

Un bridge déjà lancé garde l'ancienne table en mémoire (faux écart de modèle
possible) jusqu'à `./scripts/agent.sh reload-bridge <id>` ou son prochain
démarrage.

### Catalogue de modèles réduit (2026-12-06)

Décision opérateur : `patch/retire-models.py` (appelé par `upgrade.sh`)
**repointe** les affectations vers un successeur, puis retire l'ancien modèle
dans la sauvegarde de l'upgrade (jamais supprimé) :

| Retiré | Successeur |
|---|---|
| `fable-5` | `fable-5-2` |
| `opus-5` | `opus-5-5` |
| `sonnet-5` | `sonnet-5-5` |
| `gpt-6-astra` | `gpt-6-2-astra` |
| `gpt-5-6-sol` | `gpt-6-2-sol` (y compris `default.model`) |
| `gpt-6-sol`, `gpt-6-luna`, `gpt-5-6-terra`, `gpt-5-6-luna`, `gpt-6-1-sol`, `gpt-6-1-terra` | — (aucun lien) |

Le défaut global est `opus-5-5` (`prompts/default.model`, donnée projet
que `upgrade.sh` ne modifie pas ; sur une installation qui pointe ailleurs : `ln -sfn opus-5-5.model
prompts/default.model`). Un agent qui hérite du défaut et tournait sous Codex
change alors de moteur : redémarrage requis, jamais automatique.

`mythos-5-2` et `mythos-5-1` restent au catalogue (voir § Mythos 5.2 et 5.1,
v3.3.2) : Claude Code 2.1.337 refuse encore `/model claude-mythos-5-2` sur le
compte de mx6 (« Mythos 5.2 isn't available for your account yet »).

Les créateurs 150/160/170 et les scripts de génération
(`configure-x45-models.py`, `scaffold-mono-pair.py`, `scaffold-observers.py`)
utilisent la nouvelle matrice. Un agent déjà lancé garde son modèle jusqu'à
son prochain démarrage (le bridge peut le signaler en `model_mismatch`
d'ici là) ; aucun redémarrage n'est automatique. Un passage de `opus-5` à
`opus-5-5` ou de `gpt-6-astra` à `gpt-6-2-astra` ne change pas de moteur.

Dry-run puis application manuelle sur une machine qui reçoit ce changement par
cherry-pick :

```bash
python3 patch/retire-models.py --check prompts
python3 patch/retire-models.py --backup "removed/$(date -u +%Y%m%dT%H%M%S%6NZ)-retire-models" prompts
```

### Effort `AUTO` et Autocompact (2026-12-06)

Le panneau Login/Model choisit l'effort dans un menu déroulant étroit aux noms
du CLI (`auto`, `low` … `max` ; `auto` = `AUTO` → `/effort auto`, modèles
claude), à la place des boutons A/L/M/H/X/M, et ajoute une colonne **Autocompact** : menu déroulant `auto`,
`100k` … `900k`, `1m`, écrit dans `prompts/<id>.autocompact` (même cascade que
`.effort`). Aucune migration : sans fichier, la valeur est `1m` (plafonnée par
le CLI à la fenêtre d'un modèle plus petit). Au prochain démarrage, chaque
agent claude reçoit `/autocompact <valeur>` après `/model` — y compris le
défaut `1m`, qui remplace une taille choisie auparavant à la main dans le
profil. Pour garder le comportement du CLI, choisir `auto` sur la ligne
`Défaut` du panneau (`prompts/default.autocompact`). Le CLI enregistre ce réglage par modèle
dans le `settings.json` du profil : il est donc partagé par les agents du même
login et du même modèle. Un bridge ou un dashboard déjà lancé ne connaît ni
`AUTO` ni l'endpoint `/api/config/autocompact` avant son redémarrage
(fenêtre opératoire). Détail : [docs/ENGINES.md](../docs/ENGINES.md).

### Garde anti-`rm` des profils Claude (v3.2.29)

`scripts/claude-rm-guard.py` est un hook `PreToolUse` (Bash) qui refuse
`rm`, `rmdir`, `unlink`, `find … -delete` et `find … -exec rm` en position de
commande (après `;`/`&&`/`|`, dans `$( )`, `sh -c`, `xargs`, derrière
`sudo`/`env`…) et renvoie vers `safe_rm` ou `removed/`. Une simple mention
citée (`echo 'rm -rf'`, `grep`, message `send.sh`) passe.

`upgrade.sh` l'ajoute aux `login/claude*/settings.json` avec
`patch/merge-rm-guard-hook.py` : `[MERGE]` au dry-run, `[OK]` ensuite ; les
autres hooks sont conservés, la commande est idempotente. Une installation en
v3.2.28 ou antérieure exécute encore son ancien `upgrade.sh` : relancer
l'upgrade une seconde fois, ou appliquer directement :

```bash
python3 patch/merge-rm-guard-hook.py --check login/claude*/settings.json
python3 patch/merge-rm-guard-hook.py login/claude*/settings.json
```

Le hook ne s'applique qu'aux sessions Claude Code démarrées après la fusion.

### Dashboard systemd durci (v3.1.4+)

`upgrade.sh` met à jour le framework, mais ne modifie jamais les unités locales
dans `/etc/systemd/system`. Après une mise à jour, comparer le drop-in du
dashboard avec `setup/multiagent-dashboard-hardening.conf.example`, puis lancer :

```bash
./scripts/check-dashboard-systemd.sh
sudo systemctl daemon-reload
sudo systemctl restart multiagent-dashboard.service
```

Le service ne charge pas le shell interactif ni NVM. Exposer les binaires dans
un répertoire stable présent dans le `PATH` du drop-in (ne pas inscrire une
version NVM en dur dans l'unité) :

```bash
mkdir -p ~/.local/bin
# NE PAS lier un binaire sur lui-même : si `command -v` résout déjà dans
# ~/.local/bin (installeurs claude/codex), ln -sfn REMPLACERAIT le binaire
# par un lien auto-référent cassé.
for b in node claude codex; do
  src=$(command -v "$b") || continue
  [ "$src" = "$HOME/.local/bin/$b" ] || ln -sfn "$src" ~/.local/bin/"$b"
done
```

Le backend doit pouvoir écrire dans `logs/`, `uploads/`, `crontab/`,
`keepalive/` et `prompts/`. Ce dernier contient notamment les sélections
`*.model`, `*.login` et `*.effort` du panneau web.

La ligne de défaut global du panneau est libellée `Défaut` (2026-12-06), avec
l'infobulle « Défaut global : affecte tous les agents sans override
explicite ». Elle ne présente pas de popup
supplémentaire : sélectionner cette ligne constitue la confirmation explicite ;
le backend continue d'exiger `confirm_global=true` pour tout autre client.
Pour empêcher l'architecte d'hériter d'une future bascule globale, créer
manuellement un override projet (adapter le modèle Claude choisi) :

```bash
ln -sfn ./opus-5-5.model prompts/000.model
```

Les fichiers `prompts/*.model` sont des données projet préservées : cette
opération reste volontairement manuelle et hors du périmètre d'`upgrade.sh`.

### Étape 1: Identifier votre version actuelle

```bash
git describe --tags 2>/dev/null || git log --oneline -1
```

### Étape 2: Sauvegarder vos fichiers projet

```bash
BACKUP_DIR="../multi-agent-backup-$(date +%Y%m%d)"
mkdir -p $BACKUP_DIR
cp -r prompts/ $BACKUP_DIR/
cp -r pool-requests/knowledge/ $BACKUP_DIR/
cp project-config.md $BACKUP_DIR/ 2>/dev/null || true
echo "Backup: $BACKUP_DIR"
```

### Étape 3: Arrêter les agents

> **`infra.sh stop` vide Redis.** Sa fonction `do_stop` lance `FLUSHALL` avant
> d'arrêter Redis : les inbox des agents et les messages non encore consommés
> sont perdus. `tmux kill-server` ferme en plus **toutes** les sessions tmux de
> l'utilisateur. Si des messages doivent survivre à la mise à jour, arrêter
> seulement les agents avec `./scripts/agent.sh stop all` (Redis intact,
> sessions sauvegardées) ; le dashboard, le watchdog et l'agent 000 restent
> alors en marche pendant la mise à jour.

```bash
./scripts/infra.sh stop 2>/dev/null || true
tmux kill-server 2>/dev/null || true
```

### Étape 4: Lancer le script de mise à jour

```bash
# Simuler d'abord (aucune modification)
./patch/upgrade.sh --dry-run

# Appliquer la mise à jour
./patch/upgrade.sh
```

Pour installer explicitement la ligne 3.1 :

```bash
./patch/upgrade.sh v3.1.1
```

### Étape 5: Installer les dépendances

```bash
pip install -r requirements.txt
```

### Étape 6: Vérifier hors ligne et s'arrêter

```bash
python3 patch/migrate-v320-agents.py --check
python3 patch/rebalance-agent-prompts.py --check
python3 -m pytest tests/test_v320_upgrade_agents.py -q
```

Ne démarrer ni l'infrastructure ni les agents à la fin de cette procédure.

---

## Ce que fait upgrade.sh

1. Clone la release depuis GitHub (surchargeable : `MA_UPGRADE_REPO_URL=file:///miroir`).
2. Vérifie l'intégrité (manifest de checksums + signature GPG du tag, voir C3).
3. Affiche le plan (répertoires, fichiers, migrations) — `--dry-run` s'arrête là.
4. Archive l'état courant dans `removed/<horodatage>_upgrade_backup/`.
5. Synchronise les répertoires framework (`rsync --delete`), en préservant
   `setup/secrets.cfg`. `MA_UPGRADE_KEEP_LOCAL=1` synchronise sans
   `--delete` : les fichiers propres au site sous ces répertoires (ex.
   `scripts/<projet>/`) restent en place pendant l'upgrade ; un fichier retiré
   par la release reste alors aussi — le dry-run doit n'en compter aucun.
6. **Migrations idempotentes** (v2→v3 comme v3.X→v3.X+1) :
   - `bench/` en fusion (jamais de suppression ; `results/` et `heldout.txt`
     locaux préservés) ;
   - synchronisation des 5 `.md` canoniques de `prompts/` (backup préalable ;
     les liens symboliques locaux ne sont pas touchés) ;
   - fusion des règles `permissions.deny` (protection oracle V3) dans les
     `login/claude*/settings.json` existants via `patch/merge-deny-rules.py`
     — union des règles uniquement, le reste du fichier ne bouge pas.
   - migration résultat-first et livraison pilotée par les preuves des prompts agents existants avec
     `patch/rebalance-agent-prompts.py` : contenus locaux conservés, originaux
     sous `removed/rebalance-prompts/`, rapport dans l'upgrade backup.
   - remplacement sauvegardé des créateurs framework `150`, `160` et `170` par
     leurs versions v3.2 ;
   - migration topologique par `patch/migrate-v320-agents.py` : ancien mono vers
     paire `1XX+2XX`, ajout du Contradictor aux x45/z21 existants, sans démarrer
     de service. Tout cas ambigu produit `MANUAL` et interrompt la passe.
7. Installe les dépendances Python.

Depuis v3.1.17, les sessions tmux et les clés Redis n'utilisent plus
`MA_PREFIX` : `agent-300`, `agent:300:inbox`, `wal`, `completion`. Si Redis est
joignable pendant l'upgrade, `migrate-agent-addresses.sh --apply` déplace les
anciennes clés automatiquement. Sinon, elles seront recréées sous leur nom
canonique au redémarrage ; le migrateur reste exécutable manuellement avant ce
redémarrage.

### Migration des prompts v3.2.X

Voir la référence normative
[HOW TO WRITE AND REWRITE PROMPTS](../docs/HOW_TO_WRITE_AND_REWRITE_PROMPTS.md).

#### Passage v3.1.17 ou antérieur vers v3.2.0 : deux passes obligatoires

Le premier appel s'exécute encore avec l'ancien `upgrade.sh` chargé en mémoire :
il installe le nouvel outillage. Le second appel exécute effectivement la
synchronisation des créateurs et les migrations sémantique/topologique :

```bash
./patch/upgrade.sh v3.2.0
./patch/upgrade.sh v3.2.0
```

Une installation déjà en v3.2.X n'a besoin que d'une passe pour les mises à
jour suivantes.

Le dry-run compte les prompts concernés et liste chaque conversion topologique
sans modifier les fichiers ni Redis. La passe réelle
ajoute la finalité résultat-first et le contrat de décision par hard gates aux
prompts projet, notamment aux créateurs 150/160/170. Les anciens rôles
1XX/3XX/5XX/7XX/8XX/9XX reçoivent leur contrat spécialisé ; les futurs
mono/x45/z21 héritent de la même écriture.

Après la passe :

```bash
python3 patch/migrate-v320-agents.py --check
# attendu : {"manual": 0, "migrate": 0}
```

Contrôle après upgrade :

```bash
python3 patch/rebalance-agent-prompts.py --check
```

Le résultat normal est `updated=0`. Opt-out d'urgence :

```bash
MA_SKIP_PROMPT_REBALANCE=1 ./patch/upgrade.sh
```

### Authentifications clonées et anciennes sessions keepalive

Après migration depuis une version préfixée, ne pas conserver en parallèle les
anciennes sessions keepalive `A-agent-002-*` et les nouvelles `agent-002-*`.
Le sweep v3.2.1 arrête uniquement les anciennes sessions keepalive reconnues.

Chaque profil doit être authentifié séparément. Copier un répertoire de profil
copie aussi son refresh token : le sweep détecte alors l'empreinte commune,
marque les profils `cloned_refresh_token` et refuse de les utiliser. Sans
démarrer l'infrastructure ni les agents, réauthentifier chaque compte concerné,
puis lancer une seule passe explicite :

```bash
CODEX_HOME="$PWD/login/codex1a" codex login --device-auth
# Répéter séparément pour chaque profil concerné.
python3 scripts/audit-codex-sessions.py
python3 scripts/crontab-scheduler.py --keepalive-sweep-once
```

Ne pas lancer `codex logout` sur des profils clonés : il peut révoquer le
credential encore partagé par les autres profils. La connexion par appareil
doit être terminée humainement et séparément pour chaque compte avant l'audit
et le sweep.

Le sweep nettoie les anciennes sessions keepalive, vérifie l'unicité des
refresh tokens sans jamais les afficher et écrit son diagnostic dans
`keepalive/sweep_report.json`.

---

## Migration v3.0.x → v3.1.x : Claude Code + Codex CLI

La ligne 3.0.x pilote uniquement Claude Code. La ligne 3.1.x ajoute Codex CLI
interactif avec le forfait ChatGPT, sans remplacer les prompts, mémoires,
historiques ou streams Redis des agents.

### Résumé des changements

| Élément | v3.0.x | v3.1.x |
|---|---|---|
| Moteur | Claude Code | Déduit du modèle : `claude-*` ou `gpt-*` |
| Modèles GPT | absents | `gpt-5.6-sol`, `gpt-5.6-terra`, `gpt-5.6-luna` |
| Slot visible | `claude1a`…`claude4b` | `login1a`…`login4b` |
| Profil physique | `login/claude1a` | `login/claude1a` ou `login/codex1a` selon le modèle |
| Instructions projet | `CLAUDE.md` | `CLAUDE.md` et `AGENTS.md → CLAUDE.md` |
| Interface | modèle Claude + profil Claude | un modèle et un slot neutre ; aucun sélecteur de CLI |

Exemple de résolution :

```text
login2b + claude-opus-4-8 → CLAUDE_CONFIG_DIR=login/claude2b
login2b + gpt-5.6-sol     → CODEX_HOME=login/codex2b
```

Le changement de modèle est atomique : sélectionner un modèle `gpt-*` dans le
dashboard sélectionne Codex. Il ne faut créer aucun fichier `.cli`.

### Mise à jour automatique recommandée

Depuis une v3.0.x récente, **une seule exécution** suffit :

```bash
./scripts/infra.sh stop 2>/dev/null || true
./patch/upgrade.sh v3.1.1
```

### Ce que `upgrade.sh` fait automatiquement

Le périmètre de `upgrade.sh` ne change pas. Il effectue notamment :

1. met à jour les répertoires framework `scripts/`, `web/`, `docs/`, `patch/`,
   `setup/`, `tests/`, `templates/`, `examples/`, `framework/` et `.github/` ;
2. installe donc automatiquement le moteur Codex, ses marqueurs TUI, le bridge,
   le backend et les sources du dashboard 3.1.x ;
3. met à jour `CLAUDE.md`, `README.md`, les dépendances et la documentation ;
4. synchronise uniquement les cinq prompts canoniques ;
5. fusionne les règles `permissions.deny` des profils Claude ;
6. conserve volontairement tous les `.model`, `.login`, liens de sélection,
   prompts d’agents, mémoires et credentials du projet.

Il **ne crée donc pas** `AGENTS.md`, les modèles GPT, les slots neutres, les
profils Codex ou les nouveaux liens `.login`. Ces opérations sont manuelles
parce qu’elles appartiennent à la configuration du projet.

### Ce qu’il faut faire manuellement après `upgrade.sh`

Depuis la racine du projet, créer d’abord les fichiers de compatibilité 3.1.x :

```bash
cd /home/ubuntu/multi-agent

# Codex lit AGENTS.md ; une seule source reste maintenue.
ln -sfn CLAUDE.md AGENTS.md

# Catalogue des modèles exposés dans l’interface.
printf 'gpt-5.6-sol\n'   > prompts/gpt-5-6-sol.model
printf 'gpt-5.6-terra\n' > prompts/gpt-5-6-terra.model
printf 'gpt-5.6-luna\n'  > prompts/gpt-5-6-luna.model

# Slots neutres visibles dans le dashboard.
for slot in 1a 1b 2a 2b 3a 3b 4a 4b; do
  printf 'login%s\n' "$slot" > "prompts/login${slot}.login"
done
```

Migrer ensuite les liens explicites existants sans changer le slot choisi :

```bash
while IFS= read -r link; do
  target=$(readlink "$link")
  base=$(basename "$target")
  if [[ "$base" =~ ^claude([1-4][ab])\.login$ ]]; then
    prefix="${target%$base}"
    ln -sfn "${prefix}login${BASH_REMATCH[1]}.login" "$link"
  fi
done < <(find prompts -type l -name '*.login' -print)
```

Si le profil par défaut historique était `claude1a`, le résultat devient :

```bash
ln -sfn login1a.login prompts/default.login
```

Adapter `login1a` si un autre slot était le défaut. Ne pas renommer les
répertoires physiques `login/claude*` : ils restent utilisés par Claude Code.

### Création des profils Codex

Les slots neutres ne contiennent aucun credential. Chaque profil physique
Codex doit être connecté une fois :

```bash
source setup/login_create.sh \
  codex1a codex1b codex2a codex2b \
  codex3a codex3b codex4a codex4b
```

Choisir **Sign in with ChatGPT**, jamais une clé API. Il est possible de ne
créer que les profils réellement utilisés, par exemple :

```bash
source setup/login_create.sh codex1a codex1b
```

Contrôle :

```bash
CODEX_HOME="$PWD/login/codex1a" codex login status
# attendu : Logged in using ChatGPT
```

### Vérifications après upgrade

```bash
grep -m1 'Multi-Agent System' CLAUDE.md
readlink AGENTS.md
readlink prompts/default.login
cat prompts/login1a.login
for f in prompts/gpt-5-6-{sol,terra,luna}.model; do echo "$f: $(cat "$f")"; done
```

Résultat attendu :

```text
# Multi-Agent System v3.1.1
CLAUDE.md
login1a.login
login1a
prompts/gpt-5-6-sol.model: gpt-5.6-sol
prompts/gpt-5-6-terra.model: gpt-5.6-terra
prompts/gpt-5-6-luna.model: gpt-5.6-luna
```

Après ces vérifications, conserver tous les services et agents arrêtés. Leur
démarrage ne fait pas partie de l'upgrade et nécessite une décision opérateur
séparée.

Dans le panneau Login/Model, choisir par exemple `login1a` et
`gpt-5-6-sol`. Le tmux doit démarrer Codex, saisir `/model gpt-5.6-sol`, puis
charger le même `deviens agent` et les mêmes fichiers mémoire que Claude.

### Réparation manuelle si une ancienne instance reste incohérente

Cette procédure est idempotente et peut être exécutée par Claude ou Codex :

```bash
cd /home/ubuntu/multi-agent

# Catalogue minimal attendu
for slot in 1a 1b 2a 2b 3a 3b 4a 4b; do
  printf 'login%s\n' "$slot" > "prompts/login${slot}.login"
done

printf 'gpt-5.6-sol\n'   > prompts/gpt-5-6-sol.model
printf 'gpt-5.6-terra\n' > prompts/gpt-5-6-terra.model
printf 'gpt-5.6-luna\n'  > prompts/gpt-5-6-luna.model

# Migration de tous les liens explicites claudeXa.login → loginXa.login
while IFS= read -r link; do
  target=$(readlink "$link")
  base=$(basename "$target")
  if [[ "$base" =~ ^claude([1-4][ab])\.login$ ]]; then
    prefix="${target%$base}"
    ln -sfn "${prefix}login${BASH_REMATCH[1]}.login" "$link"
  fi
done < <(find prompts -type l -name '*.login' -print)

ln -sfn CLAUDE.md AGENTS.md
ln -sfn login1a.login prompts/default.login  # seulement si 1a est votre défaut
```

Ne pas renommer les répertoires physiques `login/claude*` et `login/codex*` :
ils stockent des authentifications différentes. Seuls les fichiers/symlinks
de sélection sous `prompts/` utilisent le préfixe neutre `login`.

Si l’interface affiche encore l’erreur « model incompatible with engine
claude », le backend 3.0 tourne encore : redémarrer `web.sh` après l’upgrade et
vérifier que `CLAUDE.md` annonce bien 3.1.1.

---

## Migration v2.X → v3.X : lancer l'upgrade DEUX FOIS

L'upgrade.sh **déjà présent** sur une machine v2 ne connaît pas les
migrations v3 (bench/, deny, prompts canoniques) :

```bash
./patch/upgrade.sh          # passe 1 : installe le nouvel outillage (patch/, scripts/, tests/…)
./patch/upgrade.sh --dry-run   # contrôle : la section Migrations doit apparaître
./patch/upgrade.sh          # passe 2 : applique les migrations v3
python3 -m pytest tests/ -q  # 579+ tests attendus verts
```

Les migrations étant idempotentes, relancer une passe de trop est sans effet.

**Note descendante** : cet upgrade.sh (≥ v3.0.1) refuse les releases plus
anciennes que sa liste de manifest (écart « fichiers hors manifest ») —
c'est l'abandon sûr attendu, rien n'est modifié.

---

## Intégrité du framework (C3)

Les agents tournent en bypass-permissions : une mise à jour altérée
propagerait du code injecté. Deux protections dans `upgrade.sh` :

1. **Manifest de checksums** — `patch/checksums.sha256` est généré par
   `hub-release.sh` à chaque release (sha256 de tous les fichiers framework
   trackés git). `upgrade.sh` recalcule les checksums du framework téléchargé
   et **abandonne** en cas d'écart ou de fichier hors manifest.
2. **Signature GPG du tag** — si `user.signingkey` est configurée sur le hub,
   `hub-release.sh` signe le tag (`git tag -s`). `upgrade.sh` tente
   `git verify-tag` quand la cible est un tag.

Mode strict (recommandé en production) :

```bash
MA_UPGRADE_STRICT=1 ./patch/upgrade.sh v2.13.0
```

En strict, le manifest **et** la signature de tag sont obligatoires (la clé
publique de release doit être importée : `gpg --import release-key.asc`).
Par défaut (non strict), le manifest est vérifié s'il est présent (échec =
abandon) et l'absence de signature ne produit qu'un avertissement.

Avant le remplacement des répertoires framework, l'état courant est archivé
dans `removed/<horodatage>_upgrade_backup/` — aucune suppression définitive.

---

## Mise à jour de Keycloak (cadence)

L'image Keycloak est **épinglée par tag complet + digest** (C2) dans trois
fichiers qui doivent rester identiques :

- `scripts/infra.sh` (variable `KEYCLOAK_IMAGE`)
- `web/docker-compose.yml` (clé `image:`)
- `setup/install_keycloak.sh` (variable `KEYCLOAK_IMAGE`)

Cadence recommandée :

1. **Mensuel** : vérifier les annonces de sécurité Keycloak
   (https://www.keycloak.org/security) et les nouveaux tags sur
   https://quay.io/repository/keycloak/keycloak?tab=tags.
2. **Patch de la même ligne majeure** (ex. 23.0.x → 23.0.y) : traiter la mise à
   jour Keycloak dans une fenêtre de maintenance distincte. Ne pas la redémarrer
   dans la procédure d'upgrade du framework ; conserver les services arrêtés et
   confier le démarrage à l'opérateur.
3. **Montée majeure** (ex. 23 → 26) : traiter comme une migration dédiée —
   les variables d'admin et le mode de démarrage changent entre lignes
   majeures ; tester l'import du realm sur une machine de test d'abord.

Pour récupérer le digest d'un tag :

```bash
docker pull quay.io/keycloak/keycloak:<TAG>
docker inspect quay.io/keycloak/keycloak:<TAG> --format '{{index .RepoDigests 0}}'
```

---

## Historique des versions

| Version | Date | Changements majeurs |
|---------|------|---------------------|
| v3.3.10 | 2026-12 | Opus 5.6 et Sonnet 5.6 au catalogue (Claude Code ≥ 2.1.355), liens et advisors repointés de 5.5 vers 5.6, `opus-5-5` et `sonnet-5-5` conservés |
| v3.3.9 | 2026-12 | Codex ≥ 0.174 : panneau `/status` à onglets lu (onglet Session) puis refermé avant l'auto-init ; si la saisie ne revient pas, le bridge n'est pas lancé (patch mx30) |
| v3.3.8 | 2026-12 | GPT-6.3-Astra au catalogue (codex-cli récent), chiffre du niveau d'effort codex lu dans l'écran (`MAX` ne tombe plus sur « Persistent ») |
| v3.3.7 | 2026-12 | En-tête du terminal compact sur une ligne (`399-199 (L) 4b`, pourcentage dans la jauge) |
| v3.3.2 | 2026-12 | Mythos 5.2 et 5.1 au catalogue des modèles (comptes approuvés seulement ; `X`, `MAX` et Ultracode non déclarés), `/model` refusé par le compte signalé au démarrage et dans le dashboard |
| v3.3.0 | 2026-11 | `hub-release.sh --worktree --no-push`, build frontend en échec visible (`web.sh`), suite de tests rapide (`-m "not slow"`), retour documenté vers v3.2.38 |
| v3.2.7 | 2026-07 | Contradictor centré sur la demande utilisateur, distinction prompts agents/échanges/preuves, verdict exécution-développement-validation-livraison et plan de reprise |
| v3.2.X | 2026-07 | Prompts résultat-first 70/20/10, créateurs 150/160/170, migration automatique et récupérable des prompts projet via upgrade.sh |
| v3.2.0 | 2026-07 | Gates x45, anti-spécialisation R4, coût mesuré, banc scellé, méthodologies delta/Pareto, ablation, compétences partagées, topologies variables, observateurs paramétriques NNN-2XX/NNN-8XX |
| v3.0.4–v3.0.7 | 2026-07 | redis.sh mot de passe env-only, `.github/` dans les manifests, scroll tmux (DISABLE_MOUSE dans les profils), défaut opus-4-8, dashboard résilient aux rebuilds frontend, triangle auto-resolve par vivacité (send.sh/done.sh), sessions Keycloak 7 j — les instances existantes appliquent les durées via kcadm (`docs/AUTH.md`) |
| v3.0 | 2026-07 | Boucle verify au bridge (C1), WAL/budgets/stall (C2), banc bench/ (C0), migrations upgrade.sh |
| v3.1.2 | 2026-07 | Agent Architecte `000` visible dans la grille et les mises à jour temps réel, contrôles toujours protégés |
| v3.1.1 | 2026-07 | Slots neutres `login1a…login4b`, migration des liens Claude, modèle comme unique sélecteur |
| v3.1.0 | 2026-07 | Codex CLI interactif, profils ChatGPT, marqueurs TUI multi-moteurs |
| v2.5 | 2026-03 | Effort selector, usage bars, agents 310/311/312, keepalive panel, Keycloak proxy-edge |
| v2.4 | 2026-02 | Format mono/x45/z21, Chrome Bridge extension, agent 150, patch/ dir |
| v2.3 | 2026-02 | Dashboard web React+FastAPI, Keycloak auth, proxy.sh |
| v2.2 | 2026-01 | x45 auto-amélioration, satellites, crontab-scheduler |
| v2.1 | 2026-01 | Bridge Redis Streams, healthcheck, tmux batching |
| v2.0 | 2026-01 | Version initiale |

---

*Issues: https://github.com/OlesVanHermann/multi-agent/issues*
