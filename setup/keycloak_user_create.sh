#!/bin/bash
# keycloak_user_create.sh - Create a Keycloak user with password
# Usage: ./setup/keycloak_user_create.sh <username> <password|-> [admin|operator|viewer]
#
#   <password>  « - » : lu sur stdin (saisie masquée au terminal). À préférer :
#               un mot de passe en argument reste visible dans ps et dans
#               l'historique du shell.
#   [rôle]      rôle realm appliqué par le backend (admin > operator > viewer).
#               Sans rôle, rien ne change : le compte n'a aucun rôle et reçoit
#               MA_DEFAULT_ROLE (« admin » par défaut) — voir setup/KEYCLOAK.md.

set -e

RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'
BLUE='\033[0;34m'; NC='\033[0m'

log_info() { echo -e "${BLUE}[INFO]${NC} $1"; }
log_ok() { echo -e "${GREEN}[OK]${NC} $1"; }
log_warn() { echo -e "${YELLOW}[WARN]${NC} $1"; }
log_error() { echo -e "${RED}[ERROR]${NC} $1"; }

USERNAME="${1:-}"
PASSWORD="${2:-}"
ROLE="${3:-}"

if [ -z "$USERNAME" ] || [ -z "$PASSWORD" ]; then
    echo "Usage: $0 <username> <password|-> [admin|operator|viewer]"
    echo ""
    echo "Example: $0 dev1 - admin     # password read from stdin"
    exit 1
fi

# ══ BLOC COMMUN keycloak_*.sh — début ════════════════════════════════════════
# Identique dans keycloak_user_create.sh, keycloak_user_delete.sh,
# keycloak_user_list.sh et keycloak_passwd_modify.sh ; l'identité des quatre
# copies est verrouillée par tests/test_keycloak_setup_hardening.py. Modifier
# les quatre ensemble.
#
# Relevé mx9 2026-12-05 (F-12) — trois règles :
#   1. setup/secrets.cfg est LU, jamais exécuté (ni source ni eval) : une
#      valeur « $(…) » reste du texte, et seules les clés Keycloak en sortent ;
#   2. aucun secret en argument d'un processus — ps et /proc/*/cmdline sont
#      lisibles par tous les comptes de la machine. Mots de passe et jetons
#      voyagent par stdin ou par un descripteur de fichier ;
#   3. formulaires, JSON et URL sortent d'un encodeur, jamais d'une
#      concaténation : un « " » dans un mot de passe ne change plus le JSON,
#      un « / » dans un nom ne change plus l'URL.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SECRETS_FILE="$SCRIPT_DIR/secrets.cfg"
SECRETS_LIB="$SCRIPT_DIR/../scripts/secrets.sh"

# kc_load_secrets CLÉ… — prend ces clés dans $SECRETS_FILE, et elles seules.
# Le fichier est lu par load_secrets_cfg (scripts/secrets.sh), le lecteur
# commun à infra.sh, agent.sh et web.sh : chaque ligne CLÉ=valeur est prise
# littéralement, rien n'est évalué. Ce lecteur exporte TOUTES les clés du
# fichier ; il tourne donc dans un sous-shell, d'où ne sortent que les clés
# demandées : une ligne PATH=…, USERNAME=… ou KC_PY=… du fichier ne peut ni
# détourner une commande ni remplacer une variable déjà contrôlée. Comme
# avant, le fichier prime sur l'environnement.
# Même fonction dans install_keycloak.sh, verrouillée par le même test.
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

# Nom de compte ou de realm : il entre dans des URL, donc alphabet fermé —
# ^[A-Za-z0-9][A-Za-z0-9._@-]{0,62}$, écrit sans intervalle pour ne pas
# dépendre de la locale.
kc_valid_name() {
    local alnum='ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789'
    case "$1" in
        ""|[!$alnum]*|*[!$alnum._@-]*) return 1 ;;
    esac
    [ "${#1}" -le 63 ]
}

# Identifiant renvoyé par Keycloak : forme d'UUID exigée avant de le placer
# dans le chemin d'une URL.
kc_is_uuid() {
    local h='[0123456789abcdefABCDEF]'
    case "$1" in
        $h$h$h$h$h$h$h$h-$h$h$h$h-$h$h$h$h-$h$h$h$h-$h$h$h$h$h$h$h$h$h$h$h$h) return 0 ;;
    esac
    return 1
}

# Encodeurs — code Python STATIQUE. Les valeurs arrivent sur stdin, terminées
# par NUL : jamais interpolées dans le code, jamais en argument de python3.
#   form      nom\0valeur\0…          formulaire encodé (corps ou query)
#   user      nom\0mot de passe\0     compte Keycloak à créer
#   password  mot de passe\0          CredentialRepresentation
#   role      nom\0                   rôle realm à créer
#   rolemap   JSON du rôle\0nom\0     corps du role-mapping, si le nom concorde
#   actionoff JSON d'une action\0     la même action requise, désactivée —
#                                     seulement VERIFY_PROFILE encore active
KC_PY='
import json, sys, urllib.parse
f = [x.decode("utf-8") for x in sys.stdin.buffer.read().split(b"\0")[:-1]]
mode = sys.argv[1]
if mode == "form":
    out = urllib.parse.urlencode(list(zip(f[0::2], f[1::2])))
elif mode == "user":
    out = json.dumps({"username": f[0], "enabled": True, "credentials": [
        {"type": "password", "value": f[1], "temporary": False}]})
elif mode == "password":
    out = json.dumps({"type": "password", "value": f[0], "temporary": False})
elif mode == "role":
    out = json.dumps({"name": f[0]})
elif mode == "rolemap":
    role = json.loads(f[0])
    if role["name"] != f[1]:
        sys.exit(1)
    out = json.dumps([{"id": role["id"], "name": role["name"]}])
elif mode == "actionoff":
    action = json.loads(f[0])
    if action.get("alias") != "VERIFY_PROFILE" or action.get("enabled") is not True:
        sys.exit(1)
    action["enabled"] = False
    out = json.dumps(action)
else:
    sys.exit(2)
sys.stdout.write(out)
'
kc_encode() {   # kc_encode <mode> valeur…
    local mode="$1"
    shift
    printf '%s\0' "$@" | python3 -c "$KC_PY" "$mode"
}

# Réglages : secrets.cfg (lu, pas exécuté), sinon environnement, sinon défaut.
# Le repli « admin » du mot de passe est gardé : une installation encore dans
# cet état doit pouvoir en sortir avec ces scripts (kc_admin_token l'annonce).
kc_config() {
    kc_load_secrets KEYCLOAK_URL KEYCLOAK_HEALTH_URL KEYCLOAK_ADMIN KEYCLOAK_ADMIN_PASSWORD KEYCLOAK_REALM
    KEYCLOAK_URL="${KEYCLOAK_URL:-http://localhost:8080}"
    KEYCLOAK_ADMIN="${KEYCLOAK_ADMIN:-admin}"
    KEYCLOAK_ADMIN_PASSWORD="${KEYCLOAK_ADMIN_PASSWORD:-admin}"
    REALM="${KEYCLOAK_REALM:-multi-agent}"
    if ! kc_valid_name "$REALM"; then
        log_error "Invalid KEYCLOAK_REALM (letters, digits, . _ @ - only)"
        exit 1
    fi
}

# Jeton admin (realm master) dans ADMIN_TOKEN. Le mot de passe voyage dans le
# corps de la requête, que curl lit sur stdin.
KC_DEFAULT_ADMIN_WARNED=""
kc_admin_token() {
    TOKEN_RESP=$(kc_encode form grant_type password client_id admin-cli \
                     username "$KEYCLOAK_ADMIN" password "$KEYCLOAK_ADMIN_PASSWORD" \
        | curl -s --max-time 10 --data-binary @- \
              "$KEYCLOAK_URL/realms/master/protocol/openid-connect/token" 2>/dev/null) || true
    ADMIN_TOKEN=$(printf '%s' "$TOKEN_RESP" \
        | python3 -c 'import json, sys; print(json.load(sys.stdin).get("access_token", ""))' 2>/dev/null) || true
    # Le jeton part dans un en-tête HTTP : alphabet d'un JWT, rien d'autre.
    case "$ADMIN_TOKEN" in
        ""|*[!A-Za-z0-9._~+/=-]*)
            ADMIN_TOKEN=""
            # secrets.cfg n'est plus évalué par le shell : « $ » y est littéral.
            case "$KEYCLOAK_ADMIN_PASSWORD" in
                *[\$\`\\]*) log_warn "KEYCLOAK_ADMIN_PASSWORD contains \$, a backquote or a backslash: secrets.cfg is read literally (no shell expansion)" ;;
            esac
            # Cas relevé en service : secrets.cfg fort, Keycloak resté en admin/admin.
            log_info "secrets.cfg only sets the admin password when Keycloak is first created — setup/KEYCLOAK.md, « Mot de passe admin de Keycloak »"
            return 1 ;;
    esac
    # Keycloak vient d'accepter un mot de passe par défaut PUBLIÉ (console
    # créée en admin/admin jusqu'à v3.3.2, ou repli de kc_config). Le script
    # continue — c'est avec lui que l'opérateur sort de cet état — mais le
    # dit, une fois par exécution.
    case "$KEYCLOAK_ADMIN_PASSWORD" in
        admin|changeme)
            if [ -z "$KC_DEFAULT_ADMIN_WARNED" ]; then
                KC_DEFAULT_ADMIN_WARNED=1
                log_warn "The Keycloak admin password is a published default: change it — setup/KEYCLOAK.md, « Mot de passe admin de Keycloak »"
            fi ;;
    esac
}

# Appel de l'API admin. curl lit l'en-tête Authorization dans un descripteur
# (substitution de processus), pas sur sa ligne de commande ; stdin reste
# libre pour un corps passé par « --data-binary @- ».
kc_curl() {
    curl -s --max-time 10 -H @<(printf 'Authorization: Bearer %s\n' "$ADMIN_TOKEN") "$@"
}

# Identifiant du compte $1, vide s'il n'existe pas. Correspondance EXACTE :
# exact=true côté Keycloak, nom recomparé ici, forme d'UUID exigée.
kc_user_id() {
    local resp id
    resp=$(kc_curl "$KEYCLOAK_URL/admin/realms/$REALM/users?$(kc_encode form username "$1" exact true)" 2>/dev/null) || true
    id=$(printf '%s' "$resp" | python3 -c '
import json, sys
users = json.load(sys.stdin)
ids = [str(u.get("id")) for u in users if isinstance(u, dict)
       and str(u.get("username", "")).lower() == sys.argv[1].lower()]
print(ids[0] if len(ids) == 1 else "")' "$1" 2>/dev/null) || true
    if kc_is_uuid "$id"; then printf '%s' "$id"; fi
}

# Mot de passe de la variable $1 : « - » = lu sur stdin (une ligne, sans écho
# au terminal). Donné en argument, il reste visible dans ps et l'historique.
kc_password_arg() {
    local pw="${!1}"
    if [ "$pw" = "-" ]; then
        pw=""
        IFS= read -rs -p "Password: " pw || true
        if [ -t 0 ]; then echo >&2; fi
        printf -v "$1" '%s' "$pw"
    else
        log_warn "Password given as an argument: visible in ps and in the shell history — pass '-' to read it from stdin"
    fi
}

# Refuse un mot de passe vide, court, par défaut ou égal au nom du compte.
# « viewer123 » : mot de passe publié du compte viewer des releases <= v3.3.2,
# que le relais de login du dashboard refuse quel que soit le compte
# (web/backend/multi_agent/default_credentials.py).
kc_check_password() {   # kc_check_password <compte> <mot de passe>
    local lower
    lower=$(printf '%s' "$2" | tr '[:upper:]' '[:lower:]')
    if [ "${#2}" -lt 8 ]; then
        log_error "Password refused: at least 8 characters required"
    elif [ "$lower" = "changeme" ] || [ "$lower" = "password" ] || [ "$lower" = "admin" ] \
        || [ "$lower" = "viewer123" ]; then
        log_error "Password refused: published default (changeme, password, admin, viewer123)"
    elif [ "$lower" = "$(printf '%s' "$1" | tr '[:upper:]' '[:lower:]')" ]; then
        log_error "Password refused: same as the username"
    else
        return 0
    fi
    return 1
}

# Un compte fait d'un nom et d'un mot de passe ne peut pas se connecter tant
# que le realm exige un profil complet : c'est l'action requise VERIFY_PROFILE,
# active par défaut dans un realm importé par Keycloak >= 24 (e-mail, prénom et
# nom obligatoires). Le dashboard ne se connecte que par mot de passe (direct
# grant) : aucune page ne peut y compléter un profil, et Keycloak répond
# « Account is not fully set up » à chaque login. kc_disable_verify_profile
# désactive cette action dans le realm. Retourne 0 seulement si elle vient de
# l'être (204) ; 1 si elle l'était déjà ou si rien n'a pu être fait.
kc_disable_verify_profile() {
    local url="$KEYCLOAK_URL/admin/realms/$REALM/authentication/required-actions/VERIFY_PROFILE"
    local rep body code
    rep=$(kc_curl "$url" 2>/dev/null) || return 1
    body=$(kc_encode actionoff "$rep" 2>/dev/null) || return 1
    [ -n "$body" ] || return 1
    code=$(printf '%s' "$body" | kc_curl -o /dev/null -w "%{http_code}" -X PUT \
        -H "Content-Type: application/json" --data-binary @- "$url" 2>/dev/null) || return 1
    [ "$code" = "204" ]
}

# Test de login du compte $1 avec le mot de passe $2 (direct grant du client
# du dashboard) ; réponse brute dans LOGIN_RESP, 0 si un jeton est rendu.
# Réponse « Account is not fully set up » : si VERIFY_PROFILE en est la cause,
# l'action est désactivée dans le realm et le test rejoué UNE fois.
# LOGIN_NOT_SET_UP=1 quand le compte reste refusé pour cette raison.
LOGIN_RESP=""
LOGIN_NOT_SET_UP=""
kc_login_test() {
    local attempt
    LOGIN_NOT_SET_UP=""
    for attempt in 1 2; do
        LOGIN_RESP=$(kc_encode form grant_type password client_id multi-agent-web \
                         username "$1" password "$2" \
            | curl -s --max-time 10 --data-binary @- \
                  "$KEYCLOAK_URL/realms/$REALM/protocol/openid-connect/token" 2>/dev/null) || true
        case "$LOGIN_RESP" in
            *'"access_token"'*) return 0 ;;
            *"not fully set up"*) ;;
            *) return 1 ;;
        esac
        LOGIN_NOT_SET_UP=1
        [ "$attempt" = 1 ] || break
        kc_admin_token || break
        kc_disable_verify_profile || break
        log_warn "Realm '$REALM' asked every account for a complete profile (e-mail, first and last name: required action VERIFY_PROFILE), which a password login can never fill in — disabled in the realm"
        LOGIN_NOT_SET_UP=""
    done
    return 1
}
# ══ BLOC COMMUN keycloak_*.sh — fin ══════════════════════════════════════════

# Corps du role-mapping pour $ROLE ([{"id": …, "name": …}]), vide si le rôle
# n'existe pas dans le realm.
realm_role_mapping() {
    local rep
    rep=$(kc_curl "$KEYCLOAK_URL/admin/realms/$REALM/roles/$ROLE" 2>/dev/null) || true
    kc_encode rolemap "$rep" "$ROLE" 2>/dev/null || true
}

# ── Arguments : tout est contrôlé AVANT le premier appel réseau ──
if ! kc_valid_name "$USERNAME"; then
    log_error "Invalid username: 1 to 63 characters among letters, digits, . _ @ - (the first one a letter or a digit)"
    exit 1
fi
case "$ROLE" in
    ""|admin|operator|viewer) ;;
    *)
        log_error "Invalid role (expected: admin, operator or viewer)"
        exit 1
        ;;
esac
kc_password_arg PASSWORD
kc_check_password "$USERNAME" "$PASSWORD" || exit 1

kc_config

# Check Keycloak
log_info "Checking Keycloak at $KEYCLOAK_URL..."
HTTP_CODE=$(curl -s -o /dev/null -w "%{http_code}" --max-time 5 "${KEYCLOAK_HEALTH_URL:-http://localhost:9000}/health/ready" 2>/dev/null || echo "000")
if [ "$HTTP_CODE" != "200" ]; then
    log_error "Keycloak is not reachable (HTTP $HTTP_CODE)"
    exit 1
fi
log_ok "Keycloak is up"

# Get admin token
log_info "Getting admin token..."
if ! kc_admin_token; then
    log_error "Failed to get admin token. Check admin credentials."
    exit 1
fi
log_ok "Admin token obtained"

# Check user doesn't already exist
if [ -n "$(kc_user_id "$USERNAME")" ]; then
    log_error "User '$USERNAME' already exists in realm '$REALM'"
    exit 1
fi

# Rôle realm : lu (créé s'il manque) AVANT le compte, pour ne jamais laisser
# un compte sans le rôle demandé — il recevrait MA_DEFAULT_ROLE.
ROLE_MAPPING=""
if [ -n "$ROLE" ]; then
    ROLE_MAPPING=$(realm_role_mapping)
    if [ -z "$ROLE_MAPPING" ]; then
        log_info "Realm role '$ROLE' not found — creating it..."
        kc_encode role "$ROLE" | kc_curl -o /dev/null -X POST \
            -H "Content-Type: application/json" --data-binary @- \
            "$KEYCLOAK_URL/admin/realms/$REALM/roles" 2>/dev/null || true
        ROLE_MAPPING=$(realm_role_mapping)
    fi
    if [ -z "$ROLE_MAPPING" ]; then
        log_error "Cannot read or create realm role '$ROLE' — no account created"
        exit 1
    fi
fi

# Create user
log_info "Creating user '$USERNAME' in realm '$REALM'..."
USER_JSON=$(kc_encode user "$USERNAME" "$PASSWORD" 2>/dev/null) || USER_JSON=""
if [ -z "$USER_JSON" ]; then
    log_error "Cannot encode the account (the password must be valid UTF-8)"
    exit 1
fi
CREATE_RESP=$(printf '%s' "$USER_JSON" | kc_curl -o /dev/null -w "%{http_code}" \
    -X POST \
    -H "Content-Type: application/json" \
    --data-binary @- \
    "$KEYCLOAK_URL/admin/realms/$REALM/users" 2>/dev/null) || true

if [ "$CREATE_RESP" = "201" ]; then
    log_ok "User '$USERNAME' created"
else
    log_error "Failed to create user (HTTP $CREATE_RESP)"
    exit 1
fi

# Assign the realm role
if [ -n "$ROLE" ]; then
    USER_ID=$(kc_user_id "$USERNAME")
    MAP_RESP="000"
    if [ -n "$USER_ID" ]; then
        MAP_RESP=$(printf '%s' "$ROLE_MAPPING" | kc_curl -o /dev/null -w "%{http_code}" \
            -X POST \
            -H "Content-Type: application/json" \
            --data-binary @- \
            "$KEYCLOAK_URL/admin/realms/$REALM/users/$USER_ID/role-mappings/realm" 2>/dev/null) || true
    fi
    if [ "$MAP_RESP" = "204" ]; then
        log_ok "Realm role '$ROLE' assigned to '$USERNAME'"
    else
        log_error "Failed to assign realm role '$ROLE' (HTTP $MAP_RESP)"
        # Sans rôle, le compte recevrait MA_DEFAULT_ROLE (admin par défaut) :
        # il est retiré plutôt que laissé avec un autre niveau que demandé.
        DEL_RESP="000"
        if [ -n "$USER_ID" ]; then
            DEL_RESP=$(kc_curl -o /dev/null -w "%{http_code}" -X DELETE \
                "$KEYCLOAK_URL/admin/realms/$REALM/users/$USER_ID" 2>/dev/null) || true
        fi
        if [ "$DEL_RESP" = "204" ]; then
            log_error "User '$USERNAME' removed again — nothing was created"
        else
            log_error "User '$USERNAME' EXISTS WITHOUT ROLE (MA_DEFAULT_ROLE applies) — delete it: ./setup/keycloak_user_delete.sh $USERNAME"
        fi
        exit 1
    fi
else
    log_info "No role given: '$USERNAME' has no realm role and gets MA_DEFAULT_ROLE from the backend ('admin' unless configured)"
fi

# Test login + verify JWT contains preferred_username
log_info "Testing login..."
kc_login_test "$USERNAME" "$PASSWORD" || true

ACCESS_TOKEN=$(printf '%s' "$LOGIN_RESP" | python3 -c "import sys,json; print(json.load(sys.stdin).get('access_token',''))" 2>/dev/null) || true

if [ -z "$ACCESS_TOKEN" ] && [ -n "$LOGIN_NOT_SET_UP" ]; then
    log_warn "User created, but Keycloak refuses its login: « Account is not fully set up » (a required action is pending on the account, or the realm asks for profile fields)"
    log_warn "  The dashboard cannot sign this account in until that is fixed: setup/KEYCLOAK.md, « Account is not fully set up »"
elif [ -z "$ACCESS_TOKEN" ]; then
    log_info "User created but login test failed (client 'multi-agent-web' may not be configured)"
else
    # Decode JWT and check preferred_username
    JWT_USERNAME=$(printf '%s' "$ACCESS_TOKEN" | cut -d. -f2 | python3 -c "
import sys,base64,json
b = sys.stdin.read().strip()
b += '=' * (-len(b) % 4)
payload = json.loads(base64.urlsafe_b64decode(b))
print(payload.get('preferred_username', ''))
" 2>/dev/null) || true

    if [ "$JWT_USERNAME" = "$USERNAME" ]; then
        log_ok "Login test passed — JWT contains preferred_username='$USERNAME'"
    else
        log_info "Login OK but JWT missing preferred_username (got: '$JWT_USERNAME')"
        log_info "Fixing: adding 'profile' scope to client..."

        # Get admin token (le premier a pu expirer)
        if kc_admin_token; then
            # Get client UUID
            FIX_CLIENT=$(kc_curl "$KEYCLOAK_URL/admin/realms/$REALM/clients?clientId=multi-agent-web" 2>/dev/null \
                | python3 -c "import sys,json; c=json.load(sys.stdin); print(c[0]['id'] if c else '')" 2>/dev/null) || true

            # Check if profile scope exists, create if not
            PROFILE_ID=$(kc_curl "$KEYCLOAK_URL/admin/realms/$REALM/client-scopes" 2>/dev/null \
                | python3 -c "import sys,json; [print(s['id']) for s in json.load(sys.stdin) if s['name']=='profile']" 2>/dev/null) || true

            if [ -z "$PROFILE_ID" ]; then
                kc_curl -X POST -H "Content-Type: application/json" \
                    "$KEYCLOAK_URL/admin/realms/$REALM/client-scopes" \
                    -d '{"name":"profile","protocol":"openid-connect","attributes":{"include.in.token.scope":"true"}}' >/dev/null 2>&1 || true

                PROFILE_ID=$(kc_curl "$KEYCLOAK_URL/admin/realms/$REALM/client-scopes" 2>/dev/null \
                    | python3 -c "import sys,json; [print(s['id']) for s in json.load(sys.stdin) if s['name']=='profile']" 2>/dev/null) || true

                if kc_is_uuid "$PROFILE_ID"; then
                    kc_curl -X POST -H "Content-Type: application/json" \
                        "$KEYCLOAK_URL/admin/realms/$REALM/client-scopes/$PROFILE_ID/protocol-mappers/models" \
                        -d '{"name":"preferred_username","protocol":"openid-connect","protocolMapper":"oidc-usermodel-attribute-mapper","config":{"user.attribute":"username","claim.name":"preferred_username","jsonType.label":"String","id.token.claim":"true","access.token.claim":"true","userinfo.token.claim":"true"}}' >/dev/null 2>&1 || true
                fi
            fi

            # Les deux identifiants entrent dans un chemin d'URL : UUID exigé.
            if kc_is_uuid "$FIX_CLIENT" && kc_is_uuid "$PROFILE_ID"; then
                kc_curl -X PUT \
                    "$KEYCLOAK_URL/admin/realms/$REALM/clients/$FIX_CLIENT/default-client-scopes/$PROFILE_ID" >/dev/null 2>&1 || true
                log_ok "Profile scope fixed — logout/login to get username in JWT"
            fi
        fi
    fi
fi

echo ""
log_ok "Done. User '$USERNAME' created in realm '$REALM'."
