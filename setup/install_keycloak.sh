#!/bin/bash
# install_keycloak.sh - Install Docker + Keycloak on Mac or Ubuntu
# Usage: ./setup/install_keycloak.sh
#
# Detects OS, installs Docker if missing, starts Keycloak container
# with realm auto-import from web/keycloak/realm-multi-agent.json

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BASE_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
REALM_FILE="$BASE_DIR/web/keycloak/realm-multi-agent.json"

# C2 : version Keycloak épinglée (tag complet + digest) — garder identique
# à scripts/infra.sh et web/docker-compose.yml.
KEYCLOAK_IMAGE="${KEYCLOAK_IMAGE:-quay.io/keycloak/keycloak:26.8.2@sha256:c68e286cacd87b942ac1939a0a1481461109d6acd3a57dc496969a319a76bbf0}"

# Colors
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'
BLUE='\033[0;34m'; NC='\033[0m'

log_info() { echo -e "${BLUE}[INFO]${NC} $1"; }
log_ok() { echo -e "${GREEN}[OK]${NC} $1"; }
log_warn() { echo -e "${YELLOW}[WARN]${NC} $1"; }
log_error() { echo -e "${RED}[ERROR]${NC} $1"; }

# ── Secrets ──
# setup/secrets.cfg est LU, jamais exécuté (ni source ni eval) : une valeur
# « $(…) » reste du texte (relevé mx9 2026-12-05, F-12).
SECRETS_FILE="$BASE_DIR/setup/secrets.cfg"
SECRETS_LIB="$BASE_DIR/scripts/secrets.sh"

# kc_load_secrets CLÉ… — prend ces clés dans $SECRETS_FILE, et elles seules.
# Le fichier est lu par load_secrets_cfg (scripts/secrets.sh), le lecteur
# commun à infra.sh, agent.sh et web.sh : chaque ligne CLÉ=valeur est prise
# littéralement, rien n'est évalué. Ce lecteur exporte TOUTES les clés du
# fichier ; il tourne donc dans un sous-shell, d'où ne sortent que les clés
# demandées : une ligne PATH=…, BASE_DIR=… ou REALM_FILE=… du fichier ne peut
# ni détourner une commande ni remplacer une variable du script. Comme avant,
# le fichier prime sur l'environnement.
# Même fonction dans les scripts keycloak_*.sh, verrouillée par
# tests/test_keycloak_setup_hardening.py.
kc_load_secrets() {
    local key value
    [ -f "$SECRETS_FILE" ] || return 0
    # Fichier présent mais illisible : arrêt, plutôt que les valeurs par défaut.
    if [ ! -r "$SECRETS_FILE" ]; then
        log_error "Cannot read $SECRETS_FILE (not readable by this account)"
        exit 1
    fi
    if [ ! -f "$SECRETS_LIB" ]; then
        log_error "Cannot read $SECRETS_FILE: $SECRETS_LIB is missing"
        exit 1
    fi
    case "$(ls -ld "$SECRETS_FILE" 2>/dev/null)" in
        ????------*) ;;
        *) log_warn "$SECRETS_FILE is readable by other accounts — fix: chmod 600 $SECRETS_FILE" ;;
    esac
    source "$SECRETS_LIB"
    if ! declare -F load_secrets_cfg >/dev/null; then
        log_error "Cannot read $SECRETS_FILE: $SECRETS_LIB does not provide load_secrets_cfg"
        exit 1
    fi
    for key in "$@"; do
        if value=$(load_secrets_cfg "$SECRETS_FILE" && [ -n "${!key+x}" ] && printf '%s' "${!key}"); then
            printf -v "$key" '%s' "$value"
        fi
    done
}

kc_load_secrets KEYCLOAK_ADMIN KEYCLOAK_ADMIN_PASSWORD KEYCLOAK_URL KEYCLOAK_PUBLIC_URL \
    KEYCLOAK_DB_USERNAME KEYCLOAK_DB_PASSWORD KEYCLOAK_DATA_VOLUME KEYCLOAK_IMAGE

# Fichier --env-file des mots de passe : vidé (plus aucun secret sur disque)
# puis déplacé dans removed/ — jamais de rm.
KC_ENV_FILE=""
dispose_env_file() {
    [ -n "$KC_ENV_FILE" ] && [ -f "$KC_ENV_FILE" ] || return 0
    : > "$KC_ENV_FILE"
    mkdir -p "$BASE_DIR/removed"
    mv "$KC_ENV_FILE" "$BASE_DIR/removed/$(date +%Y%m%d_%H%M%S)_$(basename "$KC_ENV_FILE")" 2>/dev/null || true
    KC_ENV_FILE=""
}

# ── Detect OS ──

detect_os() {
    case "$(uname -s)" in
        Darwin) echo "mac" ;;
        Linux)  echo "linux" ;;
        *)      echo "unknown" ;;
    esac
}

OS=$(detect_os)
log_info "Detected OS: $OS"

# ── Install Docker ──

install_docker_mac() {
    if command -v docker &>/dev/null; then
        log_ok "Docker already installed"
        return
    fi

    if ! command -v brew &>/dev/null; then
        log_error "Homebrew not found. Install it first: https://brew.sh"
        exit 1
    fi

    log_info "Installing Docker via Homebrew..."
    brew install docker colima

    log_info "Starting Colima (Docker runtime for Mac)..."
    colima start --memory 4 --cpu 2
    log_ok "Docker ready via Colima"
}

install_docker_linux() {
    if command -v docker &>/dev/null; then
        log_ok "Docker already installed"
    else
        log_info "Installing Docker..."
        sudo apt-get update -qq
        sudo apt-get install -y -qq docker.io docker-compose-plugin
        sudo systemctl enable docker
        sudo systemctl start docker
        sudo usermod -aG docker "$USER"
        log_ok "Docker installed"
        log_warn "You may need to log out and back in for docker group to take effect"
    fi

    # Ensure Docker daemon is running
    if ! docker info &>/dev/null 2>&1; then
        if sudo docker info &>/dev/null 2>&1; then
            log_warn "Docker requires sudo — using sudo for this session"
            log_warn "Fix: sudo usermod -aG docker \$USER && logout/login"
        else
            log_info "Starting Docker daemon..."
            sudo systemctl start docker
        fi
    fi
}

# ── Install Docker based on OS ──

case "$OS" in
    mac)   install_docker_mac ;;
    linux) install_docker_linux ;;
    *)     log_error "Unsupported OS: $(uname -s)"; exit 1 ;;
esac

# Resolve docker command (with or without sudo)
DOCKER="docker"
if ! docker info &>/dev/null 2>&1; then
    if sudo docker info &>/dev/null 2>&1; then
        DOCKER="sudo docker"
    else
        log_error "Docker is not running. Start it manually."
        exit 1
    fi
fi

log_ok "Docker is running"

# ── Start Keycloak ──

if $DOCKER ps --format '{{.Names}}' 2>/dev/null | grep -q '^ma-keycloak$'; then
    log_ok "Keycloak container already running"
else
    # Refuse default/empty admin credentials
    case "${KEYCLOAK_ADMIN_PASSWORD:-}" in
        ""|admin|changeme)
            log_error "KEYCLOAK_ADMIN_PASSWORD absent ou valeur par défaut (admin/changeme)."
            log_error "Copier setup/secrets.cfg.template vers setup/secrets.cfg et définir un mot de passe fort."
            exit 1
            ;;
    esac
    # --env-file est lu ligne à ligne : un saut de ligne dans un mot de passe
    # y ajouterait une variable.
    case "$KEYCLOAK_ADMIN_PASSWORD${KEYCLOAK_DB_PASSWORD:-}" in
        *$'\n'*|*$'\r'*)
            log_error "KEYCLOAK_ADMIN_PASSWORD / KEYCLOAK_DB_PASSWORD : saut de ligne interdit."
            exit 1
            ;;
    esac

    # Stop and remove old container if exists (stopped)
    $DOCKER rm -f ma-keycloak 2>/dev/null || true

    REALM_MOUNT=""
    if [ -f "$REALM_FILE" ]; then
        REALM_MOUNT="-v $REALM_FILE:/opt/keycloak/data/import/realm-multi-agent.json:ro"
        log_info "Realm file found: $REALM_FILE"
    else
        log_warn "No realm file at $REALM_FILE — Keycloak will start without auto-import"
    fi

    log_info "Starting Keycloak container (production mode)..."
    # Mots de passe hors de la ligne de commande de docker (ps la montre à
    # tous les comptes de la machine) : fichier --env-file privé (mktemp,
    # 600), vidé puis rangé dans removed/ dès que docker l'a lu.
    KC_ENV_FILE="$(mktemp "${TMPDIR:-/tmp}/ma-keycloak-env.XXXXXXXXXX")"
    trap dispose_env_file EXIT
    chmod 600 "$KC_ENV_FILE"
    printf 'KC_BOOTSTRAP_ADMIN_PASSWORD=%s\nKC_DB_PASSWORD=%s\n' \
        "$KEYCLOAK_ADMIN_PASSWORD" "${KEYCLOAK_DB_PASSWORD:-password}" > "$KC_ENV_FILE"

    # HTTP allowed because bound to 127.0.0.1 only; KC_HOSTNAME pins the
    # token issuer (strict check in the backend) to KEYCLOAK_PUBLIC_URL
    # (dashboard behind a public reverse proxy) or KEYCLOAK_URL.
    $DOCKER run -d --name ma-keycloak \
        -p 127.0.0.1:8080:8080 \
        -p 127.0.0.1:9000:9000 \
        --env-file "$KC_ENV_FILE" \
        -e KC_BOOTSTRAP_ADMIN_USERNAME="${KEYCLOAK_ADMIN:-admin}" \
        -e KC_DB=dev-file \
        -e KC_DB_USERNAME="${KEYCLOAK_DB_USERNAME:-sa}" \
        -e KC_HEALTH_ENABLED=true \
        -e KC_HTTP_ENABLED=true \
        -e KC_HOSTNAME="${KEYCLOAK_PUBLIC_URL:-${KEYCLOAK_URL:-http://localhost:8080}}" \
        -e KC_PROXY_HEADERS=xforwarded \
        $REALM_MOUNT \
        -v "${KEYCLOAK_DATA_VOLUME:-ma-keycloak-data}:/opt/keycloak/data" \
        --restart unless-stopped \
        "$KEYCLOAK_IMAGE" start --import-realm
    dispose_env_file

    log_ok "Keycloak container started"
fi

# ── Health check ──

log_info "Waiting for Keycloak to be ready..."
MAX_WAIT=120
ELAPSED=0

while [ $ELAPSED -lt $MAX_WAIT ]; do
    HTTP_CODE=$(curl -s -o /dev/null -w "%{http_code}" --max-time 3 "http://localhost:9000/health/ready" 2>/dev/null || echo "000")
    if [ "$HTTP_CODE" = "200" ]; then
        log_ok "Keycloak is ready! (${ELAPSED}s)"
        break
    fi
    sleep 3
    ELAPSED=$((ELAPSED + 3))
    if [ $((ELAPSED % 15)) -eq 0 ]; then
        log_info "  Still waiting... (${ELAPSED}s, HTTP $HTTP_CODE)"
    fi
done

if [ $ELAPSED -ge $MAX_WAIT ]; then
    log_error "Keycloak did not become ready within ${MAX_WAIT}s"
    log_info "Check logs: $DOCKER logs ma-keycloak"
    exit 1
fi

# ── Summary ──

echo ""
echo -e "${GREEN}════════════════════════════════════════════════════════${NC}"
echo -e "${GREEN}   KEYCLOAK INSTALLED AND READY${NC}"
echo -e "${GREEN}════════════════════════════════════════════════════════${NC}"
echo ""
echo "  Admin console: http://localhost:8080/admin"
echo "  Admin user:    ${KEYCLOAK_ADMIN:-admin} (password: setup/secrets.cfg)"
echo "                 That password is only applied when the data volume is first"
echo "                 created. Existing volume: setup/KEYCLOAK.md, « Mot de passe admin de Keycloak »"
echo "  Health check:  http://localhost:9000/health/ready"
echo ""
echo "  The realm import ships NO dashboard account. Create the first one"
echo "  (password read from stdin, role admin):"
echo "    ./setup/keycloak_user_create.sh <username> - admin"
echo ""
echo "  Change password:"
echo "    ./setup/keycloak_passwd_modify.sh <username> -"
echo ""
echo -e "${GREEN}════════════════════════════════════════════════════════${NC}"
