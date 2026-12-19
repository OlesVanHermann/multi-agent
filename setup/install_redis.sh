#!/bin/bash
# install_redis.sh - Install Docker + Redis on Mac or Ubuntu
# Usage: ./setup/install_redis.sh

set -e

# Colors
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'
BLUE='\033[0;34m'; NC='\033[0m'

log_info() { echo -e "${BLUE}[INFO]${NC} $1"; }
log_ok() { echo -e "${GREEN}[OK]${NC} $1"; }
log_warn() { echo -e "${YELLOW}[WARN]${NC} $1"; }
log_error() { echo -e "${RED}[ERROR]${NC} $1"; }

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
    colima start --memory 2 --cpu 2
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

    if ! docker info &>/dev/null 2>&1; then
        if sudo docker info &>/dev/null 2>&1; then
            log_warn "Docker requires sudo — using sudo for this session"
        else
            log_info "Starting Docker daemon..."
            sudo systemctl start docker
        fi
    fi
}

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

# ── Mot de passe Redis ──
# Écrire dans l'inbox d'un agent, c'est lui faire exécuter des commandes : un
# Redis sans mot de passe donne ce pouvoir à tout process local et à tout
# conteneur du réseau docker. Le mot de passe est celui de setup/secrets.cfg,
# lu littéralement (rien n'est évalué).

BASE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
source "$BASE_DIR/scripts/lib.sh"
SECRETS_FILE="$BASE_DIR/setup/secrets.cfg"
REDIS_PASS=""
ALLOW_NOAUTH="${MA_ALLOW_REDIS_NOAUTH:-}"
if [ -f "$SECRETS_FILE" ]; then
    REDIS_PASS=$(grep -m1 '^REDIS_PASSWORD=' "$SECRETS_FILE" 2>/dev/null | cut -d= -f2- || true)
    grep -q '^MA_ALLOW_REDIS_NOAUTH=1$' "$SECRETS_FILE" 2>/dev/null && ALLOW_NOAUTH=1
fi
case "$REDIS_PASS" in
    \"*\") REDIS_PASS="${REDIS_PASS#\"}"; REDIS_PASS="${REDIS_PASS%\"}" ;;
    \'*\') REDIS_PASS="${REDIS_PASS#\'}"; REDIS_PASS="${REDIS_PASS%\'}" ;;
esac
if ! ma_redis_password_usable "$REDIS_PASS"; then
    log_error "REDIS_PASSWORD contient un espace, un guillemet double, un antislash ou un caractère de contrôle : valeur non supportée."
    exit 1
fi

# Authentifié par l'environnement, jamais par l'argv de docker.
redis_ping() {
    ma_docker_with_env "$DOCKER" REDISCLI_AUTH "$REDIS_PASS" \
        exec -e REDISCLI_AUTH ma-redis redis-cli ping 2>/dev/null
}

# ── Start Redis ──

if $DOCKER ps --format '{{.Names}}' 2>/dev/null | grep -q '^ma-redis$'; then
    log_ok "Redis container already running"
else
    if [ -z "$REDIS_PASS" ] && [ "$ALLOW_NOAUTH" != "1" ]; then
        log_error "REDIS_PASSWORD absent de setup/secrets.cfg : Redis ne sera pas créé sans authentification."
        log_error "  -> install -m 600 setup/secrets.cfg.template setup/secrets.cfg   (s'il n'existe pas)"
        log_error "  -> y écrire REDIS_PASSWORD=<valeur de : openssl rand -hex 24>, puis relancer ce script"
        log_error "  -> ou, pour assumer un Redis ouvert : MA_ALLOW_REDIS_NOAUTH=1 ./setup/install_redis.sh"
        exit 1
    fi

    $DOCKER rm -f ma-redis 2>/dev/null || true

    log_info "Starting Redis container..."
    ma_redis_container_run "$DOCKER" 6379 "$REDIS_PASS" redis:8-alpine

    log_ok "Redis container started"
fi

# ── Health check ──

log_info "Waiting for Redis to be ready..."
MAX_WAIT=30
ELAPSED=0

while [ $ELAPSED -lt $MAX_WAIT ]; do
    if redis_ping | grep -q PONG; then
        log_ok "Redis is ready! (${ELAPSED}s)"
        break
    fi
    sleep 1
    ELAPSED=$((ELAPSED + 1))
done

if [ $ELAPSED -ge $MAX_WAIT ]; then
    log_error "Redis did not become ready within ${MAX_WAIT}s"
    log_info "Check logs: $DOCKER logs ma-redis"
    exit 1
fi

# Un conteneur créé AVANT le mot de passe répond PONG au client authentifié
# sans rien exiger : seule une commande anonyme refusée prouve la protection.
if [ -n "$REDIS_PASS" ] && ! $DOCKER exec ma-redis redis-cli ping 2>&1 | grep -q NOAUTH; then
    log_error "REDIS_PASSWORD est défini, mais ce conteneur accepte les commandes SANS mot de passe"
    log_error "(créé avant le mot de passe). Le recréer :"
    log_error "  $DOCKER stop ma-redis && $DOCKER rename ma-redis ma-redis-sans-auth && ./setup/install_redis.sh"
    exit 1
fi
if [ -z "$REDIS_PASS" ]; then
    log_warn "Redis tourne SANS mot de passe (MA_ALLOW_REDIS_NOAUTH=1) : tout process local peut piloter les agents."
fi

# ── Summary ──

echo ""
echo -e "${GREEN}════════════════════════════════════════════════════════${NC}"
echo -e "${GREEN}   REDIS INSTALLED AND READY${NC}"
echo -e "${GREEN}════════════════════════════════════════════════════════${NC}"
echo ""
echo "  Host:    127.0.0.1:6379"
echo "  Volume:  ma-redis-data (persistent)"
echo ""
echo "  Auth:    REDIS_PASSWORD de setup/secrets.cfg"
echo "  Test:    ./scripts/redis.sh PING"
echo "  Logs:    docker logs ma-redis"
echo "  Stop:    docker stop ma-redis"
echo ""
echo -e "${GREEN}════════════════════════════════════════════════════════${NC}"
