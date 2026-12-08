"""Routes /api/agent-chat : proxy vers le shim Robeke (B1)."""

import json
import re

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response, StreamingResponse

from .. import config as cfg
from ..auth import _extract_username_from_jwt, _get_freemium_token, _request_token
from ..deps import read_body_capped

router = APIRouter()

_RPC_MAX_BODY = 1_000_000
# Types de contenu du shim rendus tels quels au navigateur. Tout autre type
# (text/html, image/svg+xml…) serait interprété sous l'origine du dashboard,
# où un script peut piloter les agents : il est servi en binaire inerte.
_SAFE_PROXY_MEDIA = frozenset({"application/json", "text/plain", "text/event-stream",
                               "application/x-ndjson"})


def _proxied_media_type(resp) -> str:
    raw = resp.headers.get("content-type", "application/json")
    base = raw.split(";", 1)[0].strip().lower()
    return raw if base in _SAFE_PROXY_MEDIA else "application/octet-stream"


@router.get("/api/agent-chat/health")
async def agent_chat_health():
    """Proxy to shim /health — public, wraps 'ok' text in JSON."""
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(f"{cfg.AGENT_SHIM_URL}/health", timeout=5.0)
            text = resp.text.strip()
            if text == "ok":
                return {"status": "ok"}
            return {"status": text}
    except Exception:
        return Response(
            content=json.dumps({"status": "error", "detail": "shim unreachable"}),
            status_code=503,
            media_type="application/json",
        )


@router.get("/api/agent-chat/spec")
async def agent_chat_spec():
    """Proxy to shim /spec — public."""
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(f"{cfg.AGENT_SHIM_URL}/spec", timeout=5.0)
            return Response(content=resp.content, status_code=resp.status_code,
                            media_type=_proxied_media_type(resp))
    except Exception:
        return Response(
            content=json.dumps({"error": "shim unreachable"}),
            status_code=503,
            media_type="application/json",
        )


@router.post("/api/agent-chat/rpc")
async def agent_chat_rpc(request: Request):
    """Proxy to shim /rpc — auth bridge: dashboard JWT -> freemium JWT."""
    username = _extract_username_from_jwt(_request_token(request))
    if not username:
        return Response(
            content=json.dumps({"error": "cannot extract username from token"}),
            status_code=401,
            media_type="application/json",
        )

    freemium_token = await _get_freemium_token(username)
    if not freemium_token:
        return Response(
            content=json.dumps({"error": "failed to obtain freemium token"}),
            status_code=502,
            media_type="application/json",
        )

    try:
        body = await read_body_capped(request, _RPC_MAX_BODY)
    except HTTPException as exc:
        return Response(content=json.dumps({"error": "request too large" if exc.status_code == 413
                                            else "invalid request"}),
                        status_code=exc.status_code, media_type="application/json")
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                f"{cfg.AGENT_SHIM_URL}/rpc",
                content=body,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {freemium_token}",
                },
                timeout=120.0,  # MCP calls can be long
            )
            return Response(content=resp.content, status_code=resp.status_code,
                            media_type=_proxied_media_type(resp))
    except httpx.TimeoutException:
        return Response(
            content=json.dumps({"error": "shim timeout"}),
            status_code=504,
            media_type="application/json",
        )
    except Exception:
        return Response(
            content=json.dumps({"error": "shim unreachable"}),
            status_code=503,
            media_type="application/json",
        )


@router.get("/api/agent-chat/facts")
async def agent_chat_facts(request: Request):
    """Proxy to shim /api/facts — requires auth."""
    username = _extract_username_from_jwt(_request_token(request))
    if not username:
        return Response(content=json.dumps({"error": "unauthorized"}), status_code=401,
                        media_type="application/json")
    freemium_token = await _get_freemium_token(username)
    if not freemium_token:
        return Response(content=json.dumps({"error": "failed to obtain freemium token"}), status_code=502,
                        media_type="application/json")
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                f"{cfg.AGENT_SHIM_URL}/api/facts",
                headers={"Authorization": f"Bearer {freemium_token}"},
                timeout=10.0,
            )
            return Response(content=resp.content, status_code=resp.status_code,
                            media_type=_proxied_media_type(resp))
    except Exception:
        return Response(content=json.dumps({"error": "shim unreachable"}), status_code=503,
                        media_type="application/json")


@router.get("/api/agent-chat/events")
async def agent_chat_events(request: Request):
    """SSE proxy to shim /events/progress — requires auth with user isolation."""
    username = _extract_username_from_jwt(_request_token(request))
    if not username:
        return Response(content=json.dumps({"error": "unauthorized"}), status_code=401,
                        media_type="application/json")
    freemium_token = await _get_freemium_token(username)
    if not freemium_token:
        return Response(content=json.dumps({"error": "failed to obtain freemium token"}), status_code=502,
                        media_type="application/json")
    async def stream():
        async with httpx.AsyncClient() as client:
            async with client.stream("GET", f"{cfg.AGENT_SHIM_URL}/events/progress",
                                     headers={"Authorization": f"Bearer {freemium_token}"},
                                     timeout=httpx.Timeout(connect=10, read=300, write=10, pool=10)) as resp:
                async for chunk in resp.aiter_bytes():
                    yield chunk
    try:
        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    except Exception:
        return Response(content=json.dumps({"error": "shim unreachable"}), status_code=503,
                        media_type="application/json")


@router.get("/api/agent-chat/conversations")
async def agent_chat_conversations(request: Request):
    """Proxy to shim /api/conversations — requires auth."""
    username = _extract_username_from_jwt(_request_token(request))
    if not username:
        return Response(content=json.dumps({"error": "unauthorized"}), status_code=401,
                        media_type="application/json")
    freemium_token = await _get_freemium_token(username)
    if not freemium_token:
        return Response(content=json.dumps({"error": "failed to obtain freemium token"}), status_code=502,
                        media_type="application/json")
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                f"{cfg.AGENT_SHIM_URL}/api/conversations",
                headers={"Authorization": f"Bearer {freemium_token}"},
                timeout=10.0,
            )
            return Response(content=resp.content, status_code=resp.status_code,
                            media_type=_proxied_media_type(resp))
    except Exception:
        return Response(content=json.dumps({"error": "shim unreachable"}), status_code=503,
                        media_type="application/json")


@router.get("/api/agent-chat/conversations/{conv_id}/messages")
async def agent_chat_conversation_messages(conv_id: str, request: Request):
    """Proxy to shim /api/conversations/{id}/messages — requires auth."""
    if not re.match(r'^[a-zA-Z0-9_-]+$', conv_id):
        raise HTTPException(status_code=400, detail="Invalid conversation ID format")
    username = _extract_username_from_jwt(_request_token(request))
    if not username:
        return Response(content=json.dumps({"error": "unauthorized"}), status_code=401,
                        media_type="application/json")
    freemium_token = await _get_freemium_token(username)
    if not freemium_token:
        return Response(content=json.dumps({"error": "failed to obtain freemium token"}), status_code=502,
                        media_type="application/json")
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                f"{cfg.AGENT_SHIM_URL}/api/conversations/{conv_id}/messages",
                headers={"Authorization": f"Bearer {freemium_token}"},
                timeout=10.0,
            )
            return Response(content=resp.content, status_code=resp.status_code,
                            media_type=_proxied_media_type(resp))
    except Exception:
        return Response(content=json.dumps({"error": "shim unreachable"}), status_code=503,
                        media_type="application/json")
