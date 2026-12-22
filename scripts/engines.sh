#!/bin/bash
# engines.sh — Couche « moteur CLI » : source unique de vérité côté shell.
#
# Le framework ne parle pas à une API : il pilote un CLI agentique interactif
# dans tmux (send-keys / capture-pane). Historiquement ce CLI était toujours
# `claude`. Cette couche généralise la notion : un agent porte désormais trois
# dimensions résolues par resolve_config() —
#
#   .login  → profil d'authentification (répertoire dans login/)
#   .model  → identifiant de modèle       (ex. claude-opus-4-8, gpt-5.6-sol)
#   moteur  → déduit du préfixe du modèle (claude-* | gpt-*)
#
# L'équivalent Python est scripts/agent-bridge/engines.py (marqueurs UI, noms
# de process). Toute évolution se fait dans CES DEUX fichiers uniquement.
#
# Usage: source "$SCRIPT_DIR/engines.sh"

# Moteurs supportés
ENGINES=(claude codex)

# Moteur par défaut lorsqu'aucun modèle n'est imposé.
ENGINE_DEFAULT="claude"

# ── Validation ──

engine_is_valid() {
    local cli="$1"
    local e
    for e in "${ENGINES[@]}"; do
        [[ "$cli" == "$e" ]] && return 0
    done
    return 1
}

# Préfixe attendu de l'identifiant de modèle, par moteur.
# Garde-fou : empêche d'envoyer `/model gpt-5.6-sol` à Claude Code (échec
# silencieux dans le TUI : le modèle reste celui par défaut, sans erreur).
engine_model_prefix() {
    case "$1" in
        claude) printf 'claude-' ;;
        codex)  printf 'gpt-' ;;
    esac
}

engine_model_is_compatible() {
    local cli="$1" model="$2"
    [ -z "$model" ] && return 0          # pas de modèle imposé → CLI par défaut
    local prefix
    prefix=$(engine_model_prefix "$cli")
    [ -z "$prefix" ] && return 1
    [[ "$model" == "$prefix"* ]]
}

# ── Variables d'environnement d'authentification ──
# claude : CLAUDE_CONFIG_DIR   [Documenté: README.md + scripts/agent.sh]
# codex  : CODEX_HOME          [Documenté: developers.openai.com/codex/cli/reference]
engine_config_env() {
    case "$1" in
        claude) printf 'CLAUDE_CONFIG_DIR' ;;
        codex)  printf 'CODEX_HOME' ;;
    esac
}

# ── Drapeau « pas de confirmation humaine » ──
# claude : --dangerously-skip-permissions            [Documenté: README.md]
# codex  : --dangerously-bypass-approvals-and-sandbox
#          [Vérifié: codex-cli 0.144.1 — `codex --help`. Il n'existe PAS
#           d'alias --yolo dans cette version.]
# ⚠ MÊME exigence d'isolation que le README pour les deux moteurs.
engine_bypass_flag() {
    case "$1" in
        claude) printf -- '--dangerously-skip-permissions' ;;
        codex)  printf -- '--dangerously-bypass-approvals-and-sandbox' ;;
    esac
}

# ── Sélection du modèle ──
# claude : pas d'option de lancement fiable → slash-command `/model X` envoyée
#          au TUI après démarrage (comportement historique, conservé tel quel).
# codex  : option de lancement `--model X` (alias -m)
#          [Documenté: developers.openai.com/codex/models]
#          → on la privilégie : pas de danse send-keys, pas de menu à confirmer.
engine_model_via_slash() {
    return 0
}

# The model is the only user-facing engine selector. Login files keep naming a
# stable account slot (login1a..4b); each engine uses the matching
# CODEX_HOME (codex1a..4b), so agent prompts and memory never move.
engine_for_model() {
    case "$1" in
        gpt-*) printf 'codex\n' ;;
        *)     printf 'claude\n' ;;
    esac
}

engine_effective_profile() {
    local cli="$1" profile="$2" slot
    [ -z "$profile" ] && return 0
    slot="${profile#login}"; slot="${slot#claude}"; slot="${slot#codex}"
    printf '%s%s\n' "$cli" "$slot"
}

# ── Effort de raisonnement ──
# L'effort se règle PAR LA COMMANDE DU CLI, pas par une option de lancement :
# l'opérateur doit pouvoir le changer en cours d'exécution (dashboard).
# Cinq niveaux, lettres = noms réels des CLI (décision opérateur, 2026-10-09) :
#     L → low | M → medium | H → high | X → xhigh | MAX → max
# Ultracode n'est PAS un niveau : interrupteur séparé (engine_apply_ultracode),
# Claude uniquement. Ultra (codex) n'est jamais proposé.
# [Relevé: Claude Code 2.1.295 sur mx3, 2026-10-09 — « Set effort level to
#  low|medium|high|xhigh|max » ; codex-cli 0.160.1 — « Model changed to
#  <model> low|medium|high|xhigh|max »]
# Avant 2026-10-09 : L=medium M=high H=xhigh X=max U=ultracode — les fichiers
# existants sont convertis par patch/migrate-effort-letters.py.
#
# AUTO → « /effort auto » : le CLI reprend son niveau par défaut (claude
# uniquement ; codex n'a pas de niveau automatique, voir
# engine_codex_effort_row). Confirmation différente des niveaux :
# engine_effort_confirmation.
# [Relevé: Claude Code 2.1.337, TUI réel, 2026-12-06 — « /effort auto » →
#  « Effort level set to auto », footer « ◐ medium » sur claude-opus-5-5 ;
#  le CLI annonce aussi « · Ultracode off » si Ultracode était actif, comme
#  pour « Set effort level to <niveau> »]
engine_effort_level() {
    case "$2" in
        AUTO) printf 'auto' ;;
        L) printf 'low' ;;
        M) printf 'medium' ;;
        H) printf 'high' ;;
        X) printf 'xhigh' ;;
        MAX) printf 'max' ;;
    esac
}

# Ligne de confirmation de « /effort <niveau> » dans le pane claude.
engine_effort_confirmation() {
    case "$1" in
        auto) printf 'Effort level set to auto' ;;
        *) printf 'Set effort level to %s' "$1" ;;
    esac
}

# Chiffre du niveau dans le picker codex « Select Reasoning Level »
# [Vérifié: codex-cli 0.144.4 ; confirmé 0.153.3 (capture opérateur mx6,
# 2026-09-04), 0.160.1 (mx3, 2026-10-09) et 0.170.0 (mx9, 2026-11-18, écran
# « Select Reasoning Level for GPT-6.2-Astra » ; mêmes chiffres pour
# GPT-5.6-Luna, dont la ligne 5 annonce « Max consumes usage limits faster »,
# écran Advanced Reasoning de Luna non relevé) — 1.Low 2.Medium 3.High
# 4.Extra high 5.More reasoning… → Advanced Reasoning 1.Max]
# AUTO (hérité d'un défaut global claude) n'existe pas sous codex : il vaut le
# niveau par défaut du framework, H (high).
#
# Le chiffre est LU dans le pane, par le libellé de la ligne, jamais supposé :
# la liste dépend du MODÈLE.
# [Relevé: codex-cli 0.177.4, Codex jetable codex1a, tmux isolé 110x54, mx9,
#  2026-12-12 — « Select Reasoning Level for GPT-6.3-Astra » : 1.Low
#  2.Medium (default) 3.High 4.Extra high 5.Persistent 6.More reasoning… ;
#  « 5 » → « • Model changed to gpt-6.3-astra persistent ». Même version,
#  GPT-6.2-Astra et GPT-6.2-Sol : 1.Low (default) … 4.Extra high
#  5.More reasoning…, sans Persistent. Avec un chiffre fixe, MAX tapait 5 et
#  laissait un agent GPT-6.3-Astra en « persistent ».]
# « Persistent » n'est pas un niveau du framework : il n'est jamais choisi.
#
# engine_codex_effort_row <pane> <effort(L|M|H|X|MAX|AUTO)> → chiffre de la
# ligne dans le DERNIER écran « Select Reasoning Level » du pane ; code 1 si
# le libellé n'y est pas (rien n'est alors tapé). MAX → ligne
# « More reasoning… », qui ouvre Advanced Reasoning.
# Lecture par chaînes fixes, comme _engine_codex_picker_entries.
engine_codex_effort_row() {
    local label
    case "$2" in
        L) label="Low" ;;
        M) label="Medium" ;;
        H|AUTO) label="High" ;;
        X) label="Extra high" ;;
        MAX) label="More reasoning" ;;
        # Valeur absente ou inconnue : défaut du framework, H (high).
        *) label="High" ;;
    esac
    printf '%s\n' "$1" | awk -v want="$label" '
        index($0, "Select Reasoning Level") { row = ""; inlist = 1; next }
        !inlist { next }
        {
            rest = ""
            if (index($0, "› ") == 1) { rest = substr($0, length("› ") + 1) }
            else if (index($0, "  ") == 1) { rest = substr($0, 3) }
            if (!match(rest, /^[1-9]\. /)) next
            name = substr(rest, 4)
            if (index(name, want) != 1) next
            tail = substr(name, length(want) + 1)
            if (tail == "" || index(tail, "  ") == 1 || index(tail, " (") == 1 \
                || index(tail, "…") == 1 || index(tail, "...") == 1) {
                row = substr(rest, 1, 1)
            }
        }
        END { if (row == "") exit 1; printf "%s", row }'
}

# Chiffre d'un modèle dans le picker codex « Select Model and Effort ».
# - Insensible à la casse : codex-cli ≥ 0.160.1 affiche le nom d'affichage
#   (« 5. GPT-5.6-Sol », « 2. GPT-6-Astra ») et plus l'identifiant configuré.
#   [Relevé: picker /model codex-cli 0.160.1, codex1a sur ma2 et TUI sur mx3,
#   2026-10-07 — sans -i, modèle « introuvable », effort jamais appliqué,
#   agent resté sur « GPT-6.1-Sol default »]
# - Espace ou tiret entre les parties du nom : gpt-6.1-terra s'affiche
#   « 3. GPT-6.1 Terra ». Le nom se termine donc par la colonne de
#   description (2 espaces ou plus), « (current) » ou la fin de ligne — une
#   simple espace ne suffit plus (gpt-6.1 ne doit pas trouver « GPT-6.1 Terra »).
# - Seules les positions 1 à 9 se choisissent au chiffre : un chiffre
#   SÉLECTIONNE ET CONFIRME, « 10 » serait tapé 1 puis 0 et choisirait le
#   modèle 1. engine_apply_model_effort atteint les lignes ≥ 10 aux flèches.
#   [Relevé: picker /model codex-cli 0.170.0, codex1a sur mx81, 2026-11-18 —
#   10 modèles, 8 lignes affichées puis « ↓ » (pane 110x60 comme 110x2000) :
#   GPT-5.6-Terra (9) et GPT-5.6-Luna (10) hors écran à l'ouverture]
# - codex-cli 0.171.0 n'affiche plus de numéro à partir de la ligne 10 :
#   voir _engine_codex_picker_entries.

# Entrées du DERNIER picker « Select Model and Effort » du pane, une par
# ligne : « <n°> <1 si surlignée, 0 sinon> <nom et description> ». Seules
# les lignes entre le titre et l'aide « enter select » sont lues, et le
# numéro seulement en tête d'entrée (« GPT-5.6-Luna » contient « 5. »).
# - codex-cli ≤ 0.170.0 : « › 3. GPT-6.1 Terra », « › 10. GPT-5.6-Luna ».
# - codex-cli 0.171.0 : plus de numéro à partir de la ligne 10, colonne
#   laissée vide — « ›     GPT-5.6-Luna (current)  … » surlignée, six
#   espaces puis le nom sinon. Son numéro vaut celui de l'entrée juste
#   au-dessus + 1 ; 0 (inconnu) si cette entrée manque ou est elle-même
#   inconnue : le modèle est alors « introuvable », jamais deviné.
#   [Relevé: picker /model codex-cli 0.171.0, mx9, 2026-11-22 et 2026-11-23
#    — panes 110x2000 et 110x54, avec et sans écran alternatif ; Luna (10)
#    courante ou non, surlignée ou non ; Enter sur « ›     GPT-5.6-Luna »
#    → « Select Reasoning Level for GPT-5.6-Luna »]
# Lecture par chaînes fixes (index, substr, length) : aucune classe de
# caractères avec « › », aucune répétition {n} (mawk, awk BSD, LC_ALL=C).
_engine_codex_picker_entries() {
    printf '%s\n' "$1" | awk '
        index($0, "Select Model and Effort") { out = ""; inlist = 1; prev = 0; next }
        !inlist { next }
        index($0, "enter select") { inlist = 0; next }
        {
            mark = 0; rest = ""
            if (index($0, "› ") == 1) { mark = 1; rest = substr($0, length("› ") + 1) }
            else if (index($0, "  ") == 1) { rest = substr($0, 3) }
            if (match(rest, /^[0-9]+\. /)) {
                n = substr(rest, 1, RLENGTH - 2) + 0
                label = substr(rest, RLENGTH + 1)
            } else if (substr(rest, 1, 4) == "    " && length(rest) > 4 && substr(rest, 5, 1) != " ") {
                n = prev ? prev + 1 : 0
                label = substr(rest, 5)
            } else { prev = 0; next }
            prev = n
            out = out n " " mark " " label "\n"
        }
        END { printf "%s", out }'
}

# Numéro de l'entrée qui porte <model_id> (« (current) » si vide) parmi des
# lignes de _engine_codex_picker_entries ; code 1 si absente ou inconnue.
_engine_codex_entry_row() {
    local entries="$1" model="$2" pattern row
    if [ -n "$model" ]; then
        case "$model" in *[!A-Za-z0-9._-]*) return 1 ;; esac
        pattern=$(printf '%s' "$model" | sed 's/\./\\./g; s/-/[- ]/g')
        row=$(printf '%s\n' "$entries" | grep -iE "^[0-9]+ [01] ${pattern}( {2,}| \(|$)" \
            | head -1 | cut -d' ' -f1)
    else
        row=$(printf '%s\n' "$entries" | grep -E '^[0-9]+ [01] .*\(current\)' \
            | head -1 | cut -d' ' -f1)
    fi
    case "$row" in ''|0) return 1 ;; esac
    printf '%s' "$row"
}

# engine_codex_model_row <pane> <model_id> → numéro de la ligne VISIBLE qui
# porte le modèle, quel qu'il soit (sinon code 1)
engine_codex_model_row() {
    [ -n "$2" ] || return 1
    _engine_codex_entry_row "$(_engine_codex_picker_entries "$1")" "$2"
}

# engine_codex_model_digit <pane> <model_id> → chiffre 1-9 (sinon code 1)
engine_codex_model_digit() {
    local digit
    digit=$(engine_codex_model_row "$1" "$2") || return 1
    case "$digit" in
        [1-9]) printf '%s' "$digit" ;;
        *) return 1 ;;
    esac
}

# engine_codex_current_row <pane> → numéro de la ligne « (current) » visible.
# Jamais lu dans le nom : sur codex-cli 0.171.0, l'ancienne lecture tirait 5
# de « ›     GPT-5.6-Luna (current) » (« 5.6 ») et un changement d'effort
# seul choisissait alors GPT-6-Astra, sans erreur.
engine_codex_current_row() {
    _engine_codex_entry_row "$(_engine_codex_picker_entries "$1")" ""
}

# engine_codex_picker_cursor <pane> → numéro de la ligne surlignée
# (« › 3. GPT-6.1 Terra (current) », « ›     GPT-5.6-Luna » = 10 en
# 0.171.0). À l'ouverture, le curseur est sur le modèle courant, pas sur la
# ligne 1.
# [Relevé: picker /model codex-cli 0.170.0, mx81 et mx9, 2026-11-18 ;
#  0.171.0, mx9, 2026-11-23]
engine_codex_picker_cursor() {
    local row
    row=$(_engine_codex_picker_entries "$1" | grep -E '^[0-9]+ 1 ' | head -1 | cut -d' ' -f1)
    case "$row" in ''|0) return 1 ;; esac
    printf '%s' "$row"
}

# _engine_codex_cursor_on <pane> <model_id> → code 0 si l'entrée surlignée
# porte <model_id> (« (current) » si vide), vérifié sur son nom.
_engine_codex_cursor_on() {
    _engine_codex_entry_row "$(_engine_codex_picker_entries "$1" | grep -E '^[0-9]+ 1 ')" "$2" >/dev/null
}

# Partie du pane qui suit le DERNIER titre « Select Model and Effort ». Sur
# un agent en marche, le transcript reste affiché au-dessus du picker : un
# message passé (« › 1. Fais… ») ou une liste numérotée (« 2. GPT-6-Astra  … »)
# ne doit jamais être lu comme une ligne du picker — le chiffre tapé
# choisirait un autre modèle.
_engine_codex_picker_view() {
    printf '%s\n' "$1" | awk '/Select Model and Effort/ { buf = "" } { buf = buf $0 "\n" } END { printf "%s", buf }'
}

# Ligne cherchée dans le pane : <model_id>, ou « (current) » si vide.
_engine_codex_find_row() {
    _engine_codex_entry_row "$(_engine_codex_picker_entries "$1")" "$2"
}

# Envoie <Down|Up> au picker et attend que le curseur bouge (1 s au plus).
# Met à jour les variables pane et cursor de l'appelant ; code 1 si le
# curseur n'a pas bougé (bord d'une liste qui ne boucle pas).
_engine_codex_picker_step() {
    local target="$1" key="$2" before="$cursor" j
    tmux send-keys -t "$target" "$key"
    for j in 1 2 3 4 5 6 7 8 9 10; do
        sleep 0.1
        pane=$(_engine_codex_picker_view "$(tmux capture-pane -t "$target" -p 2>/dev/null)")
        cursor=$(engine_codex_picker_cursor "$pane")
        [ "$cursor" != "$before" ] && return 0
    done
    return 1
}

# ── Ultracode (claude uniquement) ──
# Interrupteur de SESSION, indépendant du niveau : /effort <niveau> ne le
# change jamais, et il n'est jamais persisté (repart à off au redémarrage).
# [Relevé: Claude Code 2.1.292-2.1.295 sur mx3, 2026-10-09 — « /effort
#  ultracode on » → « Ultracode on (this session only): … Effort stays <n>. »,
#  footer « · ultracode · », bordure « ultracode » ; « /effort ultracode off »
#  → « Ultracode off. Effort stays <n>. »]
# engine_apply_ultracode <session> <cli> <on|off>
engine_apply_ultracode() {
    local session="$1" cli="$2" state="${3:-off}" target attempt before after marker
    [ "$cli" = "claude" ] || return 0
    case "$state" in on|off) ;; *) return 1 ;; esac
    target="${session}:0.0"
    marker="Ultracode $state"
    for attempt in 1 2 3; do
        before=$(tmux capture-pane -t "$target" -p -S -2000 2>/dev/null | grep -Fc "$marker" || true)
        tmux send-keys -t "$target" C-u; sleep 0.3
        tmux send-keys -t "$target" -l "/effort ultracode $state"
        sleep 0.8; tmux send-keys -t "$target" Enter; sleep 1.5
        after=$(tmux capture-pane -t "$target" -p -S -2000 2>/dev/null | grep -Fc "$marker" || true)
        [ "$after" -gt "$before" ] && return 0
    done
    echo "engine_apply_ultracode: /effort ultracode $state non confirmé ($session)" >&2
    return 1
}

# ── Autocompact (claude uniquement) ──
# « /autocompact auto|<tokens> » : taille de contexte où le CLI résume la
# conversation. Réglage PAR MODÈLE, persisté par le CLI dans le settings.json
# du PROFIL : à renvoyer après chaque /model et à chaque démarrage.
# Valeurs acceptées : celles de engines.AUTOCOMPACT_CHOICES (auto, 100k…1m).
# [Relevé: Claude Code 2.1.337, TUI réel, 2026-12-06 — « /autocompact 200k »
#  → « Auto-compact window for Opus 5.5 set to 200k tokens », « /autocompact
#  auto » → « … set to auto » ; picker fermé sans choix → « Auto-compact
#  window for Opus 5.5 unchanged: auto (400k tokens) »]
# Valeur appliquée sans fichier .autocompact (décision opérateur,
# 2026-12-06). Miroir de engines.AUTOCOMPACT_DEFAULT, verrouillé par test.
engine_autocompact_default() {
    printf '1m'
}

# engine_autocompact_valid <valeur> → code 0 si la valeur est proposée
engine_autocompact_valid() {
    case "$1" in auto|[1-9]00k|1m) return 0 ;; *) return 1 ;; esac
}

# engine_apply_autocompact <session> <cli> <auto|100k…900k|1m>
engine_apply_autocompact() {
    local session="$1" cli="$2" value="${3:-$(engine_autocompact_default)}" target attempt before after
    local marker='Auto-compact window for .* (set to|unchanged)'
    [ "$cli" = "claude" ] || return 0
    if ! engine_autocompact_valid "$value"; then
        echo "engine_apply_autocompact: valeur '$value' refusée ($session)" >&2
        return 1
    fi
    target="${session}:0.0"
    for attempt in 1 2 3; do
        before=$(tmux capture-pane -t "$target" -p -S -2000 2>/dev/null | grep -Ec "$marker" || true)
        tmux send-keys -t "$target" C-u; sleep 0.3
        tmux send-keys -t "$target" -l "/autocompact $value"
        sleep 0.8; tmux send-keys -t "$target" Enter; sleep 1.5
        after=$(tmux capture-pane -t "$target" -p -S -2000 2>/dev/null | grep -Ec "$marker" || true)
        [ "$after" -gt "$before" ] && return 0
    done
    echo "engine_apply_autocompact: /autocompact $value non confirmé ($session)" >&2
    return 1
}

# ── Application modèle + effort via le TUI (démarrage ET en cours de session) ──
# engine_apply_model_effort <session> <cli> <model_id> <effort(L|M|H|X|MAX)>
#
# claude : `/model <id>` (argument direct) puis `/effort <niveau>`.
#          [Vérifié: TUI réel — /effort accepte l'argument, statut « ● high »]
#          rc 1 si /effort n'est pas confirmé OU si le compte refuse le
#          modèle (message sur stderr dans les deux cas).
# codex  : les arguments de /model sont AVALÉS COMME PROMPT (vérifié 0.144.4,
#          le modèle répond poliment et rien ne change) — seul le picker
#          fonctionne : /model ⏎ → chiffre du modèle ⏎ → chiffre du niveau ⏎.
#          Le chiffre du modèle est PARSÉ dans le pane (l'ordre de la liste
#          change entre versions) ; modèle vide → entrée « (current) ».
engine_apply_model_effort() {
    # Défaut = H (high), le même que le dashboard quand aucun fichier .effort
    # n'existe (avant 2026-10-09 la lettre de high était M).
    local session="$1" cli="$2" model="$3" effort="${4:-H}"
    local target="${session}:0.0"
    case "$cli" in
        claude)
            # Refus de /model par le COMPTE : le TUI garde l'ancien modèle et
            # n'affiche qu'une ligne. Sans ce contrôle, l'agent tournerait sur
            # un autre modèle que celui configuré, sans aucune erreur.
            # [Relevé: Claude Code 2.1.334 sur mx9, 2026-12-05 — `/model
            #  claude-mythos-5-2` → « Mythos 5.2 isn't available for your
            #  account yet. Run /model to pick another model. » ; même texte
            #  pour claude-mythos-5-1 (« Mythos 5.1 … »).]
            # Seule cette forme est relevée, donc seule elle est détectée.
            # Comptage avant/après comme pour /effort : une ancienne ligne de
            # refus restée dans le scrollback ne fait pas échouer un /model
            # accepté. Le recomptage a lieu APRÈS l'effort : l'effort est
            # appliqué dans tous les cas, et le refus a plus de temps pour
            # s'afficher. Aucune confirmation n'est exigée pour /model.
            local refused_marker="isn't available for your account yet"
            local refused_before=0 refused_after=0 rc=0
            if [ -n "$model" ]; then
                refused_before=$(tmux capture-pane -t "$target" -p -J -S -2000 2>/dev/null \
                    | grep -Fc "$refused_marker" || true)
                tmux send-keys -t "$target" -l "/model $model"
                sleep 0.5; tmux send-keys -t "$target" Enter; sleep 3
            fi
            local lvl attempt before_count after_count confirm
            lvl=$(engine_effort_level "$cli" "$effort")
            confirm=$(engine_effort_confirmation "$lvl")
            if [ -n "$lvl" ]; then
                rc=1
                # Juste après /model, le re-rendu du TUI peut MANGER la frappe
                # (constaté au démarrage : /effort n'apparaît jamais, sans
                # erreur). Comme le bridge : vérifier l'effet réel — le footer
                # affiche « <niveau> · /effort » quand c'est pris — et
                # réessayer, composer nettoyé (C-u) avant chaque tentative.
                for attempt in 1 2 3; do
                    # Ne jamais valider sur une ANCIENNE confirmation encore
                    # visible dans le scrollback : une frappe avalée serait
                    # déclarée réussie si le niveau avait déjà été utilisé.
                    before_count=$(tmux capture-pane -t "$target" -p -S -2000 2>/dev/null \
                        | grep -Fc "$confirm" || true)
                    tmux send-keys -t "$target" C-u; sleep 0.3
                    tmux send-keys -t "$target" -l "/effort $lvl"
                    sleep 0.8; tmux send-keys -t "$target" Enter; sleep 1.5
                    # Ligne de résultat du TUI : « Set effort level to <lvl> … »
                    # ou « Effort level set to auto » (l'indicateur du footer
                    # n'est pas rendu en permanence).
                    after_count=$(tmux capture-pane -t "$target" -p -S -2000 2>/dev/null \
                        | grep -Fc "$confirm" || true)
                    if [ "$after_count" -gt "$before_count" ]; then
                        rc=0
                        break
                    fi
                done
                [ "$rc" -eq 0 ] || \
                    echo "engine_apply_model_effort: /effort $lvl non confirmé ($session)" >&2
            fi
            if [ -n "$model" ]; then
                refused_after=$(tmux capture-pane -t "$target" -p -J -S -2000 2>/dev/null \
                    | grep -Fc "$refused_marker" || true)
                if [ "${refused_after:-0}" -gt "${refused_before:-0}" ]; then
                    echo "engine_apply_model_effort: /model $model refusé par le CLI (compte sans accès à ce modèle) — l'agent garde son modèle précédent ($session)" >&2
                    rc=1
                fi
            fi
            return "$rc"
            ;;
        codex)
            [ -z "$model" ] && [ -z "$effort" ] && return 0
            tmux send-keys -t "$target" C-u; sleep 0.3
            tmux send-keys -t "$target" -l "/model"
            sleep 0.5; tmux send-keys -t "$target" Enter
            local i pane="" digit=""
            for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
                pane=$(tmux capture-pane -t "$target" -p 2>/dev/null)
                printf '%s' "$pane" | grep -q "Select Model and Effort" && break
                sleep 0.5
            done
            if ! printf '%s' "$pane" | grep -q "Select Model and Effort"; then
                echo "engine_apply_model_effort: picker /model non ouvert ($session)" >&2
                return 1
            fi
            # Nom d'affichage, casse, espace ou tiret : voir
            # engine_codex_model_digit. Modèle vide → ligne « (current) ».
            # Seul le picker est lu, pas le transcript au-dessus.
            local cursor="" prev="" steps=0 key="" row=""
            pane=$(_engine_codex_picker_view "$pane")
            row=$(_engine_codex_find_row "$pane" "$model")
            # La liste défile (8 lignes visibles en 0.170.0, « ↓ » / « ↑ »
            # aux bords) et la fenêtre suit le curseur, posé à l'ouverture sur
            # le modèle courant : GPT-5.6-Terra (9) et GPT-5.6-Luna (10) sont
            # cachées sous un modèle courant du haut, GPT-6.2-Sol (1) au-dessus
            # d'un modèle courant du bas. Ligne non affichée : descendre, puis
            # remonter, jusqu'à la voir. Un sens s'arrête quand le curseur ne
            # progresse plus (retour à l'autre bout : la liste boucle ; ou
            # bord d'une liste qui ne bouclerait pas). Rien n'est validé
            # pendant ce parcours.
            # [Relevé: picker /model codex-cli 0.170.0, mx9, 2026-11-18 —
            #  courant en ligne 3 → lignes 1-8 ; courant en ligne 10 → lignes
            #  3-10 ; Down sur la ligne 10 → ligne 1 (la liste boucle) ; même
            #  défilement et même bouclage en 0.171.0, mx9, 2026-11-23]
            cursor=$(engine_codex_picker_cursor "$pane")
            for key in Down Up; do
                steps=0
                while [ -z "$row" ] && [ -n "$cursor" ] && [ "$steps" -lt 40 ]; do
                    prev="$cursor"
                    _engine_codex_picker_step "$target" "$key" || break
                    row=$(_engine_codex_find_row "$pane" "$model")
                    steps=$((steps + 1))
                    [ -n "$row" ] || [ -z "$cursor" ] && break
                    if [ "$key" = Down ]; then
                        [ "$cursor" -le "$prev" ] && break
                    else
                        [ "$cursor" -ge "$prev" ] && break
                    fi
                done
                [ -n "$row" ] && break
            done
            if [ -z "$row" ]; then
                tmux send-keys -t "$target" Escape
                echo "engine_apply_model_effort: modèle '$model' introuvable dans le picker ($session)" >&2
                return 1
            fi
            if [ "$row" -le 9 ]; then
                # Un chiffre SÉLECTIONNE ET CONFIRME instantanément dans les
                # pickers codex (vérifié 0.144.4), même pour une ligne hors de
                # la fenêtre (vérifié 0.170.0, mx9 : « 2 » avec les lignes 3-10
                # affichées → GPT-6.2-Astra) — un Enter supplémentaire
                # validerait l'entrée surlignée de l'écran suivant.
                digit="$row"
                tmux send-keys -t "$target" -l "$digit"
            else
                # Ligne ≥ 10 : flèches jusqu'à elle, puis Enter seulement si
                # l'entrée surlignée porte le modèle, vérifié sur son nom
                # (0.171.0 n'affiche plus son numéro ; « 1 » choisirait
                # aussitôt la ligne 1).
                # [Relevé: 0.170.0, mx9, 2026-11-18 — « › 10. GPT-5.6-Luna »
                #  puis Enter → « Select Reasoning Level for GPT-5.6-Luna » ;
                #  0.171.0, mx9, 2026-11-23 — même effet sur
                #  « ›     GPT-5.6-Luna »]
                steps=0
                cursor=$(engine_codex_picker_cursor "$pane")
                while [ -n "$cursor" ] && [ "$cursor" != "$row" ] && [ "$steps" -lt 40 ]; do
                    if [ "$cursor" -lt "$row" ]; then
                        _engine_codex_picker_step "$target" Down || break
                    else
                        _engine_codex_picker_step "$target" Up || break
                    fi
                    steps=$((steps + 1))
                done
                if [ "$cursor" != "$row" ] || ! _engine_codex_cursor_on "$pane" "$model"; then
                    tmux send-keys -t "$target" Escape
                    echo "engine_apply_model_effort: ligne $row du picker non surlignée pour '$model' ($session)" >&2
                    return 1
                fi
                tmux send-keys -t "$target" Enter
            fi
            for i in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
                pane=$(tmux capture-pane -t "$target" -p 2>/dev/null)
                printf '%s' "$pane" | grep -q "Select Reasoning Level" && break
                sleep 0.5
            done
            if ! printf '%s' "$pane" | grep -q "Select Reasoning Level"; then
                echo "engine_apply_model_effort: écran d'effort non atteint ($session)" >&2
                return 1
            fi
            # Chiffre du niveau LU dans l'écran (il dépend du modèle, voir
            # engine_codex_effort_row). Libellé absent : rien n'est tapé, les
            # deux écrans sont refermés et l'agent garde son modèle et son
            # niveau précédents.
            local lvl_digit=""
            for i in 1 2 3 4 5 6; do
                lvl_digit=$(engine_codex_effort_row "$pane" "$effort") && break
                sleep 0.5
                pane=$(tmux capture-pane -t "$target" -p 2>/dev/null)
            done
            if [ -z "$lvl_digit" ]; then
                tmux send-keys -t "$target" Escape
                sleep 0.3
                tmux send-keys -t "$target" Escape
                echo "engine_apply_model_effort: niveau '$effort' introuvable dans l'écran d'effort ($session)" >&2
                return 1
            fi
            tmux send-keys -t "$target" -l "$lvl_digit"
            if [ "$effort" = "MAX" ]; then
                # More reasoning… ouvre Advanced Reasoning : 1=Max (2=Ultra
                # n'est jamais proposé — décision opérateur, 2026-10-09), puis
                # Enter confirme le sous-choix.
                # [Relevé: TUI codex-cli 0.144.x sur mx6, 2026-07-28 ; 0.160.1
                #  sur mx3, 2026-10-07 ; 0.170.0 sur mx9, 2026-11-18 (GPT-6.2-
                #  Astra : 1.Max 2.Ultra) — à contre-relever à chaque montée
                #  de version du picker]
                for i in 1 2 3 4 5 6 7 8 9 10; do
                    pane=$(tmux capture-pane -t "$target" -p 2>/dev/null)
                    printf '%s' "$pane" | grep -q "Advanced Reasoning" && break
                    sleep 0.5
                done
                if ! printf '%s' "$pane" | grep -q "Advanced Reasoning"; then
                    tmux send-keys -t "$target" Escape
                    echo "engine_apply_model_effort: écran Advanced Reasoning non atteint ($session)" >&2
                    return 1
                fi
                tmux send-keys -t "$target" -l "1"
                sleep 0.3
                tmux send-keys -t "$target" Enter
            fi
            sleep 1
            ;;
    esac
}

# ── Advisor (claude uniquement) ──
# Catalogue dynamique : prompts/<nom>.advisor → <nom>.model ; la valeur lue
# (identifiant claude-…) est passée telle quelle à `/advisor`, aucune liste
# n'est figée ici — le CLI décide de ce qu'il accepte.
# [Relevé: TUI Claude Code 2.1.292 — `/advisor claude-sonnet-5-5` → « Advisor
#  set to Sonnet 5.5 » ; `/advisor off` → « Advisor disabled » ; refus →
#  « <id> cannot be used as an advisor. Valid options: … » ou « Invalid
#  advisor model: Model '<x>' not found ». Le choix est aussi
#  persisté dans advisorModel du settings.json du PROFIL : plusieurs agents
#  partagent un profil, donc chaque démarrage envoie explicitement la valeur
#  de l'agent, « off » compris.]
# [Relevé: mx30, 2026-11-10 — `/advisor claude-fable-5-2` : Claude Code
#  2.1.319 → « claude-fable-5-2 cannot be used as an advisor. Valid options:
#  fable, opus, sonnet, off » (`fable` → Fable 5.1) ; Claude Code 2.1.322 →
#  « Advisor set to Fable 5.2 » (`fable` → Fable 5.2). Une session lancée
#  sur un binaire < 2.1.322 refuse donc fable-5-2.advisor : engine_apply_advisor
#  le signale et l'advisor prend effet au redémarrage sur le binaire à jour.]

# engine_apply_advisor <session> <cli> <model_id>  (vide → off)
engine_apply_advisor() {
    local session="$1" cli="$2" value="${3:-off}" target attempt before after marker
    [ "$cli" = "claude" ] || return 0
    # La valeur vient d'un fichier .advisor (ou de l'API) et est TAPÉE dans le
    # TUI : un saut de ligne y soumettrait la suite comme un prompt.
    if [[ ! "$value" =~ ^[A-Za-z0-9._:-]{1,64}$ ]]; then
        echo "engine_apply_advisor: valeur invalide, rien n'est tapé ($session)" >&2
        return 1
    fi
    target="${session}:0.0"
    if [ "$value" = "off" ]; then marker="Advisor disabled"; else marker="Advisor set to"; fi
    for attempt in 1 2 3; do
        before=$(tmux capture-pane -t "$target" -p -S -2000 2>/dev/null | grep -Fc "$marker" || true)
        tmux send-keys -t "$target" C-u; sleep 0.3
        tmux send-keys -t "$target" -l "/advisor $value"
        sleep 0.8; tmux send-keys -t "$target" Enter; sleep 1.5
        after=$(tmux capture-pane -t "$target" -p -S -2000 2>/dev/null | grep -Fc "$marker" || true)
        [ "$after" -gt "$before" ] && return 0
        # Deux formes de refus relevées : identifiant connu mais non éligible,
        # ou identifiant inconnu (« Invalid advisor model: Model 'x' not found »).
        if tmux capture-pane -t "$target" -p 2>/dev/null \
            | grep -Fq -e "$value cannot be used as an advisor" -e "Model '$value' not found"; then
            echo "engine_apply_advisor: $value refusé par le CLI ($session)" >&2
            return 1
        fi
    done
    echo "engine_apply_advisor: /advisor $value non confirmé ($session)" >&2
    return 1
}

# ── Répertoire temporaire privé ──
# engine_private_tmpdir <cli> <owner> : TMPDIR propre à un agent (ou session
# keepalive) pour les moteurs qui en ont besoin, vide sinon. Miroir de
# engines.private_tmpdir (Python). Codex supprime au démarrage les répertoires
# d'outils $TMPDIR/arg0/* qu'il juge abandonnés : partagé, ce nettoyage
# emportait apply_patch et le wrapper sandbox des autres Codex (mx81,
# 2026-10-10). /tmp/codex-* est exclu du vieillissement par tmpfiles.
engine_private_tmpdir() {
    local cli="$1" owner="$2"
    [ "$cli" = "codex" ] || return 0
    [[ "$owner" =~ ^[A-Za-z0-9_-]+$ ]] || return 0
    printf '/tmp/codex-%s\n' "$owner"
}

# Identifiant de session des deux moteurs : UUID strict. Il finit dans une
# ligne de shell (send-keys) et dans prompts/<dir>/<id>.session.
# engine_session_id_is_valid <id>
engine_session_id_is_valid() {
    [[ "${1:-}" =~ ^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$ ]]
}

# ── Construction de la commande de lancement ──
# engine_launch_cmd <cli> <profiles_dir> <login_profile> <model> [effort] [owner] [resume_id]
# Écrit sur stdout la commande complète à passer à `tmux send-keys`.
# Retourne 1 (et n'écrit rien) si une validation échoue.
# Une seule commande, sans `&&` de premier niveau : agent.sh la préfixe par
# CLAUDE_WRAPPER (confinement OS), qui doit couvrir le CLI lui-même.
engine_launch_cmd() {
    local cli="$1" profiles_dir="$2" login="$3" model="$4" effort="${5:-}" owner="${6:-}" resume_id="${7:-}"

    engine_is_valid "$cli" || return 1

    if [ -n "$login" ] && [[ ! "$login" =~ ^[a-zA-Z0-9_-]+$ ]]; then
        return 1
    fi
    if [ -n "$model" ] && [[ ! "$model" =~ ^[a-zA-Z0-9_.:-]+$ ]]; then
        return 1
    fi
    # Identifiant injecté dans une ligne de shell (send-keys) : UUID strict.
    if [ -n "$resume_id" ] && ! engine_session_id_is_valid "$resume_id"; then
        return 1
    fi
    engine_model_is_compatible "$cli" "$model" || return 1

    local cmd=""

    # VERROU c — l'environnement. Une OPENAI_API_KEY qui traîne dans le shell
    # ferait basculer Codex en facturation au token, sans le dire. On la retire
    # de l'environnement du CLI et de tout ce qu'il lancera.
    # [Vérifié: codex-cli 0.144.1 — `env -u … codex …` parse]
    if [ "$cli" = "codex" ] && [ "${CODEX_ALLOW_API_KEY:-0}" != "1" ]; then
        cmd="env -u OPENAI_API_KEY -u CODEX_API_KEY "
    fi

    local tmpdir
    tmpdir=$(engine_private_tmpdir "$cli" "$owner")
    if [ -n "$tmpdir" ]; then
        cmd+="TMPDIR=$tmpdir "
    fi

    if [ -n "$login" ]; then
        cmd+="$(engine_config_env "$cli")=$profiles_dir/$login "
    fi
    # Le TMPDIR privé est créé PAR la commande lancée : un préfixe
    # `mkdir … && cli` ne confinerait que mkdir sous CLAUDE_WRAPPER et lancerait
    # le CLI hors du wrapper. `sh -c … exec` : même utilisateur, même sandbox,
    # puis le CLI remplace le shell (process au premier plan et environnement
    # inchangés pour engine_cli_running / engine_running_profile).
    if [ -n "$tmpdir" ]; then
        # /tmp/codex-<owner> est un nom prévisible dans un répertoire partagé :
        # un autre compte pouvait le créer avant nous et y remplacer les outils
        # que Codex y dépose. Il doit nous appartenir, ne pas être un lien, et
        # rester fermé aux autres (0700).
        cmd+="sh -c 'mkdir -p -m 700 \"\$TMPDIR\" && [ -O \"\$TMPDIR\" ] && [ ! -L \"\$TMPDIR\" ] && chmod 700 \"\$TMPDIR\" || { echo \"TMPDIR \$TMPDIR refuse: pas un repertoire prive de cet utilisateur\" >&2; exit 1; }; exec \"\$0\" \"\$@\"' "
    fi
    # Reprise d'une conversation (agent.sh update) — même session, même profil.
    # claude : option `--resume <id>`, ajoutée en fin de commande
    #          [Vérifié: Claude Code 2.1.322 — `claude --help` ; TUI réel mx5
    #           2026-11-10, conversation rouverte]
    # codex  : SOUS-COMMANDE `resume <id>`, donc juste après le binaire ; elle
    #          accepte les mêmes options que le lancement
    #          [Vérifié: codex-cli 0.167.0 — `codex resume --help` ; TUI réel mx5
    #           2026-11-10 avec bypass, --no-alt-screen et -c]
    cmd+="$cli"
    if [ -n "$resume_id" ] && [ "$cli" = "codex" ]; then
        cmd+=" resume $resume_id"
    fi
    cmd+=" $(engine_bypass_flag "$cli")"

    # Codex sans écran alternatif. En écran alternatif, Codex redessine TOUT le
    # pane (prompts/tmux.height = 2000 lignes) à chaque rafraîchissement : son
    # thread d'affichage saturait (codex-main à 100 % d'un cœur sur 320-120 et
    # 321-121, saisie au compte-gouttes) quand Claude Code, en mode ligne,
    # restait vers 1 %. En mode ligne, seul le bas est redessiné et
    # l'historique part dans le scrollback tmux, comme Claude Code.
    # [Relevé: codex-cli 0.170.0 sur mx81, 2026-11-22 — deux Codex jetables
    #  110x2000 côte à côte (codex1a) : mêmes états lus par le bridge au repos,
    #  occupé puis repos, footer, composer ; picker /model, /status, /exit +
    #  identifiant de reprise et reprise identiques ; CPU d'un tour court
    #  2,79 s en écran alternatif contre 0,57 s avec --no-alt-screen]
    if [ "$cli" = "codex" ]; then
        cmd+=" --no-alt-screen"
    fi

    # Both TUIs receive the model after startup through `/model`.

    # VERROU b — le drapeau. Même si un login par clé API a échappé au préflight
    # (trousseau inaccessible, CODEX_SKIP_LOGIN_CHECK=1), Codex refusera de
    # démarrer autrement qu'en ChatGPT.
    # [Documenté: developers.openai.com/codex/config-reference — forced_login_method]
    # [Vérifié: codex-cli 0.144.1 — valeur TOML nue, pas de guillemets à échapper
    #  dans le send-keys tmux]
    if [ "$cli" = "codex" ] && [ "${CODEX_ALLOW_API_KEY:-0}" != "1" ]; then
        cmd+=" -c forced_login_method=chatgpt"
    fi

    if [ -n "$resume_id" ] && [ "$cli" = "claude" ]; then
        cmd+=" --resume $resume_id"
    fi

    printf '%s\n' "$cmd"
}

# ── Sortie du CLI et reprise de session (agent.sh update) ───────────────────

# Le CLI tourne-t-il au premier plan du pane 0 ? Noms de process lus dans
# markers.<cli>.yaml (process_names) — un shell au premier plan = CLI sorti.
# engine_cli_running <session> <cli>
engine_cli_running() {
    local session="$1" cli="$2" current name
    current=$(tmux display-message -t "${session}:0.0" -p '#{pane_current_command}' 2>/dev/null) \
        || return 1
    while IFS= read -r name; do
        [ -n "$name" ] && [ "$current" = "$name" ] && return 0
    done < <(engine_marker_get "$cli" process_names)
    return 1
}

# Quitte le CLI par SA commande de sortie (exit_command des marqueurs), composer
# vidé d'abord (C-u). Jamais Ctrl-C : décision opérateur 2026-11-13 — la double
# frappe Ctrl-C ne quittait pas (Claude Code 2.1.296 et 2.1.322, mx6), alors que
# la commande quitte et imprime la ligne de reprise. Envoi unique ; attente de
# la sortie au plus 10 s, sinon échec sans autre frappe (CLI intact).
# [Vérifié: TUI réels mx6 2026-11-13 — Claude Code 2.1.296 et 2.1.322, codex-cli
#  0.167.0 : sortie en ~2 s, identifiant de reprise lu par engine_resume_ids.]
# engine_exit_cli <session> <cli>
engine_exit_cli() {
    local session="$1" cli="$2" target="${1}:0.0" cmd i
    cmd=$(engine_marker_get "$cli" exit_command)
    [ -n "$cmd" ] || return 1
    tmux send-keys -t "$target" C-u 2>/dev/null || return 1
    sleep 0.3
    tmux send-keys -t "$target" -l "$cmd" 2>/dev/null || return 1
    sleep 0.5
    tmux send-keys -t "$target" Enter 2>/dev/null || return 1
    for i in $(seq 1 20); do
        sleep 0.5
        engine_cli_running "$session" "$cli" || return 0
    done
    return 1
}

# Profil sur lequel le CLI tourne RÉELLEMENT : répertoire de la variable
# d'auth du moteur (CLAUDE_CONFIG_DIR / CODEX_HOME) lue dans l'environnement du
# process au premier plan du pane. La configuration (.login) peut avoir changé
# depuis le lancement : seul le process fait foi pour reprendre SA session.
# [Vérifié: mx5 2026-11-12 — Claude Code 2.1.296/2.1.303 et codex-cli 0.162.1 :
#  claude1a, claude3a, claude4a, codex1a lus sur les agents en cours]
# engine_running_profile <session> <cli>  → chemin du profil, ou rc 1
engine_running_profile() {
    local session="$1" cli="$2" var pane_pid fg value
    var=$(engine_config_env "$cli")
    [ -n "$var" ] || return 1
    pane_pid=$(tmux display-message -t "${session}:0.0" -p '#{pane_pid}' 2>/dev/null) || return 1
    fg=$(ps -o tpgid= -p "$pane_pid" 2>/dev/null | tr -d ' ')
    [ -n "$fg" ] && [ "$fg" != "-1" ] && [ -r "/proc/$fg/environ" ] || return 1
    value=$(tr '\0' '\n' < "/proc/$fg/environ" | grep -m1 "^${var}=") || return 1
    printf '%s\n' "${value#*=}"
}

# Raisons pour lesquelles le CLI n'est PAS au repos (une par ligne, vide = au
# repos) : même scan de pane que la couleur du dashboard, plus les marqueurs
# d'approbation et de messages en file (engines.rest_blockers).
# engine_rest_blockers <session> <cli>
engine_rest_blockers() {
    python3 "$ENGINES_PY" rest-blockers "$1" --cli "$2" 2>/dev/null || echo etat_illisible
}

# Identifiants de reprise présents dans un texte de pane (stdin, capture -J),
# un par ligne, dans l'ordre. Motif : resume_hint_pattern du moteur.
# engine_resume_ids <cli>  < capture
engine_resume_ids() {
    python3 "$ENGINES_PY" resume-ids --cli "$1" 2>/dev/null
}

# Le titre seul peut être dans le transcript. Le pied du panneau doit aussi
# être la dernière ligne visible (capture-pane sans lignes vides finales).
_engine_status_panel_visible() {
    [[ -n "$2" && -n "$3" && "$1" == *"$2"* && ${1##*$'\n'} =~ $3 ]]
}

# Depuis Codex 0.174, le panneau s'ouvre sur le premier onglet. Lire seulement
# ce qui suit son dernier titre, même si le transcript contient déjà un UUID.
# Un identifiant absent est toléré (1). Une saisie non rétablie interdit de
# lancer le bridge (4), sinon le panneau avalerait sa première instruction.
_engine_codex_status_panel_id() {
    local target=$1 title=$2 footer=$3 dismiss=$4 key prefix pane sid="" i
    key=$(engine_marker_get codex status_session_key) || return 4
    prefix=$(engine_marker_get codex composer_prefix) || return 4
    tmux send-keys -t "$target" "$key" 2>/dev/null || true
    for i in {1..10}; do
        sleep 0.15
        pane=$(tmux capture-pane -t "$target" -p 2>/dev/null) || continue
        _engine_status_panel_visible "$pane" "$title" "$footer" || continue
        sid=$(printf '%s\n' "${pane##*"$title"}" |
            python3 "$ENGINES_PY" status-ids --cli codex 2>/dev/null | tail -1)
        engine_session_id_is_valid "$sid" && break
    done
    # Même sans UUID, refermer le panneau. Ne jamais envoyer Échap sur un
    # composer déjà revenu (rembobinage de la conversation).
    pane=$(tmux capture-pane -t "$target" -p 2>/dev/null) || return 4
    if _engine_status_panel_visible "$pane" "$title" "$footer"; then
        tmux send-keys -t "$target" "$dismiss" 2>/dev/null || return 4
    fi
    for i in {1..20}; do
        sleep 0.1
        pane=$(tmux capture-pane -t "$target" -p 2>/dev/null) || continue
        _engine_status_panel_visible "$pane" "$title" "$footer" && continue
        if printf '%s\n' "$pane" | tail -5 | grep -qE "^[[:space:]]*$prefix"; then
            engine_session_id_is_valid "$sid" || return 1
            printf '%s\n' "$sid"
            return 0
        fi
    done
    return 4
}

# Identifiant de la session EN COURS, lu par la commande de statut du CLI
# (status_command / status_session_pattern des marqueurs), puis fenêtre de
# statut refermée (status_dismiss_key ; non applicable = rien à fermer).
# Sécurité en plus de engine_exit_session_id : relevé dès le démarrage.
# Seul un identifiant APPARU après la commande compte (scrollback ignoré).
# engine_status_session_id <session> <cli> → identifiant, rc 1 absent, rc 4 saisie indisponible
engine_status_session_id() {
    local session="$1" cli="$2" target="${1}:0.0" cmd dismiss before ids i sid=""
    local title="" footer="" pane
    cmd=$(engine_marker_get "$cli" status_command)
    [ -n "$cmd" ] || return 1
    # Valeur « non applicable » = motif inerte : jamais une touche à envoyer.
    dismiss=$(engine_marker_get "$cli" status_dismiss_key | grep -v '__NEVER__')
    if [ "$cli" = codex ]; then
        title=$(engine_marker_get "$cli" status_panel_title) || return 1
        footer=$(engine_marker_get "$cli" status_panel_footer) || return 1
    fi
    before=$(tmux capture-pane -t "$target" -p -J -S - 2>/dev/null \
        | python3 "$ENGINES_PY" status-ids --cli "$cli" 2>/dev/null | grep -c . || true)
    tmux send-keys -t "$target" C-u 2>/dev/null || return 1
    sleep 0.3
    tmux send-keys -t "$target" -l "$cmd" 2>/dev/null || return 1
    sleep 0.6
    tmux send-keys -t "$target" Enter 2>/dev/null || return 1
    for i in $(seq 1 20); do
        sleep 0.5
        if [ -n "$title" ]; then
            pane=$(tmux capture-pane -t "$target" -p 2>/dev/null) || continue
            if _engine_status_panel_visible "$pane" "$title" "$footer"; then
                _engine_codex_status_panel_id "$target" "$title" "$footer" "$dismiss"
                return $?
            fi
        fi
        ids=$(tmux capture-pane -t "$target" -p -J -S - 2>/dev/null \
            | python3 "$ENGINES_PY" status-ids --cli "$cli" 2>/dev/null || true)
        if [ "$(printf '%s\n' "$ids" | grep -c . || true)" -gt "${before:-0}" ]; then
            sid=$(printf '%s\n' "$ids" | grep . | tail -1)
            break
        fi
    done
    if [ -z "$title" ] && [ -n "$dismiss" ]; then
        tmux send-keys -t "$target" "$dismiss" 2>/dev/null || true
        sleep 0.5
    fi
    engine_session_id_is_valid "$sid" || return 1
    printf '%s\n' "$sid"
}

# Quitte le CLI par sa commande de sortie et écrit l'identifiant de session
# qu'il imprime en quittant. Seul un identifiant APPARU à cette sortie compte :
# un ancien, resté dans le scrollback, n'est jamais repris.
# rc 1 : le CLI n'a pas quitté (intact). rc 0 sans sortie : aucun identifiant.
# Partagé par `agent.sh update` (reprise immédiate) et `agent.sh stop`
# (prompts/<dir>/<id>.session, reprise au start suivant).
# engine_exit_session_id <session> <cli>
engine_exit_session_id() {
    local session="$1" cli="$2" before ids after
    before=$(tmux capture-pane -t "${session}:0" -p -J -S - 2>/dev/null \
        | engine_resume_ids "$cli" | grep -c . || true)
    engine_exit_cli "$session" "$cli" || return 1
    sleep 1   # la ligne de reprise suit la sortie de l'écran du TUI
    ids=$(tmux capture-pane -t "${session}:0" -p -J -S - 2>/dev/null \
        | engine_resume_ids "$cli" || true)
    after=$(printf '%s\n' "$ids" | grep -c . || true)
    if [ "${after:-0}" -gt "${before:-0}" ]; then
        printf '%s\n' "$ids" | grep . | tail -1
    fi
    return 0
}

# Moteur qui tourne RÉELLEMENT au premier plan du pane 0 (vide si aucun).
# engine_running_cli <session>
engine_running_cli() {
    local cli
    for cli in "${ENGINES[@]}"; do
        if engine_cli_running "$1" "$cli"; then
            printf '%s\n' "$cli"
            return 0
        fi
    done
    return 1
}

# Le pane affiche-t-il encore le chargement d'une session reprise ?
# Libellés : resume_loading_markers (inertes quand __NON_APPLICABLE__).
# engine_resume_loading <session> <cli>
engine_resume_loading() {
    local session="$1" cli="$2" pane marker
    pane=$(tmux capture-pane -t "${session}:0.0" -p 2>/dev/null) || return 1
    while IFS= read -r marker; do
        [ -n "$marker" ] && printf '%s' "$pane" | grep -qF -- "$marker" && return 0
    done < <(engine_marker_get "$cli" resume_loading_markers)
    return 1
}

# ── Profils de login ────────────────────────────────────────────────────────
# Le répertoire login/<profil>/ n'a pas la même structure selon le moteur
# (CLAUDE_CONFIG_DIR vs CODEX_HOME). Plutôt qu'une 4e dimension de config,
# le PRÉFIXE du nom de profil porte le moteur : claude1a → claude, codex2b → codex.
# Pendant Python : engines.profile_engine() / engines.is_valid_profile().

ENGINES_PY="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/agent-bridge/engines.py"

# Moteur d'un profil. Écrit le moteur sur stdout, ou retourne 1 si inconnu.
engine_from_profile() {
    local profile="$1" e
    [ -z "$profile" ] && return 1
    case "$profile" in login[1-4][ab]) printf 'slot\n'; return 0 ;; esac
    for e in "${ENGINES[@]}"; do
        case "$profile" in
            "$e"*) printf '%s\n' "$e"; return 0 ;;
        esac
    done
    return 1
}

# Nom de profil valide : <moteur><chiffre><lettre>  (claude1a, codex2b…)
engine_profile_is_valid() {
    local profile="$1" e
    [[ "$profile" =~ ^login[1-4][ab]$ ]] && return 0
    for e in "${ENGINES[@]}"; do
        [[ "$profile" =~ ^${e}[0-9][a-z]$ ]] && return 0
    done
    return 1
}

# ── Lecture d'un marqueur UI ────────────────────────────────────────────────
# Délègue à engines.py : une seule implémentation du parsing YAML + de la
# validation fail-fast. Une valeur par ligne sur stdout.
engine_marker_get() {
    local cli="$1" key="$2"
    python3 "$ENGINES_PY" get "$key" --cli "$cli" 2>/dev/null
}

# ═══════════════════════════════════════════════════════════════════════════
# FACTURATION — le forfait ChatGPT, pas l'API à l'usage
#
# Codex accepte DEUX modes d'authentification :
#   « Sign in with ChatGPT » → usage décompté sur l'abonnement (ce qu'on veut)
#   « Provide your own API key » → facturation au token (ce qu'on ne veut PAS)
#
# Trois façons de basculer SILENCIEUSEMENT sur la facturation à l'usage :
#   1. un `codex login` passé fait avec une clé API, encore en cache
#   2. OPENAI_API_KEY présent dans l'environnement du shell
#   3. CODEX_API_KEY idem
#
# Sur 8 agents qui tournent en continu, ça se compte en centaines d'euros avant
# qu'on s'en aperçoive. Trois verrous, donc :
#   a. préflight  : refus de démarrer si le profil est authentifié par clé API
#   b. lancement  : -c forced_login_method=chatgpt
#   c. environnement : env -u OPENAI_API_KEY -u CODEX_API_KEY
#
# Opt-in explicite pour la facturation à l'usage : CODEX_ALLOW_API_KEY=1
# ═══════════════════════════════════════════════════════════════════════════

# Libellés exacts de `codex login status` (écrits sur stderr).
# [Documenté: openai/codex — codex-rs/cli/src/login.rs:440,449,456]
# [Vérifié: codex-cli 0.144.1]
CODEX_AUTH_API_KEY='Logged in using an API key'
CODEX_AUTH_CHATGPT='Logged in using ChatGPT'

# engine_codex_preflight <profiles_dir> <login_profile>
# Vérifie que CE profil est authentifié par ChatGPT. Retourne 1 + message sur
# stderr sinon. Le préflight est PAR PROFIL : chaque compte a son CODEX_HOME.
engine_codex_preflight() {
    local profiles_dir="$1" login="$2"
    local codex_bin="${CODEX_BIN:-codex}"
    local codex_home status rc=0

    if [ "${CODEX_SKIP_LOGIN_CHECK:-0}" = "1" ]; then
        return 0   # conteneurs / trousseau inaccessible ; les verrous b et c tiennent
    fi

    if ! command -v "$codex_bin" >/dev/null 2>&1; then
        echo "Codex CLI introuvable : $codex_bin" >&2
        return 1
    fi

    if [ -n "$login" ]; then
        codex_home="$profiles_dir/$login"
    else
        codex_home="${CODEX_HOME:-$HOME/.codex}"
    fi

    status=$(CODEX_HOME="$codex_home" "$codex_bin" login status 2>&1) || rc=$?

    if [ "$rc" -ne 0 ]; then
        echo "Profil '$login' non authentifié ($codex_home)." >&2
        echo "  → CODEX_HOME='$codex_home' codex login --device-auth   (« Sign in with ChatGPT » par code)" >&2
        return 1
    fi

    # Opt-in explicite : facturation à l'usage assumée.
    [ "${CODEX_ALLOW_API_KEY:-0}" = "1" ] && return 0

    # Tester la clé API EN PREMIER : un diagnostic mixte ne doit pas être pris
    # pour un login ChatGPT au seul motif qu'il mentionne « ChatGPT ».
    if printf '%s' "$status" | grep -qF "$CODEX_AUTH_API_KEY"; then
        echo "Profil '$login' authentifié par CLÉ API → facturation au token, hors forfait." >&2
        echo "  → CODEX_HOME='$codex_home' codex logout && CODEX_HOME='$codex_home' codex login --device-auth" >&2
        echo "  → puis se connecter avec « Sign in with ChatGPT » (URL + code)" >&2
        echo "  (Pour assumer la facturation à l'usage : CODEX_ALLOW_API_KEY=1)" >&2
        return 1
    fi

    if printf '%s' "$status" | grep -qF "$CODEX_AUTH_CHATGPT"; then
        return 0
    fi

    echo "Profil '$login' : méthode d'authentification inattendue — $status" >&2
    echo "  → CODEX_HOME='$codex_home' codex login --device-auth   (« Sign in with ChatGPT » par code)" >&2
    return 1
}
