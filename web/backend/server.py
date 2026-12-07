"""Multi-Agent Dashboard API — module d'assemblage FastAPI (B1).

Le code applicatif vit dans le package multi_agent/ :
  config.py    constantes et variables d'environnement
  state.py     état mutable partagé (redis_pool, cache)
  auth.py      vérification JWT Keycloak + pont freemium
  ratelimit.py rate limiter Redis + fallback local
  cache.py     boucle de rafraîchissement du cache agents
  routers/     routes HTTP et WebSocket par domaine

Ce module ne fait qu'assembler : lifespan, middlewares, routers, statiques.
Entrée uvicorn : multi_agent.backend:app (qui ré-exporte app d'ici).
"""

import asyncio
import hmac
import json
import os
import subprocess
from contextlib import asynccontextmanager

import redis.asyncio as redis
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from multi_agent import config as cfg
from multi_agent import state
from multi_agent.auth import (
    ACCESS_COOKIE,
    CSRF_COOKIE,
    _PUBLIC_PATHS,
    _PUBLIC_PREFIXES,
    _verify_jwt_minimal,
    required_role_level,
    role_name,
    token_role_level,
)
from multi_agent.cache import _cache_loop, _seed_prompt_history
from multi_agent.prompts import AmbiguousAgentConfig
from multi_agent.ratelimit import _check_rate_limit
from multi_agent.routers import agent_chat, agents, chat, crontab, echo, system, ws
from multi_agent.routers import config as config_routes
from multi_agent.tmuxio import _tmux_server_alive, scheduler_shell_command

# === Ré-exports compat tests (lecture seule) ===
from multi_agent.config import (  # noqa: F401
    BASE_DIR,
    _EXPECTED_AUDIENCE,
    _EXPECTED_ISSUER,
)
from multi_agent.cache import PANE_STATE_TTL, _pane_states_from_redis  # noqa: F401
from multi_agent.ratelimit import _RATE_WINDOW, _check_rate_limit_local  # noqa: F401

__all__ = ["app"]


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup/shutdown events"""
    state.redis_pool = redis.Redis(
        host=cfg.REDIS_HOST,
        port=cfg.REDIS_PORT,
        password=cfg.REDIS_PASSWORD or None,
        decode_responses=True
    )
    try:
        await state.redis_pool.ping()
        print(f"Connected to Redis at {cfg.REDIS_HOST}:{cfg.REDIS_PORT}")
    except Exception as e:
        print(f"WARNING: Redis connection failed: {e}")

    # Seed prompt history stream from existing .history files
    await _seed_prompt_history()

    # Start background cache refresh
    state._cache_task = asyncio.create_task(_cache_loop())
    print(f"Background cache started (refresh every {cfg.CACHE_REFRESH_INTERVAL}s)")

    # Start crontab-scheduler if not already running.
    _crontab_session = f"agent-001"
    _crontab_script = cfg.BASE_DIR / "scripts" / "crontab-scheduler.py"
    _crontab_log = cfg.BASE_DIR / "logs" / "crontab-scheduler.log"
    try:
        # Jamais spawner le PREMIER serveur tmux depuis le backend : sous
        # l'unité durcie, il naîtrait dans le namespace sandboxé et /home
        # serait read-only pour TOUTES les sessions futures (agents compris).
        # SANS INVOQUER tmux : toute commande tmux (has-session comprise)
        # crée le socket ET le serveur — la version précédente de cette garde
        # provoquait elle-même l'empoisonnement au premier démarrage du
        # backend après un infra.sh stop. On teste le SOCKET (tmuxio).
        _server_up = await _tmux_server_alive()
        check = subprocess.run(
            ["tmux", "has-session", "-t", _crontab_session],
            capture_output=True, timeout=5
        ) if _server_up else None
        if not _server_up:
            print("WARNING: serveur tmux absent — scheduler NON démarré par le "
                  "backend (sandbox). Le démarrer depuis un shell : "
                  "voir scripts/crontab-scheduler.py (en-tête).")
        elif check.returncode != 0 and _crontab_script.exists():
            os.makedirs(cfg.BASE_DIR / "logs", exist_ok=True)
            # secrets.cfg lu littéralement, jamais « source » : voir
            # scheduler_shell_command (tmuxio).
            subprocess.run([
                "tmux", "new-session", "-d", "-s", _crontab_session,
                scheduler_shell_command(
                    cfg.BASE_DIR, _crontab_script, _crontab_log,
                    cfg.BASE_DIR / "setup" / "secrets.cfg",
                    cfg.BASE_DIR / "scripts" / "secrets.sh"),
            ], timeout=5)
            print(f"Crontab scheduler started: {_crontab_session}")
        else:
            print(f"Crontab scheduler already running: {_crontab_session}")
    except Exception as e:
        print(f"WARNING: Could not start crontab scheduler: {e}")

    yield

    # Stop background cache
    if state._cache_task:
        state._cache_task.cancel()
        try:
            await state._cache_task
        except asyncio.CancelledError:
            pass

    if state.redis_pool:
        await state.redis_pool.close()


app = FastAPI(
    title="Multi-Agent Dashboard API",
    version="1.0.0",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


@app.exception_handler(AmbiguousAgentConfig)
async def _ambiguous_agent_config_handler(request, exc):
    """Override dupliqué (répertoires copiés hors API) : 409 réparable
    avec le détail des chemins, jamais un 500 opaque."""
    return JSONResponse(status_code=409, content={"detail": str(exc)})

# Origines : liste explicite (ALLOWED_ORIGINS) + dev local. Défaut = même
# origine seulement — voir multi_agent/config.py. « * » n'est transmis à
# Starlette que si l'opérateur l'a écrit lui-même.
app.add_middleware(
    CORSMiddleware,
    allow_origins=(["*"] if cfg._ALLOW_ANY_ORIGIN
                   else cfg._ALLOWED_ORIGINS + cfg._ALLOWED_ORIGINS_LOCAL_DEV),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


async def _verify_token(token: str) -> bool:
    """Vérification JWT hors de la boucle d'événements.

    Le rafraîchissement du JWK Set est une E/S réseau bloquante : la faire
    dans la boucle figerait toutes les requêtes et tous les WebSockets le
    temps de la réponse de Keycloak.
    """
    return await asyncio.to_thread(_verify_jwt_minimal, token)


def _routed_path(request: Request) -> str:
    """Chemin sur lequel le ROUTEUR décide (scope ASGI, root_path retiré).

    Jamais `request.url.path` : cette URL est reconstruite à partir de
    l'en-tête Host fourni par le client. Si elle différait du chemin routé,
    une requête « /api/… » pourrait passer pour un chemin public.
    """
    scope = request.scope
    path = scope.get("path", "")
    root_path = scope.get("root_path", "")
    if root_path and path.startswith(root_path):
        if path == root_path:
            return ""
        if path[len(root_path)] == "/":
            return path[len(root_path):]
    return path


def _json_error(status_code: int, detail: str) -> Response:
    return Response(content=json.dumps({"detail": detail}), status_code=status_code,
                    media_type="application/json")


# === JWT Auth Middleware ===
# Keycloak JWT verification on all /api/* routes (except paths publics et /auth/*)

@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    path = _routed_path(request)

    # Rate limit all API requests — authenticated sessions are exempt.
    # Plusieurs navigateurs d'un même opérateur partagent une seule IP publique :
    # sans exemption, le quota commun produit des 429 sur /api/ws-ticket qui
    # cassent les reconnexions WS et déclenchent le polling de secours (tempête
    # auto-entretenue). Le JWT n'est vérifié ici QUE dans le cas déjà en
    # dépassement — le chemin nominal reste inchangé.
    # Le relais /auth/* (login, refresh, logout) a son propre compteur : il
    # n'était couvert par aucune limite. Les tentatives de mot de passe ont en
    # plus un compteur serré, dans la route (multi_agent/ratelimit.py).
    is_auth_relay = path.startswith("/auth/")
    if path.startswith("/api/") or is_auth_relay:
        client_ip = request.headers.get("x-real-ip") or (request.client.host if request.client else "unknown")
        if not await _check_rate_limit(client_ip, "auth" if is_auth_relay else ""):
            auth_header = request.headers.get("authorization", "")
            token = auth_header[7:] if auth_header.startswith("Bearer ") else request.cookies.get(ACCESS_COOKIE, "")
            if not (token and await _verify_token(token)):
                return _json_error(429, "Rate limit exceeded")

    # Skip auth for public paths, static files, and WebSocket upgrades (handled separately)
    if path in _PUBLIC_PATHS or any(path.startswith(p) for p in _PUBLIC_PREFIXES):
        return await call_next(request)

    # Skip non-API paths (frontend static files served by StaticFiles mount)
    if not path.startswith("/api/") and not path.startswith("/ws/"):
        return await call_next(request)

    # Extract token: header Authorization ou cookie HttpOnly (B3).
    # B4 : plus aucun JWT accepté en query string (fuite via access logs).
    auth_header = request.headers.get("authorization", "")
    token = None
    token_from_cookie = False
    if auth_header.startswith("Bearer "):
        token = auth_header[7:]
    elif request.cookies.get(ACCESS_COOKIE):
        token = request.cookies.get(ACCESS_COOKIE)
        token_from_cookie = True

    if not token or not await _verify_token(token):
        return _json_error(401, "Authentication required")

    # B3 : anti-CSRF double-submit — quand l'auth vient du cookie (envoyé
    # automatiquement par le navigateur), toute requête mutative doit porter
    # le header X-CSRF-Token égal au cookie ma_csrf (lisible par le JS légitime).
    if token_from_cookie and request.method in ("POST", "PUT", "PATCH", "DELETE"):
        csrf_cookie = request.cookies.get(CSRF_COOKIE, "")
        csrf_header = request.headers.get("x-csrf-token", "")
        if not csrf_cookie or not hmac.compare_digest(csrf_cookie, csrf_header):
            return _json_error(403, "CSRF token missing or invalid")

    # Rôles du realm, appliqués ICI et pas dans le frontend : lecture pour
    # viewer, envoi de commandes pour operator, cycle de vie et configuration
    # pour admin (multi_agent/auth.py, setup/KEYCLOAK.md).
    needed = required_role_level(request.method, path)
    if token_role_level(token) < needed:
        return _json_error(403, f"Insufficient role: '{role_name(needed)}' required")

    return await call_next(request)


# === Security Headers Middleware ===
# Déclaré APRÈS auth_middleware, donc à l'extérieur : les 401/403/429 émis
# par l'auth portent aussi ces en-têtes (ils en étaient dépourvus).

def _request_is_https(request: Request) -> bool:
    return request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["X-Permitted-Cross-Domain-Policies"] = "none"
    csp = cfg.content_security_policy(request.headers)
    if csp and "content-security-policy" not in response.headers:
        response.headers["Content-Security-Policy"] = csp
    path = _routed_path(request)
    # Réponses d'API et d'auth : jamais dans un cache (navigateur, proxy).
    if path.startswith(("/api/", "/auth/")) and "cache-control" not in response.headers:
        response.headers["Cache-Control"] = "no-store"
    if cfg.HSTS_MAX_AGE > 0 and _request_is_https(request):
        response.headers["Strict-Transport-Security"] = f"max-age={cfg.HSTS_MAX_AGE}"
    return response


# === Routers ===

app.include_router(system.router)
app.include_router(agents.router)
app.include_router(config_routes.router)
app.include_router(crontab.router)
app.include_router(chat.router)
app.include_router(agent_chat.router)
app.include_router(echo.router)
app.include_router(ws.router)


# === Static Files (Frontend) ===

# Serve static assets (JS, CSS, etc.)
# Montage inconditionnel (check_dir=False) : dist/ peut être absent ou partiel
# pendant un rebuild du frontend — toute résolution se fait à la requête,
# jamais à l'import (un restart en plein rebuild ne doit ni planter ni
# laisser un backend sans routes frontend).
frontend_path = os.path.join(os.path.dirname(__file__), cfg.FRONTEND_DIR)


class _LazyStaticFiles(StaticFiles):
    async def check_config(self):
        # starlette re-vérifie le directory à la 1re requête même avec
        # check_dir=False (RuntimeError → 500) ; absent pendant un rebuild,
        # on veut un 404 qui s'auto-répare à la requête suivante.
        pass


app.mount("/assets", _LazyStaticFiles(directory=os.path.join(frontend_path, "assets"), check_dir=False), name="assets")


def _index_response():
    """index.html à la requête — 503 Retry-After pendant la fenêtre de rebuild"""
    index = os.path.join(frontend_path, "index.html")
    if not os.path.isfile(index):
        return Response(
            "Frontend en cours de build — réessayer dans quelques secondes.",
            status_code=503,
            media_type="text/plain",
            headers={"Retry-After": "5"},
        )
    return FileResponse(
        index,
        headers={"Cache-Control": "no-cache, no-store, must-revalidate", "Pragma": "no-cache"},
    )


@app.get("/")
async def serve_index():
    """Serve frontend index.html (no-cache to pick up new builds)"""
    return _index_response()


@app.get("/{path:path}")
async def serve_spa(path: str):
    """Catch-all for SPA routing — path-traversal hardened"""
    if not path or path.startswith("/") or ".." in path or "\\" in path:
        return _index_response()
    candidate = os.path.normpath(os.path.join(frontend_path, path))
    fp_abs = os.path.abspath(frontend_path)
    if not (candidate == fp_abs or candidate.startswith(fp_abs + os.sep)):
        return _index_response()
    if os.path.isfile(candidate):
        return FileResponse(candidate)
    return _index_response()


# === Main ===

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8050, ws_ping_interval=25.0, ws_ping_timeout=90.0)
