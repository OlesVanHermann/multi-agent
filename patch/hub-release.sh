#!/bin/bash
# hub-release.sh — Release workflow: test → bump → tag → push
# Usage: ./patch/hub-release.sh [major|minor|patch] [--worktree] [--no-push]
#        Default: patch
#
#   --worktree  release construite dans un worktree propre de HEAD. À utiliser
#               quand seul login/ est modifié localement (profils réécrits par
#               les CLI en cours) : le manifest est calculé sur le contenu
#               commité, login/ n'est ni lu ni touché.
#   --no-push   s'arrête avant le push GitHub et affiche la commande à lancer
#               (le push demande la passphrase SSH de l'opérateur).

set -euo pipefail

BASE="$(cd "$(dirname "$0")/.." && pwd)"
cd "$BASE"

# Colors
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
CYAN='\033[0;36m'
BOLD='\033[1m'
NC='\033[0m'

BUMP_TYPE="patch"
NO_PUSH=false
USE_WORKTREE=false
for arg in "$@"; do
    case "$arg" in
        major|minor|patch) BUMP_TYPE="$arg" ;;
        --no-push)         NO_PUSH=true ;;
        --worktree)        USE_WORKTREE=true ;;
        -h|--help)         sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *)
            echo "Unknown argument: $arg (use major|minor|patch, --worktree, --no-push)" >&2
            exit 1 ;;
    esac
done

echo -e "${BOLD}=== Multi-Agent Release ===${NC}"
echo ""

# 1. Releases are made from a maintained release line.
CURRENT=$(git branch --show-current)
case "$CURRENT" in
    main) RELEASE_LINE="3.3"; RELEASE_REMOTE_BRANCH="main" ;;
    v3.2) RELEASE_LINE="3.2"; RELEASE_REMOTE_BRANCH="v3.2" ;;
    v3.1) RELEASE_LINE="3.1"; RELEASE_REMOTE_BRANCH="v3.1" ;;
    *)
        echo -e "${RED}Error: releases are allowed from 'main', 'v3.2' or 'v3.1' (currently '$CURRENT').${NC}"
        exit 1 ;;
esac

# 2. Check clean working tree
RELEASE_WT=""
cleanup_release_worktree() {
    if [ -n "$RELEASE_WT" ] && [ -d "$RELEASE_WT" ]; then
        git -C "$BASE" worktree remove --force "$RELEASE_WT" 2>/dev/null || true
    fi
}
trap cleanup_release_worktree EXIT

if [ -n "$(git status --porcelain)" ]; then
    if ! $USE_WORKTREE; then
        echo -e "${RED}Error: Working tree not clean. Commit or stash changes first.${NC}"
        git status --short
        echo -e "${YELLOW}Si seul login/ est modifié (profils des CLI en cours) : relancer avec --worktree.${NC}"
        exit 1
    fi
    # --worktree : seul login/ peut être modifié. Tout autre changement non
    # commité serait absent de la release sans que rien ne le signale.
    DIRTY_OUTSIDE_LOGIN=$(git status --porcelain -- . ':!login' || true)
    if [ -n "$DIRTY_OUTSIDE_LOGIN" ]; then
        echo -e "${RED}Error: changements non commités hors login/ — ils ne seraient pas dans la release :${NC}"
        echo "$DIRTY_OUTSIDE_LOGIN" | head -20
        exit 1
    fi
fi

if $USE_WORKTREE; then
    # mktemp -d : nom imprévisible, répertoire créé en 700 par ce compte. Le
    # chemin « ma-release-<pid> » se devinait : un autre compte local pouvait
    # le préparer (répertoire à lui, lien) et toucher l'arbre de la release.
    RELEASE_WT="$(mktemp -d "${TMPDIR:-/tmp}/ma-release.XXXXXXXXXX")"
    echo -e "${CYAN}Release dans un worktree propre : $RELEASE_WT${NC}"
    git worktree add --quiet --detach "$RELEASE_WT" HEAD
    cd "$RELEASE_WT"
fi

# 3. Garde-fou anti-fuite de secrets (D3)
echo -e "${CYAN}[1/6] Checking secrets (D3)...${NC}"
if ./patch/check-secrets.sh; then
    echo -e "${GREEN}Secret check passed.${NC}"
else
    echo -e "${RED}Secret check FAILED. Aborting release.${NC}"
    exit 1
fi
echo ""

# 4. Run tests
echo -e "${CYAN}[2/6] Running tests...${NC}"
if python3 -m pytest tests/ -v 2>&1; then
    echo -e "${GREEN}Tests passed.${NC}"
else
    echo -e "${RED}Tests FAILED. Aborting release.${NC}"
    exit 1
fi
echo ""

# 4. Get current version and bump
CURRENT_TAG=$(git tag --list "v${RELEASE_LINE}.*" --sort=-v:refname | head -1)
if [ -z "$CURRENT_TAG" ]; then
    # A new release line starts at .0 when the default patch bump is used.
    CURRENT_TAG="v${RELEASE_LINE}.-1"
fi

# Parse version (strip 'v' prefix)
VERSION="${CURRENT_TAG#v}"
IFS='.' read -r MAJOR MINOR PATCH_NUM <<< "$VERSION"

case "$BUMP_TYPE" in
    major)
        MAJOR=$((MAJOR + 1))
        MINOR=0
        PATCH_NUM=0
        ;;
    minor)
        MINOR=$((MINOR + 1))
        PATCH_NUM=0
        ;;
    patch)
        PATCH_NUM=$((PATCH_NUM + 1))
        ;;
    *)
        echo -e "${RED}Unknown bump type: $BUMP_TYPE (use major|minor|patch)${NC}"
        exit 1
        ;;
esac

NEW_VERSION="v${MAJOR}.${MINOR}.${PATCH_NUM}"

echo -e "${CYAN}[3/6] Version: ${YELLOW}$CURRENT_TAG${NC} → ${GREEN}$NEW_VERSION${NC}"
echo ""

# C3 preflight: verify the framework before this script modifies the version
# documents. Running this guard after the edits made every release reject its
# own CLAUDE.md and README.md changes as a dirty working tree.
FRAMEWORK_PATHS=(scripts web docs patch setup tests templates examples framework .github bench
                 'login/*/settings.json'
                 prompts/150-create-mono prompts/160-create-x45 prompts/170-create-z21
                 prompts/RULES.md prompts/CONVENTIONS.md prompts/PATHS.md
                 prompts/AGENT.md prompts/CHROME.md
                 prompts/agent_mono.type prompts/agent_x45.type prompts/agent_z21.type
                 prompts/gpt-6-2-sol.model prompts/gpt-6-2-astra.model
                 prompts/gpt-6-3-astra.model
                 prompts/opus-5-5.model prompts/fable-5-2.model
                 prompts/mythos-5-2.model prompts/mythos-5-1.model
                 prompts/sonnet-5-5.model prompts/fable-5-2.advisor
                 prompts/opus-5-5.advisor prompts/sonnet-5-5.advisor
                 prompts/opus-5-6.model prompts/sonnet-5-6.model
                 prompts/opus-5-6.advisor prompts/sonnet-5-6.advisor
                 'prompts/codex*.login'
                 requirements.txt CLAUDE.md AGENTS.md README.md LICENSE .gitignore)
DIRTY_FRAMEWORK=$(git status --porcelain -- "${FRAMEWORK_PATHS[@]}" || true)
if [ -n "$DIRTY_FRAMEWORK" ]; then
    echo -e "${RED}ERROR: fichiers framework modifiés non commités — committer ou remiser avant release :${NC}" >&2
    echo "$DIRTY_FRAMEWORK" | head -20 >&2
    exit 1
fi

# 5. Update version in CLAUDE.md + README.md
echo -e "${CYAN}[4/6] Updating version in CLAUDE.md + README.md...${NC}"
for DOC in CLAUDE.md README.md; do
    sed -i "s/Multi-Agent System v[0-9]*\.[0-9]*/Multi-Agent System v${MAJOR}.${MINOR}/" "$DOC" 2>/dev/null || true
    sed -i "s/Multi-Agent System v[0-9]*\.[0-9]*\.[0-9]*/Multi-Agent System v${MAJOR}.${MINOR}.${PATCH_NUM}/" "$DOC" 2>/dev/null || true
done

# Count changes since last tag
# NB : les tags release sont des commits orphelins → la plage couvre tout
# l'historique. Pas de `| head` ici : sous pipefail, git log tué par SIGPIPE
# (141) avorterait le script en silence — la limite se passe à git (-n 10).
# Première release d'une ligne (CURRENT_TAG fictif « .-1 ») : la référence
# « depuis » est le dernier tag publié, toutes lignes confondues.
SINCE_TAG="$CURRENT_TAG"
if ! git rev-parse -q --verify "refs/tags/$SINCE_TAG" >/dev/null 2>&1; then
    SINCE_TAG=$(git tag --list 'v*' --sort=-v:refname | sed -n '1p')
fi
COMMIT_COUNT=$(git rev-list --count "${SINCE_TAG}..HEAD" 2>/dev/null || echo "0")
CHANGES=$(git log --oneline -n 10 "${SINCE_TAG}..HEAD" 2>/dev/null || true)

# C3 : manifest d'intégrité des fichiers framework (vérifié par upgrade.sh).
# Basé sur les fichiers trackés git → identique au contenu d'un clone frais.
# Miroir exact de MANIFEST_PATHS dans upgrade.sh — verrouillé par
# tests/test_upgrade_manifest_sync.py, modifier les deux ensemble.
echo -e "${CYAN}Generating patch/checksums.sha256 (C3)...${NC}"
# Garde C3 : sha256sum lit le CONTENU DE L'ARBRE DE TRAVAIL. Un fichier
# framework tracké mais modifié non commité empoisonne le manifest — vécu sur
# la release v3.2.22 (login/claude1a+4a/settings.json modifiés sur le hub,
# jamais commités : upgrade.sh a refusé la release sur toutes les machines).
# Refuser de générer le manifest tant que ces chemins ne sont pas propres.
# ':!...' = pathspec git d'exclusion (le manifest ne peut pas se contenir lui-même)
git ls-files -z -- "${FRAMEWORK_PATHS[@]}" ':!patch/checksums.sha256' \
    | LC_ALL=C sort -z \
    | xargs -0 sha256sum > patch/checksums.sha256
git add patch/checksums.sha256

# Commit version bump
git add CLAUDE.md README.md
git commit -m "release: $NEW_VERSION" --allow-empty 2>/dev/null || true
RELEASE_COMMIT=$(git rev-parse HEAD)

# Le manifest doit décrire exactement le contenu commité (ce que reçoit
# upgrade.sh). Contrôlé ici, dans l'arbre de la release.
if [ -n "$(git status --porcelain)" ] || ! LC_ALL=C sha256sum --quiet -c patch/checksums.sha256; then
    echo -e "${RED}ERROR: manifest patch/checksums.sha256 incohérent avec le commit de release.${NC}" >&2
    exit 1
fi
echo ""

# --worktree : retour dans l'arbre principal, avance rapide de la branche.
if $USE_WORKTREE; then
    cd "$BASE"
    git merge --ff-only --quiet "$RELEASE_COMMIT"
fi

# 6. Tag sur un commit orphelin (signé GPG si une clé est configurée — C3)
echo -e "${CYAN}[5/6] Creating tag $NEW_VERSION...${NC}"
TAG_SIGN_FLAG="-a"
if git config --get user.signingkey >/dev/null 2>&1; then
    TAG_SIGN_FLAG="-s"
    echo -e "${GREEN}Signing tag with GPG key $(git config --get user.signingkey)${NC}"
else
    echo -e "${YELLOW}No user.signingkey configured — tag annoté non signé.${NC}"
fi
TREE=$(git rev-parse "$RELEASE_COMMIT^{tree}")
ORPHAN=$(git commit-tree "$TREE" -m "release: $NEW_VERSION")
git tag "$TAG_SIGN_FLAG" "$NEW_VERSION" "$ORPHAN" -m "Version ${NEW_VERSION} - ${COMMIT_COUNT} commits since ${SINCE_TAG}"

# Le tag publié ne doit porter qu'un commit (pas l'historique du hub) et le
# même arbre que la branche.
if [ "$(git rev-list --count "$NEW_VERSION")" != "1" ] \
   || [ "$(git rev-parse "$NEW_VERSION^{tree}")" != "$(git rev-parse "HEAD^{tree}")" ]; then
    echo -e "${RED}ERROR: tag $NEW_VERSION incohérent (historique ou arbre) — rien n'a été poussé.${NC}" >&2
    exit 1
fi
echo ""

# 7. Push to GitHub via orphan commit (single commit, no history)
PUSH_CMD="git push --force origin $ORPHAN:refs/heads/$RELEASE_REMOTE_BRANCH && git push --force origin $NEW_VERSION"
if $NO_PUSH; then
    echo -e "${CYAN}[6/6] --no-push : release prête, non poussée.${NC}"
    echo -e "Commande à lancer (passphrase SSH) :"
    echo -e "  ${CYAN}cd $BASE && $PUSH_CMD${NC}"
else
    echo -e "${CYAN}[6/6] Pushing to GitHub (origin) via orphan commit...${NC}"
    git push --force origin "$ORPHAN:refs/heads/$RELEASE_REMOTE_BRANCH"
    git push --force origin "$NEW_VERSION"
fi
echo ""

# Summary
echo -e "${GREEN}${BOLD}=== Release $NEW_VERSION Complete ===${NC}"
echo ""
echo -e "Tag:     ${GREEN}$NEW_VERSION${NC}"
echo -e "Commits: ${CYAN}$COMMIT_COUNT${NC} since $SINCE_TAG"
echo ""
if [ -n "$CHANGES" ]; then
    echo -e "${BOLD}Changes:${NC}"
    echo "$CHANGES" | sed 's/^/  /'
    echo ""
fi

echo -e "${BOLD}Update projects:${NC}"
echo -e "  ${CYAN}ssh user@machine 'cd /path/multi-agent && ./upgrade.sh'${NC}"
echo ""
echo -e "Or manual:"
echo -e "  ${CYAN}git remote add hub ubuntu@mx9.di2amp.com:/home/ubuntu/multi-agent.git${NC}"
echo -e "  ${CYAN}git fetch hub && git merge hub/main${NC}"
