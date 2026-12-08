"""Routes système : health, lecture de fichiers, upload, logs frontend, proxy Keycloak (B1)."""

import base64
import json
import logging
import os
import re
import secrets
import time
import urllib.parse
from pathlib import Path

import httpx
from fastapi import APIRouter, HTTPException, Request, UploadFile
from fastapi.responses import Response

from .. import config as cfg
from .. import default_credentials
from .. import state
from ..auth import ACCESS_COOKIE, CSRF_COOKIE, REFRESH_COOKIE
from ..deps import read_body_capped
from ..prompts import _resolve_prompts_dir
from ..ratelimit import _check_rate_limit, client_key

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/api/health")
async def health():
    """Health check — reads from background cache"""
    return state._cache["health"]


@router.get("/api/file")
async def read_prompt_file(path: str = "", reverse: bool = False):
    """Read a file from allowed directories (prompts/, logs/).
    Resolves named directories: prompts/345/file → prompts/345-name/file.
    reverse=true returns lines in reverse order (newest first for LOGS.md).
    """
    if not path:
        raise HTTPException(status_code=400, detail="path required")
    # Block path traversal attempts
    if ".." in path or "\x00" in path:
        raise HTTPException(status_code=403, detail="forbidden")
    full = (cfg.BASE_DIR / path).resolve()
    allowed_roots = [
        (cfg.BASE_DIR / "prompts").resolve(),
        (cfg.BASE_DIR / "logs").resolve(),
    ]
    if not any(str(full) == str(root) or str(full).startswith(str(root) + os.sep) for root in allowed_roots):
        raise HTTPException(status_code=403, detail="forbidden")
    # Reject symlinks pointing outside allowed directories
    if full.is_symlink():
        target = full.resolve()
        if not any(str(target) == str(root) or str(target).startswith(str(root) + os.sep) for root in allowed_roots):
            raise HTTPException(status_code=403, detail="forbidden")
    # If not found, try resolving named directory (345 → 345-develop-fonction-beta)
    if not full.exists():
        parts = Path(path).parts  # e.g. ('prompts', '345', '345-system.md')
        if len(parts) >= 2 and parts[0] == 'prompts' and re.match(r'^\d{3}$', parts[1]):
            resolved_dir = _resolve_prompts_dir(cfg.BASE_DIR / "prompts", parts[1])
            if resolved_dir:
                full = (resolved_dir / Path(*parts[2:])).resolve()
                if not any(str(full) == str(root) or str(full).startswith(str(root) + os.sep) for root in allowed_roots):
                    raise HTTPException(status_code=403, detail="forbidden")
    if not full.exists() or not full.is_file():
        raise HTTPException(status_code=404, detail="not found")
    MAX_FILE_SIZE = 10 * 1024 * 1024  # 10 MB
    if full.stat().st_size > MAX_FILE_SIZE:
        raise HTTPException(status_code=413, detail="file too large")
    try:
        content = full.read_text(encoding="utf-8")
        if reverse:
            lines = content.splitlines()
            content = "\n".join(reversed(lines))
    except Exception:
        raise HTTPException(status_code=500, detail="read error")
    return {"path": path, "content": content}


# B7 : destination dédiée (cfg.UPLOAD_DIR, 0700, jamais servie statiquement),
# taille bornée (cfg.MAX_UPLOAD_BYTES) et liste blanche d'extensions optionnelle.
MAX_UPLOAD_SIZE = cfg.MAX_UPLOAD_BYTES


@router.post("/api/upload")
async def upload_file(file: UploadFile):
    """Upload a file to the dedicated uploads dir and return its path."""
    if not file.filename:
        raise HTTPException(status_code=400, detail="no filename")
    # Sanitize: strip path components, replace spaces, remove ..
    safe_name = os.path.basename(file.filename).replace(" ", "_")
    safe_name = re.sub(r'[^\w.\-]', '_', safe_name)
    if not safe_name or safe_name.startswith('.'):
        safe_name = f"upload_{int(time.time())}"
    if cfg.UPLOAD_ALLOWED_EXT:
        ext = safe_name.rsplit(".", 1)[-1].lower() if "." in safe_name else ""
        if ext not in cfg.UPLOAD_ALLOWED_EXT:
            raise HTTPException(status_code=415, detail="file type not allowed")
    cfg.UPLOAD_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    ts = time.strftime("%Y%m%d_%H%M%S")
    dest = cfg.UPLOAD_DIR / f"{ts}_{safe_name}"
    counter = 1
    # Création exclusive en 0600 : jamais d'écriture à travers un fichier ou
    # un lien déjà présent sous ce nom, et un contenu lisible du seul
    # propriétaire même si le répertoire a été créé plus ouvert à la main.
    while True:
        try:
            fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            break
        except FileExistsError:
            dest = cfg.UPLOAD_DIR / f"{ts}_{counter}_{safe_name}"
            counter += 1
    size = 0
    try:
        with os.fdopen(fd, "wb") as f:
            while chunk := await file.read(8192):
                size += len(chunk)
                if size > MAX_UPLOAD_SIZE:
                    dest.unlink(missing_ok=True)
                    raise HTTPException(status_code=413, detail="file too large")
                f.write(chunk)
    except HTTPException:
        raise
    except Exception as e:
        logger.error("upload failed: %s", e)
        raise HTTPException(status_code=500, detail="upload failed")
    return {"path": str(dest), "name": safe_name, "size": size}


# B7 : corps borné (anti-flood) en plus du rate limit /api/* du middleware
# et du plafond journalier de 50 Mo ci-dessous.
MAX_FRONTEND_LOG_BODY = 256 * 1024


@router.post("/api/logs/frontend")
async def post_frontend_logs(request: Request):
    """Receive frontend log events and append them as JSONL to logs/frontend/."""
    raw = await read_body_capped(request, MAX_FRONTEND_LOG_BODY)
    try:
        body = json.loads(raw)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Invalid JSON")
    events = body.get("events", [])
    if not events:
        return {"ok": True, "written": 0}
    if not isinstance(events, list) or len(events) > 20 \
            or not all(isinstance(e, dict) for e in events):
        raise HTTPException(status_code=400, detail="events must be a list of max 20 objects")

    cfg.FRONTEND_LOG_DIR.mkdir(parents=True, exist_ok=True)

    date_str = time.strftime("%Y-%m-%d", time.gmtime())
    log_path = cfg.FRONTEND_LOG_DIR / f"frontend-{date_str}.jsonl"

    if log_path.exists() and log_path.stat().st_size > 50_000_000:
        return {"ok": True, "written": 0, "capped": True}

    lines = "\n".join(json.dumps(e, separators=(",", ":"))[:10000] for e in events) + "\n"
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(lines)

    return {"ok": True, "written": len(events)}


# B3 : le proxy /auth/* pose les jetons en cookies HttpOnly ; le JS ne voit
# plus access_token/refresh_token (vol par XSS impossible via localStorage).
_TOKEN_SUFFIX = "/protocol/openid-connect/token"
_LOGOUT_SUFFIX = "/protocol/openid-connect/logout"


def _cookie_secure(request: Request) -> bool:
    return request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"


def _jwt_claims(token: str) -> dict:
    """Décode le payload JWT sans vérification (jeton reçu de Keycloak à l'instant)."""
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        return json.loads(base64.urlsafe_b64decode(part))
    except Exception:
        return {}


def _clear_auth_cookies(resp: Response, secure: bool) -> None:
    resp.delete_cookie(ACCESS_COOKIE, path="/", httponly=True, secure=secure, samesite="strict")
    resp.delete_cookie(REFRESH_COOKIE, path="/auth", httponly=True, secure=secure, samesite="strict")
    resp.delete_cookie(CSRF_COOKIE, path="/", secure=secure, samesite="strict")


def _token_response_with_cookies(request: Request, upstream: httpx.Response) -> Response:
    """Réponse du token endpoint : jetons en cookies, corps sans jetons (B3)."""
    try:
        data = upstream.json()
        access = data["access_token"]
    except Exception:
        return Response(content=upstream.content, status_code=upstream.status_code,
                        media_type="application/json")
    refresh = data.get("refresh_token", "")
    claims = _jwt_claims(access)
    expires_in = int(data.get("expires_in", 300))
    refresh_expires_in = int(data.get("refresh_expires_in", 0)) or 1800
    sanitized = {
        "token_type": data.get("token_type", "Bearer"),
        "expires_in": expires_in,
        "refresh_expires_in": refresh_expires_in,
        "user": {
            "username": claims.get("preferred_username"),
            "email": claims.get("email"),
            "name": claims.get("name"),
            "roles": claims.get("roles") or (claims.get("realm_access") or {}).get("roles", []),
        },
    }
    secure = _cookie_secure(request)
    resp = Response(content=json.dumps(sanitized), status_code=200, media_type="application/json")
    resp.set_cookie(ACCESS_COOKIE, access, max_age=expires_in, path="/",
                    httponly=True, secure=secure, samesite="strict")
    if refresh:
        resp.set_cookie(REFRESH_COOKIE, refresh, max_age=refresh_expires_in, path="/auth",
                        httponly=True, secure=secure, samesite="strict")
    resp.set_cookie(CSRF_COOKIE, secrets.token_urlsafe(32), max_age=refresh_expires_in, path="/",
                    httponly=False, secure=secure, samesite="strict")
    return resp


_RELAY_MAX_BODY = 1_000_000
_FORM_CONTENT_TYPE = "application/x-www-form-urlencoded"
# En-têtes du navigateur transmis à Keycloak. Authorization n'en fait plus
# partie : le client du dashboard est public, rien ne s'authentifie ainsi.
_RELAY_REQ_HEADERS = frozenset({"accept", "accept-language"})
# En-têtes de la réponse Keycloak rendus au navigateur. Liste POSITIVE : les
# Set-Cookie de Keycloak, ses en-têtes CORS (webOrigins du client) et un
# éventuel Location ne doivent jamais sortir sous l'origine du dashboard.
_RELAY_RESP_HEADERS = frozenset({"content-type", "cache-control", "pragma",
                                 "www-authenticate", "retry-after"})


def _loggable(value) -> str:
    """Texte venu du client, pour le journal : sans caractère de contrôle ni
    saut de ligne (il ne doit pas pouvoir forger une ligne), tronqué."""
    return "".join(ch for ch in str(value or "")[:80] if ch.isprintable())


def _relay_error(status: int, error: str, description: str, **headers) -> Response:
    return Response(content=json.dumps({"error": error, "error_description": description}),
                    status_code=status, headers={"Content-Type": "application/json", **headers})


@router.api_route("/auth/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"])
async def proxy_keycloak(request: Request, path: str):
    """Auth endpoint: proxy to Keycloak. Returns 503 if Keycloak is unavailable.

    Seuls les chemins exacts de cfg._KEYCLOAK_RELAY_PATHS passent (realm
    multi-agent : token, logout, discovery). Aucun chemin n'est normalisé :
    tout autre chemin, « .. » ou encodage compris, est refusé avant Keycloak.

    Le relais ne transmet que ce dont le dashboard a besoin : la méthode du
    chemin, les grants password et refresh_token, le client du dashboard, un
    corps réencodé depuis le formulaire validé, et jamais la query string.
    """

    if path not in cfg._KEYCLOAK_RELAY_PATHS:
        return _relay_error(403, "forbidden", "Path not allowed")
    allowed_methods = cfg._KEYCLOAK_RELAY_METHODS[path]
    if request.method not in allowed_methods:
        return _relay_error(405, "method_not_allowed", "Method not allowed",
                            Allow=", ".join(sorted(allowed_methods)))

    # path est égal à une entrée de la liste : c'est cette valeur qui est relayée.
    url = f"{cfg.KEYCLOAK_URL}/{path}"
    try:
        body = await read_body_capped(request, _RELAY_MAX_BODY)
    except HTTPException as exc:
        if exc.status_code == 413:
            return Response(content=json.dumps({"error": "request too large"}), status_code=413,
                            media_type="application/json")
        return _relay_error(400, "invalid_request", "Invalid request")

    is_token_endpoint = path.endswith(_TOKEN_SUFFIX)
    is_logout_endpoint = path.endswith(_LOGOUT_SUFFIX)
    headers = {k: v for k, v in request.headers.items() if k.lower() in _RELAY_REQ_HEADERS}

    if is_token_endpoint or is_logout_endpoint:
        form = urllib.parse.parse_qs(body.decode("utf-8", errors="replace"), keep_blank_values=True)
        client_ids = form.get("client_id", [])
        if len(client_ids) > 1 or (client_ids and client_ids[0] != cfg._EXPECTED_AUDIENCE):
            return _relay_error(400, "unauthorized_client", "Client not allowed")
        grants = form.get("grant_type", [])
        if is_token_endpoint and (len(grants) != 1 or grants[0] not in cfg._KEYCLOAK_RELAY_GRANTS):
            return _relay_error(400, "unsupported_grant_type", "Grant type not allowed")
        # Tentatives de mot de passe : compteur serré par client, en plus du
        # plafond général du relais posé par le middleware.
        if is_token_endpoint and grants[0] == "password" \
                and not await _check_rate_limit(client_key(request.headers, request.client), "login"):
            return _relay_error(429, "too_many_requests",
                                "Too many login attempts. Retry in a minute.",
                                **{"Retry-After": "60"})
        # Mots de passe par défaut PUBLIÉS (dev1, dev2, viewer, admin des
        # releases <= v3.3.2) : refusés ici, avant Keycloak, quel que soit le
        # compte. Un realm déjà importé garde ces comptes ; sans ce refus, un
        # dashboard publié s'ouvrait avec un mot de passe lisible sur GitHub.
        if is_token_endpoint and grants[0] == "password" \
                and default_credentials.is_published_password((form.get("password") or [""])[0]):
            print(f"[auth] DEFAULT PASSWORD REFUSED "
                  f"user={_loggable((form.get('username') or [''])[0])!r} "
                  f"from={_loggable(client_key(request.headers, request.client))}")
            return _relay_error(
                403, "default_password_refused",
                "This password is a published default and is refused. An administrator must "
                "set a new one: ./setup/keycloak_passwd_modify.sh <user> -")
        # B3 : le refresh token n'est plus dans le corps envoyé par le JS ;
        # l'injecter depuis le cookie HttpOnly pour refresh et logout.
        cookie_refresh = request.cookies.get(REFRESH_COOKIE)
        if cookie_refresh and "refresh_token" not in form \
                and (is_logout_endpoint or grants[:1] == ["refresh_token"]):
            form["refresh_token"] = [cookie_refresh]
        # Keycloak reçoit le formulaire VALIDÉ, réencodé : jamais les octets
        # du client, qu'un autre parseur pourrait lire autrement que nous.
        body = urllib.parse.urlencode(form, doseq=True).encode()
        headers["content-type"] = _FORM_CONTENT_TYPE
    else:
        body = b""

    async with httpx.AsyncClient() as client:
        try:
            response = await client.request(
                method=request.method, url=url, headers=headers, content=body,
                timeout=30.0
            )
            if is_token_endpoint and response.status_code == 200:
                return _token_response_with_cookies(request, response)
            safe_headers = {k: v for k, v in response.headers.items() if k.lower() in _RELAY_RESP_HEADERS}
            resp = Response(content=response.content, status_code=response.status_code,
                            headers=safe_headers)
            if is_logout_endpoint:
                _clear_auth_cookies(resp, _cookie_secure(request))
            return resp
        except Exception:
            resp = Response(
                content=json.dumps({"error": "service_unavailable", "error_description": "Keycloak is not reachable. Start Keycloak first."}),
                status_code=503,
                headers={"Content-Type": "application/json"},
            )
            # Déconnexion : les cookies partent même si Keycloak ne répond
            # pas. Sinon « Logout » pendant une panne laissait la session dans
            # le navigateur — rouverte sans mot de passe au rechargement.
            if is_logout_endpoint:
                _clear_auth_cookies(resp, _cookie_secure(request))
            return resp
