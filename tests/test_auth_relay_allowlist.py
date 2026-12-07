"""
Relais /auth/* du dashboard vers Keycloak : seul le realm multi-agent passe.

Relevé mx9, 2026-11-22 (relais de v3.2.36, Keycloak 26.8.2) : le contrôle
testait le préfixe sur le chemin brut et « .. » sur le chemin normalisé, puis
relayait le chemin brut. « …/openid-connect/../../../master/… » (ou %2e%2e)
atteignait ainsi le realm master, son endpoint token et la console
d'administration derrière tout proxy qui transmet le chemin tel quel
(scripts/proxy.sh, nginx sans URI). Le relais n'accepte plus qu'une liste
exacte de chemins et ne relaie que la valeur de cette liste.
"""
import base64
import json
import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'web', 'backend'))

pytest.importorskip("fastapi")
import httpx  # noqa: E402

OC = "realms/multi-agent/protocol/openid-connect"


def _fake_jwt(claims: dict) -> str:
    def enc(d):
        return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return f"{enc({'alg': 'RS256'})}.{enc(claims)}.fakesig"


@pytest.fixture(scope="module")
def srv():
    import server
    return server


@pytest.fixture
def system_mod(srv):
    from multi_agent.routers import system
    return system


@pytest.fixture
def upstream(system_mod, monkeypatch):
    """Keycloak factice : enregistre chaque requête relayée (méthode, URL)."""
    calls = []
    token = _fake_jwt({"preferred_username": "alice"})

    class _FakeKeycloak:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def request(self, method, url, **kwargs):
            calls.append((method, url))
            if url.endswith("/protocol/openid-connect/token"):
                return httpx.Response(200, json={"access_token": token, "expires_in": 300,
                                                 "refresh_token": "r", "refresh_expires_in": 1800})
            return httpx.Response(200, json={"relayed": url})

    # Seul le module du relais voit le faux client ; le client de test reste httpx.
    monkeypatch.setattr(system_mod, "httpx", SimpleNamespace(AsyncClient=lambda *a, **k: _FakeKeycloak()))
    return calls


@pytest.fixture
def client(srv):
    transport = httpx.ASGITransport(app=srv.app, raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url="http://test")


def _request(method: str, path: str, body: bytes = b""):
    """Requête telle que la route la reçoit, « .. » littéral compris (aucun client
    HTTP Python ne l'envoie sans le résoudre ; curl --path-as-is, lui, le fait)."""
    from starlette.requests import Request
    full = "/auth/" + path
    scope = {"type": "http", "method": method, "path": full, "raw_path": full.encode(),
             "query_string": b"", "headers": [], "scheme": "http",
             "server": ("test", 80), "client": ("127.0.0.1", 1)}

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(scope, receive)


# Chemins tels que la route les reçoit (déjà décodés une fois par Starlette).
REFUSED_PATHS = [
    ("GET", f"{OC}/../../../master/.well-known/openid-configuration"),
    ("POST", f"{OC}/../../../master/protocol/openid-connect/token"),
    ("GET", f"{OC}/../../../../admin/master/console/"),
    ("GET", f"{OC}/../../../../admin/realms/multi-agent/users"),
    ("GET", f"{OC}/x/../token"),
    ("GET", f"{OC}/%2e%2e/%2e%2e/%2e%2e/master/.well-known/openid-configuration"),
    ("GET", f"{OC}/..\\..\\..\\master/.well-known/openid-configuration"),
    ("GET", "realms/master/.well-known/openid-configuration"),
    ("POST", "realms/master/protocol/openid-connect/token"),
    ("GET", "admin/master/console/"),
    ("GET", "realms/multi-agent/account/"),
    ("GET", "resources/"),
    ("GET", f"{OC}/certs"),
    ("GET", f"{OC}/auth"),
    ("POST", f"{OC}/token/introspect"),
    ("POST", f"{OC}/token/"),
    ("GET", "realms/MULTI-AGENT/.well-known/openid-configuration"),
]

# Formes encodées qu'un client HTTP envoie réellement sur le réseau.
REFUSED_URLS = [
    ("GET", f"/auth/{OC}/%2e%2e/%2e%2e/%2e%2e/master/.well-known/openid-configuration"),
    ("GET", f"/auth/{OC}/%2E%2E%2F%2E%2E%2F%2E%2E%2Fmaster/.well-known/openid-configuration"),
    ("GET", f"/auth/{OC}/%2e%2e/%2e%2e/%2e%2e/%2e%2e/admin/master/console/"),
    ("POST", f"/auth/{OC}/%2e%2e/%2e%2e/%2e%2e/master/protocol/openid-connect/token"),
]


@pytest.mark.anyio
class TestKeycloakRelayAllowlist:
    @pytest.mark.parametrize("method,path", REFUSED_PATHS)
    async def test_route_refuses_and_relays_nothing(self, system_mod, upstream, method, path):
        resp = await system_mod.proxy_keycloak(_request(method, path), path)
        assert resp.status_code == 403
        assert upstream == []

    @pytest.mark.parametrize("method,url", REFUSED_URLS)
    async def test_encoded_traversal_refused_over_http(self, client, upstream, method, url):
        async with client:
            r = await client.request(method, url, content=b"grant_type=password")
        assert r.status_code == 403
        assert upstream == []

    async def test_discovery_relayed_verbatim(self, client, upstream, system_mod):
        async with client:
            r = await client.get("/auth/realms/multi-agent/.well-known/openid-configuration")
        assert r.status_code == 200
        assert upstream == [("GET", f"{system_mod.cfg.KEYCLOAK_URL}/realms/multi-agent/.well-known/openid-configuration")]

    async def test_token_relayed_with_cookies(self, client, upstream, system_mod):
        async with client:
            r = await client.post(f"/auth/{OC}/token",
                                  content=b"grant_type=password&client_id=multi-agent-web",
                                  headers={"content-type": "application/x-www-form-urlencoded"})
        assert r.status_code == 200
        assert upstream == [("POST", f"{system_mod.cfg.KEYCLOAK_URL}/{OC}/token")]
        assert "access_token" not in r.json()
        assert any(c.startswith("ma_access=") for c in r.headers.get_list("set-cookie"))

    async def test_logout_relayed(self, client, upstream, system_mod):
        async with client:
            r = await client.post(f"/auth/{OC}/logout", content=b"client_id=multi-agent-web",
                                  headers={"content-type": "application/x-www-form-urlencoded"})
        assert r.status_code == 200
        assert upstream == [("POST", f"{system_mod.cfg.KEYCLOAK_URL}/{OC}/logout")]
