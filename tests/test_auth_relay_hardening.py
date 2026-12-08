"""
Relais /auth/* : seul ce dont le dashboard a besoin atteint Keycloak.

Relevé mx9, 2026-12-05. La liste de chemins (v3.2.36) fermait la traversée
vers le realm master, mais le relais transmettait encore tel quel tout le
reste : n'importe quelle méthode, n'importe quel grant (client_credentials,
token-exchange, device…), n'importe quel client_id, la query string, l'en-tête
Authorization, et rendait au navigateur les Set-Cookie et en-têtes CORS de
Keycloak. Le corps était lu en entier avant tout contrôle, et le relais —
joignable sans authentification — n'avait aucune limite de débit.
"""
import base64
import json
import os
import sys
import urllib.parse
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'web', 'backend'))

pytest.importorskip("fastapi")
import httpx  # noqa: E402

OC = "realms/multi-agent/protocol/openid-connect"
DISCOVERY = "realms/multi-agent/.well-known/openid-configuration"
FORM = {"content-type": "application/x-www-form-urlencoded"}
LOGIN = b"grant_type=password&client_id=multi-agent-web&username=alice&password=s3cret"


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


@pytest.fixture(autouse=True)
def _fresh_rate_limit(srv, monkeypatch):
    """Compteur local vide à chaque test, sans Redis."""
    from multi_agent import ratelimit, state
    monkeypatch.setattr(state, "redis_pool", None)
    monkeypatch.setattr(ratelimit, "_rate_buckets", {})


@pytest.fixture
def keycloak(system_mod, monkeypatch):
    """Keycloak factice : enregistre ce que le relais lui envoie, et répond
    avec des en-têtes qui ne doivent jamais sortir sous l'origine du dashboard."""
    box = SimpleNamespace(calls=[], status=200, down=False)
    token = _fake_jwt({"preferred_username": "alice", "roles": ["admin"]})

    class _FakeKeycloak:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def request(self, method, url, **kwargs):
            box.calls.append({"method": method, "url": url, **kwargs})
            if box.down:
                raise httpx.ConnectError("Keycloak arrêté")
            hostile = {"set-cookie": "KEYCLOAK_SESSION=abc; Path=/",
                       "access-control-allow-origin": "*",
                       "access-control-allow-credentials": "true",
                       "location": "https://evil.net/",
                       "www-authenticate": "Bearer realm=\"multi-agent\""}
            if box.status != 200:
                return httpx.Response(box.status, json={"error": "invalid_grant"}, headers=hostile)
            if url.endswith("/protocol/openid-connect/token"):
                return httpx.Response(200, headers=hostile, json={
                    "access_token": token, "expires_in": 300,
                    "refresh_token": "nouveau-refresh", "refresh_expires_in": 1800})
            return httpx.Response(200, json={"relayed": url}, headers=hostile)

    monkeypatch.setattr(system_mod, "httpx",
                        SimpleNamespace(AsyncClient=lambda *a, **k: _FakeKeycloak()))
    return box


@pytest.fixture
def client(srv):
    transport = httpx.ASGITransport(app=srv.app, raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url="http://test")


def _sent_form(call) -> dict:
    return urllib.parse.parse_qs(call["content"].decode(), keep_blank_values=True)


@pytest.mark.anyio
class TestMethods:
    @pytest.mark.parametrize("method,path,allow", [
        ("GET", f"{OC}/token", "POST"), ("PUT", f"{OC}/token", "POST"),
        ("DELETE", f"{OC}/token", "POST"), ("OPTIONS", f"{OC}/token", "POST"),
        ("GET", f"{OC}/logout", "POST"), ("DELETE", f"{OC}/logout", "POST"),
        ("POST", DISCOVERY, "GET"), ("PUT", DISCOVERY, "GET"), ("DELETE", DISCOVERY, "GET"),
    ])
    async def test_only_the_expected_method_is_relayed(self, client, keycloak, method, path, allow):
        async with client:
            r = await client.request(method, f"/auth/{path}", content=LOGIN, headers=FORM)
        assert r.status_code == 405
        assert r.headers["allow"] == allow
        assert keycloak.calls == []


@pytest.mark.anyio
class TestGrantsAndClient:
    @pytest.mark.parametrize("body", [
        b"grant_type=client_credentials&client_id=multi-agent-web",
        b"grant_type=authorization_code&client_id=multi-agent-web&code=x",
        b"grant_type=urn%3Aietf%3Aparams%3Aoauth%3Agrant-type%3Atoken-exchange&client_id=multi-agent-web",
        b"grant_type=urn%3Aietf%3Aparams%3Aoauth%3Agrant-type%3Adevice_code&client_id=multi-agent-web",
        b"grant_type=urn%3Aopenid%3Aparams%3Agrant-type%3Aciba&client_id=multi-agent-web",
        b"grant_type=PASSWORD&client_id=multi-agent-web",
        b"grant_type=&client_id=multi-agent-web",
        b"client_id=multi-agent-web&username=a&password=b",
        b"",
        # Deux valeurs : lequel des deux Keycloak retiendrait-il ?
        b"grant_type=password&grant_type=client_credentials&client_id=multi-agent-web",
        b"grant_type=client_credentials&grant_type=password&client_id=multi-agent-web",
    ])
    async def test_other_grants_never_reach_keycloak(self, client, keycloak, body):
        async with client:
            r = await client.post(f"/auth/{OC}/token", content=body, headers=FORM)
        assert r.status_code == 400
        assert r.json()["error"] == "unsupported_grant_type"
        assert keycloak.calls == []

    @pytest.mark.parametrize("body", [
        b"grant_type=password&client_id=admin-cli&username=admin&password=x",
        b"grant_type=password&client_id=account&username=a&password=x",
        b"grant_type=password&client_id=security-admin-console&username=a&password=x",
        b"grant_type=password&client_id=&username=a&password=x",
        b"grant_type=password&client_id=multi-agent-web&client_id=admin-cli&username=a&password=x",
        b"grant_type=password&client_id=admin-cli&client_id=multi-agent-web&username=a&password=x",
    ])
    async def test_other_clients_never_reach_keycloak(self, client, keycloak, body):
        async with client:
            token = await client.post(f"/auth/{OC}/token", content=body, headers=FORM)
            logout = await client.post(f"/auth/{OC}/logout", content=body, headers=FORM)
        assert token.status_code == 400 and token.json()["error"] == "unauthorized_client"
        assert logout.status_code == 400 and logout.json()["error"] == "unauthorized_client"
        assert keycloak.calls == []

    @pytest.mark.parametrize("grant", ["password", "refresh_token"])
    async def test_dashboard_grants_are_relayed(self, client, keycloak, grant):
        body = f"grant_type={grant}&client_id=multi-agent-web&username=a&password=b".encode()
        async with client:
            r = await client.post(f"/auth/{OC}/token", content=body, headers=FORM)
        assert r.status_code == 200
        assert len(keycloak.calls) == 1
        assert _sent_form(keycloak.calls[0])["grant_type"] == [grant]


@pytest.mark.anyio
class TestWhatKeycloakReceives:
    async def test_query_string_is_never_forwarded(self, client, keycloak, system_mod):
        """Keycloak lit aussi les paramètres d'URL : ils contourneraient les
        contrôles faits sur le corps."""
        url = f"/auth/{OC}/token?grant_type=client_credentials&client_id=admin-cli&scope=openid"
        async with client:
            r = await client.post(url, content=LOGIN, headers=FORM)
        assert r.status_code == 200
        call = keycloak.calls[0]
        assert call["url"] == f"{system_mod.cfg.KEYCLOAK_URL}/{OC}/token"
        assert "?" not in call["url"]
        assert not call.get("params")

    async def test_body_is_reencoded_from_the_validated_form(self, client, keycloak):
        raw = (b"grant_type=password&client_id=multi-agent-web"
               b"&username=al%26ice&password=p+w%3D%25&scope=openid")
        async with client:
            await client.post(f"/auth/{OC}/token", content=raw, headers=FORM)
        assert _sent_form(keycloak.calls[0]) == {
            "grant_type": ["password"], "client_id": ["multi-agent-web"],
            "username": ["al&ice"], "password": ["p w=%"], "scope": ["openid"]}

    async def test_content_type_is_forced_and_browser_headers_dropped(self, client, keycloak):
        async with client:
            await client.post(f"/auth/{OC}/token", content=LOGIN, headers={
                "content-type": "text/plain", "authorization": "Basic YWRtaW4tY2xpOng=",
                "cookie": "ma_refresh=r; other=1", "x-forwarded-for": "10.0.0.1",
                "x-forwarded-host": "evil.net", "origin": "https://evil.net",
                "accept-language": "fr"})
        sent = {k.lower(): v for k, v in keycloak.calls[0]["headers"].items()}
        assert sent["content-type"] == "application/x-www-form-urlencoded"
        assert sent.get("accept-language") == "fr"
        for leaked in ("authorization", "cookie", "x-forwarded-for", "x-forwarded-host",
                       "origin", "host", "content-length"):
            assert leaked not in sent, leaked

    async def test_refresh_token_comes_from_the_cookie_for_refresh_only(self, client, keycloak):
        cookies = {"cookie": "ma_refresh=refresh-du-cookie"}
        async with client:
            await client.post(f"/auth/{OC}/token", headers={**FORM, **cookies},
                              content=b"grant_type=refresh_token&client_id=multi-agent-web")
            await client.post(f"/auth/{OC}/token", headers={**FORM, **cookies}, content=LOGIN)
            await client.post(f"/auth/{OC}/logout", headers={**FORM, **cookies},
                              content=b"client_id=multi-agent-web")
        refresh, login, logout = (_sent_form(c) for c in keycloak.calls)
        assert refresh["refresh_token"] == ["refresh-du-cookie"]
        assert "refresh_token" not in login
        assert logout["refresh_token"] == ["refresh-du-cookie"]

    async def test_discovery_sends_no_body(self, client, keycloak):
        async with client:
            r = await client.request("GET", f"/auth/{DISCOVERY}", content=b"x=1")
        assert r.status_code == 200
        assert keycloak.calls[0]["content"] == b""


@pytest.mark.anyio
class TestWhatTheBrowserReceives:
    @pytest.mark.parametrize("status", [200, 400, 401])
    async def test_keycloak_cookies_and_cors_headers_are_dropped(self, client, keycloak, status):
        keycloak.status = status
        async with client:
            token = await client.post(f"/auth/{OC}/token", content=LOGIN, headers=FORM)
            discovery = await client.get(f"/auth/{DISCOVERY}")
            logout = await client.post(f"/auth/{OC}/logout", content=b"client_id=multi-agent-web",
                                       headers=FORM)
        for r in (token, discovery, logout):
            assert r.status_code == status
            assert "access-control-allow-origin" not in r.headers
            assert "location" not in r.headers
            assert not any("KEYCLOAK" in c for c in r.headers.get_list("set-cookie"))

    async def test_tokens_stay_out_of_the_response_body(self, client, keycloak):
        async with client:
            r = await client.post(f"/auth/{OC}/token", content=LOGIN, headers=FORM)
        body = r.json()
        assert "access_token" not in body and "refresh_token" not in body
        cookies = r.headers.get_list("set-cookie")
        assert all("HttpOnly" in c for c in cookies if c.startswith(("ma_access=", "ma_refresh=")))
        assert all("SameSite=strict" in c or "SameSite=Strict" in c for c in cookies)

    async def test_logout_clears_cookies_even_when_keycloak_is_down(self, client, keycloak):
        """Sinon « Logout » pendant une panne laissait la session dans le
        navigateur : rouverte sans mot de passe au rechargement."""
        keycloak.down = True
        async with client:
            r = await client.post(f"/auth/{OC}/logout", content=b"client_id=multi-agent-web",
                                  headers={**FORM, "cookie": "ma_access=a; ma_refresh=r; ma_csrf=c"})
        assert r.status_code == 503
        cleared = {c.split("=", 1)[0] for c in r.headers.get_list("set-cookie")
                   if "Max-Age=0" in c or "max-age=0" in c or "1970" in c}
        assert {"ma_access", "ma_refresh", "ma_csrf"} <= cleared

    async def test_login_failure_when_keycloak_is_down_sets_no_cookie(self, client, keycloak):
        keycloak.down = True
        async with client:
            r = await client.post(f"/auth/{OC}/token", content=LOGIN, headers=FORM)
        assert r.status_code == 503
        assert r.headers.get_list("set-cookie") == []


def _stream_request(path: str, chunks, headers=()):
    """Requête dont le corps arrive par morceaux, sans Content-Length (chunked)."""
    from starlette.requests import Request
    full = "/auth/" + path
    scope = {"type": "http", "method": "POST", "path": full, "raw_path": full.encode(),
             "query_string": b"", "headers": list(headers), "scheme": "http",
             "server": ("test", 80), "client": ("127.0.0.1", 1)}
    pending = list(chunks)
    served = []

    async def receive():
        chunk = pending.pop(0)
        served.append(len(chunk))
        return {"type": "http.request", "body": chunk, "more_body": bool(pending)}

    return Request(scope, receive), served


@pytest.mark.anyio
class TestBodySize:
    async def test_declared_oversize_is_refused_before_reading(self, system_mod, keycloak):
        big = system_mod._RELAY_MAX_BODY + 1
        request, served = _stream_request(f"{OC}/token", [b"x" * 10],
                                          headers=[(b"content-length", str(big).encode())])
        resp = await system_mod.proxy_keycloak(request, f"{OC}/token")
        assert resp.status_code == 413
        assert served == []            # pas un octet lu
        assert keycloak.calls == []

    async def test_chunked_oversize_is_abandoned_at_the_first_byte_over(self, system_mod, keycloak):
        chunk = b"a" * 400_000
        request, served = _stream_request(f"{OC}/token", [chunk] * 50)
        resp = await system_mod.proxy_keycloak(request, f"{OC}/token")
        assert resp.status_code == 413
        assert len(served) == 3        # 1,2 Mo lus sur 20 Mo, puis abandon
        assert keycloak.calls == []

    async def test_invalid_content_length_is_refused(self, system_mod, keycloak):
        request, _ = _stream_request(f"{OC}/token", [LOGIN], headers=[(b"content-length", b"abc")])
        resp = await system_mod.proxy_keycloak(request, f"{OC}/token")
        assert resp.status_code == 400
        assert keycloak.calls == []

    async def test_normal_login_fits(self, client, keycloak):
        async with client:
            r = await client.post(f"/auth/{OC}/token", content=LOGIN, headers=FORM)
        assert r.status_code == 200


@pytest.mark.anyio
class TestRelayRateLimit:
    REFRESH = b"grant_type=refresh_token&client_id=multi-agent-web"

    async def test_password_attempts_are_capped(self, client, keycloak, monkeypatch):
        from multi_agent import ratelimit
        monkeypatch.setattr(ratelimit, "_LOGIN_RATE_LIMIT", 3)
        keycloak.status = 401
        async with client:
            answers = [await client.post(f"/auth/{OC}/token", content=LOGIN, headers=FORM)
                       for _ in range(5)]
        assert [r.status_code for r in answers] == [401, 401, 401, 429, 429]
        assert len(keycloak.calls) == 3   # au-delà de la limite, Keycloak n'est plus sollicité
        assert answers[-1].headers["retry-after"] == "60"
        assert "error_description" in answers[-1].json()   # message affiché par le formulaire

    async def test_refresh_loop_of_a_stale_tab_does_not_block_login(self, client, keycloak, monkeypatch):
        """Un onglet resté sur une session expirée retente son refresh sans fin :
        depuis la même IP, l'opérateur doit pouvoir se reconnecter."""
        from multi_agent import ratelimit
        monkeypatch.setattr(ratelimit, "_LOGIN_RATE_LIMIT", 3)
        async with client:
            for _ in range(40):
                await client.post(f"/auth/{OC}/token", content=self.REFRESH, headers=FORM)
            login = await client.post(f"/auth/{OC}/token", content=LOGIN, headers=FORM)
        assert login.status_code == 200

    async def test_whole_relay_is_capped_too(self, client, keycloak, monkeypatch):
        from multi_agent import ratelimit
        monkeypatch.setattr(ratelimit, "_AUTH_RATE_LIMIT", 2)
        async with client:
            for _ in range(3):
                await client.get("/api/agents")              # 401, compteur « api »
            codes = [(await client.post(f"/auth/{OC}/token", content=self.REFRESH,
                                        headers=FORM)).status_code for _ in range(3)]
            discovery = await client.get(f"/auth/{DISCOVERY}")
            api = await client.get("/api/agents")
        assert codes == [200, 200, 429]
        assert discovery.status_code == 429
        assert len(keycloak.calls) == 2
        assert api.status_code == 401     # l'API n'est pas bloquée par le relais

    async def test_authenticated_session_keeps_refreshing_over_the_limit(self, srv, client, keycloak,
                                                                         monkeypatch):
        """Plusieurs navigateurs d'un opérateur partagent une IP : une session
        valide n'est pas bloquée par le compteur des anonymes."""
        from multi_agent import ratelimit
        monkeypatch.setattr(ratelimit, "_AUTH_RATE_LIMIT", 1)
        monkeypatch.setattr(srv, "_verify_jwt_minimal", lambda t: t == "session-valide")
        body = b"grant_type=refresh_token&client_id=multi-agent-web"
        async with client:
            await client.post(f"/auth/{OC}/token", content=LOGIN, headers=FORM)
            anonymous = await client.post(f"/auth/{OC}/token", content=LOGIN, headers=FORM)
            session = await client.post(f"/auth/{OC}/token", content=body, headers={
                **FORM, "cookie": "ma_access=session-valide; ma_refresh=r"})
        assert anonymous.status_code == 429
        assert session.status_code == 200

    def test_password_limit_is_the_tight_one(self):
        from multi_agent import ratelimit
        assert 0 < ratelimit._LOGIN_RATE_LIMIT < ratelimit._AUTH_RATE_LIMIT <= ratelimit._RATE_LIMIT

    def test_client_key_prefers_the_proxy_header(self):
        from multi_agent import ratelimit
        peer = SimpleNamespace(host="127.0.0.1")
        assert ratelimit.client_key({"x-real-ip": "203.0.113.7"}, peer) == "203.0.113.7"
        assert ratelimit.client_key({}, peer) == "127.0.0.1"
        assert ratelimit.client_key({}, None) == "unknown"

    def test_client_key_is_bounded(self):
        from multi_agent import ratelimit
        assert len(ratelimit._bucket_key("x" * 5000, "auth")) <= 5 + ratelimit._CLIENT_KEY_MAX


def _login(username: str, password: str) -> bytes:
    return urllib.parse.urlencode({"grant_type": "password", "client_id": "multi-agent-web",
                                   "username": username, "password": password}).encode()


@pytest.mark.anyio
class TestPublishedDefaultPasswords:
    """Relevé mx9, 2026-12-05 : sur un dashboard publié, le compte « viewer »
    créé par l'import du realm acceptait encore le mot de passe écrit dans le
    dépôt GitHub (releases <= v3.3.2). Un realm importé n'est jamais réimporté :
    le relais refuse donc ces mots de passe lui-même, avant Keycloak."""

    @pytest.mark.parametrize("username,password", [
        ("viewer", "viewer123"), ("dev1", "changeme"), ("dev2", "changeme"),
        ("admin", "changeme"), ("admin", "admin"),
        # Keycloak accepte l'e-mail et ignore la casse du nom : le refus porte
        # sur le mot de passe, pas sur le nom du compte.
        ("VIEWER", "viewer123"), ("viewer@multi-agent.local", "viewer123"),
        ("un-autre-compte", "changeme"),
    ])
    async def test_published_default_password_never_reaches_keycloak(self, client, keycloak,
                                                                     username, password):
        async with client:
            r = await client.post(f"/auth/{OC}/token", content=_login(username, password), headers=FORM)
        assert r.status_code == 403
        assert r.json()["error"] == "default_password_refused"
        assert "keycloak_passwd_modify.sh" in r.json()["error_description"]   # affiché par le formulaire
        assert keycloak.calls == []
        assert "set-cookie" not in r.headers

    @pytest.mark.parametrize("password", ["s3cret", "Changeme", "changeme ", "viewer1234", ""])
    async def test_any_other_password_is_relayed(self, client, keycloak, password):
        async with client:
            r = await client.post(f"/auth/{OC}/token", content=_login("viewer", password), headers=FORM)
        assert r.status_code == 200
        assert len(keycloak.calls) == 1

    async def test_refresh_is_not_concerned(self, client, keycloak):
        body = b"grant_type=refresh_token&client_id=multi-agent-web&password=changeme"
        async with client:
            r = await client.post(f"/auth/{OC}/token", content=body,
                                  headers={**FORM, "cookie": "ma_refresh=r"})
        assert r.status_code == 200

    async def test_refused_attempts_count_against_the_login_limit(self, client, keycloak, monkeypatch):
        from multi_agent import ratelimit
        monkeypatch.setattr(ratelimit, "_LOGIN_RATE_LIMIT", 2)
        async with client:
            answers = [await client.post(f"/auth/{OC}/token", content=_login("viewer", "viewer123"),
                                         headers=FORM) for _ in range(4)]
        assert [r.status_code for r in answers] == [403, 403, 429, 429]
        assert keycloak.calls == []

    async def test_refusal_is_logged_without_the_password_and_without_raw_client_text(
            self, client, keycloak, capsys):
        hostile = "viewer\x1b[2K\r\n[auth] LOGIN OK user='root'"
        async with client:
            await client.post(f"/auth/{OC}/token", content=_login(hostile, "viewer123"),
                              headers={**FORM, "x-real-ip": "203.0.113.9"})
        lines = [line for line in capsys.readouterr().out.splitlines() if "DEFAULT PASSWORD REFUSED" in line]
        assert len(lines) == 1, "une seule ligne : le nom saisi ne peut pas en forger une autre"
        assert "\x1b" not in lines[0]
        assert "viewer123" not in lines[0]
        assert "from=203.0.113.9" in lines[0]
