#!/bin/bash
# sync-to-git.sh — Sync framework changes from /multi-agent/ to /multi-agent-git/ and push to hub
#
# Usage: ./sync-to-git.sh "description of changes"
#        ./sync-to-git.sh "add-ma-prefix"
#        ./sync-to-git.sh "fix-timeout" --dry-run
#
# Setup (once per Mac):
#   git clone https://github.com/YOUR-ORG/multi-agent.git ~/multi-agent-git
#   cd ~/multi-agent-git && git remote add hub ubuntu@hub.example.com:/home/ubuntu/multi-agent.git
#
# Config: set these env vars or edit defaults below

set -euo pipefail

# === CONFIG ===
# Source: your working multi-agent (with project modifications)
MA_SRC="${MA_SRC:-$HOME/multi-agent}"
# Destination: clean git repo for pushing patches
MA_GIT="${MA_GIT:-$HOME/multi-agent-git}"
# Hub remote name in the git repo
HUB_REMOTE="${HUB_REMOTE:-hub}"

# Detect project name from project-config.md or directory
if [ -f "$MA_SRC/project-config.md" ]; then
    PROJECT_NAME=$(grep '^PROJECT_NAME=' "$MA_SRC/project-config.md" 2>/dev/null | cut -d= -f2 | tr -d ' ' || true)
fi
PROJECT_NAME="${PROJECT_NAME:-$(basename "$(realpath "$MA_SRC/project" 2>/dev/null || echo "unknown")")}"
# Le nom du projet entre dans un NOM DE BRANCHE lu par les scripts du hub : il
# est réduit aux mêmes caractères que la description (un « | » ou un « ; » y
# devenait une commande exécutée sur le hub par hub-receive.sh).
PROJECT_NAME=$(printf '%s' "$PROJECT_NAME" | tr -cd 'A-Za-z0-9._-')
PROJECT_NAME="${PROJECT_NAME:-unknown}"

# Colors
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'
CYAN='\033[0;36m'; BOLD='\033[1m'; NC='\033[0m'

# === ARGS ===
DESCRIPTION="${1:-}"
DRY_RUN=false
[[ "${2:-}" == "--dry-run" || "${1:-}" == "--dry-run" ]] && DRY_RUN=true
[[ "${1:-}" == "--dry-run" ]] && DESCRIPTION=""

# Sanitize description for git branch name (spaces → hyphens, lowercase)
DESCRIPTION=$(echo "$DESCRIPTION" | tr ' ' '-' | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9._-')

if [ -z "$DESCRIPTION" ]; then
    echo "Usage: $0 <description> [--dry-run]"
    echo ""
    echo "  description   Short slug for the patch (e.g. 'fix-timeout', 'add-prefix')"
    echo "  --dry-run     Show what would be synced without doing it"
    echo ""
    echo "Config (env vars):"
    echo "  MA_SRC=$MA_SRC"
    echo "  MA_GIT=$MA_GIT"
    echo "  HUB_REMOTE=$HUB_REMOTE"
    echo "  PROJECT_NAME=$PROJECT_NAME"
    exit 1
fi

BRANCH="patch/${PROJECT_NAME}/${DESCRIPTION}"

echo -e "${BOLD}=== sync-to-git ===${NC}"
echo -e "  Source:  ${CYAN}$MA_SRC${NC}"
echo -e "  Dest:    ${CYAN}$MA_GIT${NC}"
echo -e "  Project: ${CYAN}$PROJECT_NAME${NC}"
echo -e "  Branch:  ${CYAN}$BRANCH${NC}"
echo ""

# === VALIDATE ===
if [ ! -d "$MA_SRC/scripts" ]; then
    echo -e "${RED}Error: $MA_SRC doesn't look like a multi-agent directory (no scripts/)${NC}"
    exit 1
fi

if [ ! -d "$MA_GIT/.git" ]; then
    echo -e "${RED}Error: $MA_GIT is not a git repository${NC}"
    echo "Run: git clone https://github.com/YOUR-ORG/multi-agent.git $MA_GIT"
    exit 1
fi

# === SYNC FRAMEWORK DIRS ===
# Sync each framework directory individually (no --delete to preserve git-only files)
FRAMEWORK_DIRS=(scripts web docs tests patch setup examples framework)
FRAMEWORK_FILES=(requirements.txt CLAUDE.md README.md HOW_TO_SETUP.md HOW_TO_UPGRADE.md)

# Global excludes (junk that should never be synced)
EXCLUDES=(
    --exclude=".git/"
    --exclude="__pycache__/"
    --exclude=".pytest_cache/"
    --exclude="*.pyc"
    --exclude=".DS_Store"
    --exclude=".venv/"
    --exclude="node_modules/"
    --exclude="dump.rdb"
    --exclude=".claude/"
    --exclude="keycloak*/"
    --exclude="*.jar"
    # Secrets et état machine : jamais vers le hub, où qu'ils se trouvent.
    # (setup/secrets.cfg est ignoré par git, mais un secrets.cfg copié
    # ailleurs — scripts/, comme le disaient d'anciens guides — ne l'était
    # pas : il partait dans la branche patch avec « git add -A ».)
    --exclude="secrets.cfg"
    --exclude="*.secrets"
    --include=".env.development"   # fichier versionné du frontend (réglages de dev)
    --exclude=".env"
    --exclude=".env.*"
    --exclude=".credentials.json"
    --exclude="auth.json"
    --exclude="*.pem"
    --exclude="*.key"
    --exclude="id_rsa*"
    --exclude="id_ed25519*"
    --exclude="*.bak-*"
)

echo -e "${CYAN}[1/4] Syncing framework files...${NC}"

if $DRY_RUN; then
    echo -e "${YELLOW}[DRY RUN] Would sync:${NC}"
    echo ""
    for dir in "${FRAMEWORK_DIRS[@]}"; do
        if [ -d "$MA_SRC/$dir" ]; then
            changes=$(rsync -avc --dry-run "${EXCLUDES[@]}" "$MA_SRC/$dir/" "$MA_GIT/$dir/" 2>&1 | grep -v '/$' | grep -v 'building\|sent\|total' | head -20)
            if [ -n "$changes" ]; then
                echo "  $dir/:"
                echo "$changes" | sed 's/^/    /'
            fi
        fi
    done
    for f in "${FRAMEWORK_FILES[@]}"; do
        if [ -f "$MA_SRC/$f" ]; then
            if ! cmp -s "$MA_SRC/$f" "$MA_GIT/$f" 2>/dev/null; then
                echo "  $f (modified)"
            fi
        fi
    done
    echo ""
    echo -e "${YELLOW}[DRY RUN] Would create branch: $BRANCH${NC}"
    exit 0
fi

# Sync directories
for dir in "${FRAMEWORK_DIRS[@]}"; do
    if [ -d "$MA_SRC/$dir" ]; then
        mkdir -p "$MA_GIT/$dir"
        rsync -avc "${EXCLUDES[@]}" "$MA_SRC/$dir/" "$MA_GIT/$dir/" 2>&1 | grep -v '/$' | grep -v 'building\|sent\|total'
    fi
done

# Sync individual files
for f in "${FRAMEWORK_FILES[@]}"; do
    if [ -f "$MA_SRC/$f" ]; then
        cp -v "$MA_SRC/$f" "$MA_GIT/$f" 2>&1
    fi
done
echo ""

# === GIT ===
cd "$MA_GIT"

echo -e "${CYAN}[2/4] Creating branch $BRANCH...${NC}"
# Stash any synced files, checkout main, then create branch
git stash --quiet 2>/dev/null || true
git checkout main --quiet 2>/dev/null || true
git pull "$HUB_REMOTE" main --quiet 2>/dev/null || true
git checkout -B "$BRANCH" main --quiet
git stash pop --quiet 2>/dev/null || true

echo -e "${CYAN}[3/4] Committing changes...${NC}"
git add -A

# Garde-fou anti-fuite AVANT le commit : la branche part ensuite en push
# forcé sur le hub, d'où toute machine projet la rapatrie.
if [ -f patch/check-secrets.sh ] && ! bash patch/check-secrets.sh; then
    echo -e "${RED}Secrets ou état machine détectés : rien n'est commité ni poussé.${NC}"
    git reset --quiet
    git checkout main --quiet 2>/dev/null || true
    exit 1
fi

# Check if there are actual changes
if git diff --cached --quiet; then
    echo -e "${YELLOW}No changes to commit. Framework is already in sync.${NC}"
    git checkout main --quiet
    exit 0
fi

# Show what changed
echo ""
git diff --cached --stat
echo ""

git commit -m "patch($PROJECT_NAME): $DESCRIPTION

Synced from $MA_SRC
$(date -Iseconds)"

echo ""
echo -e "${CYAN}[4/4] Pushing to hub...${NC}"
git push "$HUB_REMOTE" "$BRANCH" --force

echo ""
echo -e "${GREEN}${BOLD}=== Done ===${NC}"
echo -e "  Branch: ${GREEN}$BRANCH${NC}"
echo -e "  Commits:"
git log --oneline main.."$BRANCH" | sed 's/^/    /'
echo ""
echo -e "On the hub, inception will process this patch automatically."
echo -e "Or manually: ${CYAN}./patch/hub-cherry-pick.sh $BRANCH${NC}"

# Return to main
git checkout main --quiet
