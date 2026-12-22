#!/bin/bash
# lib.sh — Fonctions partagées entre les scripts shell.
#
# A6 : source unique de vérité du format d'ID agent côté shell.
# L'équivalent Python est scripts/agent-bridge/ids.py. Toute évolution
# du format se fait dans CES DEUX fichiers uniquement.
#
# Usage: source "$SCRIPT_DIR/lib.sh"

# Format d'ID agent : NNN ou NNN-NNN.
AGENT_ID_REGEX='^[0-9]{3}(-[0-9]{3})?$'

# Retourne 0 si l'ID est valide, 1 sinon (silencieux)
is_valid_agent_id() {
    [[ "$1" =~ $AGENT_ID_REGEX ]]
}

# Adressage canonique : l'identifiant complet suffit, sans préfixe d'installation.
agent_session_name() { printf 'agent-%s\n' "$1"; }
agent_status_key()   { printf 'agent:%s\n' "$1"; }
agent_inbox_key()    { printf 'agent:%s:inbox\n' "$1"; }
agent_outbox_key()   { printf 'agent:%s:outbox\n' "$1"; }

# IDs des agents dont la session tmux tourne, un par ligne.
# A6 : le format d'ID n'est connu que d'ici — les appelants ne réécrivent
# jamais la regex de session.
list_live_agent_ids() {
    local session id
    while IFS= read -r session; do
        id="${session#agent-}"
        is_valid_agent_id "$id" && printf '%s\n' "$id"
    done < <(tmux list-sessions -F '#S' 2>/dev/null | grep '^agent-')
}

# Vérifie qu'un PID appartient bien au watchdog (healthcheck.py --watchdog).
# Ne jamais tuer un PID recyclé par un autre process : le fichier
# logs/watchdog.pid peut survivre à un reboot.
watchdog_pid_matches() {
    local pid="$1" args
    [ -n "$pid" ] || return 1
    args=$(ps -p "$pid" -o args= 2>/dev/null) || return 1
    case "$args" in
        *healthcheck.py*--watchdog*) return 0 ;;
        *) return 1 ;;
    esac
}

# ── CDP bridge (framework/cdp-bridge) ──────────────────────────────────────
# GET /health du bridge. Il exige « Authorization: Bearer <jeton> » sur CHAQUE
# requête, lectures comprises : le jeton vient de CDP_BRIDGE_TOKEN, sinon de
# son fichier (même règle que cdp-bridge-host.js : CDP_BRIDGE_TOKEN_FILE, sinon
# $XDG_CONFIG_HOME/cdp-bridge/token, sinon ~/.config/cdp-bridge/token).
# L'en-tête passe par un descripteur, jamais par l'argv de curl (ps).
# Sortie : le corps de la réponse. Code de retour :
#   0  le bridge a répondu (un bridge d'avant le jeton répond sans en-tête) ;
#   4  il tourne mais refuse le jeton (401) : jeton absent, ou autre compte ;
#   autre  rien n'écoute sur le port.
cdp_bridge_health() {
    local port=${CDP_BRIDGE_PORT:-9222} token=${CDP_BRIDGE_TOKEN:-} file=${CDP_BRIDGE_TOKEN_FILE:-}
    local out code
    if [ -z "$token" ]; then
        if [ -z "$file" ]; then
            case "${XDG_CONFIG_HOME:-}" in
                /*) file="$XDG_CONFIG_HOME/cdp-bridge/token" ;;
                *)  file="$HOME/.config/cdp-bridge/token" ;;
            esac
        fi
        if [ -f "$file" ] && [ -r "$file" ]; then
            IFS= read -r token < "$file" || true
        fi
    fi
    token=${token%$'\r'}
    case "$token" in
        # Sans jeton exploitable (absent, ou avec un blanc qui couperait
        # l'en-tête) : requête nue, à laquelle un bridge à jour répond 401.
        ""|*[[:space:][:cntrl:]]*)
            out=$(curl -s --max-time 3 -w '\n%{http_code}' \
                "http://127.0.0.1:$port/health") || return 1 ;;
        *)
            out=$(curl -s --max-time 3 -w '\n%{http_code}' \
                -H @<(printf 'Authorization: Bearer %s\n' "$token") \
                "http://127.0.0.1:$port/health") || return 1 ;;
    esac
    code=${out##*$'\n'}
    printf '%s\n' "${out%$'\n'*}"
    [ "$code" != "401" ] || return 4
    return 0
}

# État du bridge en un mot, pour les résumés : ok | refused | down.
cdp_bridge_state() {
    local rc=0
    cdp_bridge_health >/dev/null 2>&1 || rc=$?
    case "$rc" in
        0) echo ok ;;
        4) echo refused ;;
        *) echo down ;;
    esac
}

# ── Secrets d'administration : hors de l'environnement des agents ──────────
# Le serveur tmux garde l'environnement du process qui l'a démarré, et chaque
# pane créé ensuite en hérite : CLI de l'agent, ses outils, ses journaux, le
# contexte qu'il envoie au modèle. Le mot de passe admin de Keycloak n'a rien
# à y faire (aucun outil d'agent ne s'en sert, et setup/secrets.cfg leur est
# interdit par les règles deny des profils). Même liste que
# MA_SECRETS_NOT_EXPORTED (scripts/secrets.sh), verrouillée par
# tests/test_scripts_hardening.py.
MA_ADMIN_SECRET_KEYS="KEYCLOAK_ADMIN_PASSWORD KEYCLOAK_DB_PASSWORD KC_BOOTSTRAP_ADMIN_PASSWORD KC_DB_PASSWORD"

# À appeler AVANT de démarrer le serveur tmux ou d'y créer une session :
#   - retire l'export de ces clés dans le shell courant (la valeur reste
#     lisible par le script lui-même, pas par ses enfants) ;
#   - les retire de l'environnement global d'un serveur tmux déjà en route
#     (démarré par une version qui les exportait). Sans serveur : sans effet.
ma_forget_admin_secrets() {
    local key
    for key in $MA_ADMIN_SECRET_KEYS; do
        if [ -n "${!key+x}" ]; then
            export -n "$key"
        fi
        tmux set-environment -g -u "$key" 2>/dev/null || true
    done
    return 0
}

# ── Redis : authentification ────────────────────────────────────────────────
# Écrire dans agent:<id>:inbox, c'est faire exécuter des commandes à un agent
# lancé sans confirmation de permissions. Un Redis sans mot de passe donne ce
# pouvoir à tout process local et à tout conteneur du réseau docker.

# Lance docker avec des variables transmises par l'environnement, jamais par
# l'argv (lisible par tout compte local dans ps / /proc/*/cmdline) : `docker
# -e VAR` sans valeur la reprend de l'environnement du client, que sudo ne
# conserve qu'avec --preserve-env.
# ma_docker_with_env <commande docker> <VAR> <valeur> [--and <VAR> <valeur>]… <args docker…>
ma_docker_with_env() {
    local docker_cmd=$1
    shift
    (
        preserved=""
        while :; do
            export "$1=$2"
            preserved="${preserved:+$preserved,}$1"
            shift 2
            [ "${1:-}" = "--and" ] || break
            shift
        done
        if [ "$docker_cmd" = "sudo docker" ]; then
            exec sudo --preserve-env="$preserved" docker "$@"
        fi
        exec $docker_cmd "$@"
    )
}

# 0 si le mot de passe peut être écrit tel quel dans redis.conf.
ma_redis_password_usable() {
    case "$1" in
        *[[:space:]]*|*[[:cntrl:]]*|*\"*|*\\*) return 1 ;;
    esac
    return 0
}

# Script exécuté DANS le conteneur : le mot de passe arrive par l'environnement
# du conteneur et part dans un fichier de configuration interne. Ni l'argv de
# `docker run`, ni celui de redis-server ne le portent. La main est rendue à
# l'entrypoint de l'image, qui baisse les privilèges comme pour un lancement
# ordinaire.
MA_REDIS_BOOT='printf '\''appendonly yes\nrequirepass "%s"\n'\'' "$REDIS_PASSWORD" > /tmp/ma-redis.conf || exit 1
if command -v docker-entrypoint.sh >/dev/null 2>&1; then
    exec docker-entrypoint.sh redis-server /tmp/ma-redis.conf
fi
exec redis-server /tmp/ma-redis.conf'

# Crée le conteneur ma-redis, lié à la seule boucle locale.
# Image nommée par l'appelant : tests/test_redis_image_version.py vérifie
# qu'elle est identique partout (un volume écrit par Redis 8 ne se relit pas
# avec Redis 7).
# ma_redis_container_run <commande docker> <port> <mot de passe ou vide> <image>
ma_redis_container_run() {
    local docker_cmd=$1 port=$2 password=$3 image=$4
    if [ -n "$password" ]; then
        ma_docker_with_env "$docker_cmd" REDIS_PASSWORD "$password" \
            run -d --name ma-redis -p "127.0.0.1:${port}:6379" \
            -v ma-redis-data:/data --restart unless-stopped \
            -e REDIS_PASSWORD "$image" sh -c "$MA_REDIS_BOOT"
    else
        $docker_cmd run -d --name ma-redis -p "127.0.0.1:${port}:6379" \
            -v ma-redis-data:/data --restart unless-stopped \
            "$image" redis-server --appendonly yes
    fi
}

# 0 si l'instance REFUSE une commande non authentifiée (NOAUTH). C'est la seule
# preuve que le mot de passe protège réellement Redis : redis-cli muni d'un
# mot de passe répond PONG aussi sur une instance qui n'en exige aucun.
# 1 si elle l'ACCEPTE (PONG). 2 si la sonde ne conclut pas (Redis injoignable,
# conteneur absent, réponse inattendue) : ne jamais en déduire « ouvert ».
# ma_redis_refuses_anonymous <commande docker> <port>
ma_redis_refuses_anonymous() {
    local docker_cmd=$1 port=${2:-6379} reply
    if command -v redis-cli &>/dev/null; then
        reply=$(env -u REDISCLI_AUTH redis-cli -p "$port" PING 2>&1) || true
    else
        reply=$($docker_cmd exec ma-redis redis-cli -p 6379 PING 2>&1) || true
    fi
    case "$reply" in
        *NOAUTH*) return 0 ;;
        *PONG*) return 1 ;;
    esac
    return 2
}

# Commande ssh d'un agent distant (prompts/<dir>/remote.ssh), tapée telle quelle
# dans un shell local par agent.sh. 0 si elle est sûre à taper : une ligne,
# « ssh » puis des mots sans métacaractère shell, sans option qui lance un
# programme local.
remote_ssh_command_valid() {
    local cmd=$1
    case "$cmd" in
        *$'\n'*|*$'\r'*) return 1 ;;
    esac
    [[ "$cmd" =~ ^ssh([[:blank:]]+[A-Za-z0-9_.@:/=%+,~-]+)+[[:blank:]]*$ ]] || return 1
    shopt -s nocasematch
    if [[ "$cmd" =~ (proxycommand|localcommand|knownhostscommand) ]]; then
        shopt -u nocasematch
        return 1
    fi
    shopt -u nocasematch
    return 0
}

# Secrets du bridge (REDIS_PASSWORD, HEALTH_TOKEN) : JAMAIS tapés dans le pane.
# La ligne de lancement envoyée par `tmux send-keys` reste à l'écran de la
# fenêtre « bridge », passe dans l'argv du client tmux (lisible par tout
# compte local) et finit dans l'historique du shell du pane. Le bridge lit
# lui-même setup/secrets.cfg (agent.py : _load_local_secrets) ; cette fonction
# n'imprime que le préfixe `env -u …` qui écarte une valeur périmée héritée du
# serveur tmux. Une valeur fournie par le seul environnement de l'appelant
# (absente de secrets.cfg) passe par l'environnement de la session tmux : à
# appeler AVANT de créer la fenêtre du bridge.
# bridge_secret_prefix <session>
bridge_secret_prefix() {
    local session=$1 key prefix="env"
    local secrets="${BASE_DIR:-}/setup/secrets.cfg"
    for key in REDIS_PASSWORD HEALTH_TOKEN; do
        if [ -f "$secrets" ] && grep -q "^${key}=" "$secrets" 2>/dev/null; then
            tmux set-environment -t "$session" -u "$key" 2>/dev/null || true
            prefix+=" -u $key"
        elif [ -n "${!key:-}" ]; then
            tmux set-environment -t "$session" "$key" "${!key}" 2>/dev/null || true
        else
            prefix+=" -u $key"
        fi
    done
    printf '%s' "$prefix"
}

# Boucle verify du bridge : opt-in de LANCEMENT (voir agent.py VERIFY_ENABLED).
# N'imprime que la forme littérale — la valeur de l'appelant n'est jamais
# recopiée dans la ligne tapée.
bridge_verify_flag() {
    case "${VERIFY_ENABLE:-}" in
        1|true|yes|on|TRUE|YES|ON) printf 'VERIFY_ENABLE=1 ' ;;
    esac
    # Échappatoire du garde « pane 0 = shell » (agent.py PASTE_INTO_SHELL_ALLOWED).
    case "${BRIDGE_PASTE_INTO_SHELL:-}" in
        1|true|yes|on|TRUE|YES|ON) printf 'BRIDGE_PASTE_INTO_SHELL=1 ' ;;
    esac
}

# Coordinateur d'un triangle NNN-YZZ : NNN-1ZZ.
# Retourne 1 pour un ID global ou pour le coordinateur lui-même.
triangle_master_id() {
    local agent_id="$1" triangle member suffix master
    if [[ ! "$agent_id" =~ ^([0-9]{3})-([0-9]{3})$ ]]; then
        return 1
    fi
    triangle="${BASH_REMATCH[1]}"
    member="${BASH_REMATCH[2]}"
    suffix="${member:1:2}"
    master="${triangle}-1${suffix}"
    [ "$agent_id" != "$master" ] || return 1
    printf '%s\n' "$master"
}

# Triangle auto-resolve — règle partagée send.sh / done.sh.
# Depuis un émetteur en triangle (NNN-XXX), une cible nue YYY est résolue en
# NNN-YYY (même triangle), avec priorité par vivacité tmux :
#   0. cible préfixée `=` (ex. `=100`) → JAMAIS résolue : adressage global
#      explicite. L'auto-resolve est un raccourci de confort ; sans cette
#      échappatoire, un Master global devenait structurellement injoignable
#      depuis un triangle dont le coordinateur local tourne ;
#   1. NNN-YYY tourne  → résolu (raccourci intra-triangle) ;
#   2. sinon YYY tourne → cible nue conservée (plan global, ex. Master 100 —
#      un triangle doit pouvoir signaler hors triangle, cf. z21 « Master +
#      Dev + Master 100 ») ;
#   3. sinon, si NNN-YYY est un membre connu (prompt présent) → résolu ;
#      sinon cible nue conservée : une simple fenêtre de redémarrage de
#      l'agent global ne doit pas détourner le message vers une inbox de
#      triangle que personne ne démarrera jamais.
# Cible finale sur stdout ; le WARNING éventuel part sur stderr.
resolve_triangle_target() {
    local from="$1" to="$2" caller="${3:-send.sh}"
    local triangle resolved base_dir
    # Adressage global explicite : `=YYY` court-circuite l'auto-resolve.
    if [[ "$to" == =* ]]; then
        printf '%s\n' "${to#=}"
        return
    fi
    if [[ "$from" =~ ^([0-9]+)-[0-9]+$ ]]; then
        triangle="${BASH_REMATCH[1]}"
        if [[ "$to" =~ ^[0-9]+$ ]]; then
            resolved="${triangle}-${to}"
            if tmux has-session -t "=$(agent_session_name "$resolved")" 2>/dev/null; then
                echo "[$caller] WARNING: auto-resolved $to -> $resolved (sender $from is in triangle $triangle)" >&2
                to="$resolved"
            elif ! tmux has-session -t "=$(agent_session_name "$to")" 2>/dev/null; then
                # Aucune des deux sessions ne tourne : ne résoudre que si le
                # membre de triangle existe réellement dans les prompts.
                base_dir="${BASE_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
                if compgen -G "$base_dir/prompts/${triangle}*/${resolved}*" >/dev/null 2>&1; then
                    echo "[$caller] WARNING: auto-resolved $to -> $resolved (sender $from is in triangle $triangle)" >&2
                    to="$resolved"
                else
                    echo "[$caller] WARNING: $to conservé (aucun membre $resolved connu ; l'inbox globale sera rejouée)" >&2
                fi
            fi
        fi
    fi
    printf '%s\n' "$to"
}

# ── Session CLI sauvegardée à l'arrêt : prompts/<dir>/<id>.session ──────────
#
# `agent.sh stop` quitte un CLI au repos par sa commande de sortie, lit
# l'identifiant de session qu'il imprime et l'écrit ici ; le start suivant
# reprend cette session si le profil et le moteur n'ont pas changé.
# Trois lignes :
#   <profil>        profil EFFECTIF du process (claude3a, codex1a…)
#   <moteur>        un moteur de ENGINES
#   <identifiant>   UUID de la session
# Lu au chemin EXACT, jamais en cascade comme .model/.login : un satellite
# 300-100 ne reprend jamais la session de 300. Fichier d'état local : ignoré
# par git, jamais synchronisé vers le hub.
# Requiert engines.sh (engine_is_valid, engine_session_id_is_valid).

# Répertoire de prompts de l'agent : parmi prompts/NNN et prompts/NNN-*, celui
# qui porte ses fichiers (.md, .history, -system.md, .session), sinon le
# premier existant, sinon prompts/ (agents à plat).
# agent_prompt_dir <agent_id> <prompts_dir>
agent_prompt_dir() {
    local id="$1" prompts="$2" base="${1%%-*}" dir first=""
    for dir in "$prompts/$base" "$prompts/$base"-*/; do
        dir="${dir%/}"
        [ -d "$dir" ] || continue
        [ -n "$first" ] || first="$dir"
        if [ -e "$dir/$id.md" ] || [ -e "$dir/$id.history" ] \
            || [ -e "$dir/$id-system.md" ] || [ -e "$dir/$id.session" ]; then
            printf '%s\n' "$dir"
            return 0
        fi
    done
    printf '%s\n' "${first:-$prompts}"
}

# agent_session_file <agent_id> <prompts_dir>
agent_session_file() {
    printf '%s/%s.session\n' "$(agent_prompt_dir "$1" "$2")" "$1"
}

# Écrit le fichier : mode 600, remplacement atomique. rc 1 si une valeur est
# invalide (rien n'est écrit).
# session_file_write <file> <profil> <moteur> <identifiant>
session_file_write() {
    local file="$1" profile="$2" cli="$3" sid="$4" tmp
    [[ "$profile" =~ ^[A-Za-z0-9_-]+$ ]] || return 1
    engine_is_valid "$cli" || return 1
    engine_session_id_is_valid "$sid" || return 1
    tmp=$(mktemp "${file}.XXXXXX") || return 1
    chmod 600 "$tmp"
    printf '%s\n%s\n%s\n' "$profile" "$cli" "$sid" > "$tmp" && mv -f "$tmp" "$file"
}

# Identifiant de la session en cours relevé AU DÉMARRAGE (commande de statut
# du CLI) et écrit aussitôt — sécurité en plus de la sortie : un arrêt qui ne
# peut pas le relire (agent occupé, commandes en fond, CLI qui ne quitte pas)
# laisse un fichier qui pointe déjà la conversation en cours. Profil : celui
# du PROCESS, comme à l'arrêt.
# session_record_at_start <agent_id> <session> <cli> <prompts_dir>
#   rc 0 = identifiant écrit (stdout), 1 = non relevé, 2 = profil illisible,
#   3 = écriture impossible, 4 = saisie indisponible après le panneau de statut
session_record_at_start() {
    local agent_id="$1" session="$2" cli="$3" prompts_dir="$4" sid profile
    sid=$(engine_status_session_id "$session" "$cli") || return $?
    profile=$(engine_running_profile "$session" "$cli") || return 2
    session_file_write "$(agent_session_file "$agent_id" "$prompts_dir")" \
        "$(basename "$profile")" "$cli" "$sid" || return 3
    printf '%s\n' "$sid"
}

# Identifiant à reprendre pour ce profil et ce moteur.
# rc 0 : identifiant sur stdout ; rc 1 : pas de fichier ;
# rc 2 : fichier qui ne colle pas, raison sur stdout.
# session_file_resume_id <file> <profil> <moteur>
session_file_resume_id() {
    local file="$1" want_profile="$2" want_cli="$3"
    local profile="" cli="" sid="" extra=""
    [ -f "$file" ] || return 1
    { IFS= read -r profile; IFS= read -r cli; IFS= read -r sid; IFS= read -r extra; } \
        < "$file" || true
    if [ -z "$profile" ] || [ -n "$extra" ] || ! engine_is_valid "$cli" \
        || ! engine_session_id_is_valid "$sid"; then
        echo "fichier illisible"
        return 2
    fi
    if [ "$cli" != "$want_cli" ]; then
        echo "moteur $cli enregistré, $want_cli configuré"
        return 2
    fi
    if [ "$profile" != "$want_profile" ]; then
        echo "profil $profile enregistré, ${want_profile:-(aucun)} configuré"
        return 2
    fi
    printf '%s\n' "$sid"
}

# Archive le fichier dans removed/ (jamais de suppression) et écrit sa
# destination. Un fichier écarté ne doit plus resservir après un arrêt fait
# sans sauvegarde.
# session_file_archive <file> <removed_dir>
session_file_archive() {
    local file="$1" removed="$2" dest
    [ -e "$file" ] || return 0
    mkdir -p "$removed" || return 1
    dest="$removed/$(date +%Y%m%d_%H%M%S)_$(basename "$file")"
    [ -e "$dest" ] && dest="$dest.$$"
    mv "$file" "$dest" && printf '%s\n' "$dest"
}
