"""Rate limiting : compteur partagé Redis (B5) + fallback local par process (B1)."""

import collections
import logging
import time

from . import config as cfg
from . import state

logger = logging.getLogger(__name__)

_rate_buckets: dict[str, collections.deque] = {}
_RATE_LIMIT = 300
_RATE_WINDOW = 60
# Relais /auth/* (login, refresh, logout) : compteurs À PART. Le relais
# n'était couvert par aucune limite — seul /api/* l'était — alors que chaque
# appel coûte un aller-retour Keycloak.
#   « auth »  : tous les appels du relais, même plafond que l'API. Large
#               exprès : un onglet resté ouvert sur une session expirée
#               retente son refresh en boucle et ne doit pas, depuis la même
#               IP, empêcher l'opérateur de se reconnecter.
#   « login » : les seules tentatives de mot de passe (grant password), bien
#               plus serré — chacune coûte un hachage de mot de passe, et la
#               protection anti-brute-force de Keycloak est par compte, pas
#               par adresse (essai d'un même mot de passe sur N comptes).
_AUTH_RATE_LIMIT = 300
_LOGIN_RATE_LIMIT = 30
# Borne la taille des clés : l'identifiant du client peut venir d'un en-tête.
_CLIENT_KEY_MAX = 64


def client_key(headers, client) -> str:
    """Identifiant du client pour les compteurs : X-Real-IP posé par le
    reverse proxy, sinon l'adresse du pair."""
    return headers.get("x-real-ip") or (client.host if client else "unknown")


def _limit_for(scope: str) -> int:
    if scope == "auth":
        return _AUTH_RATE_LIMIT
    if scope == "login":
        return _LOGIN_RATE_LIMIT
    return _RATE_LIMIT


def _bucket_key(client_ip: str, scope: str) -> str:
    client_ip = (client_ip or "unknown")[:_CLIENT_KEY_MAX]
    return f"{scope}:{client_ip}" if scope else client_ip


def _check_rate_limit_local(client_ip: str, scope: str = "") -> bool:
    """In-process fallback when Redis is unavailable (per-worker counter)."""
    now = time.time()
    key = _bucket_key(client_ip, scope)
    bucket = _rate_buckets.get(key)
    if bucket is None:
        bucket = collections.deque()
        _rate_buckets[key] = bucket
    while bucket and bucket[0] < now - _RATE_WINDOW:
        bucket.popleft()
    if len(bucket) >= _limit_for(scope):
        return False
    bucket.append(now)
    if len(_rate_buckets) > 10000:
        oldest_key = next(iter(_rate_buckets))
        del _rate_buckets[oldest_key]
    return True


async def _check_rate_limit(client_ip: str, scope: str = "") -> bool:
    """B5: shared counter in Redis — the limit holds across uvicorn workers.

    Fixed window: INCR + EXPIRE NX (atomic pipeline). Falls back to the
    per-process counter if Redis is down (never blocks all traffic).
    `scope` sépare les compteurs ("" = /api/* et WebSockets, "auth" = relais
    /auth/*, "login" = tentatives de mot de passe).
    """
    if state.redis_pool is not None:
        try:
            key = f"ratelimit:{_bucket_key(client_ip, scope)}"
            pipe = state.redis_pool.pipeline()
            pipe.incr(key)
            pipe.expire(key, _RATE_WINDOW, nx=True)
            count, _ = await pipe.execute()
            return int(count) <= _limit_for(scope)
        except Exception as e:
            logger.warning("Rate limit via Redis failed, local fallback: %s", e)
    return _check_rate_limit_local(client_ip, scope)
