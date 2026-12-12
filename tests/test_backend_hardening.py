"""
Durcissements du backend du dashboard (relevé mx9, 2026-12-05).

- JWKS : un client PyJWKClient neuf était construit à CHAQUE vérification de
  jeton — cache toujours vide, donc un aller-retour HTTP bloquant vers
  Keycloak par requête, y compris pour un jeton forgé par un anonyme et
  au-delà du rate limit. Le client est maintenant unique et son cache borné.
- Type de jeton : un ID token (signé par le même realm, aud = client) passait
  pour un jeton d'accès.
- En-têtes de sécurité absents des 401/403/429 ; réponses d'API sans
  Cache-Control ; pas de HSTS.
- Upload : création exclusive en 0600 (jamais à travers un lien existant).
- Corps de requête bornés avant d'être chargés en mémoire.
- Proxy agent-chat : un type de contenu actif (text/html…) du shim n'est
  plus servi sous l'origine du dashboard.
"""
import os
import stat
import sys
import time
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'web', 'backend'))

pytest.importorskip("fastapi")
import httpx  # noqa: E402

pyjwt = pytest.importorskip("jwt")
pytest.importorskip("cryptography")

from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402


@pytest.fixture(scope="module")
def srv():
    import server
    return server


@pytest.fixture(scope="module")
def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def jwks(srv, rsa_key, monkeypatch):
    """PyJWKClient factice : compte les constructions et les demandes de clé."""
    box = SimpleNamespace(built=[], lookups=0)

    class FakePyJWKClient:
        def __init__(self, uri, **kwargs):
            box.built.append({"uri": uri, **kwargs})

        def get_signing_key_from_jwt(self, token):
            box.lookups += 1
            return SimpleNamespace(key=rsa_key.public_key())

    monkeypatch.setattr(pyjwt, "PyJWKClient", FakePyJWKClient)
    return box


def _token(rsa_key, srv, **extra):
    claims = {"iss": srv._EXPECTED_ISSUER, "aud": "account", "azp": srv._EXPECTED_AUDIENCE,
              "exp": int(time.time()) + 300, "iat": int(time.time()) - 5,
              "preferred_username": "alice"}
    claims.update(extra)
    return pyjwt.encode(claims, rsa_key, algorithm="RS256")


class TestSharedJwksClient:
    def test_one_client_for_many_verifications(self, srv, rsa_key, jwks):
        from multi_agent import auth
        good = _token(rsa_key, srv)
        for _ in range(25):
            assert srv._verify_jwt_minimal(good) is True
            assert srv._verify_jwt_minimal("jeton.forge.xxx") is False
            assert auth._extract_username_from_jwt(good) == "alice"
        assert len(jwks.built) == 1, "un client JWKS par vérification = un appel Keycloak par requête"
        assert jwks.lookups == 75

    def test_client_caches_the_key_set_with_bounded_lifetime_and_timeout(self, srv, rsa_key, jwks):
        from multi_agent import auth, config
        srv._verify_jwt_minimal(_token(rsa_key, srv))
        built = jwks.built[0]
        assert built["uri"] == config.KEYCLOAK_JWKS_URL
        assert built["cache_jwk_set"] is True
        assert 0 < built["lifespan"] <= 3600
        assert 0 < built["timeout"] <= 10
        # Pas de cache par clé : il n'expire jamais (clé retirée toujours acceptée).
        assert not built.get("cache_keys", False)
        assert built["lifespan"] == auth._JWKS_LIFESPAN_S

    def test_client_is_rebuilt_when_the_jwks_url_changes(self, srv, rsa_key, jwks, monkeypatch):
        from multi_agent import config
        srv._verify_jwt_minimal(_token(rsa_key, srv))
        monkeypatch.setattr(config, "KEYCLOAK_JWKS_URL", "http://127.0.0.1:1/autre/certs")
        srv._verify_jwt_minimal(_token(rsa_key, srv))
        assert [b["uri"] for b in jwks.built][-1] == "http://127.0.0.1:1/autre/certs"
        assert len(jwks.built) == 2

    def test_real_pyjwt_client_accepts_these_arguments(self):
        """Les arguments passés existent bien dans la version installée de PyJWT."""
        from multi_agent import auth
        client = pyjwt.PyJWKClient("http://127.0.0.1:1/certs", cache_jwk_set=True,
                                   lifespan=auth._JWKS_LIFESPAN_S, timeout=auth._JWKS_TIMEOUT_S)
        assert client.jwk_set_cache is not None


class TestTokenType:
    @pytest.mark.parametrize("typ", ["ID", "Refresh", "Offline", "Logout"])
    def test_non_access_tokens_are_rejected(self, srv, rsa_key, jwks, typ):
        assert srv._verify_jwt_minimal(_token(rsa_key, srv, typ=typ)) is False

    def test_id_token_with_client_audience_is_rejected(self, srv, rsa_key, jwks):
        """Forme réelle d'un ID token Keycloak : aud = le client du dashboard."""
        token = _token(rsa_key, srv, typ="ID", aud=srv._EXPECTED_AUDIENCE)
        assert srv._verify_jwt_minimal(token) is False

    @pytest.mark.parametrize("extra", [{"typ": "Bearer"}, {}])
    def test_access_tokens_are_accepted(self, srv, rsa_key, jwks, extra):
        assert srv._verify_jwt_minimal(_token(rsa_key, srv, **extra)) is True


class TestUsernameUsesTheSamePolicy:
    """La lecture du nom de compte (favoris, chat, agent-chat) avait sa propre
    vérification : ni audience, ni type de jeton, émetteur comparé par suffixe.
    Sans effet tant que le middleware passait avant elle ; elle passe
    maintenant par la même fonction, pour qu'une route ajoutée plus tard
    n'hérite pas d'une version faible."""

    def test_username_of_a_valid_access_token(self, srv, rsa_key, jwks):
        from multi_agent import auth
        token = _token(rsa_key, srv)
        assert auth._extract_username_from_jwt(token) == "alice"
        assert auth._extract_username_from_jwt("Bearer " + token) == "alice"

    def _refused(self, srv):
        from multi_agent import config
        return [
            {"typ": "ID"}, {"typ": "Refresh"},
            {"typ": "ID", "aud": srv._EXPECTED_AUDIENCE},
            # Jeton du même realm pour un autre client (signé par les mêmes clés).
            {"azp": "admin-cli", "aud": "account"},
            {"azp": "account", "aud": ["account", "realm-management"]},
            # Même suffixe « /realms/<realm> », autre émetteur.
            {"iss": f"https://evil.example/realms/{config.KEYCLOAK_REALM}"},
            {"iss": f"{srv._EXPECTED_ISSUER}/../realms/{config.KEYCLOAK_REALM}"},
            {"exp": int(time.time()) - 60},
        ]

    def test_token_refused_by_the_middleware_gives_no_identity(self, srv, rsa_key, jwks):
        from multi_agent import auth
        cases = self._refused(srv)
        assert len(cases) == 8
        for extra in cases:
            token = _token(rsa_key, srv, **extra)
            assert srv._verify_jwt_minimal(token) is False, extra
            assert auth._extract_username_from_jwt(token) is None, extra
            assert auth._extract_username_from_jwt("Bearer " + token) is None, extra

    @pytest.mark.parametrize("claim", ["", None, ["alice"], {"name": "alice"}, 42])
    def test_unusable_username_claim_is_no_identity(self, srv, rsa_key, jwks, claim):
        """Jeton valide, claim inutilisable : pas de compte, donc 401 sur ces routes."""
        from multi_agent import auth
        token = _token(rsa_key, srv, preferred_username=claim)
        assert srv._verify_jwt_minimal(token) is True
        assert auth._extract_username_from_jwt(token) is None

    @pytest.mark.parametrize("value", ["", "Bearer ", "pas-un-jeton", "a.b.c", None])
    def test_garbage_is_no_identity(self, srv, jwks, value):
        from multi_agent import auth
        assert auth._extract_username_from_jwt(value) is None

    def test_wrong_signature_is_no_identity(self, srv, rsa_key, jwks):
        from multi_agent import auth
        other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        forged = _token(other, srv)
        assert srv._verify_jwt_minimal(forged) is False
        assert auth._extract_username_from_jwt(forged) is None

    def test_one_decode_for_the_whole_backend(self):
        """Une seule vérification de JWT dans le backend : pas de politique bis."""
        import pathlib
        backend = pathlib.Path(__file__).resolve().parents[1] / "web" / "backend"
        decodes = []
        # Code du dépôt seulement : un virtualenv posé sous web/backend
        # contiendrait le source de PyJWT.
        sources = [backend / "server.py", *sorted((backend / "multi_agent").rglob("*.py"))]
        for path in sources:
            if "__pycache__" in path.parts:
                continue
            text = path.read_text(encoding="utf-8")
            if "jwt.decode(" in text:
                decodes.append((str(path.relative_to(backend)), text.count("jwt.decode(")))
        assert decodes == [("multi_agent/auth.py", 1)], decodes
        source = (backend / "multi_agent" / "auth.py").read_text(encoding="utf-8")
        assert '"verify_iss": False' not in source
        assert "iss.endswith" not in source


@pytest.fixture
def client(srv, monkeypatch):
    from multi_agent import ratelimit, state
    monkeypatch.setattr(srv, "_verify_jwt_minimal", lambda t: t == "good")
    monkeypatch.setattr(state, "redis_pool", None)
    monkeypatch.setattr(ratelimit, "_rate_buckets", {})
    transport = httpx.ASGITransport(app=srv.app, raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url="http://test")


GOOD = {"Authorization": "Bearer good"}
SECURITY_HEADERS = {"x-content-type-options": "nosniff", "x-frame-options": "DENY",
                    "referrer-policy": "strict-origin-when-cross-origin"}


@pytest.mark.anyio
class TestSecurityHeaders:
    async def test_refusals_carry_the_security_headers(self, client, monkeypatch):
        from multi_agent import config, ratelimit
        async with client:
            unauthenticated = await client.get("/api/agents")
            csrf = await client.post("/api/chat", json={"text": "x"},
                                     headers={"cookie": "ma_access=good"})
            monkeypatch.setattr(config, "DEFAULT_ROLE_LEVEL", 0)
            role = await client.get("/api/agents", headers=GOOD)
            monkeypatch.setattr(ratelimit, "_RATE_LIMIT", 0)
            limited = await client.get("/api/agents")
        assert (unauthenticated.status_code, csrf.status_code, role.status_code,
                limited.status_code) == (401, 403, 403, 429)
        for r in (unauthenticated, csrf, role, limited):
            for name, value in SECURITY_HEADERS.items():
                assert r.headers.get(name) == value, (r.status_code, name)
            assert r.headers.get("cache-control") == "no-store"

    async def test_api_and_auth_responses_are_never_cached(self, client):
        async with client:
            api = await client.get("/api/agents", headers=GOOD)
            auth = await client.get("/auth/realms/master/.well-known/openid-configuration")
        assert api.status_code == 200 and api.headers.get("cache-control") == "no-store"
        assert auth.status_code == 403 and auth.headers.get("cache-control") == "no-store"

    async def test_existing_cache_policy_is_kept(self, client):
        async with client:
            sse = await client.get("/", headers=GOOD)
        # index.html (ou le 503 de rebuild) : politique propre, hors /api/.
        assert sse.headers.get("cache-control") != "no-store"

    async def test_hsts_only_over_https(self, client):
        async with client:
            plain = await client.get("/api/agents", headers=GOOD)
            tls = await client.get("/api/agents", headers={**GOOD, "x-forwarded-proto": "https"})
        assert "strict-transport-security" not in plain.headers
        assert tls.headers["strict-transport-security"].startswith("max-age=")
        assert int(tls.headers["strict-transport-security"].split("=", 1)[1]) > 0

    async def test_hsts_can_be_disabled(self, client, monkeypatch):
        from multi_agent import config
        monkeypatch.setattr(config, "HSTS_MAX_AGE", 0)
        async with client:
            tls = await client.get("/api/agents", headers={**GOOD, "x-forwarded-proto": "https"})
        assert "strict-transport-security" not in tls.headers


@pytest.mark.anyio
class TestContentSecurityPolicy:
    """Aucun script hors de l'origine du dashboard ne s'exécute dans la page."""

    async def test_policy_is_sent_on_pages_and_refusals(self, client):
        async with client:
            page = await client.get("/", headers={"host": "dash.example.com"})
            refused = await client.get("/api/agents", headers={"host": "dash.example.com"})
        for r in (page, refused):
            csp = r.headers["content-security-policy"]
            directives = dict(d.strip().split(" ", 1) for d in csp.split(";"))
            assert directives["script-src"] == "'self'"       # ni inline, ni eval, ni tiers
            assert directives["object-src"] == "'none'"
            assert directives["base-uri"] == "'none'"
            assert directives["frame-ancestors"] == "'none'"
            assert "'unsafe-inline'" not in directives["default-src"]
            assert "*" not in csp.replace("'self'", "")

    async def test_websocket_sources_are_the_served_host_only(self, client):
        async with client:
            r = await client.get("/", headers={"host": "dash.example.com:8443"})
        connect = [d for d in r.headers["content-security-policy"].split(";")
                   if d.strip().startswith("connect-src")][0].split()
        assert connect == ["connect-src", "'self'", "ws://dash.example.com:8443",
                           "wss://dash.example.com:8443"]

    @pytest.mark.parametrize("host", ["evil.net; script-src *", "evil.net 'unsafe-inline'",
                                      "a b", "x\"y", "evil.net,*", "é.example"])
    async def test_host_header_cannot_inject_directives(self, client, host):
        from multi_agent import config
        csp = config.content_security_policy({"host": host})
        assert "script-src 'self';" in csp
        assert "script-src *" not in csp and "unsafe-inline' ws" not in csp
        assert all(src.startswith(("ws://", "wss://")) is False or " " not in src
                   for src in csp.split())
        directives = [d.strip().split(" ")[0] for d in csp.split(";")]
        assert directives.count("script-src") == 1

    def test_operator_can_replace_or_disable_the_policy(self, monkeypatch):
        from multi_agent import config
        monkeypatch.setattr(config, "CONTENT_SECURITY_POLICY", "default-src 'none'")
        assert config.content_security_policy({"host": "h"}) == "default-src 'none'"
        monkeypatch.setattr(config, "CONTENT_SECURITY_POLICY", "")
        assert config.content_security_policy({"host": "h"}) == ""

    def test_built_frontend_has_no_inline_script(self):
        """La politique suppose un bundle sans script en ligne : le vérifier
        sur le build présent (ignoré s'il n'y en a pas)."""
        import re
        index = os.path.join(os.path.dirname(__file__), "..", "web", "frontend", "dist", "index.html")
        if not os.path.isfile(index):
            pytest.skip("pas de build du frontend sur cette machine")
        html = open(index, encoding="utf-8").read()
        for tag in re.findall(r"<script\b[^>]*>(.*?)</script>", html, flags=re.S | re.I):
            assert tag.strip() == "", "script en ligne dans index.html : bloqué par la CSP"
        assert not re.search(r"\son[a-z]+\s*=", html, flags=re.I)
        for src in re.findall(r"<script\b[^>]*\bsrc=[\"']([^\"']+)", html, flags=re.I):
            assert not re.match(r"^(?:[a-z]+:)?//", src, flags=re.I), f"script tiers : {src}"


@pytest.fixture
def upload_dir(tmp_path, monkeypatch):
    from multi_agent import config
    from multi_agent.routers import system
    d = tmp_path / "uploads"
    monkeypatch.setattr(config, "UPLOAD_DIR", d)
    # Horodatage figé : la collision de nom devient déterministe.
    monkeypatch.setattr(system, "time", SimpleNamespace(
        strftime=lambda fmt, *a: "20260101_000000", time=time.time, gmtime=time.gmtime))
    return d


@pytest.mark.anyio
class TestUploadFileCreation:
    async def test_file_is_private_to_the_owner(self, client, upload_dir):
        async with client:
            r = await client.post("/api/upload", files={"file": ("cle.txt", b"secret")}, headers=GOOD)
        assert r.status_code == 200
        path = r.json()["path"]
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
        assert stat.S_IMODE(os.stat(upload_dir).st_mode) == 0o700

    async def test_existing_name_is_never_overwritten(self, client, upload_dir):
        upload_dir.mkdir(mode=0o700)
        taken = upload_dir / "20260101_000000_notes.txt"
        taken.write_bytes(b"premier")
        async with client:
            r = await client.post("/api/upload", files={"file": ("notes.txt", b"second")}, headers=GOOD)
        assert r.status_code == 200
        assert taken.read_bytes() == b"premier"
        assert r.json()["path"] == str(upload_dir / "20260101_000000_1_notes.txt")

    async def test_upload_never_writes_through_a_planted_link(self, client, upload_dir, tmp_path):
        """Un lien déposé sous le nom attendu ne redirige pas l'écriture."""
        victim = tmp_path / "authorized_keys"
        victim.write_bytes(b"intact")
        upload_dir.mkdir(mode=0o700)
        (upload_dir / "20260101_000000_notes.txt").symlink_to(victim)
        async with client:
            r = await client.post("/api/upload", files={"file": ("notes.txt", b"attaque")}, headers=GOOD)
        assert r.status_code == 200
        assert victim.read_bytes() == b"intact"
        assert r.json()["path"] == str(upload_dir / "20260101_000000_1_notes.txt")


@pytest.mark.anyio
class TestBoundedBodies:
    async def test_notes_refuses_an_oversized_body_before_loading_it(self, client):
        from multi_agent import config
        too_big = b'{"content": "' + b"a" * (config.MAX_JSON_BODY_BYTES + 10) + b'"}'
        async with client:
            r = await client.post("/api/agent/300/notes", content=too_big,
                                  headers={**GOOD, "content-type": "application/json"})
        assert r.status_code == 413

    @pytest.mark.parametrize("body", [b"[]", b'"x"', b'{"content": 5}', b'{"content": null}', b"{"])
    async def test_notes_refuses_a_malformed_body(self, client, body):
        async with client:
            r = await client.post("/api/agent/300/notes", content=body,
                                  headers={**GOOD, "content-type": "application/json"})
        assert r.status_code == 400

    async def test_frontend_logs_refuse_an_oversized_body(self, client):
        from multi_agent.routers import system
        async with client:
            r = await client.post("/api/logs/frontend", headers=GOOD,
                                  content=b"x" * (system.MAX_FRONTEND_LOG_BODY + 1))
        assert r.status_code == 413


class TestAgentChatProxyMediaType:
    @pytest.mark.parametrize("upstream,served", [
        ("application/json", "application/json"),
        ("application/json; charset=utf-8", "application/json; charset=utf-8"),
        ("text/event-stream", "text/event-stream"),
        ("text/plain", "text/plain"),
        ("text/html", "application/octet-stream"),
        ("text/html; charset=utf-8", "application/octet-stream"),
        ("image/svg+xml", "application/octet-stream"),
        ("application/xhtml+xml", "application/octet-stream"),
        ("TEXT/HTML", "application/octet-stream"),
        ("application/javascript", "application/octet-stream"),
    ])
    def test_only_inert_types_are_passed_through(self, upstream, served):
        from multi_agent.routers.agent_chat import _proxied_media_type
        resp = SimpleNamespace(headers={"content-type": upstream})
        assert _proxied_media_type(resp) == served

    def test_missing_type_defaults_to_json(self):
        from multi_agent.routers.agent_chat import _proxied_media_type
        assert _proxied_media_type(SimpleNamespace(headers={})) == "application/json"
