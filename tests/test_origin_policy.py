"""
Origine des requêtes : même hôte par défaut, plus de « * » implicite.

Relevé mx9, 2026-12-05 : ALLOWED_ORIGINS valait « * » par défaut, avec
allow_credentials. Starlette renvoyait alors l'Origin du demandeur avec
Access-Control-Allow-Credentials, et l'Origin des WebSockets n'était pas
contrôlée. Les cookies de session sont SameSite=Strict, mais « même site »
veut dire même domaine enregistrable : un autre sous-domaine ou un autre port
du même hôte recevait les cookies et pouvait lire l'API et les terminaux
(clés, jetons affichés dans les panes) avec la session de l'opérateur.
"""
import asyncio
import importlib
import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'web', 'backend'))

pytest.importorskip("fastapi")
import httpx  # noqa: E402


@pytest.fixture(scope="module")
def srv():
    import server
    return server


@pytest.fixture
def cfg(monkeypatch):
    """Configuration par défaut, quel que soit l'environnement du lanceur."""
    from multi_agent import config
    monkeypatch.setattr(config, "_ALLOWED_ORIGINS", [])
    monkeypatch.setattr(config, "_ALLOW_ANY_ORIGIN", False)
    return config


SAME_HOST = [
    ("https://dash.example.com", {"host": "dash.example.com"}),
    ("https://dash.example.com:8443", {"host": "dash.example.com"}),
    ("http://dash.example.com", {"host": "dash.example.com:8050"}),
    ("https://DASH.Example.com", {"host": "dash.example.com"}),
    ("https://dash.example.com/", {"host": "dash.example.com"}),
    ("https://dash.example.com", {"host": "127.0.0.1:8050", "x-forwarded-host": "dash.example.com"}),
    ("https://dash.example.com", {"host": "backend", "x-forwarded-host": "edge.example.net, dash.example.com:443"}),
    ("http://127.0.0.1:8050", {"host": "127.0.0.1:8050"}),
    ("http://[::1]:8050", {"host": "[::1]:8050"}),
]

FOREIGN = [
    ("https://evil.example.com", {"host": "dash.example.com"}),            # sous-domaine frère
    ("https://example.com", {"host": "dash.example.com"}),                 # domaine parent
    ("https://dash.example.com.evil.net", {"host": "dash.example.com"}),   # suffixe
    ("https://evildash.example.com", {"host": "dash.example.com"}),        # préfixe
    ("https://dash.example.com@evil.net", {"host": "dash.example.com"}),   # userinfo
    ("https://evil.net/dash.example.com", {"host": "dash.example.com"}),
    ("https://evil.net", {"host": "dash.example.com", "x-forwarded-host": ""}),
    ("null", {"host": "dash.example.com"}),
    ("", {"host": "dash.example.com"}),
    ("dash.example.com", {"host": "dash.example.com"}),                    # pas une origine
    ("chrome-extension://dash.example.com", {"host": "dash.example.com"}),
    ("file://dash.example.com", {"host": "dash.example.com"}),
    ("http://[::1", {"host": "[::1]:8050"}),                               # origine invalide
    ("https://evil.net", {}),
]


class TestOriginAllowed:
    @pytest.mark.parametrize("origin,headers", SAME_HOST)
    def test_same_host_is_allowed(self, cfg, origin, headers):
        assert cfg.origin_allowed(origin, headers) is True

    @pytest.mark.parametrize("origin,headers", FOREIGN)
    def test_foreign_origin_is_refused(self, cfg, origin, headers):
        assert cfg.origin_allowed(origin, headers) is False

    def test_local_dev_origins_stay_allowed(self, cfg):
        assert cfg.origin_allowed("http://localhost:5173", {"host": "127.0.0.1:8050"})
        assert cfg.origin_allowed("http://localhost:8050", {"host": "127.0.0.1:8050"})

    def test_explicit_list_opens_named_origins_only(self, cfg, monkeypatch):
        monkeypatch.setattr(cfg, "_ALLOWED_ORIGINS", ["https://console.example.net"])
        assert cfg.origin_allowed("https://console.example.net", {"host": "dash.example.com"})
        assert cfg.origin_allowed("https://console.example.net/", {"host": "dash.example.com"})
        assert not cfg.origin_allowed("https://other.example.net", {"host": "dash.example.com"})
        assert not cfg.origin_allowed("http://console.example.net", {"host": "dash.example.com"})

    def test_explicit_star_still_opens_everything(self, cfg, monkeypatch):
        monkeypatch.setattr(cfg, "_ALLOW_ANY_ORIGIN", True)
        assert cfg.origin_allowed("https://evil.net", {"host": "dash.example.com"})


class TestDefaultConfiguration:
    def _reloaded(self, monkeypatch, value):
        from multi_agent import config
        if value is None:
            monkeypatch.delenv("ALLOWED_ORIGINS", raising=False)
        else:
            monkeypatch.setenv("ALLOWED_ORIGINS", value)
        return importlib.reload(config)

    def test_default_is_not_star(self, monkeypatch):
        from multi_agent import config
        try:
            cfg = self._reloaded(monkeypatch, None)
            assert cfg._ALLOWED_ORIGINS == []
            assert cfg._ALLOW_ANY_ORIGIN is False
            cfg = self._reloaded(monkeypatch, "")
            assert cfg._ALLOW_ANY_ORIGIN is False
        finally:
            monkeypatch.undo()
            importlib.reload(config)

    def test_star_must_be_written_by_the_operator(self, monkeypatch):
        from multi_agent import config
        try:
            cfg = self._reloaded(monkeypatch, "https://a.example/ , *")
            assert cfg._ALLOW_ANY_ORIGIN is True
            cfg = self._reloaded(monkeypatch, "https://a.example/, https://b.example")
            assert cfg._ALLOW_ANY_ORIGIN is False
            assert cfg._ALLOWED_ORIGINS == ["https://a.example", "https://b.example"]
        finally:
            monkeypatch.undo()
            importlib.reload(config)


@pytest.mark.anyio
class TestCorsDoesNotReflectForeignOrigins:
    """Sans « * » explicite, aucune réponse n'autorise une origine étrangère
    à lire l'API avec les cookies de l'opérateur."""

    # La couche CORS est SOUS l'authentification : seule une requête portant
    # une session valide l'atteint — c'est exactement le cas à protéger (le
    # navigateur de l'opérateur joint ses cookies à la requête de l'attaquant).
    SESSION = {"cookie": "ma_access=jeton-de-l-operateur"}

    @pytest.fixture
    def client(self, srv, monkeypatch):
        monkeypatch.setattr(srv, "_verify_jwt_minimal", lambda t: True)
        transport = httpx.ASGITransport(app=srv.app, raise_app_exceptions=False)
        return httpx.AsyncClient(transport=transport, base_url="http://dash.example.com")

    def _skip_if_operator_opened_everything(self, srv):
        if srv.cfg._ALLOW_ANY_ORIGIN:
            pytest.skip("ALLOWED_ORIGINS=* dans l'environnement du lanceur")

    @pytest.mark.parametrize("origin", ["https://evil.example.com", "https://evil.net", "null"])
    async def test_simple_request(self, srv, client, origin):
        self._skip_if_operator_opened_everything(srv)
        async with client:
            r = await client.get("/api/agents", headers={"origin": origin, **self.SESSION})
        assert r.status_code == 200          # la session est valide…
        # …mais la réponse reste illisible depuis ailleurs : sans
        # Access-Control-Allow-Origin, le navigateur la refuse au script
        # (Allow-Credentials seul, que Starlette émet toujours, n'ouvre rien).
        assert "access-control-allow-origin" not in r.headers

    @pytest.mark.parametrize("origin", ["https://evil.example.com", "https://evil.net"])
    async def test_preflight(self, srv, client, origin):
        self._skip_if_operator_opened_everything(srv)
        async with client:
            r = await client.options("/api/agent/300/send", headers={
                "origin": origin, "access-control-request-method": "POST",
                "access-control-request-headers": "content-type,x-csrf-token", **self.SESSION})
        assert r.headers.get("access-control-allow-origin") not in (origin, "*")

    async def test_local_dev_origin_still_served(self, srv, client):
        async with client:
            r = await client.get("/api/agents",
                                 headers={"origin": "http://localhost:5173", **self.SESSION})
        assert r.status_code == 200
        assert r.headers.get("access-control-allow-origin") in ("http://localhost:5173", "*")


class _StubWebSocket:
    """WebSocket minimal : ce que lisent les handlers avant accept()."""

    def __init__(self, headers):
        self.headers = headers
        self.client = SimpleNamespace(host="203.0.113.9")
        self.query_params = {}
        self.cookies = {"ma_access": "jeton"}
        self.close_code = None
        self.accepted = False

    async def accept(self):
        self.accepted = True

    async def close(self, code=1000):
        self.close_code = code


class TestWebSocketOrigin:
    """Session valide + origine étrangère : fermeture 1008 avant tout flux."""

    @pytest.fixture
    def ws_mod(self, cfg, monkeypatch):
        import multi_agent.routers.ws as ws_mod
        monkeypatch.setattr(ws_mod, "_verify_jwt_minimal", lambda t: True)
        monkeypatch.setattr(ws_mod.state, "redis_pool", None)
        return ws_mod

    @pytest.mark.parametrize("origin", ["https://evil.example.com", "https://evil.net", "null"])
    def test_agent_stream_refuses_foreign_origin(self, ws_mod, origin, capsys):
        ws = _StubWebSocket({"origin": origin, "host": "dash.example.com"})
        asyncio.run(ws_mod.websocket_agent_output(ws, "300"))
        assert ws.close_code == 1008
        assert ws.accepted is False
        assert "ORIGIN REFUSED" in capsys.readouterr().out

    @pytest.mark.parametrize("origin", ["https://evil.example.com", "https://evil.net", "null"])
    def test_status_stream_refuses_foreign_origin(self, ws_mod, origin):
        ws = _StubWebSocket({"origin": origin, "host": "dash.example.com"})
        asyncio.run(ws_mod.websocket_status(ws))
        assert ws.close_code == 1008
        assert ws.accepted is False

    def test_origin_check_passes_for_the_dashboard_itself(self, ws_mod):
        ws = _StubWebSocket({"origin": "https://dash.example.com", "host": "dash.example.com"})
        assert ws_mod._ws_origin_ok(ws) is True

    def test_no_origin_means_not_a_browser(self, ws_mod):
        """Un client sans Origin n'a pas de session ambiante : le ticket ou le
        cookie reste exigé, l'origine n'apporte rien."""
        assert ws_mod._ws_origin_ok(_StubWebSocket({"host": "dash.example.com"})) is True

    def test_refusal_log_cannot_be_forged_by_the_origin_header(self, ws_mod, capsys):
        ws = _StubWebSocket({"origin": "https://evil.net\n[ws] ACCEPTED agent=300",
                             "host": "dash.example.com"})
        assert ws_mod._ws_origin_ok(ws) is False
        out = capsys.readouterr().out
        assert out.count("\n") == 1          # une seule ligne de log
        assert "\\n[ws] ACCEPTED" in out     # le saut de ligne est échappé
