"""Vérification JWT Keycloak, rôles, + pont freemium pour l'agent-chat (B1)."""

import base64
import json
import logging
import re
import time
from typing import Optional

import httpx
from fastapi import HTTPException, Request

from . import config as cfg

logger = logging.getLogger(__name__)

# Public paths that don't require auth
_PUBLIC_PATHS = {"/api/agent-chat/health", "/api/agent-chat/spec"}
_PUBLIC_PREFIXES = ("/auth/", "/assets/", "/favicon")

# B3 : cookies HttpOnly porteurs des jetons, posés par le proxy /auth/*.
# ma_csrf n'est PAS HttpOnly : le JS le relit pour le double-submit anti-CSRF.
ACCESS_COOKIE = "ma_access"
REFRESH_COOKIE = "ma_refresh"
CSRF_COOKIE = "ma_csrf"

_jwks_cache = {"keys": None, "fetched": 0}


async def _get_jwks():
    """Fetch and cache Keycloak JWKS (public keys for JWT verification)."""
    now = time.time()
    if _jwks_cache["keys"] and now - _jwks_cache["fetched"] < 3600:
        return _jwks_cache["keys"]
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(cfg.KEYCLOAK_JWKS_URL, timeout=10)
            if resp.status_code == 200:
                _jwks_cache["keys"] = resp.json()
                _jwks_cache["fetched"] = now
                return _jwks_cache["keys"]
    except Exception:
        pass
    return _jwks_cache["keys"]  # return stale if fetch fails


_JWKS_LIFESPAN_S = 300   # durée de vie du JWK Set en cache
_JWKS_TIMEOUT_S = 5      # Keycloak est local : un fetch plus long est une panne
_jwks_state = {"key": None, "client": None}

# Claim `typ` des jetons Keycloak qui ne sont PAS des jetons d'accès. L'ID
# token est signé RS256 avec aud = client : sans ce contrôle il passait pour
# un jeton d'accès.
_NON_ACCESS_TOKEN_TYPES = frozenset({"ID", "Refresh", "Offline", "Logout"})


def _jwks_client():
    """Client JWKS UNIQUE du process.

    Avant : un PyJWKClient neuf à chaque vérification, donc un cache toujours
    vide et un aller-retour HTTP BLOQUANT vers Keycloak par requête — y
    compris pour un jeton forgé envoyé par un anonyme, y compris au-delà du
    rate limit (le middleware vérifie le jeton avant de répondre 429).
    Quelques dizaines de requêtes par seconde suffisaient à figer la boucle
    d'événements (relevé mx9, 2026-12-05).

    Le client partagé garde le JWK Set `_JWKS_LIFESPAN_S` secondes et borne
    lui-même les rafraîchissements forcés sur `kid` inconnu (cooldown PyJWT).
    Pas de cache par clé (`cache_keys`) : il n'expire jamais, une clé retirée
    de Keycloak resterait acceptée jusqu'au redémarrage du backend.
    Reconstruit si la classe ou l'URL change (tests, config rechargée).
    """
    import jwt as pyjwt
    key = (pyjwt.PyJWKClient, cfg.KEYCLOAK_JWKS_URL)
    if _jwks_state["key"] != key:
        _jwks_state["client"] = pyjwt.PyJWKClient(
            cfg.KEYCLOAK_JWKS_URL, cache_jwk_set=True,
            lifespan=_JWKS_LIFESPAN_S, timeout=_JWKS_TIMEOUT_S,
        )
        _jwks_state["key"] = key
    return _jwks_state["client"]


def _verified_claims(token: str) -> Optional[dict]:
    """Claims d'un jeton d'ACCÈS du dashboard ; None s'il est refusé.

    UNE politique pour tout le backend : signature RS256 (JWKS du realm),
    expiration, émetteur strict, audience (aud ou azp = client du dashboard),
    et pas un ID token ni un refresh token. Le middleware et la lecture du
    nom de compte passent tous deux par ici : la seconde avait sa propre
    vérification, sans audience ni type, avec un émetteur comparé par
    suffixe — inoffensive tant que le middleware passait avant, mais une
    route publique ajoutée plus tard aurait hérité de la version faible.
    """
    try:
        import jwt as pyjwt
        signing_key = _jwks_client().get_signing_key_from_jwt(token)
        payload = pyjwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],
            issuer=cfg._EXPECTED_ISSUER,
            options={"verify_aud": False, "verify_iss": True, "verify_exp": True},
        )
        if not isinstance(payload, dict):
            return None
        # Keycloak public clients without an audience mapper put the client ID
        # in azp (aud is "account"); accept either aud or azp matching.
        aud = payload.get("aud", [])
        if isinstance(aud, str):
            aud = [aud]
        if cfg._EXPECTED_AUDIENCE not in aud and payload.get("azp") != cfg._EXPECTED_AUDIENCE:
            logger.warning("JWT rejected: audience/azp mismatch (aud=%s azp=%s)", aud, payload.get("azp"))
            return None
        if payload.get("typ") in _NON_ACCESS_TOKEN_TYPES:
            logger.warning("JWT rejected: not an access token (typ=%s)", payload.get("typ"))
            return None
        return payload
    except Exception as e:
        logger.warning("JWT verification failed: %s", e)
        return None


def _verify_jwt_minimal(token: str) -> bool:
    """JWT verification: RS256 signature via Keycloak JWKS, strict issuer, audience (aud or azp)."""
    return _verified_claims(token) is not None


# === Rôles (admin > operator > viewer) ===
#
# Les rôles du realm étaient documentés (setup/KEYCLOAK.md : « viewer = Read
# only ») mais appliqués nulle part : le backend ne lisait le claim `roles`
# que pour le renvoyer au frontend. Un compte viewer pouvait donc envoyer des
# prompts à des agents lancés sans demande de permission — exécution de
# commandes sur le serveur —, les arrêter et changer la configuration
# (relevé mx9, 2026-12-05). Le contrôle est fait ici, côté serveur.

ROLE_LEVELS = cfg.ROLE_LEVELS
_ROLE_BY_LEVEL = {level: name for name, level in ROLE_LEVELS.items()}
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# Écritures ouvertes à tout compte authentifié : ticket d'ouverture des
# WebSockets (lecture seule), journal du frontend, favoris de l'utilisateur.
_VIEWER_WRITE_PATHS = frozenset({"/api/ws-ticket", "/api/logs/frontend"})
_VIEWER_WRITE_PREFIXES = ("/api/config/favoris",)
# Réservé à admin : cycle de vie des agents et toute la configuration
# (modèles, logins, effort, crontab, keepalive, réglages tmux).
_ADMIN_PATH_RE = re.compile(r"^/api/agent/[^/]+/(?:start|stop|restart|update|new-session)/?$")
_ADMIN_PREFIXES = ("/api/config/",)


def _unverified_claims(token: str) -> dict:
    """Payload d'un JWT DÉJÀ vérifié par _verify_jwt_minimal — aucune vérification ici."""
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        claims = json.loads(base64.urlsafe_b64decode(part))
        return claims if isinstance(claims, dict) else {}
    except Exception:
        return {}


def token_roles(token: str) -> set:
    """Rôles realm du jeton : claim `roles` (mapper du realm livré) et `realm_access.roles`."""
    claims = _unverified_claims(token)
    roles = []
    top = claims.get("roles")
    if isinstance(top, list):
        roles.extend(top)
    realm_access = claims.get("realm_access")
    if isinstance(realm_access, dict) and isinstance(realm_access.get("roles"), list):
        roles.extend(realm_access["roles"])
    return {r for r in roles if isinstance(r, str)}


def token_role_level(token: str) -> int:
    """Niveau du jeton : le plus haut rôle connu, sinon cfg.DEFAULT_ROLE_LEVEL."""
    levels = [ROLE_LEVELS[r] for r in token_roles(token) if r in ROLE_LEVELS]
    return max(levels) if levels else cfg.DEFAULT_ROLE_LEVEL


def required_role_level(method: str, path: str) -> int:
    """Niveau exigé pour une requête /api/* : 1 viewer, 2 operator, 3 admin.

    Lecture pour tous ; toute écriture exige au moins operator, sauf les
    exceptions nommées ; cycle de vie et configuration exigent admin. Une
    route ajoutée plus tard est donc protégée sans rien déclarer.
    """
    if method.upper() in _SAFE_METHODS:
        return ROLE_LEVELS["viewer"]
    if path in _VIEWER_WRITE_PATHS or path.startswith(_VIEWER_WRITE_PREFIXES):
        return ROLE_LEVELS["viewer"]
    if path.startswith(_ADMIN_PREFIXES) or _ADMIN_PATH_RE.match(path):
        return ROLE_LEVELS["admin"]
    return ROLE_LEVELS["operator"]


def role_name(level: int) -> str:
    return _ROLE_BY_LEVEL.get(level, "admin")


def _extract_username_from_jwt(auth_header: str) -> Optional[str]:
    """preferred_username d'un jeton d'accès du dashboard.

    Même vérification que le middleware (_verified_claims) : jamais une
    politique à part pour lire l'identité.
    """
    if not isinstance(auth_header, str) or not auth_header:
        return None
    token = auth_header[len("Bearer "):] if auth_header.startswith("Bearer ") else auth_header
    claims = _verified_claims(token)
    if claims is None:
        return None
    username = claims.get("preferred_username")
    return username if isinstance(username, str) and username else None


def _request_token(request: Request) -> str:
    """Token porteur : header Authorization d'abord, cookie HttpOnly sinon (B3)."""
    auth_header = request.headers.get("authorization", "")
    if auth_header.startswith("Bearer "):
        return auth_header[7:]
    return request.cookies.get(ACCESS_COOKIE, "")


def _get_jwt_username(request: Request) -> str:
    username = _extract_username_from_jwt(_request_token(request))
    if not username:
        raise HTTPException(status_code=401, detail="Authentication required")
    return username


# Cache: {username: (token_str, expiry_timestamp)}
_freemium_token_cache: dict[str, tuple[str, float]] = {}


async def _get_freemium_token(username: str) -> Optional[str]:
    """Get a freemium Keycloak JWT via password grant. Caches until near-expiry."""
    cached = _freemium_token_cache.get(username)
    if cached and cached[1] > time.time():
        return cached[0]
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                cfg.AGENT_FREEMIUM_TOKEN_URL,
                data={
                    "grant_type": "password",
                    "client_id": cfg.AGENT_FREEMIUM_CLIENT_ID,
                    "username": username,
                    "password": username,  # convention: password = username
                },
                timeout=10.0,
            )
            if resp.status_code != 200:
                return None
            data = resp.json()
            token = data["access_token"]
            expires_in = data.get("expires_in", 300)
            _freemium_token_cache[username] = (token, time.time() + expires_in - 60)
            return token
    except Exception:
        return None
