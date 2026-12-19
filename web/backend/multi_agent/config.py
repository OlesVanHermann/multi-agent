"""Configuration du dashboard : variables d'environnement et constantes (B1)."""

import os
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

# A6 : source unique du format d'ID agent (scripts/agent-bridge/ids.py)
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts" / "agent-bridge"))
from ids import AGENT_ID_PATTERN, AGENT_ID_RE, is_valid_agent_id  # noqa: E402,F401

# Secrets d'ADMINISTRATION que le backend n'utilise pas : retirés de son
# environnement, donc de celui de tout ce qu'il lance (serveur tmux et panes
# des agents, agent.sh, planificateur). Sous systemd,
# EnvironmentFile=setup/secrets.cfg lui donne toutes les clés du fichier ; le
# premier « tmux new-session » les léguait alors à chaque agent.
# Même liste que MA_SECRETS_NOT_EXPORTED (scripts/secrets.sh).
ADMIN_SECRET_KEYS = ("KEYCLOAK_ADMIN_PASSWORD", "KEYCLOAK_DB_PASSWORD",
                     "KC_BOOTSTRAP_ADMIN_PASSWORD", "KC_DB_PASSWORD")
for _admin_key in ADMIN_SECRET_KEYS:
    os.environ.pop(_admin_key, None)

# Frontend static files path
FRONTEND_DIR = os.environ.get("FRONTEND_DIR", "../frontend/dist")

# Keycloak URL for auth proxy
KEYCLOAK_URL = os.environ.get("KEYCLOAK_URL", "http://localhost:8080")
KEYCLOAK_REALM = os.environ.get("KEYCLOAK_REALM", "multi-agent")
KEYCLOAK_JWKS_URL = f"{KEYCLOAK_URL}/realms/{KEYCLOAK_REALM}/protocol/openid-connect/certs"
_EXPECTED_AUDIENCE = os.environ.get("KEYCLOAK_CLIENT_ID", "multi-agent-web")
# Issuer attendu dans les JWT. Derrière un reverse proxy public (TLS),
# Keycloak émet l'issuer du domaine public (KC_HOSTNAME) alors que
# KEYCLOAK_URL reste l'URL interne (JWKS, proxy /auth) : KEYCLOAK_PUBLIC_URL
# découple les deux ; KEYCLOAK_ISSUER = override explicite complet.
_KEYCLOAK_PUBLIC_URL = os.environ.get("KEYCLOAK_PUBLIC_URL", "").rstrip("/")
_EXPECTED_ISSUER = (
    os.environ.get("KEYCLOAK_ISSUER")
    or f"{_KEYCLOAK_PUBLIC_URL or KEYCLOAK_URL}/realms/{KEYCLOAK_REALM}"
)

# Relais /auth/* (routers/system.py) : chemins Keycloak EXACTS relayés au
# navigateur, realm KEYCLOAK_REALM seulement. Le realm master et /admin ne
# sont joignables que sur 127.0.0.1:8080 ou par kcadm.sh dans le conteneur.
# Liste exacte, ni préfixe ni normalisation : le contrôle par préfixe laissait
# passer « openid-connect/../../../master/… » (relevé mx9 2026-11-22).
#
# Chaque chemin n'accepte que SA méthode : un GET sur …/logout ouvrait le
# logout « RP-initiated » de Keycloak (page HTML et redirection vers
# post_logout_redirect_uri servies sous l'origine du dashboard).
_KEYCLOAK_RELAY_METHODS = {
    f"realms/{KEYCLOAK_REALM}/protocol/openid-connect/token": frozenset({"POST"}),
    f"realms/{KEYCLOAK_REALM}/protocol/openid-connect/logout": frozenset({"POST"}),
    f"realms/{KEYCLOAK_REALM}/.well-known/openid-configuration": frozenset({"GET"}),
}
_KEYCLOAK_RELAY_PATHS = frozenset(_KEYCLOAK_RELAY_METHODS)
# Le dashboard n'utilise que ces deux grants (AuthProvider.jsx). Les autres
# (authorization_code, client_credentials, token-exchange, device…) et les
# autres clients du realm (admin-cli, account…) ne passent pas par le relais.
_KEYCLOAK_RELAY_GRANTS = frozenset({"password", "refresh_token"})

# Redis
REDIS_HOST = os.environ.get("REDIS_HOST", "localhost")
REDIS_PORT = int(os.environ.get("REDIS_PORT", 6379))
REDIS_PASSWORD = os.environ.get("REDIS_PASSWORD", "")

def agent_session(agent_id: str) -> str:
    return f"agent-{agent_id}"


def agent_key(agent_id: str) -> str:
    return f"agent:{agent_id}"


def agent_inbox(agent_id: str) -> str:
    return f"agent:{agent_id}:inbox"


def agent_outbox(agent_id: str) -> str:
    return f"agent:{agent_id}:outbox"

BASE_DIR = Path(os.environ.get("MA_BASE", Path.home() / "multi-agent"))
# sessions/ est un repertoire PROJET (jamais touche par upgrade.sh) — l'ancien
# emplacement web/panel-config.json etait efface par le rsync --delete de web/
# a chaque upgrade (overrides M/D perdus). Migration lazy dans _read_panel_config.
PANEL_CONFIG_PATH = BASE_DIR / "sessions" / "panel-config.json"
PANEL_CONFIG_PATH_LEGACY = BASE_DIR / "web" / "panel-config.json"

PROMPT_HISTORY_STREAM = "prompt:history"
CHAT_STREAM = "devchat"

# Contradictor (v3.2 expérimental) : désactivé tant que l'opérateur ne
# l'active pas explicitement. L'endpoint ne démarre ni ne relance aucun agent.
ECHO_OBSERVER_ENABLED = os.environ.get("MA_ECHO_OBSERVER_ENABLED", "1") == "1"

# Background cache
CACHE_REFRESH_INTERVAL = int(os.environ.get("CACHE_REFRESH_INTERVAL", "15"))  # seconds (normal)
CACHE_FAST_INTERVAL = 3  # seconds (when agent near compacting end)
COMPACTING_WAIT_SECS = 80  # wait this long before fast-polling for compacting end

# CORS et Origin des WebSockets.
#
# Défaut (ALLOWED_ORIGINS vide) : MÊME ORIGINE seulement. Le dashboard est
# servi par ce backend ; aucune requête cross-origin légitime n'existe.
# L'ancien défaut était « * » avec allow_credentials : Starlette renvoyait
# alors l'Origin du demandeur avec Allow-Credentials, et l'Origin des
# WebSockets n'était pas contrôlé. Un site « frère » (même domaine
# enregistrable, donc même site pour SameSite=Strict : autre sous-domaine,
# autre port) pouvait lire l'API et les terminaux avec la session de
# l'opérateur (relevé mx9, 2026-12-05).
#
# ALLOWED_ORIGINS=https://a.example,https://b.example ouvre ces origines.
# « * » reste accepté mais doit être écrit explicitement par l'opérateur.
_ALLOWED_ORIGINS_ENV = os.environ.get("ALLOWED_ORIGINS", "")
_ALLOWED_ORIGINS = [o.strip().rstrip("/") for o in _ALLOWED_ORIGINS_ENV.split(",") if o.strip()]
_ALLOW_ANY_ORIGIN = "*" in _ALLOWED_ORIGINS
_ALLOWED_ORIGINS_LOCAL_DEV = ["http://localhost:5173", "http://localhost:8050"]


def _host_only(value: str) -> str:
    """Nom d'hôte d'un en-tête Host / X-Forwarded-Host : sans port, en minuscules."""
    value = (value or "").strip().lower()
    if value.startswith("["):  # IPv6 littérale : [::1]:8050
        end = value.find("]")
        return value[1:end] if end != -1 else ""
    return value.rsplit(":", 1)[0] if ":" in value else value


def origin_is_same_host(origin: str, headers) -> bool:
    """True si l'Origin désigne l'hôte qui sert la requête.

    Comparaison sur le NOM D'HÔTE seul : derrière un proxy TLS le schéma vu
    par le backend est http, et `proxy_set_header Host $host` (nginx) retire
    le port. Les cookies ne sont de toute façon isolés ni par port ni par
    schéma. X-Forwarded-Host est accepté : le JS d'une page ne peut pas
    ajouter d'en-tête à une ouverture de WebSocket.
    """
    try:
        parts = urlsplit(origin)
        host = parts.hostname
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not host:
        return False
    served = set()
    for name in ("host", "x-forwarded-host"):
        for item in (headers.get(name) or "").split(","):
            served.add(_host_only(item))
    served.discard("")
    return host.lower() in served


def origin_allowed(origin: str, headers) -> bool:
    """Origin acceptée : liste explicite, origines de dev local, ou même hôte."""
    if _ALLOW_ANY_ORIGIN:
        return True
    normalized = (origin or "").strip().rstrip("/")
    if normalized in _ALLOWED_ORIGINS or normalized in _ALLOWED_ORIGINS_LOCAL_DEV:
        return True
    return origin_is_same_host(origin, headers)


# Rôles du realm (setup/KEYCLOAK.md) : appliqués côté serveur par
# auth.required_role_level. Un compte SANS aucun de ces rôles reçoit
# MA_DEFAULT_ROLE : « admin » par défaut, car setup/keycloak_user_create.sh
# a toujours créé des comptes sans rôle et ce sont les opérateurs en place.
# Durcir : MA_DEFAULT_ROLE=viewer (lecture seule) ou none (aucun accès),
# après avoir donné un rôle à chaque compte. Valeur inconnue = none.
ROLE_LEVELS = {"viewer": 1, "operator": 2, "admin": 3}
_DEFAULT_ROLE = os.environ.get("MA_DEFAULT_ROLE", "admin").strip().lower() or "admin"
DEFAULT_ROLE_LEVEL = {**ROLE_LEVELS, "none": 0}.get(_DEFAULT_ROLE, 0)
if _DEFAULT_ROLE not in ROLE_LEVELS and _DEFAULT_ROLE != "none":
    print(f"WARNING: MA_DEFAULT_ROLE='{_DEFAULT_ROLE}' inconnu (admin|operator|viewer|none) "
          "— les comptes sans rôle n'ont AUCUN accès")

# Corps JSON maximal des routes qui lisent le corps elles-mêmes (notes).
MAX_JSON_BODY_BYTES = 8 * 1024 * 1024

# HSTS, émis seulement sur une requête arrivée en HTTPS. 0 = désactivé.
HSTS_MAX_AGE = int(os.environ.get("MA_HSTS_MAX_AGE", "15552000"))

# Content-Security-Policy. Le dashboard est UN script module et UNE feuille de
# style servis par ce backend : aucun script en ligne, aucun tiers. La
# politique interdit donc tout script qui ne vient pas de cette origine — si
# un texte d'agent, de page crawlée ou de fichier devenait un jour du HTML, il
# ne s'exécuterait pas avec la session de l'opérateur. « {ws} » est remplacé
# par les sources ws:// et wss:// de l'hôte servi (les navigateurs anciens ne
# rangent pas les WebSockets sous 'self').
# MA_CSP remplace la politique ; MA_CSP= (vide) la désactive.
_DEFAULT_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; font-src 'self' data:; connect-src 'self'{ws}; "
    "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)
CONTENT_SECURITY_POLICY = os.environ.get("MA_CSP", _DEFAULT_CSP).strip()
_CSP_HOST_RE = re.compile(r"^(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\])(?::[0-9]{1,5})?$")


def content_security_policy(headers) -> str:
    """Politique à émettre pour cette requête ('' = aucune)."""
    policy = CONTENT_SECURITY_POLICY
    if "{ws}" not in policy:
        return policy
    sources = []
    for name in ("host", "x-forwarded-host"):
        for item in (headers.get(name) or "").split(","):
            host = item.strip()
            # L'en-tête vient du client : seule une forme d'hôte stricte entre
            # dans la politique (pas de « ; », d'espace ni de guillemet).
            if host and _CSP_HOST_RE.match(host) and f"ws://{host}" not in sources:
                sources += [f"ws://{host}", f"wss://{host}"]
    return policy.replace("{ws}", "".join(f" {s}" for s in sources))

# Domain directories
CRONTAB_DIR = BASE_DIR / "crontab"
VALID_CRONTAB_PERIODS = {10, 30, 60, 120, 360}
KEEPALIVE_DIR = BASE_DIR / "keepalive"
PROFILES_DIR = BASE_DIR / "login"
FRONTEND_LOG_DIR = BASE_DIR / "logs" / "frontend"

# Upload (B7) : répertoire dédié, jamais servi statiquement, créé en 0700.
UPLOAD_DIR = Path(os.environ.get("MA_UPLOAD_DIR", str(BASE_DIR / "uploads")))
MAX_UPLOAD_BYTES = int(os.environ.get("MA_MAX_UPLOAD_MB", "5120")) * 1024 * 1024
# Extensions autorisées (liste blanche, vide = tout accepter : transfert
# générique vers les agents, le répertoire n'étant pas exposé par le web).
UPLOAD_ALLOWED_EXT = {
    e.strip().lower().lstrip(".")
    for e in os.environ.get("MA_UPLOAD_ALLOWED_EXT", "").split(",")
    if e.strip()
}

# Agent Chat (Robeke shim proxy)
AGENT_SHIM_URL = os.environ.get("AGENT_SHIM_URL", "http://127.0.0.1:8093")
AGENT_FREEMIUM_TOKEN_URL = os.environ.get(
    "AGENT_FREEMIUM_TOKEN_URL",
    "http://127.0.0.1:8040/realms/freemium/protocol/openid-connect/token",
)
AGENT_FREEMIUM_CLIENT_ID = os.environ.get("AGENT_FREEMIUM_CLIENT_ID", "freemium")
