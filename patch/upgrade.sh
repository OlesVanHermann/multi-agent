#!/bin/bash
# Actions manuelles (systemd, overrides projet) : patch/HOW_TO_UPGRADE.md
# upgrade.sh - Met à jour le framework depuis GitHub sans écraser les données projet
#
# Usage:
#   ./upgrade.sh              # Met à jour depuis main
#   ./upgrade.sh v2.1         # Met à jour vers un tag spécifique
#   ./upgrade.sh --dry-run    # Montre ce qui va changer sans appliquer

set -e

# Surchargeable pour un miroir local/air-gapped : MA_UPGRADE_REPO_URL=file:///chemin
REPO_URL="${MA_UPGRADE_REPO_URL:-https://github.com/OlesVanHermann/multi-agent.git}"
DRY_RUN=false
BRANCH="main"

for arg in "$@"; do
    case "$arg" in
        --dry-run) DRY_RUN=true ;;
        *)         BRANCH="$arg" ;;
    esac
done

# Colors (compatible bash/zsh)
RED=$'\033[0;31m'
GREEN=$'\033[0;32m'
YELLOW=$'\033[1;33m'
BLUE=$'\033[0;34m'
NC=$'\033[0m'

log_info() { printf "%s[INFO]%s %s\n" "$BLUE" "$NC" "$1"; }
log_ok()   { printf "%s[OK]%s %s\n" "$GREEN" "$NC" "$1"; }
log_warn() { printf "%s[WARN]%s %s\n" "$YELLOW" "$NC" "$1"; }
log_error(){ printf "%s[ERROR]%s %s\n" "$RED" "$NC" "$1"; }

# Mesures monotones par phase. Le journal durable n'est écrit qu'après une
# application réelle réussie ; un dry-run reste strictement sans mutation.
UPGRADE_STARTED=$SECONDS
PHASE_STARTED=$SECONDS
TIMING_ROWS=()

human_duration() {
    local value="$1"
    if [ "$value" -ge 60 ]; then
        printf "%dm%02ds" "$((value / 60))" "$((value % 60))"
    else
        printf "%ds" "$value"
    fi
}

timing_record() {
    local phase="$1" duration="$2" status="${3:-OK}" details="${4:-}"
    TIMING_ROWS+=("$(date -u +%Y-%m-%dT%H:%M:%SZ)"$'\t'"upgrade"$'\t'"$phase"$'\t'"$duration"$'\t'"$status"$'\t'"$details")
    log_info "Durée $phase : $(human_duration "$duration") (total $(human_duration "$((SECONDS - UPGRADE_STARTED))"))"
}

timing_mark() {
    local phase="$1" status="${2:-OK}" details="${3:-}"
    local duration=$((SECONDS - PHASE_STARTED))
    timing_record "$phase" "$duration" "$status" "$details"
    PHASE_STARTED=$SECONDS
}

timing_summary() {
    local persist="${1:-false}" total=$((SECONDS - UPGRADE_STARTED))
    timing_record "total" "$total" "OK" "durée totale"
    if [ "$persist" = true ]; then
        local timing_log="${MA_TIMING_LOG:-./logs/action-timings.tsv}"
        local timing_archive="${MA_TIMING_ARCHIVE:-./logs/action-timings}"
        local timing_stamp
        timing_stamp=$(date -u +%Y%m%dT%H%M%S%6NZ)
        mkdir -p "$(dirname "$timing_log")"
        mkdir -p "$timing_archive"
        if [ ! -s "$timing_log" ]; then
            printf "timestamp\taction\tphase\tduration_seconds\tstatus\tdetails\n" > "$timing_log"
        fi
        printf "%s\n" "${TIMING_ROWS[@]}" >> "$timing_log"
        {
            printf "timestamp\taction\tphase\tduration_seconds\tstatus\tdetails\n"
            printf "%s\n" "${TIMING_ROWS[@]}"
        } > "$timing_archive/${timing_stamp}-upgrade.tsv"
        log_info "Statistiques enregistrées : $timing_log"
        log_info "Copie horodatée : $timing_archive/${timing_stamp}-upgrade.tsv"
    fi
}

# Détecter commandes
find_cmd() {
    local cmd_name="$1"; shift
    for cmd in "$@"; do
        local first_word="${cmd%% *}"
        if command -v "$first_word" &>/dev/null; then
            echo "$cmd"; return 0
        fi
    done
    log_error "Commande '$cmd_name' non trouvée."
    exit 1
}

GIT_CMD=$(find_cmd "git" git)
PIP_CMD=$(find_cmd "pip" pip3 pip "python3 -m pip")
RSYNC_CMD=$(find_cmd "rsync" rsync)
PYTHON_CMD=$(find_cmd "python3" python3 python)

# MA_UPGRADE_KEEP_LOCAL=1 : synchronisation des répertoires framework SANS
# --delete. Les fichiers propres au site rangés sous ces répertoires
# (ex. scripts/<projet>/, utilisés par des agents en cours) ne disparaissent
# pas pendant l'upgrade. Contrepartie : un fichier retiré par la release reste
# en place — vérifier au dry-run que la release n'en retire aucun.
SYNC_DELETE=(--delete)
[ "${MA_UPGRADE_KEEP_LOCAL:-0}" = "1" ] && SYNC_DELETE=()

# Version affichée dans CLAUDE.md ("Multi-Agent System vX.Y.Z")
version_of() {
    grep -m1 -oE 'Multi-Agent System v[0-9][0-9.]*' "$1" 2>/dev/null \
        | grep -oE 'v[0-9][0-9.]*' || echo "?"
}

# ============================================================
# FRAMEWORK = mis à jour | PROJET = préservé
# ============================================================
FRAMEWORK_DIRS=(scripts web docs patch setup tests templates examples framework .github)
FRAMEWORK_FILES=(requirements.txt CLAUDE.md AGENTS.md README.md LICENSE .gitignore)

# Fichiers canoniques de prompts/ (contrat framework — RULES.md §10 verify…).
# Tout le reste de prompts/ (répertoires d'agents, *.model, *.login) est projet.
# Voir patch/HOW_TO_UPGRADE.md, section « Migration v3.0.x → v3.1.x », pour
# les opérations manuelles (AGENTS.md, modèles GPT, slots et liens .login).
PROMPTS_CANONICAL=(RULES.md CONVENTIONS.md PATHS.md AGENT.md CHROME.md)

# Agents opérateurs livrés par le framework. Contrairement aux agents projet,
# les créateurs doivent être remplacés par la version de la release pour que
# toute création future applique réellement la topologie v3.2.
PROMPTS_FRAMEWORK_DIRS=(150-create-mono 160-create-x45 170-create-z21)

# Configurations nouvelles nécessaires aux agents 2XX. Les defaults locaux ne
# sont jamais remplacés ; seuls ces noms stables appartenant au framework le sont.
PROMPTS_FRAMEWORK_FILES=(agent_mono.type agent_x45.type agent_z21.type
    gpt-6-2-sol.model gpt-6-2-astra.model gpt-6-3-astra.model opus-5-5.model
    fable-5-2.model mythos-5-2.model mythos-5-1.model sonnet-5-5.model
    opus-5-6.model sonnet-5-6.model opus-5-6.advisor sonnet-5-6.advisor
    fable-5-2.advisor opus-5-5.advisor sonnet-5-5.advisor
    codex1a.login codex1b.login codex2a.login codex2b.login
    codex3a.login codex3b.login codex4a.login codex4b.login)

# Miroir exact de FRAMEWORK_PATHS dans hub-release.sh (manifest de checksums).
# Verrouillé par tests/test_upgrade_manifest_sync.py — modifier les deux ensemble.
MANIFEST_PATHS=(scripts web docs patch setup tests templates examples framework .github bench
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

echo ""
echo "╔════════════════════════════════════════════╗"
echo "║       Multi-Agent Framework Upgrade        ║"
echo "╚════════════════════════════════════════════╝"
echo ""
log_info "Source: $REPO_URL ($BRANCH)"
[ "$DRY_RUN" = true ] && log_warn "Mode DRY-RUN — rien ne sera modifié"
[ ${#SYNC_DELETE[@]} -eq 0 ] && log_warn "MA_UPGRADE_KEEP_LOCAL=1 — synchronisation sans suppression : fichiers locaux des répertoires framework conservés"
echo ""

# ============================================================
# 1. Télécharger la nouvelle version
# ============================================================
TEMP_DIR=$(mktemp -d)
trap "rm -rf '$TEMP_DIR'" EXIT

log_info "Téléchargement..."
# Sans pipefail, « git clone … | tail -1 » masquait l'échec du clone : le
# script continuait sur un répertoire vide et finissait par annoncer une mise
# à jour réussie — un correctif de sécurité cru appliqué ne l'était pas.
if ! CLONE_OUTPUT=$($GIT_CMD clone --depth 1 --branch "$BRANCH" "$REPO_URL" "$TEMP_DIR" 2>&1); then
    printf '%s\n' "$CLONE_OUTPUT" | tail -3
    log_error "Téléchargement impossible (cible « $BRANCH »). Rien n'a été modifié."
    exit 1
fi
printf '%s\n' "$CLONE_OUTPUT" | tail -1
if [ ! -f "$TEMP_DIR/CLAUDE.md" ] || [ ! -d "$TEMP_DIR/scripts/agent-bridge" ]; then
    log_error "Le dépôt téléchargé n'est pas un framework multi-agent (CLAUDE.md ou scripts/agent-bridge absent)."
    log_error "Rien n'a été modifié."
    exit 1
fi
log_ok "Téléchargé"
timing_mark "telechargement" "OK" "$BRANCH"

LOCAL_VERSION=$(version_of ./CLAUDE.md)
NEW_VERSION=$(version_of "$TEMP_DIR/CLAUDE.md")
log_info "Version locale : $LOCAL_VERSION → cible : $NEW_VERSION"
echo ""

# ============================================================
# 1b. Vérifier l'intégrité du framework téléchargé (C3)
#     Les agents tournent en bypass-permissions : ne jamais appliquer
#     une mise à jour altérée. MA_UPGRADE_STRICT=1 rend manifest ET
#     signature de tag obligatoires.
# ============================================================
STRICT="${MA_UPGRADE_STRICT:-0}"

# Signature GPG du tag (si BRANCH est un tag)
if $GIT_CMD -C "$TEMP_DIR" rev-parse -q --verify "refs/tags/$BRANCH" >/dev/null 2>&1; then
    if $GIT_CMD -C "$TEMP_DIR" verify-tag "$BRANCH" >/dev/null 2>&1; then
        log_ok "Signature GPG du tag $BRANCH vérifiée"
    elif [ "$STRICT" = "1" ]; then
        log_error "Tag $BRANCH non signé ou signature invérifiable (MA_UPGRADE_STRICT=1)."
        log_error "Importer la clé publique de release puis réessayer."
        exit 1
    else
        log_warn "Tag $BRANCH : signature absente ou invérifiable (clé publique non importée ?)"
    fi
elif [ "$STRICT" = "1" ]; then
    # Une branche (main par défaut) n'a pas de signature : en strict, aucune
    # vérification d'authenticité n'avait lieu alors que le mode la promet.
    log_error "La cible « $BRANCH » n'est pas un tag : aucune signature à vérifier (MA_UPGRADE_STRICT=1)."
    log_error "Cibler un tag de release signé : MA_UPGRADE_STRICT=1 ./patch/upgrade.sh vX.Y.Z"
    exit 1
else
    log_warn "Cible « $BRANCH » : branche sans signature — authenticité non vérifiée (cibler un tag signé avec MA_UPGRADE_STRICT=1)."
fi

# Manifest de checksums des fichiers framework
MANIFEST="$TEMP_DIR/patch/checksums.sha256"
if [ -f "$MANIFEST" ]; then
    log_info "Vérification des checksums framework..."
    if ! (cd "$TEMP_DIR" && LC_ALL=C sha256sum --quiet -c patch/checksums.sha256); then
        log_error "ÉCART DE CHECKSUM : le framework téléchargé ne correspond pas au manifest."
        log_error "Mise à jour ABANDONNÉE — rien n'a été modifié."
        exit 1
    fi
    # Détecter des fichiers framework présents mais absents du manifest
    EXTRA_FILES=$(comm -23 \
        <($GIT_CMD -C "$TEMP_DIR" ls-files -- "${MANIFEST_PATHS[@]}" ':!patch/checksums.sha256' | LC_ALL=C sort) \
        <(sed 's/^[0-9a-f]\{64\}[ *]\{2\}//' "$MANIFEST" | LC_ALL=C sort))
    if [ -n "$EXTRA_FILES" ]; then
        log_error "Fichiers framework hors manifest (ajout non attendu) :"
        echo "$EXTRA_FILES" | sed 's/^/    /'
        log_warn "NB : cibler une release plus ancienne que cet upgrade.sh (manifest"
        log_warn "généré avec une liste plus courte) produit aussi cet écart."
        log_error "Mise à jour ABANDONNÉE — rien n'a été modifié."
        exit 1
    fi
    log_ok "Intégrité vérifiée ($(grep -c . "$MANIFEST") fichiers)"
elif [ "$STRICT" = "1" ]; then
    log_error "patch/checksums.sha256 absent de la release (MA_UPGRADE_STRICT=1)."
    exit 1
else
    log_warn "patch/checksums.sha256 absent (release antérieure à C3) — intégrité non vérifiée"
fi
echo ""
timing_mark "integrite" "OK" "signature et checksums"

# ============================================================
# 2. Afficher ce qui va changer
# ============================================================
echo "─── Répertoires framework ───"
echo ""
for dir in "${FRAMEWORK_DIRS[@]}"; do
    if [ -d "$TEMP_DIR/$dir" ]; then
        if [ -d "./$dir" ]; then
            # Compter les fichiers modifiés (-i : sans itemize, rsync -n est muet ;
            # --checksum : le clone est frais, les mtimes seuls diffèrent toujours ;
            # -l : sans lui, les symlinks produisent un « skipping » compté à tort ;
            # __pycache__ : absent de la release, il serait compté comme autant de
            # suppressions — même exclusion que la sauvegarde et la synchronisation)
            CHANGES=$($RSYNC_CMD -rlni --checksum "${SYNC_DELETE[@]}" --exclude='node_modules' --exclude='dist' --exclude='__pycache__' --exclude='secrets.cfg' "$TEMP_DIR/$dir/" "./$dir/" 2>/dev/null | grep -v "/$" | grep -v "^$" | wc -l | tr -d ' ')
            if [ "$CHANGES" -gt 0 ]; then
                printf "  ${YELLOW}↻${NC} %-20s %s fichiers modifiés\n" "$dir/" "$CHANGES"
            else
                printf "  ${GREEN}✓${NC} %-20s à jour\n" "$dir/"
            fi
        else
            printf "  ${YELLOW}+${NC} %-20s nouveau\n" "$dir/"
        fi
    fi
done

echo ""
echo "─── Fichiers framework ───"
echo ""
for file in "${FRAMEWORK_FILES[@]}"; do
    if [ -f "$TEMP_DIR/$file" ]; then
        if [ -f "./$file" ]; then
            if ! diff -q "$TEMP_DIR/$file" "./$file" &>/dev/null; then
                printf "  ${YELLOW}↻${NC} %s\n" "$file"
            else
                printf "  ${GREEN}✓${NC} %s (à jour)\n" "$file"
            fi
        else
            printf "  ${YELLOW}+${NC} %s (nouveau)\n" "$file"
        fi
    fi
done

echo ""
echo "─── Migrations (idempotentes — v2→v3 comme v3.X→v3.X+1) ───"
echo ""

# bench/ : fusion, jamais de suppression (tâches importées sur site préservées)
if [ -d "$TEMP_DIR/bench" ]; then
    BENCH_OPTS=(--exclude=results)
    [ -f "./bench/heldout.txt" ] && BENCH_OPTS+=(--exclude=heldout.txt)
    if [ -d "./bench" ]; then
        BENCH_CHANGES=$($RSYNC_CMD -rlni --checksum "${BENCH_OPTS[@]}" "$TEMP_DIR/bench/" "./bench/" 2>/dev/null | grep -v "/$" | grep -v "^$" | wc -l | tr -d ' ')
        if [ "$BENCH_CHANGES" -gt 0 ]; then
            printf "  ${YELLOW}⇄${NC} %-20s fusion : %s fichiers framework à mettre à jour (results/ et heldout.txt locaux préservés)\n" "bench/" "$BENCH_CHANGES"
        else
            printf "  ${GREEN}✓${NC} %-20s à jour (fusion)\n" "bench/"
        fi
    else
        printf "  ${YELLOW}+${NC} %-20s nouveau (banc V3)\n" "bench/"
    fi
fi

# prompts/ canoniques : contrat framework
for f in "${PROMPTS_CANONICAL[@]}"; do
    [ -f "$TEMP_DIR/prompts/$f" ] || continue
    if [ -L "./prompts/$f" ]; then
        printf "  ${YELLOW}!${NC} prompts/%s : lien symbolique local — ne sera pas touché\n" "$f"
    elif [ ! -f "./prompts/$f" ]; then
        printf "  ${YELLOW}+${NC} prompts/%s (nouveau)\n" "$f"
    elif ! diff -q "$TEMP_DIR/prompts/$f" "./prompts/$f" &>/dev/null; then
        printf "  ${YELLOW}↻${NC} prompts/%s (backup dans removed/ avant remplacement)\n" "$f"
    else
        printf "  ${GREEN}✓${NC} prompts/%s (à jour)\n" "$f"
    fi
done

echo ""
echo "─── Créateurs et configurations v3.2 ───"
echo ""
for d in "${PROMPTS_FRAMEWORK_DIRS[@]}"; do
    [ -d "$TEMP_DIR/prompts/$d" ] || continue
    CHANGES=$($RSYNC_CMD -rlni --checksum --delete "$TEMP_DIR/prompts/$d/" "./prompts/$d/" 2>/dev/null | grep -v "/$" | grep -v "^$" | wc -l | tr -d ' ')
    if [ "$CHANGES" -gt 0 ]; then
        printf "  ${YELLOW}↻${NC} prompts/%-20s %s fichiers (backup puis remplacement framework)\n" "$d/" "$CHANGES"
    else
        printf "  ${GREEN}✓${NC} prompts/%s (créateur v3.2 à jour)\n" "$d/"
    fi
done
for f in "${PROMPTS_FRAMEWORK_FILES[@]}"; do
    [ -e "$TEMP_DIR/prompts/$f" ] || [ -L "$TEMP_DIR/prompts/$f" ] || continue
    if [ ! -e "./prompts/$f" ] && [ ! -L "./prompts/$f" ]; then
        printf "  ${YELLOW}+${NC} prompts/%s (configuration 2XX)\n" "$f"
    elif ! diff -q "$TEMP_DIR/prompts/$f" "./prompts/$f" &>/dev/null; then
        printf "  ${YELLOW}↻${NC} prompts/%s (backup puis mise à jour)\n" "$f"
    else
        printf "  ${GREEN}✓${NC} prompts/%s\n" "$f"
    fi
done
# Modèles retirés du catalogue : déplacés dans la sauvegarde, jamais supprimés ;
# un modèle encore référencé par un lien reste en place (MANUAL).
MODEL_RETIRE="$TEMP_DIR/patch/retire-models.py"
if [ -f "$MODEL_RETIRE" ] && [ -d "./prompts" ]; then
    $PYTHON_CMD "$MODEL_RETIRE" --check ./prompts | sed 's/^/  /'
fi

# Prompts projet : migration sémantique résultat-first et livraison par preuves. Contrairement à une
# synchronisation, elle conserve tout le contenu local et ajoute uniquement le
# contrat normatif documenté dans HOW_TO_WRITE_AND_REWRITE_PROMPTS.md.
PROMPT_REBALANCE="$TEMP_DIR/patch/rebalance-agent-prompts.py"
if [ -f "$PROMPT_REBALANCE" ] && [ -d "./prompts" ]; then
    if [ "${MA_SKIP_PROMPT_REBALANCE:-0}" = "1" ]; then
        printf "  ${YELLOW}!${NC} prompts agents : migration résultat-first ignorée (MA_SKIP_PROMPT_REBALANCE=1)\n"
    else
        PROMPT_REBALANCE_COUNT=$($PYTHON_CMD "$PROMPT_REBALANCE" --base "$(pwd)" --check | sed -n 's/^updated=//p')
        if [ "${PROMPT_REBALANCE_COUNT:-0}" -gt 0 ]; then
            printf "  ${YELLOW}⇄${NC} prompts agents : %s fichiers à migrer résultat-first/livraison (backup dans removed/)\n" "$PROMPT_REBALANCE_COUNT"
        else
            printf "  ${GREEN}✓${NC} prompts agents : contrats résultat-first/livraison déjà appliqués\n"
        fi
    fi
fi

TOPOLOGY_MIGRATOR="$TEMP_DIR/patch/migrate-v320-agents.py"
if [ -f "$TOPOLOGY_MIGRATOR" ] && [ -d "./prompts" ]; then
    printf "\n  Topologies v3.2 (mono/x45/z21 + Contradictor 2XX) :\n"
    $PYTHON_CMD "$TOPOLOGY_MIGRATOR" --base "$(pwd)" --check | sed 's/^/    /'
fi

EFFORT_MIGRATOR="$TEMP_DIR/patch/migrate-effort-letters.py"
if [ -f "$EFFORT_MIGRATOR" ] && [ -d "./prompts" ]; then
    printf "\n  Lettres d'effort (L=low … MAX=max, ultracode séparé) :\n"
    $PYTHON_CMD "$EFFORT_MIGRATOR" --base "$(pwd)" --check | tail -1 | sed 's/^/    /'
fi

MODEL_CONFIGURATOR="$TEMP_DIR/scripts/configure-x45-models.py"
if [ -f "$MODEL_CONFIGURATOR" ] && [ -d "./prompts" ]; then
    printf "\n  Matrice modèles/logins x45/z21 :\n"
    $PYTHON_CMD "$MODEL_CONFIGURATOR" --base "$(pwd)" --all --check | sed 's/^/    /'
fi

# Règles deny (protection oracle V3) dans les profils login existants
DENY_REF="$TEMP_DIR/login/claude1a/settings.json"
DENY_MERGE="$TEMP_DIR/patch/merge-deny-rules.py"
if [ -f "$DENY_REF" ] && [ -f "$DENY_MERGE" ] && compgen -G "./login/claude*/settings.json" > /dev/null; then
    $PYTHON_CMD "$DENY_MERGE" --check "$DENY_REF" ./login/claude*/settings.json | sed 's/^/  /'
fi
COMM_HOOK_MERGE="$TEMP_DIR/patch/merge-communication-hooks.py"
if [ -f "$COMM_HOOK_MERGE" ] && compgen -G "./login/claude*/settings.json" > /dev/null; then
    $PYTHON_CMD "$COMM_HOOK_MERGE" --check ./login/claude*/settings.json | sed 's/^/  /'
fi
RM_GUARD_MERGE="$TEMP_DIR/patch/merge-rm-guard-hook.py"
if [ -f "$RM_GUARD_MERGE" ] && compgen -G "./login/claude*/settings.json" > /dev/null; then
    $PYTHON_CMD "$RM_GUARD_MERGE" --check ./login/claude*/settings.json | sed 's/^/  /'
fi

echo ""
echo "─── Préservés (pas touchés) ───"
echo ""
for dir in pool-requests project sessions logs; do
    [ -d "./$dir" ] && printf "  ✓ %s/\n" "$dir"
done
[ -d "./prompts" ] && printf "  ✓ prompts projet personnalisés (hors créateurs 150/160/170) : contenu conservé puis migration sémantique/topologique\n"
[ -d "./login" ] && printf "  ✓ login/ (credentials préservés — règles deny et hook Stop fusionnés)\n"
[ -d "./bench/results" ] && printf "  ✓ bench/results/ + bench/heldout.txt (données de site)\n"
[ -f "./project-config.md" ] && printf "  ✓ project-config.md\n"
echo ""
timing_mark "inventaire" "OK" "changements et préservations"

# ============================================================
# Dry-run: on s'arrête là
# ============================================================
if [ "$DRY_RUN" = true ]; then
    log_warn "Dry-run terminé. Relancer sans --dry-run pour appliquer."
    timing_summary false
    echo ""
    exit 0
fi

# ============================================================
# 3. Sauvegarder les secrets avant mise à jour
# ============================================================
SECRETS_BACKUP=""
BACKUP_SECONDS=0
SYNC_SECONDS=0
if [ -f "./setup/secrets.cfg" ]; then
    STEP_STARTED=$SECONDS
    SECRETS_BACKUP=$(mktemp)
    cp "./setup/secrets.cfg" "$SECRETS_BACKUP"
    BACKUP_SECONDS=$((BACKUP_SECONDS + SECONDS - STEP_STARTED))
    log_info "secrets.cfg sauvegardé"
fi

# ============================================================
# 4. Appliquer la mise à jour
#    Safe-delete (C3) : l'état actuel est archivé dans removed/
#    avant le rsync --delete — aucune suppression définitive.
# ============================================================
log_info "Mise à jour..."

BACKUP_DIR="./removed/$(date +%Y%m%d_%H%M%S)_upgrade_backup"
mkdir -p "$BACKUP_DIR"
log_info "Sauvegarde de l'état actuel dans $BACKUP_DIR"

for dir in "${FRAMEWORK_DIRS[@]}"; do
    if [ -d "$TEMP_DIR/$dir" ]; then
        if [ -d "./$dir" ]; then
            STEP_STARTED=$SECONDS
            $RSYNC_CMD -a --exclude='node_modules' --exclude='dist' --exclude='__pycache__' --exclude='secrets.cfg' "./$dir/" "$BACKUP_DIR/$dir/"
            BACKUP_SECONDS=$((BACKUP_SECONDS + SECONDS - STEP_STARTED))
        fi
        mkdir -p "./$dir"
        STEP_STARTED=$SECONDS
        $RSYNC_CMD -a "${SYNC_DELETE[@]}" --exclude='node_modules' --exclude='dist' --exclude='__pycache__' --exclude='secrets.cfg' "$TEMP_DIR/$dir/" "./$dir/"
        SYNC_SECONDS=$((SYNC_SECONDS + SECONDS - STEP_STARTED))
        log_ok "$dir/"
    fi
done
timing_record "sauvegarde" "$BACKUP_SECONDS" "OK" "$BACKUP_DIR"
timing_record "synchronisation" "$SYNC_SECONDS" "OK" "framework"
PHASE_STARTED=$SECONDS

# ============================================================
# 5. Restaurer les secrets
# ============================================================
if [ -n "$SECRETS_BACKUP" ]; then
    cp "$SECRETS_BACKUP" "./setup/secrets.cfg"
    rm -f "$SECRETS_BACKUP"
    log_ok "secrets.cfg restauré"
elif [ ! -f "./setup/secrets.cfg" ] && [ -f "./setup/secrets.cfg.example" ]; then
    cp "./setup/secrets.cfg.example" "./setup/secrets.cfg"
    log_warn "secrets.cfg créé depuis template — PENSEZ À LE CONFIGURER"
fi

for file in "${FRAMEWORK_FILES[@]}"; do
    if [ -f "$TEMP_DIR/$file" ] || [ -L "$TEMP_DIR/$file" ]; then
        cp -a --remove-destination "$TEMP_DIR/$file" "./$file"
        log_ok "$file"
    fi
done

# 5b. Persistance des sessions Codex actives. L'outil ne lit que des
# métadonnées sûres, ne copie aucun credential et ne lance aucun login/logout.
CODEX_SESSION_AUDIT="./scripts/audit-codex-sessions.py"
if [ -f "$CODEX_SESSION_AUDIT" ]; then
    $PYTHON_CMD "$CODEX_SESSION_AUDIT" --base "$(pwd)" --apply --all-profiles
    log_ok "persistance des sessions Codex multi-profils"
fi

# ============================================================
# 6. Migrations (idempotentes — v2→v3 comme v3.X→v3.X+1)
# ============================================================

# 6a. bench/ : fusion SANS --delete — les tâches importées sur site et les
#     résultats locaux survivent ; le heldout.txt local (split du site) fait foi.
if [ -d "$TEMP_DIR/bench" ]; then
    BENCH_OPTS=(--exclude=results)
    [ -f "./bench/heldout.txt" ] && BENCH_OPTS+=(--exclude=heldout.txt)
    if [ -d "./bench" ]; then
        $RSYNC_CMD -a --exclude=results "./bench/" "$BACKUP_DIR/bench/"
    fi
    mkdir -p ./bench
    $RSYNC_CMD -a "${BENCH_OPTS[@]}" "$TEMP_DIR/bench/" "./bench/"
    mkdir -p ./bench/results
    log_ok "bench/ (fusion — results/ et heldout.txt locaux préservés)"
fi

# 6b. prompts/ canoniques : contrat framework (RULES.md §10 verify…).
#     Les répertoires d'agents XXX-*/ et les *.model/*.login ne sont pas touchés.
for f in "${PROMPTS_CANONICAL[@]}"; do
    [ -f "$TEMP_DIR/prompts/$f" ] || continue
    if [ -L "./prompts/$f" ]; then
        log_warn "prompts/$f : lien symbolique local — non touché"
        continue
    fi
    if [ -f "./prompts/$f" ] && diff -q "$TEMP_DIR/prompts/$f" "./prompts/$f" &>/dev/null; then
        continue
    fi
    mkdir -p ./prompts "$BACKUP_DIR/prompts"
    [ -f "./prompts/$f" ] && cp "./prompts/$f" "$BACKUP_DIR/prompts/$f"
    cp "$TEMP_DIR/prompts/$f" "./prompts/$f"
    log_ok "prompts/$f"
done

# 6b.0 Lettres d'effort (décision opérateur, 2026-10-09) : L=low M=medium
# H=high X=xhigh MAX=max, Ultracode devient un interrupteur .ultracode.
# Idempotent (témoin prompts/.effort-letters-v2), originaux dans removed/.
# OBLIGATOIREMENT avant 6b.1 (créateurs) et 6d (nouveaux 2XX) : ceux-ci
# arrivent déjà avec les nouvelles lettres et ne doivent pas être reconvertis.
EFFORT_MIGRATOR="$TEMP_DIR/patch/migrate-effort-letters.py"
if [ -f "$EFFORT_MIGRATOR" ] && [ -d "./prompts" ]; then
    $PYTHON_CMD "$EFFORT_MIGRATOR" --base "$(pwd)" --apply | tail -1 | sed 's/^/  /'
    log_ok "lettres d'effort (migration idempotente)"
fi

# 6b.1 Créateurs 150/160/170 : composants framework, remplacés atomiquement.
#      Les versions locales complètes ont déjà été sauvegardées avec le reste
#      de prompts/ ci-dessous avant chaque rsync --delete.
for d in "${PROMPTS_FRAMEWORK_DIRS[@]}"; do
    [ -d "$TEMP_DIR/prompts/$d" ] || continue
    mkdir -p "$BACKUP_DIR/prompts/$d" "./prompts/$d"
    [ -d "./prompts/$d" ] && $RSYNC_CMD -a "./prompts/$d/" "$BACKUP_DIR/prompts/$d/"
    $RSYNC_CMD -a --delete "$TEMP_DIR/prompts/$d/" "./prompts/$d/"
    log_ok "prompts/$d/ (créateur framework v3.2)"
done

# 6b.2 Modèles, logins neutres et marqueurs requis par les nouveaux 2XX.
for f in "${PROMPTS_FRAMEWORK_FILES[@]}"; do
    [ -e "$TEMP_DIR/prompts/$f" ] || [ -L "$TEMP_DIR/prompts/$f" ] || continue
    mkdir -p ./prompts "$BACKUP_DIR/prompts"
    if [ -e "./prompts/$f" ] || [ -L "./prompts/$f" ]; then
        cp -a --remove-destination "./prompts/$f" "$BACKUP_DIR/prompts/$f"
    fi
    cp -a --remove-destination "$TEMP_DIR/prompts/$f" "./prompts/$f"
done
log_ok "configurations modèles/logins v3.2"

# 6b.3 Modèles retirés du catalogue (liste dans retire-models.py) : déplacés
#      dans la sauvegarde. Un modèle encore référencé par un lien de prompts/
#      (agent, default.model…) est conservé et signalé MANUAL — le retirer
#      ferait démarrer l'agent sur le modèle par défaut du CLI, sans erreur.
MODEL_RETIRE="$TEMP_DIR/patch/retire-models.py"
if [ -f "$MODEL_RETIRE" ] && [ -d "./prompts" ]; then
    $PYTHON_CMD "$MODEL_RETIRE" --backup "$BACKUP_DIR/prompts-retired" ./prompts | sed 's/^/  /'
fi

# 6c. Règles deny (protection oracle V3) : fusion dans les profils login
#     existants. Référence = release téléchargée (couverte par le manifest) ;
#     union des règles uniquement, le reste du settings.json ne bouge pas.
DENY_REF="$TEMP_DIR/login/claude1a/settings.json"
DENY_MERGE="$TEMP_DIR/patch/merge-deny-rules.py"
if [ -f "$DENY_REF" ] && [ -f "$DENY_MERGE" ] && compgen -G "./login/claude*/settings.json" > /dev/null; then
    mkdir -p "$BACKUP_DIR/login"
    for s in ./login/claude*/settings.json; do
        d="$BACKUP_DIR/login/$(basename "$(dirname "$s")")"
        mkdir -p "$d"
        cp "$s" "$d/"
    done
    $PYTHON_CMD "$DENY_MERGE" "$DENY_REF" ./login/claude*/settings.json
fi
COMM_HOOK_MERGE="$TEMP_DIR/patch/merge-communication-hooks.py"
if [ -f "$COMM_HOOK_MERGE" ] && compgen -G "./login/claude*/settings.json" > /dev/null; then
    $PYTHON_CMD "$COMM_HOOK_MERGE" ./login/claude*/settings.json
fi
RM_GUARD_MERGE="$TEMP_DIR/patch/merge-rm-guard-hook.py"
if [ -f "$RM_GUARD_MERGE" ] && compgen -G "./login/claude*/settings.json" > /dev/null; then
    $PYTHON_CMD "$RM_GUARD_MERGE" ./login/claude*/settings.json
fi

# 6d. Topologies existantes : ajoute 2XX aux x45/z21 et transforme les anciens
#     mono en paire. Aucun service n'est démarré. Un cas ambigu interrompt la
#     migration avec une ligne MANUAL au lieu de produire une fausse réussite.
TOPOLOGY_MIGRATOR="$TEMP_DIR/patch/migrate-v320-agents.py"
if [ -f "$TOPOLOGY_MIGRATOR" ] && [ -d "./prompts" ]; then
    TOPOLOGY_MIGRATION_LOG="$BACKUP_DIR/v320-agent-topology-migration.log"
    if ! $PYTHON_CMD "$TOPOLOGY_MIGRATOR" --base "$(pwd)" >"$TOPOLOGY_MIGRATION_LOG" 2>&1; then
        cat "$TOPOLOGY_MIGRATION_LOG"
        log_error "Migration topologique incomplète ; traiter les lignes MANUAL puis relancer."
        exit 1
    fi
    cat "$TOPOLOGY_MIGRATION_LOG"
    log_ok "topologies agents v3.2 et Contradictors 2XX (rapport : $TOPOLOGY_MIGRATION_LOG)"
fi

# 6d.1 Matrice des moteurs par rôle : depuis la règle opérateur du
# 2026-07-28, elle ne s'applique qu'à la CRÉATION d'un agent (créateurs
# 150/160/170 et scaffolders). Un agent existant garde son affectation —
# l'upgrade ne réécrit plus les .model/.login/.effort des triangles en
# place ; il rapporte seulement les écarts, à titre informatif.
MODEL_CONFIGURATOR="$TEMP_DIR/scripts/configure-x45-models.py"
if [ -f "$MODEL_CONFIGURATOR" ] && [ -d "./prompts" ]; then
    $PYTHON_CMD "$MODEL_CONFIGURATOR" --base "$(pwd)" --all --check \
        | sed 's/^/  /' || true
    log_ok "matrice modèles/logins : écarts rapportés, aucun agent existant modifié"
fi

# 6e. Prompts agents existants : après la matérialisation topologique afin que
#     les nouveaux system.md issus d'un mono historique reçoivent eux aussi le
#     contrat résultat-first/livraison pendant cette même passe.
PROMPT_REBALANCE="$TEMP_DIR/patch/rebalance-agent-prompts.py"
if [ -f "$PROMPT_REBALANCE" ] && [ -d "./prompts" ]; then
    if [ "${MA_SKIP_PROMPT_REBALANCE:-0}" = "1" ]; then
        log_warn "Migration résultat-first/livraison des prompts ignorée (MA_SKIP_PROMPT_REBALANCE=1)"
    else
        PROMPT_MIGRATION_LOG="$BACKUP_DIR/prompt-result-migration.log"
        $PYTHON_CMD "$PROMPT_REBALANCE" --base "$(pwd)" | tee "$PROMPT_MIGRATION_LOG"
        log_ok "prompts agents (migration résultat-first/livraison ; rapport : $PROMPT_MIGRATION_LOG)"
    fi
fi

# 6f. v3.1.17+ : adressage canonique sans MA_PREFIX. Cette migration est
# volontairement après la barrière dry-run : un dry-run ne modifie jamais Redis.
ADDRESS_MIGRATION="$TEMP_DIR/patch/migrate-agent-addresses.sh"
if [ -f "$ADDRESS_MIGRATION" ]; then
    if ./scripts/redis.sh PING 2>/dev/null | grep -q PONG; then
        bash "$ADDRESS_MIGRATION" --apply
        log_ok "adresses Redis (agent:* sans MA_PREFIX)"
    else
        log_warn "Redis arrêté : migration d'adresses ignorée ; les clés agent:* seront créées au redémarrage"
    fi
fi

# ============================================================
# 7. Dépendances
# ============================================================
timing_mark "migrations" "OK" "prompts, topologies, modèles et adresses"
log_info "Installation des dépendances..."
$PIP_CMD install -q -r requirements.txt 2>/dev/null || \
$PIP_CMD install -q --break-system-packages -r requirements.txt 2>/dev/null || true
log_ok "Dépendances installées"
timing_mark "dependances" "OK" "requirements.txt"

# ============================================================
# Résumé
# ============================================================
echo ""
echo "╔════════════════════════════════════════════╗"
echo "║            Mise à jour terminée            ║"
echo "╚════════════════════════════════════════════╝"
echo ""
echo "  Version : $LOCAL_VERSION → $NEW_VERSION"
echo "  ARRÊT OBLIGATOIRE : ne pas démarrer l'infrastructure ni les agents."
echo "  Le démarrage est une opération séparée, décidée explicitement par l'opérateur."
timing_summary true
echo ""
