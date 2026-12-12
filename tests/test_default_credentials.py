"""
Comptes par défaut PUBLIÉS (releases <= v3.3.2) : détectés au démarrage.

Relevé mx9, 2026-12-05, sur une installation en service : le compte « viewer »
créé par l'import du realm acceptait toujours le mot de passe écrit dans le
dépôt GitHub, et la console Keycloak s'ouvrait en admin/admin — alors que
setup/secrets.cfg portait un mot de passe fort (KC_BOOTSTRAP_ADMIN_PASSWORD ne
sert qu'à la CRÉATION du conteneur). Retirer les comptes du fichier realm ne
corrige que les installations neuves : un realm importé n'est jamais réimporté.

Deux défenses, une liste (web/backend/multi_agent/default_credentials.py) :
- le relais /auth refuse ces mots de passe (tests/test_auth_relay_hardening.py) ;
- `infra.sh start` essaie chaque couple sur le Keycloak local et signale les
  comptes encore ouverts (ce fichier).

Le Keycloak de ces tests est un serveur HTTP factice sur un port éphémère :
aucun service réel n'est contacté.
"""
import http.server
import importlib.util
import json
import os
import re
import socket
import stat
import subprocess
import sys
import threading
import urllib.parse
from pathlib import Path

import pytest

BASE = Path(__file__).resolve().parents[1]
MODULE = BASE / "web" / "backend" / "multi_agent" / "default_credentials.py"
INFRA = BASE / "scripts" / "infra.sh"

# Chargé par chemin : le module s'exécute seul, hors du paquet du backend, et
# le répertoire du paquet (config.py, state.py…) ne doit pas entrer dans sys.path.
_spec = importlib.util.spec_from_file_location("ma_default_credentials", MODULE)
dc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dc)


class _FakeKeycloak:
    """Répond comme le endpoint token de Keycloak, selon une table de comptes."""

    def __init__(self):
        self.accounts = {}   # (realm, username) -> (password, "live" | "pending" | "disabled")
        self.requests = []
        self.logouts = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                form = urllib.parse.parse_qs(self.rfile.read(length).decode())
                match = re.fullmatch(r"/realms/([^/]+)/protocol/openid-connect/(token|logout)", self.path)
                outer.requests.append({"path": self.path, "form": form})
                realm = urllib.parse.unquote(match.group(1)) if match else ""
                if not match or realm == "absent":
                    return self._reply(404, {"error": "Realm does not exist"})
                if match.group(2) == "logout":
                    outer.logouts.append((realm, (form.get("client_id") or [""])[0],
                                          (form.get("refresh_token") or [""])[0]))
                    return self._raw(204, b"")
                username = (form.get("username") or [""])[0]
                password = (form.get("password") or [""])[0]
                known = outer.accounts.get((realm, username))
                if known == "html":
                    return self._raw(500, b"<html>Internal Server Error</html>")
                if not known or known[0] != password:
                    return self._reply(401, {"error": "invalid_grant",
                                             "error_description": "Invalid user credentials"})
                if known[1] == "pending":
                    return self._reply(400, {"error": "invalid_grant",
                                             "error_description": "Account is not fully set up"})
                if known[1] == "disabled":
                    return self._reply(400, {"error": "invalid_grant",
                                             "error_description": "Account disabled"})
                return self._reply(200, {"access_token": "jeton-factice", "expires_in": 60,
                                         "refresh_token": f"refresh-{realm}-{username}"})

            def _reply(self, status, payload):
                self._raw(status, json.dumps(payload).encode(), "application/json")

            def _raw(self, status, body, content_type="text/html"):
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


@pytest.fixture
def keycloak():
    fake = _FakeKeycloak()
    yield fake
    fake.close()


def _closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class TestPublishedList:
    def test_every_published_default_is_listed(self):
        listed = set(dc.PUBLISHED_ACCOUNTS)
        for entry in [
            ("multi-agent", "multi-agent-web", "dev1", "changeme"),      # rôle admin
            ("multi-agent", "multi-agent-web", "dev2", "changeme"),
            ("multi-agent", "multi-agent-web", "viewer", "viewer123"),
            ("multi-agent", "multi-agent-web", "admin", "changeme"),     # indice de l'écran de login
            ("master", "admin-cli", "admin", "admin"),                   # repli des scripts de setup
            ("master", "admin-cli", "admin", "changeme"),
        ]:
            assert entry in listed

    @pytest.mark.parametrize("password,published", [
        ("changeme", True), ("viewer123", True), ("admin", True),
        ("Changeme", False), ("changeme ", False), ("", False), ("s3cret", False),
        (None, False), (b"changeme", False), (["changeme"], False),
    ])
    def test_is_published_password_is_an_exact_match(self, password, published):
        assert dc.is_published_password(password) is published

    def test_passwords_of_the_last_release_with_default_accounts_are_all_listed(self):
        """Le fichier realm de v3.3.2 (dernière release qui créait des comptes)."""
        shown = subprocess.run(["git", "-C", str(BASE), "show", "v3.3.2:web/keycloak/realm-multi-agent.json"],
                               capture_output=True, text=True)
        if shown.returncode != 0:
            pytest.skip("historique git ou tag v3.3.2 absent (installation par upgrade.sh)")
        users = json.loads(shown.stdout).get("users") or []
        assert users, "v3.3.2 créait des comptes par défaut"
        for user in users:
            for credential in user.get("credentials") or []:
                assert dc.is_published_password(credential["value"]), user["username"]
                assert any(a[2] == user["username"] and a[3] == credential["value"]
                           for a in dc.PUBLISHED_ACCOUNTS), user["username"]

    def test_configured_realm_and_client_replace_the_defaults(self):
        mapped = dc.accounts("prod", "prod-web")
        assert ("prod", "prod-web", "viewer", "viewer123") in mapped
        assert ("master", "admin-cli", "admin", "admin") in mapped
        assert not any(realm == "multi-agent" for realm, *_ in mapped)
        assert len(mapped) == len(set(mapped)) == len(dc.PUBLISHED_ACCOUNTS)


class TestProbe:
    def test_live_pending_safe(self, keycloak):
        keycloak.accounts = {("multi-agent", "viewer"): ("viewer123", "live"),
                             ("multi-agent", "dev1"): ("changeme", "pending"),
                             ("multi-agent", "dev2"): ("un-vrai-mot-de-passe", "live")}
        args = (keycloak.url, "multi-agent", "multi-agent-web")
        assert dc.probe(*args, "viewer", "viewer123") == dc.LIVE
        assert dc.probe(*args, "dev1", "changeme") == dc.PENDING
        assert dc.probe(*args, "dev2", "changeme") == dc.SAFE      # mot de passe changé
        assert dc.probe(*args, "inconnu", "changeme") == dc.SAFE   # compte supprimé

    def test_session_opened_by_a_successful_try_is_closed_at_once(self, keycloak):
        """L'audit ne garde aucun jeton et ne laisse pas une session ouverte
        dans Keycloak à chaque démarrage de l'infrastructure."""
        keycloak.accounts = {("multi-agent", "viewer"): ("viewer123", "live")}
        args = (keycloak.url, "multi-agent", "multi-agent-web")
        assert dc.probe(*args, "viewer", "viewer123") == dc.LIVE
        assert keycloak.logouts == [("multi-agent", "multi-agent-web", "refresh-multi-agent-viewer")]
        assert dc.probe(*args, "dev1", "changeme") == dc.SAFE
        assert len(keycloak.logouts) == 1, "rien à fermer quand le login est refusé"

    def test_request_is_a_direct_password_grant_on_the_realm(self, keycloak):
        dc.probe(keycloak.url + "/", "mon realm", "mon-client", "viewer", "viewer123")
        request = keycloak.requests[-1]
        assert request["path"] == "/realms/mon%20realm/protocol/openid-connect/token"
        assert request["form"] == {"grant_type": ["password"], "client_id": ["mon-client"],
                                   "username": ["viewer"], "password": ["viewer123"]}

    def test_nothing_is_concluded_from_an_ambiguous_answer(self, keycloak):
        keycloak.accounts = {("multi-agent", "viewer"): ("viewer123", "disabled"),
                             ("multi-agent", "dev1"): "html"}
        args = (keycloak.url, "multi-agent", "multi-agent-web")
        assert dc.probe(*args, "viewer", "viewer123") == dc.UNKNOWN   # verrouillé / désactivé
        assert dc.probe(*args, "dev1", "changeme") == dc.UNKNOWN      # réponse illisible
        assert dc.probe(keycloak.url, "absent", "c", "u", "changeme") == dc.UNKNOWN   # realm inconnu (404)

    def test_keycloak_down_is_unknown_not_an_error(self):
        url = f"http://127.0.0.1:{_closed_port()}"
        assert dc.probe(url, "multi-agent", "multi-agent-web", "viewer", "viewer123", timeout=2) == dc.UNKNOWN

    @pytest.mark.parametrize("url", ["", "file:///etc/passwd", "ftp://127.0.0.1/", "127.0.0.1:8080", None])
    def test_only_http_urls_are_contacted(self, url):
        assert dc.probe(url, "multi-agent", "multi-agent-web", "viewer", "viewer123") == dc.UNKNOWN

    def test_environment_proxy_is_never_used(self, keycloak, monkeypatch):
        """L'essai ne doit pas partir vers un proxy (http_proxy) : il reste local."""
        dead = f"http://127.0.0.1:{_closed_port()}"
        for name in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
            monkeypatch.setenv(name, dead)
        monkeypatch.delenv("no_proxy", raising=False)
        monkeypatch.delenv("NO_PROXY", raising=False)
        keycloak.accounts = {("multi-agent", "viewer"): ("viewer123", "live")}
        assert dc.probe(keycloak.url, "multi-agent", "multi-agent-web", "viewer", "viewer123") == dc.LIVE


class _Probe:
    """probe() factice : états fixés par (realm, compte, mot de passe)."""

    def __init__(self, results=None, default=None):
        self.results = results or {}
        self.default = dc.SAFE if default is None else default
        self.calls = []

    def __call__(self, keycloak_url, realm, client_id, username, password):
        self.calls.append((realm, client_id, username, password))
        return self.results.get((realm, username, password), self.default)


class TestAudit:
    def test_reports_open_accounts_only(self, tmp_path):
        probe = _Probe({("multi-agent", "viewer", "viewer123"): dc.LIVE,
                        ("multi-agent", "dev1", "changeme"): dc.PENDING,
                        ("master", "admin", "admin"): dc.LIVE})
        findings = dc.audit("http://kc", state_path=str(tmp_path / "state.json"), probe_fn=probe)
        assert sorted(findings) == [("live", "master", "admin"), ("live", "multi-agent", "viewer"),
                                    ("pending", "multi-agent", "dev1")]
        assert len(probe.calls) == len(dc.PUBLISHED_ACCOUNTS)
        assert ("master", "admin-cli", "admin", "admin") in probe.calls
        assert ("multi-agent", "multi-agent-web", "viewer", "viewer123") in probe.calls

    def test_safe_accounts_are_not_retried_for_a_day_open_ones_always(self, tmp_path):
        """Chaque essai refusé compte dans l'anti-force-brute de Keycloak : un
        compte au mot de passe changé ne doit pas finir verrouillé par les
        redémarrages de l'infrastructure."""
        state = str(tmp_path / "sessions" / "state.json")
        probe = _Probe({("multi-agent", "viewer", "viewer123"): dc.LIVE})
        dc.audit("http://kc", state_path=state, now=1_000_000, probe_fn=probe)
        first = len(probe.calls)
        assert first == len(dc.PUBLISHED_ACCOUNTS)

        findings = dc.audit("http://kc", state_path=state, now=1_000_000 + 3600, probe_fn=probe)
        assert findings == [("live", "multi-agent", "viewer")]
        assert probe.calls[first:] == [("multi-agent", "multi-agent-web", "viewer", "viewer123")]

        again = len(probe.calls)
        dc.audit("http://kc", state_path=state, now=1_000_000 + dc.RECHECK_SECONDS + 1, probe_fn=probe)
        assert len(probe.calls) - again == len(dc.PUBLISHED_ACCOUNTS)

    def test_fixed_account_stops_being_reported_and_reopened_one_comes_back(self, tmp_path):
        state = str(tmp_path / "state.json")
        key = ("multi-agent", "viewer", "viewer123")
        probe = _Probe({key: dc.LIVE})
        assert dc.audit("http://kc", state_path=state, now=10, probe_fn=probe)
        probe.results[key] = dc.SAFE                       # mot de passe changé
        assert dc.audit("http://kc", state_path=state, now=20, probe_fn=probe) == []
        probe.results[key] = dc.LIVE                       # realm réimporté plus tard
        assert dc.audit("http://kc", state_path=state, now=30, probe_fn=probe) == []   # pas encore réessayé
        later = 20 + dc.RECHECK_SECONDS + 1
        assert dc.audit("http://kc", state_path=state, now=later, probe_fn=probe) == [("live", *key[:2])]
        assert dc.audit("http://kc", state_path=state, now=later + 5, probe_fn=probe) == [("live", *key[:2])]

    def test_unknown_is_neither_reported_nor_remembered(self, tmp_path):
        """Keycloak pas encore prêt : rien n'est signalé, tout est réessayé."""
        state = tmp_path / "state.json"
        probe = _Probe(default=dc.UNKNOWN)
        assert dc.audit("http://kc", state_path=str(state), now=10, probe_fn=probe) == []
        assert not state.exists()
        dc.audit("http://kc", state_path=str(state), now=11, probe_fn=probe)
        assert len(probe.calls) == 2 * len(dc.PUBLISHED_ACCOUNTS)

    def test_state_file_is_private_and_holds_no_password(self, tmp_path):
        state = tmp_path / "sessions" / "state.json"
        dc.audit("http://kc", state_path=str(state), now=10, probe_fn=_Probe())
        assert stat.S_IMODE(state.stat().st_mode) == 0o600
        text = state.read_text()
        # « admin » est aussi un nom de compte : seuls les mots de passe qui ne
        # sont pas des noms permettent de vérifier qu'aucun n'est écrit.
        for password in ("viewer123", "changeme"):
            assert password in dc.PUBLISHED_PASSWORDS and password not in text
        assert all(re.fullmatch(r"[^/]+/[^/]+/\d+", key) for key in json.loads(text))
        assert set(json.loads(text).values()) == {10}
        assert list(state.parent.glob("*.tmp.*")) == []

    @pytest.mark.parametrize("content", ["", "pas du json", "[1, 2]", '{"a": "b"}', '{"a": null}'])
    def test_unreadable_state_is_ignored(self, tmp_path, content):
        state = tmp_path / "state.json"
        state.write_text(content)
        probe = _Probe()
        assert dc.audit("http://kc", state_path=str(state), now=10, probe_fn=probe) == []
        assert len(probe.calls) == len(dc.PUBLISHED_ACCOUNTS)

    def test_state_that_cannot_be_written_never_breaks_the_audit(self, tmp_path):
        blocker = tmp_path / "fichier"
        blocker.write_text("x")
        probe = _Probe({("multi-agent", "viewer", "viewer123"): dc.LIVE})
        findings = dc.audit("http://kc", state_path=str(blocker / "sous" / "state.json"), probe_fn=probe)
        assert findings == [("live", "multi-agent", "viewer")]
        assert dc.audit("http://kc", state_path=None, probe_fn=probe) == findings

    def test_clock_going_backwards_forces_a_recheck(self, tmp_path):
        state = str(tmp_path / "state.json")
        probe = _Probe()
        dc.audit("http://kc", state_path=state, now=1_000_000, probe_fn=probe)
        dc.audit("http://kc", state_path=state, now=10, probe_fn=probe)
        assert len(probe.calls) == 2 * len(dc.PUBLISHED_ACCOUNTS)


class TestCommandLine:
    def _run(self, *args):
        return subprocess.run([sys.executable, str(MODULE), *args], capture_output=True,
                              text=True, timeout=60, env={"PATH": os.environ.get("PATH", "")})

    def test_one_line_per_open_account_and_exit_3(self, keycloak, tmp_path):
        keycloak.accounts = {("multi-agent", "viewer"): ("viewer123", "live"),
                             ("multi-agent", "dev1"): ("changeme", "pending"),
                             ("master", "admin"): ("admin", "live")}
        proc = self._run("--keycloak-url", keycloak.url, "--state", str(tmp_path / "s.json"))
        assert proc.returncode == 3, proc.stderr
        assert sorted(proc.stdout.splitlines()) == ["live\tmaster\tadmin", "live\tmulti-agent\tviewer",
                                                    "pending\tmulti-agent\tdev1"]
        assert "viewer123" not in proc.stdout and "changeme" not in proc.stdout

    def test_clean_instance_is_silent_and_exits_0(self, keycloak, tmp_path):
        proc = self._run("--keycloak-url", keycloak.url, "--state", str(tmp_path / "s.json"))
        assert (proc.returncode, proc.stdout, proc.stderr) == (0, "", "")

    def test_keycloak_down_is_silent_and_exits_0(self, tmp_path):
        proc = self._run("--keycloak-url", f"http://127.0.0.1:{_closed_port()}",
                         "--state", str(tmp_path / "s.json"))
        assert (proc.returncode, proc.stdout) == (0, "")

    def test_custom_realm_and_client(self, keycloak, tmp_path):
        keycloak.accounts = {("prod", "viewer"): ("viewer123", "live")}
        proc = self._run("--keycloak-url", keycloak.url, "--realm", "prod", "--client-id", "prod-web")
        assert proc.stdout == "live\tprod\tviewer\n"
        sent = [r for r in keycloak.requests if r["path"].startswith("/realms/prod/")]
        assert sent and all(r["form"]["client_id"] == ["prod-web"] for r in sent)

    def test_module_needs_nothing_but_the_standard_library(self):
        imports = re.findall(r"^(?:import|from)\s+([A-Za-z_][\w.]*)", MODULE.read_text(), re.M)
        assert imports and not any(name.startswith(".") for name in imports)
        assert set(name.split(".")[0] for name in imports) <= {
            "argparse", "json", "os", "socket", "sys", "time", "urllib"}

    @pytest.mark.parametrize("url", ["", "ftp://127.0.0.1:21", "http://", "pas une url"])
    def test_unusable_url_is_not_reachable(self, url):
        assert dc.reachable(url) is False

    def test_reachability_is_a_plain_tcp_connection(self, keycloak):
        assert dc.reachable(keycloak.url) is True
        assert dc.reachable(f"http://127.0.0.1:{_closed_port()}") is False
        assert keycloak.requests == [], "aucun essai de login pour savoir si Keycloak répond"


def _infra_function(name):
    match = re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", INFRA.read_text(), re.S | re.M)
    assert match, f"{name} introuvable dans infra.sh"
    return match.group(0)


class TestInfraAudit:
    def _run(self, tmp_path, findings, exit_code=0, env_extra=None, with_module=True):
        base = tmp_path / "ma"
        module = base / "web" / "backend" / "multi_agent" / "default_credentials.py"
        module.parent.mkdir(parents=True)
        if with_module:
            module.write_text("# remplacé par le faux python3 du test\n")
        log = tmp_path / "python.log"
        fake = tmp_path / "bin" / "python3"
        fake.parent.mkdir()
        fake.write_text("#!/bin/bash\n"
                        f'printf "%s\\n" "$*" >> "{log}"\n'
                        f'printf "%b" "{findings}"\n'
                        f"exit {exit_code}\n")
        fake.chmod(0o755)
        env = {"PATH": f"{fake.parent}:{os.environ.get('PATH', '/usr/bin:/bin')}",
               "HOME": os.environ.get("HOME", "/tmp"), "LANG": "C.UTF-8"}
        env.update(env_extra or {})
        script = (
            f'BASE_DIR="{base}"; WEB_DIR="{base}/web"\n'
            'log_error() { echo "ERROR $1"; }\n'
            'log_warn() { echo "WARN $1"; }\n'
            + _infra_function("keycloak_default_credentials_audit") +
            'keycloak_default_credentials_audit; echo "RC=$?"\n')
        proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env, timeout=30)
        return proc, (log.read_text() if log.exists() else ""), base

    def test_open_accounts_are_named_with_the_way_to_fix_them(self, tmp_path):
        proc, calls, base = self._run(tmp_path, "live\\tmulti-agent\\tviewer\\npending\\tmulti-agent\\tdev1\\n"
                                                "live\\tmaster\\tadmin\\n", exit_code=3)
        out = proc.stdout
        assert proc.returncode == 0 and out.endswith("RC=0\n"), "signalé, jamais bloquant"
        assert "ERROR   - viewer (realm multi-agent) : le mot de passe par défaut fonctionne" in out
        assert "ERROR   - dev1 (realm multi-agent) : mot de passe par défaut jamais changé" in out
        assert "ERROR   - admin (realm master) : le mot de passe par défaut fonctionne" in out
        assert "keycloak_passwd_modify.sh" in out and "keycloak_user_delete.sh" in out
        assert "setup/KEYCLOAK.md" in out
        for password in ("viewer123", "changeme"):
            assert password not in out
        assert f"{base}/web/backend/multi_agent/default_credentials.py" in calls
        assert "--keycloak-url http://localhost:8080 --realm multi-agent --client-id multi-agent-web" in calls
        assert f"--state {base}/sessions/keycloak-default-credentials.json" in calls

    def test_configured_keycloak_realm_and_client_are_used(self, tmp_path):
        _, calls, _ = self._run(tmp_path, "", env_extra={
            "KEYCLOAK_URL": "http://127.0.0.1:8081", "KEYCLOAK_REALM": "prod",
            "KEYCLOAK_CLIENT_ID": "prod-web"})
        assert "--keycloak-url http://127.0.0.1:8081 --realm prod --client-id prod-web" in calls

    def test_clean_instance_is_silent(self, tmp_path):
        proc, calls, _ = self._run(tmp_path, "")
        assert proc.stdout == "RC=0\n" and calls

    def test_audit_script_failure_is_silent_and_never_blocks(self, tmp_path):
        proc, _, _ = self._run(tmp_path, "", exit_code=1)
        assert proc.stdout == "RC=0\n"

    def test_opt_out_and_missing_module_run_nothing(self, tmp_path):
        proc, calls, _ = self._run(tmp_path, "live\\tmulti-agent\\tviewer\\n",
                                   env_extra={"MA_SKIP_DEFAULT_CREDENTIALS_AUDIT": "1"})
        assert proc.stdout == "RC=0\n" and calls == ""

    def test_missing_module_runs_nothing(self, tmp_path):
        proc, calls, _ = self._run(tmp_path, "live\\tmulti-agent\\tviewer\\n", with_module=False)
        assert proc.stdout == "RC=0\n" and calls == ""

    def test_start_runs_the_audit_last(self):
        body = _infra_function("do_start")
        assert body.rstrip().endswith("keycloak_default_credentials_audit\n}".rstrip())
        assert body.index("INFRASTRUCTURE READY") < body.index("keycloak_default_credentials_audit")


class TestKeycloakAdminPasswordStaysOffTheCommandLine:
    def test_bootstrap_password_goes_through_the_docker_client_environment(self):
        text = INFRA.read_text()
        assert 'KC_BOOTSTRAP_ADMIN_PASSWORD="' not in text, "valeur dans l'argv de docker run"
        assert 'ma_docker_with_env "$DOCKER" KC_BOOTSTRAP_ADMIN_PASSWORD "$KEYCLOAK_ADMIN_PASSWORD"' in text
        assert re.search(r"-e KC_BOOTSTRAP_ADMIN_PASSWORD \\\n", text), "« -e VAR » sans valeur"

    def test_database_password_follows_the_same_path(self):
        text = INFRA.read_text()
        assert 'KC_DB_PASSWORD="' not in text, "valeur dans l'argv de docker run"
        assert '--and KC_DB_PASSWORD "${KEYCLOAK_DB_PASSWORD:-password}"' in text
        assert re.search(r"-e KC_DB_PASSWORD \\\n", text), "« -e VAR » sans valeur"

    def _docker(self, tmp_path, docker_cmd, fake):
        log = tmp_path / "calls.log"
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        exe = fake_bin / fake
        exe.write_text('#!/bin/bash\n'
                       'printf "ARGV:%s\\n" "$*" >> "$MA_TEST_LOG"\n'
                       'printf "ENV:%s|%s|%s\\n" "${KC_BOOTSTRAP_ADMIN_PASSWORD-<unset>}" '
                       '"${KC_DB_PASSWORD-<unset>}" "${AUTRE-<unset>}" >> "$MA_TEST_LOG"\n')
        exe.chmod(0o755)
        env = {"PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
               "HOME": str(tmp_path), "MA_TEST_LOG": str(log)}
        proc = subprocess.run(
            ["bash", "-c",
             f'source "{BASE}/scripts/lib.sh"; '
             f'ma_docker_with_env "{docker_cmd}" KC_BOOTSTRAP_ADMIN_PASSWORD "adm in-S3cret" '
             '--and KC_DB_PASSWORD "db-S3cret" run -d --name x -e KC_BOOTSTRAP_ADMIN_PASSWORD '
             '-e KC_DB_PASSWORD image start; '
             'printf "after=%s|%s\\n" "${KC_BOOTSTRAP_ADMIN_PASSWORD-<unset>}" "${KC_DB_PASSWORD-<unset>}"'],
            capture_output=True, text=True, env=env, timeout=30)
        assert proc.returncode == 0, proc.stderr
        return proc.stdout, log.read_text().splitlines()

    def test_several_variables_reach_docker_through_its_environment_only(self, tmp_path):
        stdout, calls = self._docker(tmp_path, "docker", "docker")
        assert calls == [
            "ARGV:run -d --name x -e KC_BOOTSTRAP_ADMIN_PASSWORD -e KC_DB_PASSWORD image start",
            "ENV:adm in-S3cret|db-S3cret|<unset>"]
        # Rien ne reste dans le shell appelant.
        assert stdout == "after=<unset>|<unset>\n"

    def test_sudo_keeps_exactly_the_named_variables(self, tmp_path):
        _stdout, calls = self._docker(tmp_path, "sudo docker", "sudo")
        assert calls[0] == ("ARGV:--preserve-env=KC_BOOTSTRAP_ADMIN_PASSWORD,KC_DB_PASSWORD "
                            "docker run -d --name x -e KC_BOOTSTRAP_ADMIN_PASSWORD "
                            "-e KC_DB_PASSWORD image start")
        assert "S3cret" not in calls[0]

    def test_failed_start_is_reported(self):
        """Avant : « docker run … || docker start … || true » puis « Keycloak
        starting » même quand rien n'avait démarré."""
        body = _infra_function("do_start")
        block = body[body.index("# Keycloak"):body.index("# CDP Bridge")]
        code = "\n".join(line for line in block.splitlines() if not line.lstrip().startswith("#"))
        assert "|| true" not in code
        assert "start ma-keycloak 2>/dev/null; then" in code
        assert "ni création ni relance du conteneur ma-keycloak" in code
