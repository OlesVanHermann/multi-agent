#!/bin/bash
# infra.sh - Start/stop infrastructure + Architect (agent 000)
# Usage: ./scripts/infra.sh start    # Docker, Redis, Keycloak, Dashboard, Agent 000
#        ./scripts/infra.sh stop     # Stop everything

set -e

# Raise open files limit (each agent = tmux session + claude + bridge)
ulimit -n 10240 2>/dev/null || true

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BASE_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
if [ -f "$BASE_DIR/setup/secrets.cfg" ]; then
    chmod 600 "$BASE_DIR/setup/secrets.cfg" 2>/dev/null || true
    # Lu littéralement, jamais évalué : voir scripts/secrets.sh.
    source "$SCRIPT_DIR/secrets.sh"
    load_secrets_cfg "$BASE_DIR/setup/secrets.cfg"
fi
source "$SCRIPT_DIR/engines.sh"   # E1 : moteurs CLI (claude | codex)
source "$SCRIPT_DIR/lib.sh"       # watchdog_pid_matches, IDs agents
BRIDGE_SCRIPT="$BASE_DIR/scripts/agent-bridge/agent.py"
LOG_DIR="$BASE_DIR/logs/000"
WEB_DIR="$BASE_DIR/web"
PROFILES_DIR="$BASE_DIR/login"
PROMPTS_DIR="$BASE_DIR/prompts"

# Géométrie tmux : mêmes paramètres que scripts/agent.sh, pilotés par le panneau
# Login & Model (POST /api/config/tmux-size). Sans eux, `tmux new-session -d`
# retombait sur le défaut 80x24 et l'agent 000 perdait l'essentiel de son
# transcript à chaque démarrage (écran alterné = aucun scrollback tmux).
if [ -f "$PROMPTS_DIR/tmux.width" ]; then
    TMUX_COLS=$(cat "$PROMPTS_DIR/tmux.width" | tr -d '[:space:]')
fi
if [ -f "$PROMPTS_DIR/tmux.height" ]; then
    TMUX_ROWS=$(cat "$PROMPTS_DIR/tmux.height" | tr -d '[:space:]')
fi
if [ -f "$PROMPTS_DIR/tmux.history" ]; then
    TMUX_HISTORY=$(cat "$PROMPTS_DIR/tmux.history" | tr -d '[:space:]')
fi

# Même contrainte que dans scripts/agent.sh : tmux n'applique history-limit
# qu'aux panes créés après le réglage, donc le global se pose AVANT la session.
apply_tmux_history_limit() {
    # Avant start-server : le serveur tmux hérite de l'environnement de ce shell.
    ma_forget_admin_secrets
    tmux start-server 2>/dev/null || return 0
    tmux set-option -g history-limit "${TMUX_HISTORY:-10000}" 2>/dev/null || true
}
WATCHDOG_PID_FILE="$BASE_DIR/logs/watchdog.pid"
WATCHDOG_LOG="$BASE_DIR/logs/watchdog.log"

# C2 : version Keycloak épinglée (tag complet + digest) — garder identique
# à web/docker-compose.yml et setup/install_keycloak.sh.
# Cadence de mise à jour : voir patch/HOW_TO_UPGRADE.md.
KEYCLOAK_IMAGE="${KEYCLOAK_IMAGE:-quay.io/keycloak/keycloak:26.8.2@sha256:c68e286cacd87b942ac1939a0a1481461109d6acd3a57dc496969a319a76bbf0}"

SESSION_NAME="agent-000"

# Colors
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'
BLUE='\033[0;34m'; NC='\033[0m'

log_info() { echo -e "${BLUE}[INFO]${NC} $1"; }
log_ok() { echo -e "${GREEN}[OK]${NC} $1"; }
log_warn() { echo -e "${YELLOW}[WARN]${NC} $1"; }
log_error() { echo -e "${RED}[ERROR]${NC} $1"; }

# Même cascade que le dashboard pour l'Architect : chercher l'override dans
# tous les répertoires 000-* existants, puis à plat, puis le défaut global.
resolve_000_config() {
    local ext="$1" candidate found=""
    for candidate in "$BASE_DIR"/prompts/000-*/000."$ext"; do
        [ -f "$candidate" ] || [ -L "$candidate" ] || continue
        if [ -n "$found" ]; then
            # stderr obligatoire : l'appelant capture stdout via $( ) et
            # set -e stoppe le script — sans redirection l'arrêt serait muet.
            log_error "000: plusieurs overrides .$ext: $found et $candidate" >&2
            return 1
        fi
        found="$candidate"
    done
    if [ -n "$found" ]; then
        tr -d '[:space:]' < "$found"
    elif [ -f "$BASE_DIR/prompts/000.$ext" ] || [ -L "$BASE_DIR/prompts/000.$ext" ]; then
        tr -d '[:space:]' < "$BASE_DIR/prompts/000.$ext"
    elif [ -f "$BASE_DIR/prompts/default.$ext" ] || [ -L "$BASE_DIR/prompts/default.$ext" ]; then
        tr -d '[:space:]' < "$BASE_DIR/prompts/default.$ext"
    fi
}

# ── Redis CLI helper (native or docker exec fallback) ──

redis_cli() {
    local port="${REDIS_PORT:-6379}"
    if command -v redis-cli &>/dev/null; then
        REDISCLI_AUTH="${REDIS_PASSWORD:-}" redis-cli -p "$port" "$@"
    else
        # `-e REDISCLI_AUTH=valeur` mettait le mot de passe dans l'argv de docker.
        ma_docker_with_env "${DOCKER:-docker}" REDISCLI_AUTH "${REDIS_PASSWORD:-}" \
            exec -e REDISCLI_AUTH ma-redis redis-cli -p 6379 "$@"
    fi
}

# Redis répond : vérifier qu'il EXIGE le mot de passe. redis-cli muni d'un mot
# de passe obtient PONG aussi d'une instance qui n'en demande aucun — un
# REDIS_PASSWORD ajouté après la création du conteneur (ou sur un Redis natif
# sans « requirepass ») ne protégeait donc rien, sans le moindre message.
redis_auth_audit() {
    local probe=0
    ma_redis_refuses_anonymous "${DOCKER:-docker}" "${REDIS_PORT:-6379}" || probe=$?
    [ "$probe" -eq 0 ] && return 0
    if [ "$probe" -ne 1 ]; then
        # Ni NOAUTH ni PONG : Redis injoignable ou réponse inattendue. Ne rien
        # conclure — surtout pas « ouvert », qui arrêterait un démarrage sain.
        log_warn "Contrôle d'authentification Redis non concluant (ni NOAUTH ni PONG à un PING anonyme)."
        log_warn "  vérifier : un « redis-cli -p ${REDIS_PORT:-6379} PING » sans mot de passe doit répondre NOAUTH"
        return 0
    fi
    if [ -n "${REDIS_PASSWORD:-}" ]; then
        log_error "REDIS_PASSWORD est défini, mais Redis accepte les commandes SANS mot de passe :"
        log_error "instance créée avant le mot de passe (conteneur ma-redis) ou Redis natif sans requirepass."
        log_error "  conteneur : ${DOCKER:-docker} stop ma-redis && ${DOCKER:-docker} rename ma-redis ma-redis-sans-auth && ./scripts/infra.sh start"
        log_error "  natif     : « requirepass <même mot de passe> » dans /etc/redis/redis.conf, puis sudo systemctl restart redis-server"
        [ "${MA_ALLOW_REDIS_NOAUTH:-}" = "1" ] && return 0
        exit 1
    fi
    [ "${MA_ALLOW_REDIS_NOAUTH:-}" = "1" ] && return 0
    log_warn "Redis accepte les commandes SANS mot de passe : tout process local peut écrire dans"
    log_warn "l'inbox des agents, c'est-à-dire leur faire exécuter des commandes. Pour corriger :"
    log_warn "  1. setup/secrets.cfg : REDIS_PASSWORD=<valeur de : openssl rand -hex 24>"
    log_warn "  2. conteneur : ${DOCKER:-docker} stop ma-redis && ${DOCKER:-docker} rename ma-redis ma-redis-sans-auth"
    log_warn "     natif     : « requirepass <même mot de passe> » dans /etc/redis/redis.conf + restart"
    log_warn "  3. ./scripts/infra.sh stop && ./scripts/infra.sh start && ./scripts/agent.sh start all"
    log_warn "  (MA_ALLOW_REDIS_NOAUTH=1 dans setup/secrets.cfg : assumer et faire taire cet avertissement)"
    return 0
}

# Des comptes s'ouvrent-ils encore avec un mot de passe par défaut PUBLIÉ ?
# Jusqu'à v3.3.2 le realm importé créait dev1 (admin), dev2 et viewer avec un
# mot de passe écrit dans le dépôt, et la console Keycloak se créait en
# admin/admin. Un realm importé n'est jamais réimporté : ces comptes restent.
# Un essai par compte sur le Keycloak LOCAL (default_credentials.py) ; un
# compte sain n'est pas réessayé avant 24 h. Le relais /auth du dashboard
# refuse déjà ces mots de passe ; tant que le compte les garde, tout process
# local peut encore s'en servir directement sur Keycloak.
keycloak_default_credentials_audit() {
    local audit="$WEB_DIR/backend/multi_agent/default_credentials.py"
    local findings status realm user
    [ "${MA_SKIP_DEFAULT_CREDENTIALS_AUDIT:-}" = "1" ] && return 0
    [ -f "$audit" ] || return 0
    findings=$(python3 "$audit" \
        --keycloak-url "${KEYCLOAK_URL:-http://localhost:8080}" \
        --realm "${KEYCLOAK_REALM:-multi-agent}" \
        --client-id "${KEYCLOAK_CLIENT_ID:-multi-agent-web}" \
        --state "$BASE_DIR/sessions/keycloak-default-credentials.json" 2>/dev/null) || true
    [ -n "$findings" ] || return 0
    log_error "Keycloak : des comptes s'ouvrent encore avec un mot de passe par défaut PUBLIÉ sur GitHub :"
    while IFS=$'\t' read -r status realm user; do
        case "$status" in
            live)    log_error "  - $user (realm $realm) : le mot de passe par défaut fonctionne" ;;
            pending) log_error "  - $user (realm $realm) : mot de passe par défaut jamais changé" ;;
        esac
    done <<< "$findings"
    log_error "  compte du dashboard : ./setup/keycloak_passwd_modify.sh <compte> -  ou  ./setup/keycloak_user_delete.sh <compte>"
    log_error "  admin de Keycloak (realm master) : setup/KEYCLOAK.md, « Mot de passe admin de Keycloak »"
    log_error "  Le dashboard refuse ces mots de passe ; tout process local peut encore les utiliser sur Keycloak."
    return 0
}

start_watchdog() {
    local existing=""
    [ -f "$WATCHDOG_PID_FILE" ] && existing=$(cat "$WATCHDOG_PID_FILE" 2>/dev/null || true)
    if [ -n "$existing" ] && kill -0 "$existing" 2>/dev/null; then
        log_ok "Watchdog already running (PID: $existing)"
        return
    fi
    mkdir -p "$BASE_DIR/logs"
    # Affectations en préfixe (environnement du process), pas « env VAR=… » :
    # le mot de passe ne passe par l'argv d'aucun process, même un instant.
    REDIS_HOST="${REDIS_HOST:-localhost}" \
    REDIS_PORT="${REDIS_PORT:-6379}" \
    REDIS_PASSWORD="${REDIS_PASSWORD:-}" \
        nohup python3 "$BASE_DIR/scripts/agent-bridge/healthcheck.py" --watchdog \
        >>"$WATCHDOG_LOG" 2>&1 &
    local watchdog_pid=$!
    printf '%s\n' "$watchdog_pid" >"$WATCHDOG_PID_FILE"
    log_ok "Watchdog started (PID: $watchdog_pid)"
}

stop_watchdog() {
    local watchdog_pid=""
    [ -f "$WATCHDOG_PID_FILE" ] && watchdog_pid=$(cat "$WATCHDOG_PID_FILE" 2>/dev/null || true)
    if [ -n "$watchdog_pid" ] && kill -0 "$watchdog_pid" 2>/dev/null; then
        kill "$watchdog_pid"
        log_ok "Watchdog stopped (PID: $watchdog_pid)"
    else
        log_warn "Watchdog not running"
    fi
}

# Recharge UNIQUEMENT le watchdog (ex. après upgrade, pour charger le
# nouveau healthcheck.py). Redis, Keycloak, le dashboard, l'agent 000 et
# tous les agents ne sont pas touchés. Idempotent : watchdog absent ou PID
# périmé = démarrage propre. Durée mesurée (horloge monotone) et affichée.
do_restart_watchdog() {
    local t0 t1 pid="" new_pid="" i
    t0=$(cut -d' ' -f1 /proc/uptime)
    [ -f "$WATCHDOG_PID_FILE" ] && pid=$(cat "$WATCHDOG_PID_FILE" 2>/dev/null || true)
    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
        if ! watchdog_pid_matches "$pid"; then
            log_error "PID $pid (logs/watchdog.pid) n'est pas healthcheck.py --watchdog — aucun kill" >&2
            return 1
        fi
        kill "$pid"
        for i in 1 2 3 4 5 6 7 8 9 10; do
            kill -0 "$pid" 2>/dev/null || break
            sleep 0.3
        done
        if kill -0 "$pid" 2>/dev/null; then
            kill -9 "$pid" 2>/dev/null || true
        fi
        log_ok "Watchdog stopped (PID: $pid)"
    else
        log_warn "Watchdog not running — restart = démarrage propre"
    fi
    : >"$WATCHDOG_PID_FILE" 2>/dev/null || true
    start_watchdog
    [ -f "$WATCHDOG_PID_FILE" ] && new_pid=$(cat "$WATCHDOG_PID_FILE" 2>/dev/null || true)
    if [ -z "$new_pid" ] || ! kill -0 "$new_pid" 2>/dev/null; then
        log_error "Watchdog non démarré après restart" >&2
        return 1
    fi
    t1=$(cut -d' ' -f1 /proc/uptime)
    log_ok "restart-watchdog terminé en $(awk -v a="$t0" -v b="$t1" 'BEGIN{printf "%.1f", b-a}')s (PID: $new_pid)"
}

# ── Docker helper ──

setup_docker() {
    log_info "Checking Docker..."
    if ! command -v docker &>/dev/null; then
        log_info "Docker not found. Installing..."
        if command -v brew &>/dev/null; then
            brew install --cask docker
            log_info "Docker Desktop installed. Please launch it from Applications, then re-run."
            exit 1
        elif command -v apt-get &>/dev/null; then
            sudo apt-get update -qq && sudo apt-get install -y -qq docker.io docker-compose-plugin
            sudo systemctl start docker
            sudo usermod -aG docker "$USER"
            log_ok "Docker installed"
        else
            log_error "Cannot install Docker automatically. Install Docker manually."
            exit 1
        fi
    fi

    DOCKER="docker"
    if ! docker info &>/dev/null 2>&1; then
        if sudo docker info &>/dev/null 2>&1; then
            DOCKER="sudo docker"
            log_warn "Using sudo for Docker (add user to docker group: sudo usermod -aG docker \$USER)"
        else
            log_error "Docker not running. Start Docker Desktop (Mac) or 'sudo systemctl start docker' (Linux)."
            exit 1
        fi
    fi
    log_ok "Docker ready"
}

# ── Start ──

do_start() {
    mkdir -p "$LOG_DIR"
    setup_docker

    # Redis
    log_info "Starting Redis..."
    if redis_cli ping &>/dev/null 2>&1; then
        log_ok "Redis already running"
    else
        REDIS_PASS="${REDIS_PASSWORD:-}"
        if ! ma_redis_password_usable "$REDIS_PASS"; then
            log_error "REDIS_PASSWORD contient un espace, un guillemet double, un antislash ou un caractère de contrôle : valeur non supportée."
            exit 1
        fi
        # Un conteneur ma-redis déjà créé (installation existante) est relancé
        # tel quel, puis audité plus bas. Seule la CRÉATION d'un Redis sans
        # authentification est refusée.
        if [ -z "$REDIS_PASS" ] && [ "${MA_ALLOW_REDIS_NOAUTH:-}" != "1" ] \
                && ! $DOCKER ps -a --format '{{.Names}}' 2>/dev/null | grep -qx ma-redis; then
            log_error "REDIS_PASSWORD absent : Redis ne sera pas créé sans authentification."
            log_error "Écrire dans l'inbox d'un agent, c'est lui faire exécuter des commandes ; sans mot de"
            log_error "passe, tout process local et tout conteneur du réseau docker le peut."
            log_error "  -> setup/secrets.cfg : REDIS_PASSWORD=<valeur de : openssl rand -hex 24>, puis relancer"
            log_error "  -> ou, pour assumer un Redis ouvert : MA_ALLOW_REDIS_NOAUTH=1 dans setup/secrets.cfg"
            exit 1
        fi
        # Mot de passe transmis par l'environnement du conteneur, jamais par
        # l'argv de docker ni de redis-server (ma_redis_container_run, lib.sh).
        ma_redis_container_run "$DOCKER" "${REDIS_PORT:-6379}" "$REDIS_PASS" redis:8-alpine &>/dev/null \
            || $DOCKER start ma-redis 2>/dev/null || true
        sleep 2
        if redis_cli ping &>/dev/null 2>&1; then
            log_ok "Redis started (Docker)"
            # Flush only on fresh start (not when already running)
            log_info "Flushing Redis database..."
            redis_cli FLUSHALL &>/dev/null && log_ok "Redis database cleared"
        else
            log_error "Failed to start Redis"
            exit 1
        fi
    fi
    redis_auth_audit

    # Keycloak
    log_info "Starting Keycloak..."
    if $DOCKER ps --format '{{.Names}}' | grep -q ma-keycloak; then
        log_ok "Keycloak already running"
    else
        case "${KEYCLOAK_ADMIN_PASSWORD:-}" in
            ""|admin|changeme)
                log_error "KEYCLOAK_ADMIN_PASSWORD absent ou valeur par défaut (admin/changeme)."
                log_error "Définir un mot de passe fort dans setup/secrets.cfg avant de démarrer Keycloak."
                exit 1
                ;;
        esac
        REALM_FILE="$WEB_DIR/keycloak/realm-multi-agent.json"
        REALM_MOUNT=""
        if [ -f "$REALM_FILE" ]; then
            REALM_MOUNT="-v $REALM_FILE:/opt/keycloak/data/import/realm-multi-agent.json:ro"
        fi
        # Production mode (start): HTTP allowed because bound to 127.0.0.1 only;
        # KC_HOSTNAME pins the token issuer (strict check in backend) to
        # KEYCLOAK_PUBLIC_URL (dashboard behind a public reverse proxy) or
        # KEYCLOAK_URL. Keycloak 26 uses hostname v2 and proxy-headers.
        # Mots de passe (admin, base) transmis par l'environnement du client
        # docker (« -e VAR » sans valeur), jamais par son argv : `ps` les
        # montrait à tout compte local le temps du `docker run`
        # (ma_docker_with_env, lib.sh).
        if ma_docker_with_env "$DOCKER" KC_BOOTSTRAP_ADMIN_PASSWORD "$KEYCLOAK_ADMIN_PASSWORD" \
            --and KC_DB_PASSWORD "${KEYCLOAK_DB_PASSWORD:-password}" \
            run -d --name ma-keycloak -p 127.0.0.1:8080:8080 -p 127.0.0.1:9000:9000 \
            -e KC_BOOTSTRAP_ADMIN_USERNAME="${KEYCLOAK_ADMIN:-admin}" -e KC_BOOTSTRAP_ADMIN_PASSWORD \
            -e KC_DB=dev-file -e KC_DB_USERNAME="${KEYCLOAK_DB_USERNAME:-sa}" -e KC_DB_PASSWORD \
            -e KC_HEALTH_ENABLED=true \
            -e KC_HTTP_ENABLED=true \
            -e KC_HOSTNAME="${KEYCLOAK_PUBLIC_URL:-${KEYCLOAK_URL:-http://localhost:8080}}" \
            -e KC_PROXY_HEADERS=xforwarded \
            $REALM_MOUNT \
            -v "${KEYCLOAK_DATA_VOLUME:-ma-keycloak-data}:/opt/keycloak/data" \
            --restart unless-stopped \
            "$KEYCLOAK_IMAGE" start --import-realm 2>/dev/null \
            || $DOCKER start ma-keycloak 2>/dev/null; then
            log_ok "Keycloak starting on ${KEYCLOAK_URL:-http://localhost:8080} (production mode)"
        else
            # Avant : « || true » puis « Keycloak starting » même en échec.
            log_error "Keycloak : ni création ni relance du conteneur ma-keycloak (docker run / docker start en échec)."
            log_error "  diagnostic : $DOCKER ps -a --filter name=ma-keycloak ; $DOCKER logs --tail 50 ma-keycloak"
        fi
    fi

    # CDP Bridge (Chrome Extension + Native Host)
    log_info "Checking CDP Bridge..."
    # Le bridge exige son jeton sur chaque requête, /health compris :
    # cdp_bridge_health (lib.sh) le lit et le passe hors de l'argv.
    local BRIDGE_STATUS="" BRIDGE_RC=0
    BRIDGE_STATUS=$(cdp_bridge_health 2>/dev/null) || BRIDGE_RC=$?
    if [ "$BRIDGE_RC" -eq 0 ]; then
        local BRIDGE_EXT=$(echo "$BRIDGE_STATUS" | python3 -c "import sys,json; print(json.load(sys.stdin).get('extensionConnected','?'))" 2>/dev/null || echo "?")
        log_ok "CDP Bridge running (extension=$BRIDGE_EXT)"
    elif [ "$BRIDGE_RC" -eq 4 ]; then
        log_warn "CDP Bridge running on port ${CDP_BRIDGE_PORT:-9222}, but it refuses the access token of this account"
        log_warn "  Token: CDP_BRIDGE_TOKEN, or the file named in framework/CHROME-BRIDGE.md (same user as Chrome)"
    else
        log_warn "CDP Bridge not running on port ${CDP_BRIDGE_PORT:-9222}"
        # Check if node is installed
        if ! command -v node &>/dev/null; then
            log_info "Installing Node.js..."
            if command -v brew &>/dev/null; then
                brew install node
            elif command -v apt-get &>/dev/null; then
                sudo apt-get install -y -qq nodejs npm
            fi
        fi
        # Check if extension is installed
        local CDP_BRIDGE_DIR="$BASE_DIR/framework/cdp-bridge"
        if [ -d "$CDP_BRIDGE_DIR" ]; then
            log_warn "CDP Bridge extension available at: $CDP_BRIDGE_DIR/extension/"
            log_warn "To install:"
            log_warn "  1. chrome://extensions → Load unpacked → $CDP_BRIDGE_DIR/extension/"
            log_warn "  2. Copy extension ID"
            log_warn "  3. $CDP_BRIDGE_DIR/install.sh <extension-id>"
            log_warn "  4. Restart Chrome"
        else
            log_error "CDP Bridge not found at $CDP_BRIDGE_DIR"
        fi
    fi

    # Claude Code update (if installed via npm)
    log_info "Checking Claude Code installation..."
    if command -v npm &>/dev/null; then
        if npm list -g @anthropic-ai/claude-code &>/dev/null 2>&1; then
            log_info "Claude Code installed via npm - updating..."
            npm i -g @anthropic-ai/claude-code >/dev/null 2>&1 && log_ok "Claude Code updated" || log_warn "Failed to update Claude Code"
        else
            log_info "Claude Code not installed via npm (using brew/curl installer)"
        fi
    fi

    # Web Dashboard
    "$SCRIPT_DIR/web.sh" start
    start_watchdog

    # Agent 000
    log_info "Starting agent-000..."
    # `stop 000` (dashboard, infra.sh stop) pose desired_state=stopped : le
    # remplacer au démarrage, sinon le watchdog ignorerait 000 pour toujours.
    # starting + starting_at : délai de grâce du watchdog pendant que le CLI se
    # configure, avant que le bridge existe (même règle que agent.sh start).
    redis_cli HSET agent:000 desired_state starting starting_at "$(date +%s)" > /dev/null 2>&1 || true
    if tmux has-session -t "=$SESSION_NAME" 2>/dev/null; then
        log_warn "Session $SESSION_NAME already exists. Attach with: tmux attach -t $SESSION_NAME"
    else
        # E1 : moteur / modèle / login / effort — répertoire 000-* >
        # prompts/000.<ext> > prompts/default.<ext>.
        local PROMPTS_DIR="$BASE_DIR/prompts"
        local CLI="" MODEL="" LOGIN_PROFILE="" EFFORT=""
        local ext val
        for ext in cli model login effort; do
            val=$(resolve_000_config "$ext")
            case "$ext" in
                cli)    CLI="$val" ;;
                model)  MODEL="$val" ;;
                login)  LOGIN_PROFILE="$val" ;;
                effort) EFFORT="$val" ;;
            esac
        done
        CLI=$(engine_for_model "$MODEL")
        LOGIN_PROFILE=$(engine_effective_profile "$CLI" "$LOGIN_PROFILE")

        if ! engine_is_valid "$CLI"; then
            log_error "000: moteur inconnu '$CLI' (attendu: ${ENGINES[*]})"
            exit 1
        fi
        if ! engine_model_is_compatible "$CLI" "$MODEL"; then
            log_error "000: modèle '$MODEL' incompatible avec le moteur '$CLI'"
            exit 1
        fi
        if [ "$CLI" = "codex" ] && ! engine_codex_preflight "$PROFILES_DIR" "$LOGIN_PROFILE"; then
            log_error "000: préflight Codex refusé"
            exit 1
        fi

        # Session sauvegardée à l'arrêt (prompts/<dir>/000.session) : reprise
        # si le profil et le moteur collent — même règle que agent.sh start.
        local SESSION_FILE RESUME_ID="" RESUMED="" resume_out resume_rc=0
        SESSION_FILE=$(agent_session_file 000 "$PROMPTS_DIR")
        if [ -e "$SESSION_FILE" ]; then
            if [ -n "${START_FRESH:-}" ]; then
                session_file_archive "$SESSION_FILE" "$BASE_DIR/removed" > /dev/null || true
                log_info "000: nouvelle session demandée (--fresh), 000.session archivé dans removed/"
            else
                resume_out=$(session_file_resume_id "$SESSION_FILE" "$LOGIN_PROFILE" "$CLI") || resume_rc=$?
                if [ "$resume_rc" -eq 0 ]; then
                    RESUME_ID="$resume_out"
                else
                    session_file_archive "$SESSION_FILE" "$BASE_DIR/removed" > /dev/null || true
                    log_warn "000: session sauvegardée écartée ($resume_out) — nouvelle session, 000.session archivé dans removed/"
                fi
            fi
        fi

        local LAUNCH_CMD
        if ! LAUNCH_CMD=$(engine_launch_cmd "$CLI" "$PROFILES_DIR" "$LOGIN_PROFILE" "$MODEL" "$EFFORT" "000" "$RESUME_ID"); then
            log_error "000: paramètres invalides (cli=$CLI login=$LOGIN_PROFILE model=$MODEL)"
            exit 1
        fi

        apply_tmux_history_limit
        tmux new-session -d -s "$SESSION_NAME" -x "${TMUX_COLS:-110}" -y "${TMUX_ROWS:-54}"
        tmux send-keys -t "$SESSION_NAME" "cd '$BASE_DIR' && unset CLAUDECODE && $LAUNCH_CMD" Enter
        sleep 4
        if [ -n "$RESUME_ID" ]; then
            # Reprise : attendre la fin du chargement. Un CLI qui n'est plus au
            # premier plan (session introuvable dans le profil…) repart sur une
            # nouvelle session.
            local waited=4
            while [ "$waited" -lt 60 ]; do
                if engine_cli_running "$SESSION_NAME" "$CLI"; then
                    engine_resume_loading "$SESSION_NAME" "$CLI" || { RESUMED="$RESUME_ID"; break; }
                elif [ "$waited" -ge 8 ]; then
                    break
                fi
                sleep 1
                waited=$((waited + 1))
            done
            if [ -n "$RESUMED" ]; then
                log_ok "000: session $RESUMED reprise"
            else
                session_file_archive "$SESSION_FILE" "$BASE_DIR/removed" > /dev/null || true
                log_warn "000: la reprise de $RESUME_ID n'a pas démarré — nouvelle session, 000.session archivé dans removed/"
                tmux kill-session -t "=$SESSION_NAME" 2>/dev/null || true
                LAUNCH_CMD=$(engine_launch_cmd "$CLI" "$PROFILES_DIR" "$LOGIN_PROFILE" "$MODEL" "$EFFORT" "000") || exit 1
                tmux new-session -d -s "$SESSION_NAME" -x "${TMUX_COLS:-110}" -y "${TMUX_ROWS:-54}"
                tmux send-keys -t "$SESSION_NAME" "cd '$BASE_DIR' && unset CLAUDECODE && $LAUNCH_CMD" Enter
                sleep 4
            fi
        fi

        # Modèle + effort via la commande du CLI (modifiables en cours de session).
        # codex : picker /model piloté (les arguments seraient avalés comme prompt).
        engine_apply_model_effort "$SESSION_NAME" "$CLI" "$MODEL" "$EFFORT" || \
            log_warn "000: application modèle/effort incomplète (voir ci-dessus)"
        # Advisor : persisté par PROFIL dans le CLI, donc toujours envoyé (off compris).
        engine_apply_advisor "$SESSION_NAME" "$CLI" "$(resolve_000_config advisor)" || \
            log_warn "000: advisor non appliqué (voir ci-dessus)"
        # Autocompact : persisté par PROFIL et par modèle, donc toujours envoyé.
        AUTOCOMPACT=$(resolve_000_config autocompact 2>/dev/null | tr -d "[:space:]") || AUTOCOMPACT=""
        engine_apply_autocompact "$SESSION_NAME" "$CLI" "${AUTOCOMPACT:-$(engine_autocompact_default)}" || \
            log_warn "000: autocompact non appliqué (voir ci-dessus)"
        # Ultracode : interrupteur de SESSION, jamais persisté par le CLI.
        if [ "$(resolve_000_config ultracode 2>/dev/null | tr -d "[:space:]")" = "on" ]; then
            engine_apply_ultracode "$SESSION_NAME" "$CLI" on || \
                log_warn "000: ultracode non appliqué (voir ci-dessus)"
        fi

        # L'effort est déjà appliqué et vérifié par engine_apply_model_effort.
        # Ne pas ajouter une seconde commande propre à un moteur ici.

        # Identifiant de la session en cours relevé par la commande de statut
        # du CLI et écrit dans 000.session — même règle que agent.sh start.
        local START_SID start_rc=0
        START_SID=$(session_record_at_start 000 "$SESSION_NAME" "$CLI" "$PROMPTS_DIR") || start_rc=$?
        if [ "$start_rc" -eq 0 ]; then
            log_ok "000: session $START_SID relevée au démarrage"
        elif [ "$start_rc" -eq 4 ]; then
            log_error "000: saisie indisponible après le panneau de statut — bridge non démarré"
            return 1
        else
            log_warn "000: identifiant de session non enregistré au démarrage (rc=$start_rc)"
        fi

        # Prompt injection is handled by the bridge (agent.py auto-init)

        # Secrets hors de la ligne tapée : voir bridge_secret_prefix (lib.sh).
        SECRET_PREFIX=$(bridge_secret_prefix "$SESSION_NAME")
        tmux new-window -t "$SESSION_NAME" -n bridge
        # Session reprise (AGENT_RESUMED=1) : le bridge rejoue « deviens agent »
        # mais pas « Continue. » ; nouvelle session : auto-init complet.
        tmux send-keys -t "$SESSION_NAME:bridge" "cd '$BASE_DIR' && sleep 3 && $SECRET_PREFIX AGENT_CLI='$CLI' ${RESUMED:+AGENT_RESUMED=1 }$(bridge_verify_flag)REDIS_PORT='${REDIS_PORT:-6379}' python3 '$BRIDGE_SCRIPT' 000 2>&1 | tee -a '$LOG_DIR/bridge.log'" Enter
        tmux select-window -t "$SESSION_NAME:0"
        log_ok "Agent 000 started in tmux session: $SESSION_NAME ($CLI)"
    fi

    # Summary
    echo ""
    echo -e "${GREEN}════════════════════════════════════════════════════════${NC}"
    echo -e "${GREEN}   INFRASTRUCTURE READY${NC}"
    echo -e "${GREEN}════════════════════════════════════════════════════════${NC}"
    echo ""
    echo "  Redis:     $(redis_cli ping 2>/dev/null || echo 'NOT RUNNING')"
    local BRIDGE_SUMMARY="NOT RUNNING"
    case "$(cdp_bridge_state)" in
        ok)      BRIDGE_SUMMARY="OK (port ${CDP_BRIDGE_PORT:-9222})" ;;
        refused) BRIDGE_SUMMARY="RUNNING, token refused (port ${CDP_BRIDGE_PORT:-9222})" ;;
    esac
    echo "  CDP Bridge: $BRIDGE_SUMMARY"
    echo "  Dashboard: http://localhost:8050"
    echo "  Agent 000: tmux attach -t $SESSION_NAME"
    echo ""
    echo "  Stop:      ./scripts/infra.sh stop"
    echo "  Agents:    ./scripts/agent.sh start all"
    echo ""
    echo -e "${GREEN}════════════════════════════════════════════════════════${NC}"
    # En dernier : les lignes rouges restent sous les yeux de l'opérateur.
    keycloak_default_credentials_audit
}

# ── Stop ──

do_stop() {
    # Le watchdog doit cesser avant les agents et avant toute purge Redis.
    stop_watchdog

    # Stop all worker agents first
    "$SCRIPT_DIR/agent.sh" stop all

    # Docker
    DOCKER="docker"
    if ! docker info &>/dev/null 2>&1; then
        if sudo docker info &>/dev/null 2>&1; then
            DOCKER="sudo docker"
        fi
    fi

    # Agent 000 — même arrêt que les autres agents : au repos, sortie propre du
    # CLI et session sauvegardée (prompts/<dir>/000.session) pour le start.
    log_info "Stopping agent-000..."
    if tmux has-session -t "=$SESSION_NAME" 2>/dev/null; then
        ALLOW_PROTECTED_000=1 "$SCRIPT_DIR/agent.sh" stop 000 || \
            tmux kill-session -t "=$SESSION_NAME" 2>/dev/null || true
    else
        log_warn "Session $SESSION_NAME not found"
    fi

    # Dashboard
    "$SCRIPT_DIR/web.sh" stop

    # Keycloak
    log_info "Stopping Keycloak..."
    if $DOCKER ps --format '{{.Names}}' 2>/dev/null | grep -q ma-keycloak; then
        $DOCKER stop ma-keycloak 2>/dev/null && log_ok "Keycloak stopped"
    else
        log_warn "Keycloak not running"
    fi

    # Redis - Flush all data before stopping
    if redis_cli ping &>/dev/null 2>&1; then
        log_info "Flushing Redis database..."
        redis_cli FLUSHALL &>/dev/null && log_ok "Redis database cleared"
    fi

    log_info "Stopping Redis..."
    if $DOCKER ps --format '{{.Names}}' 2>/dev/null | grep -q ma-redis; then
        $DOCKER stop ma-redis 2>/dev/null && log_ok "Redis stopped"
    else
        log_warn "Redis container not running"
    fi

    echo ""
    log_ok "Infrastructure stopped."
}

# ── Help ──

show_help() {
    echo "Usage: $0 <start|stop|restart-watchdog>"
    echo ""
    echo "  $0 start             Start Docker, Redis, Keycloak, Dashboard, Agent 000"
    echo "  $0 start --fresh     Same, Agent 000 on a NEW session (ignore the saved one)"
    echo "  $0 stop              Stop everything (Agent 000 at rest: session saved)"
    echo "  $0 restart-watchdog  Reload ONLY the watchdog (services et agents intacts)"
}

# ── Main ──

START_FRESH=""
[ "${2:-}" = "--fresh" ] && START_FRESH=1

case "$1" in
    start)  do_start ;;
    stop)   do_stop ;;
    restart-watchdog) do_restart_watchdog ;;
    -h|--help|help|"") show_help ;;
    *)      log_error "Unknown action: $1"; show_help; exit 1 ;;
esac
