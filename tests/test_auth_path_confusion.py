"""
Le middleware d'authentification décide sur le chemin que le routeur utilise.

Relevé mx9, 2026-12-05 : le middleware lisait `request.url.path`. Starlette
reconstruit cette URL à partir de l'en-tête Host fourni par le client ; avec
« Host: x/y » le chemin lu devenait « /y/api/agents », qui ne commence plus
par « /api/ » : la requête passait sans jeton, alors que le routeur, lui,
servait bien « /api/agents ». Toute l'API — envoi de commandes aux agents
compris — était ouverte à un anonyme derrière un proxy qui transmet Host tel
quel (scripts/proxy.sh, ou un accès direct au port du backend).
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'web', 'backend'))

pytest.importorskip("fastapi")
import httpx  # noqa: E402

HOSTILE_HOSTS = [
    "evil/x",
    "evil/x/",
    "evil?",
    "evil?x=",
    "evil#",
    "evil/assets",
    "evil/auth",
    "evil/favicon",
    "evil\\x",
    "evil/x?y#z",
    "evil:80/x",
    "user@evil/x",
    "[::1",
    "",
    " ",
]


@pytest.fixture(scope="module")
def srv():
    import server
    return server


@pytest.fixture
def client(srv, monkeypatch):
    from multi_agent import state
    monkeypatch.setattr(state, "redis_pool", None)
    transport = httpx.ASGITransport(app=srv.app, raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url="http://test")


def _scope(path: str, host: str) -> dict:
    return {"type": "http", "method": "GET", "path": path, "raw_path": path.encode(),
            "query_string": b"", "headers": [(b"host", host.encode("latin-1"))],
            "scheme": "http", "server": ("127.0.0.1", 8050), "client": ("127.0.0.1", 1),
            "root_path": ""}


@pytest.mark.anyio
async def test_transport_delivers_the_hostile_host_verbatim():
    """Garde du test lui-même : le Host hostile atteint bien l'application."""
    seen = {}

    async def app(scope, receive, send):
        seen["host"] = dict(scope["headers"]).get(b"host")
        seen["path"] = scope["path"]
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        await c.get("/api/agents", headers={"host": "evil/x"})
    assert seen == {"host": b"evil/x", "path": "/api/agents"}


class TestRoutedPathHelper:
    """Le chemin de décision est celui du scope ASGI, jamais l'URL reconstruite."""

    @pytest.mark.parametrize("host", HOSTILE_HOSTS)
    def test_routed_path_ignores_the_host_header(self, srv, host):
        from starlette.requests import Request
        assert srv._routed_path(Request(_scope("/api/agents", host))) == "/api/agents"

    def test_routed_path_strips_the_root_path_like_the_router(self, srv):
        from starlette.requests import Request
        scope = _scope("/dash/api/agents", "dashboard.example.com")
        scope["root_path"] = "/dash"
        assert srv._routed_path(Request(scope)) == "/api/agents"

    def test_reconstructed_url_is_not_the_routed_path(self, srv):
        """Pourquoi `request.url.path` ne doit pas décider : il dépend du Host."""
        from starlette.requests import Request
        request = Request(_scope("/api/agents", "evil/x"))
        assert srv._routed_path(request) == "/api/agents"
        print("request.url.path avec Host hostile :", repr(request.url.path))


@pytest.mark.anyio
class TestHostHeaderCannotHideTheApiPath:
    @pytest.mark.parametrize("host", HOSTILE_HOSTS)
    async def test_read_route_still_requires_a_token(self, client, host):
        async with client:
            r = await client.get("/api/agents", headers={"host": host})
        assert r.status_code == 401, f"Host {host!r} → {r.status_code} {r.text[:80]}"

    @pytest.mark.parametrize("host", HOSTILE_HOSTS)
    async def test_send_route_still_requires_a_token(self, client, host):
        async with client:
            r = await client.post("/api/agent/bad-id/keys", json={"keys": ["Enter"]},
                                  headers={"host": host})
        assert r.status_code == 401, f"Host {host!r} → {r.status_code} {r.text[:80]}"

    @pytest.mark.parametrize("host", HOSTILE_HOSTS)
    async def test_ws_path_over_http_still_requires_a_token(self, client, host):
        async with client:
            r = await client.get("/ws/status", headers={"host": host})
        assert r.status_code == 401, f"Host {host!r} → {r.status_code}"

    async def test_normal_host_unchanged(self, client):
        async with client:
            anonymous = await client.get("/api/agents", headers={"host": "dashboard.example.com"})
            public = await client.get("/api/agent-chat/health")
        assert anonymous.status_code == 401
        assert public.status_code in (200, 503)   # route publique, shim absent ou non
