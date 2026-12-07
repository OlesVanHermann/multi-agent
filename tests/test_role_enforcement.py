"""
Rôles du realm appliqués côté serveur (admin > operator > viewer).

Relevé mx9, 2026-12-05 : setup/KEYCLOAK.md promettait « viewer = Read only »
et « operator = View + send commands », mais le backend ne lisait le claim
`roles` que pour le renvoyer au frontend. Un compte viewer pouvait envoyer des
prompts aux agents (exécution de commandes sur le serveur), les arrêter et
changer la configuration. Le contrôle vit maintenant dans le middleware
d'authentification (web/backend/server.py, multi_agent/auth.py).
"""
import base64
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'web', 'backend'))

pytest.importorskip("fastapi")
import httpx  # noqa: E402

INSUFFICIENT = "Insufficient role"


def _token(**claims) -> str:
    def enc(d):
        return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return f"{enc({'alg': 'RS256'})}.{enc(claims)}.sig"


VIEWER = _token(preferred_username="v", roles=["viewer"])
OPERATOR = _token(preferred_username="o", roles=["operator", "default-roles-multi-agent"])
ADMIN = _token(preferred_username="a", realm_access={"roles": ["admin"]})
NO_ROLE = _token(preferred_username="legacy", roles=["default-roles-multi-agent", "offline_access"])


@pytest.fixture(scope="module")
def srv():
    import server
    return server


@pytest.fixture
def client(srv, monkeypatch):
    """Signature tenue pour valide : seul le contrôle de rôle est sous test.
    Redis absent : les routes sondées répondent sans effet de bord."""
    from multi_agent import auth as auth_mod, state

    def _no_keycloak():
        raise RuntimeError("pas de Keycloak dans ce test")

    monkeypatch.setattr(srv, "_verify_jwt_minimal", lambda t: True)
    # Les routes qui relisent le nom d'utilisateur revérifient la signature :
    # sans clé, elles répondent 401 — aucun appel réseau vers un Keycloak réel.
    monkeypatch.setattr(auth_mod, "_jwks_client", _no_keycloak)
    monkeypatch.setattr(state, "redis_pool", None)
    transport = httpx.ASGITransport(app=srv.app, raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url="http://test")


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


def _refused_for_role(response) -> bool:
    return response.status_code == 403 and INSUFFICIENT in response.text


# Routes sondées : chacune répond AVANT tout effet de bord (id invalide, Redis
# absent) — ce qui est observé est la décision du middleware, pas la route.
OPERATOR_WRITES = [
    ("POST", "/api/agent/300/send", {"message": "id"}),
    ("POST", "/api/agent/300/input", {"text": "id", "submit": True}),
    ("POST", "/api/agent/300/keys", {"keys": ["Enter"]}),
    ("POST", "/api/agent/300/notes", {"content": "x"}),
    ("POST", "/api/chat", {"text": "hello"}),
    ("POST", "/api/echo/300-200/observe", {"target_agent": "300-300"}),
    ("POST", "/api/agent-chat/rpc", {}),
    ("POST", "/api/upload", None),
]
ADMIN_WRITES = [
    ("POST", "/api/agent/300/start", None),
    ("POST", "/api/agent/300/stop", None),
    ("POST", "/api/agent/300/restart", None),
    ("POST", "/api/agent/300/update", None),
    ("POST", "/api/agent/300/new-session", None),
    ("POST", "/api/config/logins-models", {"agent_id": "300", "type": "model", "value": "x"}),
    ("POST", "/api/config/engine", {"agent_id": "300", "cli": "x", "model": "x"}),
    ("POST", "/api/config/effort", {"agent_id": "300", "level": "H"}),
    ("POST", "/api/config/ultracode", {"agent_id": "300", "value": "on"}),
    ("POST", "/api/config/autocompact", {"agent_id": "300", "value": "1m"}),
    ("POST", "/api/config/advisor", {"agent_id": "300", "value": ""}),
    ("POST", "/api/config/tmux-size", {"width": 100}),
    ("POST", "/api/config/history-view", {"view": "both"}),
    ("POST", "/api/config/panel", {"agent_id": "300", "panel": ""}),
    ("POST", "/api/config/keepalive/start", {"profile": "x"}),
    ("POST", "/api/config/keepalive/stop", {"profile": "x"}),
    ("POST", "/api/config/keepalive/probe", {"profile": "x"}),
    ("POST", "/api/config/crontab", {"agent_id": "300", "period": 10, "prompt": "x"}),
    ("PUT", "/api/config/crontab", {"agent_id": "300", "period": 10}),
    ("DELETE", "/api/config/crontab", {"agent_id": "300", "period": 10}),
]


@pytest.mark.anyio
class TestViewerIsReadOnly:
    @pytest.mark.parametrize("method,path,body", OPERATOR_WRITES + ADMIN_WRITES)
    async def test_viewer_cannot_write(self, client, method, path, body):
        async with client:
            r = await client.request(method, path, json=body, headers=_bearer(VIEWER))
        assert _refused_for_role(r), f"{method} {path} → {r.status_code} {r.text[:120]}"

    async def test_viewer_can_read(self, client):
        async with client:
            r = await client.get("/api/agents", headers=_bearer(VIEWER))
        assert r.status_code == 200

    async def test_viewer_keeps_ws_ticket_and_frontend_logs(self, client):
        """Le ticket ouvre les flux en lecture seule ; le journal du frontend
        n'agit sur aucun agent."""
        async with client:
            ticket = await client.post("/api/ws-ticket", headers=_bearer(VIEWER))
            logs = await client.post("/api/logs/frontend", json={"events": []},
                                     headers=_bearer(VIEWER))
        assert ticket.status_code == 503  # Redis absent : la route a été atteinte
        assert logs.status_code == 200

    async def test_viewer_keeps_own_favoris(self, client):
        async with client:
            r = await client.post("/api/config/favoris", json={"favoris": {}},
                                  headers=_bearer(VIEWER))
        # 401 = la route a été atteinte (elle revérifie la signature du jeton).
        assert not _refused_for_role(r)


@pytest.mark.anyio
class TestOperatorSendsButDoesNotAdminister:
    @pytest.mark.parametrize("method,path,body", ADMIN_WRITES)
    async def test_operator_cannot_administer(self, client, method, path, body):
        async with client:
            r = await client.request(method, path, json=body, headers=_bearer(OPERATOR))
        assert _refused_for_role(r), f"{method} {path} → {r.status_code} {r.text[:120]}"

    async def test_operator_passes_the_role_gate_on_send_routes(self, client):
        async with client:
            chat = await client.post("/api/chat", json={"text": "x"}, headers=_bearer(OPERATOR))
            keys = await client.post("/api/agent/bad-id/keys", json={"keys": ["Enter"]},
                                     headers=_bearer(OPERATOR))
        assert chat.status_code == 503      # Redis absent : route atteinte
        assert keys.status_code == 400      # id invalide : route atteinte


@pytest.mark.anyio
class TestAdminAndLegacyAccounts:
    async def test_admin_passes_the_role_gate(self, client):
        async with client:
            life = await client.post("/api/agent/bad-id/stop", headers=_bearer(ADMIN))
            conf = await client.post("/api/config/effort", headers=_bearer(ADMIN),
                                     json={"agent_id": "bad-id", "level": "H"})
        assert life.status_code == 400 and INSUFFICIENT not in life.text
        assert conf.status_code == 400 and INSUFFICIENT not in conf.text

    async def test_account_without_role_keeps_full_access_by_default(self, client):
        """keycloak_user_create.sh a toujours créé des comptes sans rôle : ce
        sont les opérateurs en place, ils ne doivent pas être enfermés dehors."""
        async with client:
            r = await client.post("/api/agent/bad-id/stop", headers=_bearer(NO_ROLE))
        assert r.status_code == 400 and INSUFFICIENT not in r.text

    async def test_default_role_can_be_tightened(self, client, monkeypatch):
        from multi_agent import config as cfg
        monkeypatch.setattr(cfg, "DEFAULT_ROLE_LEVEL", cfg.ROLE_LEVELS["viewer"])
        async with client:
            read = await client.get("/api/agents", headers=_bearer(NO_ROLE))
            write = await client.post("/api/chat", json={"text": "x"}, headers=_bearer(NO_ROLE))
        assert read.status_code == 200
        assert _refused_for_role(write)

    async def test_default_role_none_denies_everything(self, client, monkeypatch):
        from multi_agent import config as cfg
        monkeypatch.setattr(cfg, "DEFAULT_ROLE_LEVEL", 0)
        async with client:
            read = await client.get("/api/agents", headers=_bearer(NO_ROLE))
            admin_read = await client.get("/api/agents", headers=_bearer(ADMIN))
        assert _refused_for_role(read)
        assert admin_read.status_code == 200

    async def test_highest_role_wins(self, client):
        both = _token(roles=["viewer"], realm_access={"roles": ["admin"]})
        async with client:
            r = await client.post("/api/agent/bad-id/stop", headers=_bearer(both))
        assert r.status_code == 400


class TestRouteTableIsClassified:
    """Toute route mutative de l'API a un niveau voulu. Une route ajoutée sans
    être classée ici fait échouer ce test : la décision reste explicite."""

    VIEWER_WRITES = {"/api/ws-ticket", "/api/logs/frontend", "/api/config/favoris",
                     "/api/config/favoris/rename", "/api/config/favoris/delete"}
    OPERATOR_PATHS = {
        "/api/agent/{agent_id}/send", "/api/agent/{agent_id}/input",
        "/api/agent/{agent_id}/keys", "/api/agent/{agent_id}/notes",
        "/api/chat", "/api/echo/{echo_id}/observe", "/api/agent-chat/rpc", "/api/upload",
    }
    ADMIN_PATHS = {
        "/api/agent/{agent_id}/start", "/api/agent/{agent_id}/stop",
        "/api/agent/{agent_id}/restart", "/api/agent/{agent_id}/update",
        "/api/agent/{agent_id}/new-session",
        "/api/config/logins-models", "/api/config/engine", "/api/config/effort",
        "/api/config/ultracode", "/api/config/autocompact", "/api/config/advisor",
        "/api/config/tmux-size",
        "/api/config/tmux-width", "/api/config/history-view", "/api/config/panel",
        "/api/config/keepalive/start", "/api/config/keepalive/stop",
        "/api/config/keepalive/probe", "/api/config/crontab",
    }

    @pytest.mark.filterwarnings("ignore:Duplicate Operation ID")
    def test_every_mutating_api_route_has_an_expected_level(self, srv):
        from multi_agent.auth import required_role_level
        expected = {}
        expected.update({p: 1 for p in self.VIEWER_WRITES})
        expected.update({p: 2 for p in self.OPERATOR_PATHS})
        expected.update({p: 3 for p in self.ADMIN_PATHS})
        # Le schéma OpenAPI est la seule énumération publique des routes qui
        # traverse les routeurs inclus, quelle que soit la version de FastAPI.
        from fastapi.openapi.utils import get_openapi
        paths = get_openapi(title="t", version="0", routes=srv.app.routes)["paths"]
        seen = set()
        for path, operations in paths.items():
            methods = {m.upper() for m in operations} - {"GET", "HEAD", "OPTIONS", "PARAMETERS"}
            if not path.startswith("/api/") or not methods:
                continue
            seen.add(path)
            assert path in expected, f"route mutative non classée : {sorted(methods)} {path}"
            concrete = path.replace("{agent_id}", "300").replace("{echo_id}", "300-200")
            for method in methods:
                assert required_role_level(method, concrete) == expected[path], (method, path)
        assert seen == set(expected), f"routes attendues absentes : {set(expected) - seen}"

    def test_reads_are_open_to_viewer(self):
        from multi_agent.auth import required_role_level
        for path in ("/api/agents", "/api/agent/300/output", "/api/config/logins-models",
                     "/api/config/crontab", "/api/file"):
            assert required_role_level("GET", path) == 1

    def test_unknown_write_defaults_to_operator_and_config_to_admin(self):
        from multi_agent.auth import required_role_level
        assert required_role_level("POST", "/api/route-future") == 2
        assert required_role_level("DELETE", "/api/config/route-future") == 3
        assert required_role_level("PATCH", "/api/agent/300/stop") == 3


class TestTokenRoles:
    def test_roles_from_both_claims(self):
        from multi_agent.auth import token_roles
        token = _token(roles=["viewer"], realm_access={"roles": ["admin", 7]})
        assert token_roles(token) == {"viewer", "admin"}

    def test_malformed_claims_give_no_role(self):
        from multi_agent.auth import token_roles
        assert token_roles("not-a-jwt") == set()
        assert token_roles(_token(roles="admin", realm_access=["admin"])) == set()

    def test_unknown_default_role_value_fails_closed(self, monkeypatch):
        """Une faute de frappe dans MA_DEFAULT_ROLE ne doit pas donner admin."""
        import importlib
        from multi_agent import config as cfg
        monkeypatch.setenv("MA_DEFAULT_ROLE", "admn")
        try:
            assert importlib.reload(cfg).DEFAULT_ROLE_LEVEL == 0
            monkeypatch.setenv("MA_DEFAULT_ROLE", "viewer")
            assert importlib.reload(cfg).DEFAULT_ROLE_LEVEL == 1
        finally:
            monkeypatch.delenv("MA_DEFAULT_ROLE")
            assert importlib.reload(cfg).DEFAULT_ROLE_LEVEL == 3


@pytest.mark.anyio
class TestWebSocketCookieRole:
    async def test_account_without_access_cannot_open_streams(self, monkeypatch):
        from types import SimpleNamespace
        from multi_agent import config as cfg
        import multi_agent.routers.ws as ws_mod
        monkeypatch.setattr(ws_mod, "_verify_jwt_minimal", lambda t: True)
        monkeypatch.setattr(ws_mod.state, "redis_pool", None)
        ws = SimpleNamespace(query_params={}, cookies={"ma_access": NO_ROLE})
        assert await ws_mod._ws_authenticated(ws) is True
        monkeypatch.setattr(cfg, "DEFAULT_ROLE_LEVEL", 0)
        assert await ws_mod._ws_authenticated(ws) is False
        viewer = SimpleNamespace(query_params={}, cookies={"ma_access": VIEWER})
        assert await ws_mod._ws_authenticated(viewer) is True
