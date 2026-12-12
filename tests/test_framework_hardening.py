"""
Durcissement de framework/ (outillage Chrome/CDP piloté par les agents sur des
pages web NON fiables) — relevé mx9, 2026-12-05.

FW-01  cdp-bridge-host.js : l'API HTTP 127.0.0.1:9222 pilotait le vrai Chrome
       de l'opérateur sans jeton (optionnel, jamais provisionné) ni contrôle
       d'origine ; GET /json/new ouvrait un onglet depuis un simple <img> et
       /json/close/abc fermait l'onglet ACTIF.
FW-02  download-images : nom de fichier dicté par la page (traversée).
FW-03  crawl2/crawl3 : schémas non http(s) suivis (FILE://, ws://, …).
FW-04  download-images : contrôle SSRF sur l'URL puis urlretrieve qui suit les
       redirections vers les adresses internes.
FW-05  _safe_output_path : test par préfixe de chaîne (/out vs /out-evil).
FW-06  background.js : source JS construite par concaténation.
FW-07  cdp-bridge-launcher.sh versionné avec le chemin absolu d'une autre machine.
FW-08  chrome.sh : --remote-allow-origins sans port (= toute appli sur loopback:80).
FW-09  chrome-bridge.py / crawl2.py : Redis ouvert sans mot de passe.

Rien ici ne touche un Chrome, un Redis ou un tmux réels : ports éphémères sur
127.0.0.1, tmp_path et HOME temporaire uniquement. Le native host est lancé
pour de vrai (node), le test jouant le rôle de l'extension sur ses pipes.
"""
import asyncio
import base64
import contextlib
import hashlib
import http.client
import http.server
import importlib.util
import itertools
import json
import os
import re
import secrets
import shutil
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
import types
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

import pytest

ROOT = Path(__file__).resolve().parents[1]
FW = ROOT / "framework"
BRIDGE_DIR = FW / "cdp-bridge"
HOST_JS = BRIDGE_DIR / "native-host" / "cdp-bridge-host.js"
LAUNCHER = BRIDGE_DIR / "native-host" / "cdp-bridge-launcher.sh"
INSTALL_SH = BRIDGE_DIR / "install.sh"
BACKGROUND_JS = BRIDGE_DIR / "extension" / "background.js"
CHROME_SH = FW / "chrome.sh"

NODE = shutil.which("node")
needs_node = pytest.mark.skipif(NODE is None, reason="node absent")

# Variables qui changeraient le comportement des scripts chargés : toujours
# retirées, pour qu'un environnement d'agent ne fasse pas mentir un test.
_SCRUBBED_ENV = (
    "XDG_CONFIG_HOME", "CDP_BRIDGE_TOKEN", "CDP_BRIDGE_TOKEN_FILE",
    "CDP_BRIDGE_ALLOW_NO_TOKEN", "CDP_BRIDGE_HOST", "CDP_HOST",
    "REDIS_HOST", "REDIS_PORT",
    "http_proxy", "https_proxy", "ftp_proxy", "all_proxy", "no_proxy",
    "HTTP_PROXY", "HTTPS_PROXY", "FTP_PROXY", "ALL_PROXY", "NO_PROXY",
)

PUBLIC_IP = "8.8.8.8"      # « publique » pour la politique SSRF ; jamais contactée
PNG = b"\x89PNG\r\n\x1a\n" + b"not-a-real-image"
LIVE_PORTS = {6379, 9222}  # Redis et Chrome/bridge réels de la machine


# ─────────────────────────────────────────────────────────────────────────────
# Outils communs
# ─────────────────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _loopback_only(monkeypatch):
    """Garde-fou : même si le code testé régresse, aucun test ne peut joindre
    autre chose que le loopback, ni le Redis (6379) ou le Chrome (9222) réels.
    Un délai par défaut évite qu'une régression ne bloque la suite."""
    import ipaddress
    real_connect = socket.socket.connect

    def guarded(self, address):
        if isinstance(address, tuple) and len(address) >= 2:
            host, port = address[0], address[1]
            try:
                loopback = ipaddress.ip_address(host).is_loopback
            except ValueError:
                loopback = False
            if not loopback or port in LIVE_PORTS:
                raise OSError(f"connexion interdite pendant les tests : {address!r}")
        return real_connect(self, address)

    monkeypatch.setattr(socket.socket, "connect", guarded)
    previous = socket.getdefaulttimeout()
    socket.setdefaulttimeout(15)
    yield
    socket.setdefaulttimeout(previous)


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class _FakeRedisClient:
    """Client Redis en mémoire : aucune connexion."""

    def __init__(self, kwargs):
        self.kwargs = kwargs
        self.store = {}

    def ping(self):
        return True

    def get(self, key):
        return self.store.get(key)

    def set(self, key, value):
        self.store[key] = value
        return True

    def delete(self, key):
        self.store.pop(key, None)

    def keys(self, _pattern):
        return list(self.store)


def _fake_redis_module(calls):
    mod = types.ModuleType("redis")

    def Redis(*args, **kwargs):
        calls.append({"args": args, "kwargs": kwargs})
        return _FakeRedisClient(kwargs)

    mod.Redis = Redis
    return mod


_module_seq = itertools.count()


def _load(monkeypatch, tmp_path, filename, *, port=None, home=None):
    """Charge un script de framework/ comme module, sans Redis ni Chrome réels.

    Les scripts ouvrent Redis et lisent leur port À L'IMPORT : faux module
    redis, HOME temporaire et port fermé (jamais le 9222 de la machine) sont
    posés avant l'exécution du module.
    """
    if home is None:
        home = tmp_path / "home"
    Path(home).mkdir(parents=True, exist_ok=True)
    for var in _SCRUBBED_ENV:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AGENT_ID", "test-agent")
    # Pas de framework/__pycache__ écrit dans l'arbre par ces chargements.
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    port = port or _free_port()
    monkeypatch.setenv("CDP_BRIDGE_PORT", str(port))
    monkeypatch.setenv("CDP_PORT", str(port))
    calls = []
    monkeypatch.setitem(sys.modules, "redis", _fake_redis_module(calls))
    if importlib.util.find_spec("aiohttp") is None:
        # crawl2.py fait sys.exit() à l'import sans aiohttp ; il n'est utilisé
        # que dans get_ws_url(), que ces tests n'appellent jamais tel quel.
        monkeypatch.setitem(sys.modules, "aiohttp", types.ModuleType("aiohttp"))
    name = f"fw_{Path(filename).stem.replace('-', '_')}_{next(_module_seq)}"
    spec = importlib.util.spec_from_file_location(name, FW / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.redis_calls = calls
    return mod


def _all_files(root):
    """Tout ce qui n'est pas un répertoire sous root (liens compris)."""
    out = []
    for dirpath, _dirnames, filenames in os.walk(root, followlinks=False):
        for fn in filenames:
            out.append(os.path.relpath(os.path.join(dirpath, fn), root))
    return sorted(out)


class _Handler(http.server.BaseHTTPRequestHandler):
    timeout = 10

    def do_GET(self):
        self.server.hits.append(
            (self.path, {k.lower(): v for k, v in self.headers.items()}))
        route = self.server.routes.get(self.path)
        if route is None:
            self.send_error(404)
            return
        status, headers, body = route
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


class _Server(http.server.ThreadingHTTPServer):
    def __init__(self, host):
        self.address_family = socket.AF_INET6 if ":" in host else socket.AF_INET
        self.connections = 0     # connexions TCP acceptées, même sans requête HTTP
        self.hits = []
        self.routes = {}
        super().__init__((host, 0), _Handler)

    def process_request(self, request, client_address):
        self.connections += 1
        super().process_request(request, client_address)


@contextlib.contextmanager
def _http_server(routes=None, host="127.0.0.1"):
    """Serveur HTTP jetable sur <loopback>:<port libre> ; .hits = requêtes reçues."""
    srv = _Server(host)
    srv.routes.update(routes or {})
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(5)


@pytest.fixture
def fake_public_dns(monkeypatch):
    """« *.public.test » : adresse publique pour la vérification SSRF (appel
    sans port), loopback pour la connexion — le serveur de test est local, et
    127.0.0.1 nommé tel quel reste refusé par la vraie politique."""
    real = socket.getaddrinfo

    def fake(host, port, *args, **kwargs):
        if isinstance(host, str) and host.endswith(".public.test"):
            if port is None:
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_IP, 0))]
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", int(port)))]
        return real(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", fake)


# ─────────────────────────────────────────────────────────────────────────────
# FW-01 — native host réel, le test tient les pipes de l'extension
# ─────────────────────────────────────────────────────────────────────────────

class _BridgeHost:
    """`node cdp-bridge-host.js` sur un port éphémère, HOME temporaire.

    stdin/stdout sont les pipes du native messaging : un fil joue l'extension,
    répond à chaque commande et les consigne dans .commands — ce qui permet
    d'affirmer qu'une requête refusée n'a RIEN transmis au navigateur.
    """

    def __init__(self, base, *, env_extra=None, home=None, node_args=()):
        base = Path(base)
        base.mkdir(parents=True, exist_ok=True)
        self.home = Path(home) if home else base / "home"
        self.home.mkdir(parents=True, exist_ok=True)
        self.port = _free_port()
        # Environnement reconstruit : rien d'hérité ne doit activer l'opt-out
        # ni fournir un jeton.
        self.env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.home),
            "CDP_BRIDGE_PORT": str(self.port),
        }
        self.env.update(env_extra or {})
        self.stderr_path = base / f"host-{self.port}.stderr"
        self._stderr = open(self.stderr_path, "wb")
        self.commands = []
        self.proc = subprocess.Popen(
            [NODE, *node_args, str(HOST_JS)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=self._stderr, env=self.env, cwd=str(base))
        self._reader = threading.Thread(target=self._pump, daemon=True)
        self._reader.start()

    # ── fausse extension ────────────────────────────────────────────────
    def _pump(self):
        out = self.proc.stdout
        try:
            while True:
                header = out.read(4)
                if len(header) < 4:
                    return
                (length,) = struct.unpack("<I", header)
                msg = json.loads(out.read(length).decode("utf-8"))
                self.commands.append(msg)
                self._reply(msg)
        except (OSError, ValueError):
            return

    def _reply(self, msg):
        action = msg.get("action")
        params = msg.get("params") or {}
        if action == "list_tabs":
            result = [{"id": 7, "title": "Onglet", "url": "https://example.com/"}]
        elif action == "new_tab":
            result = {"tabId": 9, "url": params.get("url"), "title": ""}
        elif action in ("screenshot", "screenshot_full", "pdf"):
            result = {"data": base64.b64encode(b"BIN").decode()}
        else:
            result = {"ok": True}
        body = json.dumps({"id": msg["id"], "success": True, "result": result}).encode()
        try:
            self.proc.stdin.write(struct.pack("<I", len(body)) + body)
            self.proc.stdin.flush()
        except (OSError, ValueError):
            pass

    # ── cycle de vie ────────────────────────────────────────────────────
    def wait_ready(self, timeout=15):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise AssertionError(
                    f"le host s'est arrêté (code {self.proc.returncode}) : {self.stderr_text()}")
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=0.2).close()
                return self
            except OSError:
                time.sleep(0.05)
        raise AssertionError(f"le host n'écoute pas : {self.stderr_text()}")

    def wait_exit(self, timeout=8):
        """Code de sortie, ou None si le host tourne encore après `timeout`."""
        try:
            return self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None

    def listening(self):
        try:
            socket.create_connection(("127.0.0.1", self.port), timeout=0.3).close()
            return True
        except OSError:
            return False

    def stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        for stream in (self.proc.stdin, self.proc.stdout, self._stderr):
            try:
                stream.close()
            except (OSError, ValueError):
                pass

    def stderr_text(self):
        self._stderr.flush()
        return self.stderr_path.read_text(errors="replace")

    # ── jeton ───────────────────────────────────────────────────────────
    @property
    def token_file(self):
        return self.home / ".config" / "cdp-bridge" / "token"

    @property
    def token(self):
        return self.token_file.read_text().strip()

    # ── requêtes ────────────────────────────────────────────────────────
    def request(self, method, path, *, token="auto", headers=None, body=None, timeout=10):
        """(status, en-têtes en minuscules, corps). token="auto" : le bon jeton ;
        token=None : aucun en-tête Authorization."""
        hdrs = dict(headers or {})
        if token == "auto":
            token = self.token if self.token_file.exists() else None
        if token is not None:
            hdrs.setdefault("Authorization", f"Bearer {token}")
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
            hdrs.setdefault("Content-Type", "application/json")
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        try:
            conn.request(method, path, body=body, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, data
        finally:
            conn.close()

    def raw(self, data, timeout=5):
        with socket.create_connection(("127.0.0.1", self.port), timeout=timeout) as sock:
            sock.sendall(data)
            chunks = []
            try:
                while True:
                    chunk = sock.recv(65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
            except socket.timeout:
                pass
        return b"".join(chunks)

    def sent(self, action):
        return [c for c in self.commands if c.get("action") == action]


@pytest.fixture(scope="module")
def bridge(tmp_path_factory):
    """Host par défaut (jeton obligatoire), partagé par les tests en lecture."""
    if NODE is None:
        pytest.skip("node absent")
    host = _BridgeHost(tmp_path_factory.mktemp("bridge"))
    try:
        host.wait_ready()
        yield host
    finally:
        host.stop()


@pytest.fixture
def spawn_host(tmp_path):
    """Fabrique de hosts jetables, tous arrêtés en fin de test."""
    if NODE is None:
        pytest.skip("node absent")
    hosts = []

    def _spawn(**kwargs):
        host = _BridgeHost(tmp_path / f"host{len(hosts)}", **kwargs)
        hosts.append(host)
        return host

    yield _spawn
    for host in hosts:
        host.stop()


MUTATING = ["/command", "/json/new?https://example.com/", "/json/close/7",
            "/json/activate/7", "/navigate", "/eval", "/screenshot", "/pdf"]
READS = ["/json", "/json/list", "/json/version", "/health"]


class TestBridgeToken:
    """FW-01 point 2 — jeton obligatoire, provisionné par le host."""

    def test_token_file_created_private(self, bridge):
        st = bridge.token_file.stat()
        assert stat.S_IMODE(st.st_mode) == 0o600, oct(st.st_mode)
        assert stat.S_IMODE(bridge.token_file.parent.stat().st_mode) == 0o700
        assert st.st_uid == os.getuid()
        # crypto.randomBytes(32) en hexadécimal
        assert re.fullmatch(r"[0-9a-f]{64}", bridge.token)

    @pytest.mark.parametrize("path", READS + ["/nope"])
    def test_no_token_is_401(self, bridge, path):
        before = len(bridge.commands)
        status, _h, _b = bridge.request("GET", path, token=None)
        assert status == 401
        assert len(bridge.commands) == before

    def test_no_token_is_401_on_command(self, bridge):
        before = len(bridge.commands)
        status, _h, _b = bridge.request(
            "POST", "/command", token=None,
            body={"action": "evaluate", "params": {"expression": "1"}})
        assert status == 401
        assert len(bridge.commands) == before, "commande transmise sans jeton"

    @pytest.mark.parametrize("header", [
        "Bearer " + "0" * 64,
        "Bearer short",
        "Bearer ",
        "Basic dGVzdDp0ZXN0",
        "0" * 64,
    ])
    def test_wrong_token_is_401(self, bridge, header):
        status, _h, _b = bridge.request(
            "GET", "/health", token=None, headers={"Authorization": header})
        assert status == 401

    def test_token_with_one_char_changed_is_401(self, bridge):
        good = bridge.token
        bad = ("1" if good[0] != "1" else "2") + good[1:]
        assert bridge.request("GET", "/health", token=bad)[0] == 401
        assert bridge.request("GET", "/health", token=good)[0] == 200

    @pytest.mark.parametrize("param", ["token", "access_token", "authorization"])
    def test_token_never_accepted_in_query_string(self, bridge, param):
        status, _h, _b = bridge.request(
            "GET", f"/health?{param}={bridge.token}", token=None)
        assert status == 401

    def test_valid_token_reads_work(self, bridge):
        status, headers, body = bridge.request("GET", "/health")
        assert status == 200 and json.loads(body)["status"] == "ok"
        assert headers["content-type"].startswith("application/json")
        status, _h, body = bridge.request("GET", "/json")
        assert status == 200 and json.loads(body)[0]["id"] == "7"
        assert bridge.request("GET", "/json/version")[0] == 200

    def test_token_never_logged(self, bridge):
        bridge.request("GET", "/health")
        bridge.request("GET", "/health", token="0" * 64)
        assert bridge.token not in bridge.stderr_text()

    def test_token_persists_across_restarts(self, spawn_host, tmp_path):
        home = tmp_path / "shared-home"
        first = spawn_host(home=home).wait_ready()
        token = first.token
        first.stop()
        second = spawn_host(home=home).wait_ready()
        assert second.token == token
        assert second.request("GET", "/health", token=token)[0] == 200

    def test_token_file_env_override(self, spawn_host, tmp_path):
        custom = tmp_path / "custom-dir" / "tok"
        host = spawn_host(env_extra={"CDP_BRIDGE_TOKEN_FILE": str(custom)}).wait_ready()
        assert not host.token_file.exists(), "emplacement par défaut utilisé malgré l'override"
        assert stat.S_IMODE(custom.stat().st_mode) == 0o600
        assert stat.S_IMODE(custom.parent.stat().st_mode) == 0o700
        token = custom.read_text().strip()
        assert host.request("GET", "/health", token=token)[0] == 200
        assert host.request("GET", "/health", token=None)[0] == 401

    def test_xdg_config_home_respected(self, spawn_host, tmp_path):
        xdg = tmp_path / "xdg"
        host = spawn_host(env_extra={"XDG_CONFIG_HOME": str(xdg)}).wait_ready()
        token_file = xdg / "cdp-bridge" / "token"
        assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
        assert host.request("GET", "/health", token=token_file.read_text().strip())[0] == 200

    def test_existing_env_token_still_honoured(self, spawn_host):
        """CDP_BRIDGE_TOKEN (variable déjà lue par le code) reste une surcharge."""
        value = secrets.token_hex(32)
        host = spawn_host(env_extra={"CDP_BRIDGE_TOKEN": value}).wait_ready()
        assert host.request("GET", "/health", token=value)[0] == 200
        assert host.request("GET", "/health", token=None)[0] == 401
        assert host.request("GET", "/health", token="0" * 64)[0] == 401
        assert value not in host.stderr_text()

    @pytest.mark.parametrize("mode", [0o644, 0o640, 0o604, 0o660])
    def test_group_or_world_readable_token_file_is_refused(self, spawn_host, tmp_path, mode):
        home = tmp_path / "loose-home"
        token_file = home / ".config" / "cdp-bridge" / "token"
        token_file.parent.mkdir(parents=True)
        token_file.parent.chmod(0o700)
        value = secrets.token_hex(32)
        token_file.write_text(value + "\n")
        token_file.chmod(mode)
        host = spawn_host(home=home)
        code = host.wait_exit()
        assert code not in (None, 0), "le host a démarré avec un jeton lisible par d'autres"
        assert not host.listening()
        log = host.stderr_text()
        assert str(token_file) in log, "le refus doit nommer le fichier"
        assert value not in log, "le jeton ne doit jamais être journalisé"
        assert stat.S_IMODE(token_file.stat().st_mode) == mode, "le host ne doit pas réparer en silence"

    def test_empty_token_file_is_refused(self, spawn_host, tmp_path):
        home = tmp_path / "empty-home"
        token_file = home / ".config" / "cdp-bridge" / "token"
        token_file.parent.mkdir(parents=True)
        token_file.parent.chmod(0o700)
        token_file.write_text("")
        token_file.chmod(0o600)
        host = spawn_host(home=home)
        assert host.wait_exit() not in (None, 0), "jeton vide accepté"
        assert not host.listening()

    def test_token_file_symlink_is_refused(self, spawn_host, tmp_path):
        home = tmp_path / "link-home"
        cfg = home / ".config" / "cdp-bridge"
        cfg.mkdir(parents=True)
        cfg.chmod(0o700)
        elsewhere = tmp_path / "elsewhere-token"
        elsewhere.write_text(secrets.token_hex(32) + "\n")
        elsewhere.chmod(0o600)
        (cfg / "token").symlink_to(elsewhere)
        host = spawn_host(home=home)
        assert host.wait_exit() not in (None, 0), "lien symbolique suivi pour le jeton"
        assert not host.listening()

    def test_loose_token_directory_is_tightened(self, spawn_host, tmp_path):
        home = tmp_path / "wide-home"
        cfg = home / ".config" / "cdp-bridge"
        cfg.mkdir(parents=True)
        cfg.chmod(0o755)
        host = spawn_host(home=home).wait_ready()
        assert stat.S_IMODE(cfg.stat().st_mode) == 0o700
        assert stat.S_IMODE(host.token_file.stat().st_mode) == 0o600

    def test_token_file_owned_by_another_account_is_refused(self, spawn_host, tmp_path):
        """Sans root, on ne peut pas créer un fichier d'autrui : c'est l'uid vu
        par le host qui est déplacé (préchargement node), le fichier restant 0600."""
        home = tmp_path / "foreign-home"
        token_file = home / ".config" / "cdp-bridge" / "token"
        token_file.parent.mkdir(parents=True)
        token_file.parent.chmod(0o700)
        value = secrets.token_hex(32)
        token_file.write_text(value + "\n")
        token_file.chmod(0o600)
        preload = tmp_path / "other-uid.js"
        preload.write_text(f"process.getuid = () => {os.getuid() + 1};\n")
        host = spawn_host(home=home, node_args=("-r", str(preload)))
        assert host.wait_exit() not in (None, 0), "jeton d'un autre compte accepté"
        assert not host.listening()
        log = host.stderr_text()
        assert str(token_file) in log and value not in log
        # Témoin : le même fichier, sans le préchargement, est accepté.
        witness = spawn_host(home=home).wait_ready()
        assert witness.request("GET", "/health", token=value)[0] == 200

    def test_token_comparison_is_constant_time(self):
        """Statique : aléa et comparaison viennent de crypto, plus de « !== »."""
        src = HOST_JS.read_text()
        assert "crypto.randomBytes(32)" in src
        assert "crypto.timingSafeEqual(" in src
        assert not re.search(r"""(!==|===)\s*[`'"]Bearer""", src), "comparaison directe du jeton"

    def test_unauthenticated_curl_probe_sees_a_live_port_but_no_state(self, bridge):
        """Sonde « curl -s …/health » sans jeton (ce que fait cdp_bridge_health
        de scripts/lib.sh quand il n'en trouve pas) : le port répond toujours
        (code 0, corps 401), mais l'état du bridge n'est plus divulgué."""
        curl = shutil.which("curl")
        if curl is None:
            pytest.skip("curl absent")
        proc = subprocess.run(
            [curl, "-s", f"http://127.0.0.1:{bridge.port}/health"],
            capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL,
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(bridge.home)})
        assert proc.returncode == 0
        assert "extensionConnected" not in proc.stdout
        assert json.loads(proc.stdout)["error"].startswith("Unauthorized")


class TestBridgeOptOut:
    """FW-01 point 2 — un seul opt-out, explicite ; les défenses d'origine restent."""

    def test_opt_out_allows_no_token_but_keeps_origin_defences(self, spawn_host):
        host = spawn_host(env_extra={"CDP_BRIDGE_ALLOW_NO_TOKEN": "1"}).wait_ready()
        assert host.request("GET", "/health", token=None)[0] == 200
        assert host.request("GET", "/json", token=None)[0] == 200
        before = len(host.commands)
        port = host.port
        assert host.request("GET", "/health", token=None,
                            headers={"Origin": f"http://127.0.0.1:{port}"})[0] == 403
        assert host.request("GET", "/health", token=None,
                            headers={"Sec-Fetch-Site": "cross-site"})[0] == 403
        assert host.request("GET", "/health", token=None,
                            headers={"Host": f"evil.example:{port}"})[0] == 403
        assert host.request("GET", "/json/new?https://evil.example/", token=None)[0] == 405
        assert host.request("POST", "/command", token=None, body=b'{"action":"ping"}',
                            headers={"Content-Type": "text/plain"})[0] == 415
        assert host.request("POST", "/json/close/abc", token=None)[0] == 400
        assert len(host.commands) == before, "une requête refusée a atteint l'extension"

    @pytest.mark.parametrize("value", ["0", "true", "yes", ""])
    def test_only_the_exact_value_1_opts_out(self, spawn_host, value):
        host = spawn_host(env_extra={"CDP_BRIDGE_ALLOW_NO_TOKEN": value}).wait_ready()
        assert host.request("GET", "/health", token=None)[0] == 401


class TestBridgeOriginDefences:
    """FW-01 point 1 — défenses contre une requête émise par une page web."""

    @pytest.mark.parametrize("origin", [
        "https://evil.example", "null", "http://localhost", "http://127.0.0.1:{port}"])
    def test_origin_header_is_403(self, bridge, origin):
        before = len(bridge.commands)
        origin = origin.format(port=bridge.port)
        assert bridge.request("GET", "/json", headers={"Origin": origin})[0] == 403
        assert bridge.request("POST", "/command", headers={"Origin": origin},
                              body={"action": "evaluate", "params": {"expression": "1"}})[0] == 403
        assert len(bridge.commands) == before

    @pytest.mark.parametrize("site", ["cross-site", "same-site", "same-origin", "bogus"])
    def test_sec_fetch_site_other_than_none_is_403(self, bridge, site):
        before = len(bridge.commands)
        assert bridge.request("GET", "/json", headers={"Sec-Fetch-Site": site})[0] == 403
        assert len(bridge.commands) == before

    def test_sec_fetch_site_none_is_accepted(self, bridge):
        assert bridge.request("GET", "/health", headers={"Sec-Fetch-Site": "none"})[0] == 200

    @pytest.mark.parametrize("host", [
        "evil.example", "evil.example:{port}", "127.0.0.1", "localhost",
        "127.0.0.1:1", "localhost:1", "127.0.0.1.evil.example:{port}",
        "[::1]", "0.0.0.0:{port}"])
    def test_hostile_host_header_is_403(self, bridge, host):
        before = len(bridge.commands)
        value = host.format(port=bridge.port)
        assert bridge.request("GET", "/json", headers={"Host": value})[0] == 403
        assert len(bridge.commands) == before

    @pytest.mark.parametrize("host", ["127.0.0.1:{port}", "localhost:{port}",
                                      "[::1]:{port}", "LOCALHOST:{port}"])
    def test_loopback_host_with_port_is_accepted(self, bridge, host):
        value = host.format(port=bridge.port)
        assert bridge.request("GET", "/health", headers={"Host": value})[0] == 200

    @pytest.mark.parametrize("path", MUTATING)
    @pytest.mark.parametrize("method", ["GET", "HEAD", "DELETE", "OPTIONS"])
    def test_non_post_put_on_mutating_endpoint_is_405(self, bridge, path, method):
        before = len(bridge.commands)
        status, headers, _b = bridge.request(method, path)
        assert status == 405
        allow = {m.strip() for m in headers.get("allow", "").split(",")}
        assert {"POST", "PUT"} <= allow and "GET" not in allow
        assert len(bridge.commands) == before, f"{method} {path} a changé l'état du navigateur"

    @pytest.mark.parametrize("path", READS)
    def test_reads_are_get_only(self, bridge, path):
        status, headers, _b = bridge.request("POST", path)
        assert status == 405 and headers.get("allow", "").strip() == "GET"

    @pytest.mark.parametrize("content_type", [
        "text/plain", "application/x-www-form-urlencoded", "multipart/form-data",
        "text/plain;charset=UTF-8", "application/jsonx", None])
    def test_non_json_content_type_is_415(self, bridge, content_type):
        before = len(bridge.commands)
        headers = {} if content_type is None else {"Content-Type": content_type}
        status, _h, _b = bridge.request(
            "POST", "/command", headers=headers,
            body=b'{"action":"evaluate","params":{"expression":"1"}}')
        assert status == 415
        assert len(bridge.commands) == before

    def test_body_on_bodyless_endpoint_must_be_json_too(self, bridge):
        before = len(bridge.commands)
        status, _h, _b = bridge.request(
            "POST", "/json/close/7", body=b"x=1",
            headers={"Content-Type": "application/x-www-form-urlencoded"})
        assert status == 415
        assert len(bridge.commands) == before

    @pytest.mark.parametrize("content_type", [
        "application/json", "application/json; charset=utf-8", "Application/JSON"])
    def test_json_content_type_is_accepted(self, bridge, content_type):
        status, _h, body = bridge.request(
            "POST", "/command", headers={"Content-Type": content_type},
            body=b'{"action":"ping","params":{}}')
        assert status == 200 and json.loads(body)["success"] is True

    @pytest.mark.parametrize("bad", ["abc", "1.5", "-1", "1e3", "0x10", "07", "7abc",
                                     "%37", "7/extra", "", "%207", "9" * 40])
    @pytest.mark.parametrize("verb", ["close", "activate"])
    def test_non_integer_tab_id_is_400(self, bridge, verb, bad):
        before = len(bridge.commands)
        status, _h, _b = bridge.request("POST", f"/json/{verb}/{bad}")
        assert status == 400, f"/json/{verb}/{bad!r}"
        assert len(bridge.commands) == before, "repli sur l'onglet actif"

    @pytest.mark.parametrize("params", [
        {}, {"tabId": None}, {"tabId": "7"}, {"tabId": 1.5}, {"tabId": -3},
        {"tabId": [7]}, {"tabId": True}])
    def test_close_tab_command_requires_integer_tab_id(self, bridge, params):
        before = len(bridge.commands)
        status, _h, _b = bridge.request(
            "POST", "/command", body={"action": "close_tab", "params": params})
        assert status == 400
        assert len(bridge.commands) == before, "close_tab transmis sans identifiant sûr"

    @pytest.mark.parametrize("path,body", [
        ("/command", {"action": "evaluate", "params": {"tabId": "abc", "expression": "1"}}),
        ("/command", {"action": "navigate", "params": {"tabId": 1.5, "url": "https://example.com/"}}),
        ("/navigate", {"tabId": "7", "url": "https://example.com/"}),
        ("/eval", {"tabId": {"a": 1}, "expression": "1"}),
        ("/screenshot", {"tabId": "7"}),
        ("/pdf", {"tabId": "7"}),
    ])
    def test_tab_id_in_json_body_must_be_integer(self, bridge, path, body):
        before = len(bridge.commands)
        assert bridge.request("POST", path, body=body)[0] == 400
        assert len(bridge.commands) == before

    @pytest.mark.parametrize("body", [b"not json", b"[1,2]", b'"x"', b"null",
                                      b'{"action":""}', b'{"action":5}',
                                      b'{"action":"ping","params":[1]}'])
    def test_malformed_command_body_is_400(self, bridge, body):
        before = len(bridge.commands)
        status, _h, _b = bridge.request(
            "POST", "/command", body=body, headers={"Content-Type": "application/json"})
        assert status == 400
        assert len(bridge.commands) == before

    def test_close_forwards_exact_integer_id(self, bridge):
        status, _h, _b = bridge.request("POST", "/json/close/7")
        assert status == 200
        assert bridge.sent("close_tab")[-1]["params"] == {"tabId": 7}
        status, _h, _b = bridge.request(
            "POST", "/command", body={"action": "close_tab", "params": {"tabId": 12}})
        assert status == 200
        assert bridge.sent("close_tab")[-1]["params"] == {"tabId": 12}

    def test_activate_is_gated_but_not_implemented(self, bridge):
        before = len(bridge.commands)
        assert bridge.request("POST", "/json/activate/7")[0] == 404
        assert len(bridge.commands) == before

    @pytest.mark.parametrize("method", ["PUT", "POST"])
    def test_new_tab_with_put_or_post_forwards_url(self, bridge, method):
        status, _h, body = bridge.request(method, "/json/new?https://example.com/a?b=1")
        assert status == 200 and json.loads(body)["id"] == "9"
        assert bridge.sent("new_tab")[-1]["params"] == {"url": "https://example.com/a?b=1"}

    def test_new_tab_prefix_lookalike_is_not_a_route(self, bridge):
        before = len(bridge.commands)
        assert bridge.request("PUT", "/json/newer?https://example.com/")[0] == 404
        assert len(bridge.commands) == before

    def test_screenshot_and_pdf_by_post(self, bridge):
        status, headers, body = bridge.request("POST", "/screenshot", body={"tabId": 7})
        assert (status, headers["content-type"], body) == (200, "image/png", b"BIN")
        assert bridge.sent("screenshot")[-1]["params"] == {"tabId": 7}
        status, headers, body = bridge.request("POST", "/pdf", body={"tabId": 7})
        assert (status, headers["content-type"], body) == (200, "application/pdf", b"BIN")

    def test_no_cors_header_on_any_response(self, bridge):
        port = bridge.port
        responses = [
            bridge.request("GET", "/health"),
            bridge.request("GET", "/health", token=None),
            bridge.request("GET", "/nope"),
            bridge.request("GET", "/command"),
            bridge.request("POST", "/json/close/abc"),
            bridge.request("POST", "/command", body=b"x", headers={"Content-Type": "text/plain"}),
            bridge.request("GET", "/health", headers={"Origin": "https://evil.example"}),
            bridge.request("OPTIONS", "/command", token=None, headers={
                "Origin": "https://evil.example",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "authorization,content-type"}),
            bridge.request("OPTIONS", "/command"),
            bridge.request("GET", "/health", headers={"Host": f"evil.example:{port}"}),
        ]
        assert [r[0] for r in responses] == [200, 401, 404, 405, 400, 415, 403, 403, 405, 403]
        for _status, headers, _body in responses:
            leaked = [h for h in headers if h.startswith("access-control-")]
            assert not leaked, leaked

    def test_declared_oversize_body_is_413_without_reading_it(self, bridge):
        before = len(bridge.commands)
        conn = http.client.HTTPConnection("127.0.0.1", bridge.port, timeout=5)
        try:
            conn.putrequest("POST", "/command")
            conn.putheader("Authorization", f"Bearer {bridge.token}")
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", str(64 * 1024 * 1024))
            conn.endheaders()
            assert conn.getresponse().status == 413
        finally:
            conn.close()
        assert len(bridge.commands) == before

    def test_streamed_oversize_body_is_never_forwarded(self, spawn_host):
        host = spawn_host().wait_ready()
        chunk = b"a" * (1024 * 1024)
        status = None
        conn = http.client.HTTPConnection("127.0.0.1", host.port, timeout=10)
        try:
            conn.putrequest("POST", "/command")
            conn.putheader("Authorization", f"Bearer {host.token}")
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Transfer-Encoding", "chunked")
            conn.endheaders()
            for _ in range(12):   # 12 Mio > plafond de 10 Mio
                conn.send(b"%x\r\n" % len(chunk) + chunk + b"\r\n")
            conn.send(b"0\r\n\r\n")
            status = conn.getresponse().status
        except OSError:
            pass   # connexion coupée par le host pendant l'envoi : refus aussi
        finally:
            conn.close()
        assert status in (None, 413)
        assert host.commands == []
        assert host.request("GET", "/health")[0] == 200, "le host doit survivre"

    def test_websocket_upgrade_gets_the_same_checks(self, bridge):
        """Le host n'accepte aucun upgrade : la demande suit le chemin HTTP normal."""
        upgrade = {"Connection": "Upgrade", "Upgrade": "websocket",
                   "Sec-WebSocket-Version": "13",
                   "Sec-WebSocket-Key": base64.b64encode(os.urandom(16)).decode()}
        path = "/devtools/page/7"
        assert bridge.request("GET", path, token=None, headers=upgrade)[0] == 401
        assert bridge.request("GET", path, headers=dict(
            upgrade, Origin="https://evil.example"))[0] == 403
        status, headers, _b = bridge.request("GET", path, headers=upgrade)
        assert status == 404 and "sec-websocket-accept" not in headers

    def test_malformed_request_target_does_not_kill_the_host(self, bridge):
        raw = (f"GET http://[/x HTTP/1.1\r\nHost: 127.0.0.1:{bridge.port}\r\n"
               f"Authorization: Bearer {bridge.token}\r\nConnection: close\r\n\r\n")
        answer = bridge.raw(raw.encode())
        assert answer.startswith(b"HTTP/1.1 400"), answer[:80]
        assert bridge.proc.poll() is None
        assert bridge.request("GET", "/health")[0] == 200

    def test_bad_percent_encoding_in_new_tab_url_is_400(self, bridge):
        before = len(bridge.commands)
        assert bridge.request("PUT", "/json/new?%E0%A4%A")[0] == 400
        assert len(bridge.commands) == before


class TestBridgePythonClient:
    """FW-01 point 3 — chrome-bridge.py (et crawl3.py à travers lui) lisent le
    même fichier de jeton, sans action de l'opérateur."""

    def test_client_reads_token_and_round_trips(self, monkeypatch, tmp_path, bridge):
        mod = _load(monkeypatch, tmp_path, "chrome-bridge.py",
                    port=bridge.port, home=bridge.home)
        assert mod.check_chrome_running() is True
        assert mod.bridge_request("GET", "/health")["status"] == "ok"
        assert [t["id"] for t in mod.get_tabs()] == ["7"]
        assert mod.create_tab("https://example.com/") == "9"
        assert mod.close_tab_by_id("9") is True
        assert bridge.sent("close_tab")[-1]["params"] == {"tabId": 9}
        cdp = mod.CDP("7")
        cdp.navigate("https://example.com/next")
        assert bridge.sent("navigate")[-1]["params"] == {
            "tabId": 7, "url": "https://example.com/next"}

    def test_client_honours_token_file_env(self, monkeypatch, tmp_path, spawn_host):
        custom = tmp_path / "priv" / "tok"
        host = spawn_host(env_extra={"CDP_BRIDGE_TOKEN_FILE": str(custom)}).wait_ready()
        mod = _load(monkeypatch, tmp_path, "chrome-bridge.py", port=host.port)
        assert mod.check_chrome_running() is False     # jeton introuvable
        monkeypatch.setenv("CDP_BRIDGE_TOKEN_FILE", str(custom))
        assert mod.check_chrome_running() is True

    def test_client_falls_back_to_home_config_when_xdg_differs(
            self, monkeypatch, tmp_path, bridge):
        """Chrome (host) sans XDG_CONFIG_HOME, shell de l'agent avec : même jeton."""
        mod = _load(monkeypatch, tmp_path, "chrome-bridge.py",
                    port=bridge.port, home=bridge.home)
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-vide"))
        assert mod.check_chrome_running() is True

    def test_client_honours_existing_env_token(self, monkeypatch, tmp_path, spawn_host):
        value = secrets.token_hex(32)
        host = spawn_host(env_extra={"CDP_BRIDGE_TOKEN": value}).wait_ready()
        mod = _load(monkeypatch, tmp_path, "chrome-bridge.py", port=host.port)
        assert mod.check_chrome_running() is False
        monkeypatch.setenv("CDP_BRIDGE_TOKEN", value)
        assert mod.check_chrome_running() is True

    def test_client_without_token_gets_explicit_401(self, monkeypatch, tmp_path, bridge):
        mod = _load(monkeypatch, tmp_path, "chrome-bridge.py", port=bridge.port)
        with pytest.raises(mod.BridgeError) as err:
            mod.bridge_request("GET", "/health")
        message = str(err.value)
        assert "401" in message
        assert str(Path(tmp_path / "home" / ".config" / "cdp-bridge" / "token")) in message

    def test_client_refuses_token_file_readable_by_others(
            self, monkeypatch, tmp_path, bridge, capsys):
        home = tmp_path / "home"
        copy = home / ".config" / "cdp-bridge" / "token"
        copy.parent.mkdir(parents=True)
        copy.write_text(bridge.token + "\n")
        copy.chmod(0o644)
        mod = _load(monkeypatch, tmp_path, "chrome-bridge.py", port=bridge.port, home=home)
        assert mod.check_chrome_running() is False, "jeton exposé utilisé quand même"
        copy.chmod(0o600)
        assert mod.check_chrome_running() is True
        assert bridge.token not in capsys.readouterr().err

    def test_client_refuses_token_file_owned_by_another_account(
            self, monkeypatch, tmp_path, bridge, capsys):
        """Sans root, c'est l'uid vu par le client qui est déplacé."""
        mod = _load(monkeypatch, tmp_path, "chrome-bridge.py",
                    port=bridge.port, home=bridge.home)
        assert mod.check_chrome_running() is True
        uid = os.getuid()
        monkeypatch.setattr(os, "getuid", lambda: uid + 1)
        assert mod.check_chrome_running() is False, "jeton d'un autre compte utilisé"
        assert bridge.token not in capsys.readouterr().err

    def test_client_never_sends_token_off_loopback(self, monkeypatch, tmp_path):
        """CDP_BRIDGE_HOST détourné : le jeton ne part pas vers un hôte distant
        (ici un serveur local joint sous un nom non-loopback)."""
        value = secrets.token_hex(32)
        with _http_server({"/health": (200, {"Content-Type": "application/json"}, b"{}")}) as srv:
            real = socket.getaddrinfo

            def fake(host, port, *args, **kwargs):
                if host == "bridge.remote.test":
                    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "",
                             ("127.0.0.1", int(port)))]
                return real(host, port, *args, **kwargs)

            mod = _load(monkeypatch, tmp_path, "chrome-bridge.py",
                        port=srv.server_address[1])
            monkeypatch.setenv("CDP_BRIDGE_TOKEN", value)
            monkeypatch.setattr(socket, "getaddrinfo", fake)
            monkeypatch.setattr(mod, "BRIDGE_HOST", "bridge.remote.test")
            monkeypatch.setattr(
                mod, "BRIDGE_URL", f"http://bridge.remote.test:{srv.server_address[1]}")
            mod.bridge_request("GET", "/health")
            assert len(srv.hits) == 1
            assert "authorization" not in srv.hits[0][1]

    def test_client_token_not_forwarded_on_redirect(self, monkeypatch, tmp_path):
        value = secrets.token_hex(32)
        with _http_server({"/landing": (200, {"Content-Type": "application/json"}, b"{}")}) as other, \
                _http_server() as fake_bridge:
            fake_bridge.routes["/health"] = (
                302, {"Location": f"http://127.0.0.1:{other.server_address[1]}/landing"}, b"")
            mod = _load(monkeypatch, tmp_path, "chrome-bridge.py",
                        port=fake_bridge.server_address[1])
            monkeypatch.setenv("CDP_BRIDGE_TOKEN", value)
            try:
                mod.bridge_request("GET", "/health")
            except mod.BridgeError:
                pass
            assert fake_bridge.hits[0][1].get("authorization") == f"Bearer {value}"
            assert all("authorization" not in headers for _path, headers in other.hits)

    def test_client_ignores_http_proxy_for_the_loopback_bridge(
            self, monkeypatch, tmp_path, bridge):
        """Un http_proxy d'environnement ne doit pas recevoir le jeton."""
        with _http_server() as proxy:
            mod = _load(monkeypatch, tmp_path, "chrome-bridge.py",
                        port=bridge.port, home=bridge.home)
            monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{proxy.server_address[1]}")
            monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{proxy.server_address[1]}")
            # urlopen() met son opener en cache : le reconstruire avec ce proxy.
            monkeypatch.setattr(urllib.request, "_opener", None)
            assert mod.bridge_request("GET", "/health")["status"] == "ok"
            assert proxy.connections == 0, "requête (et jeton) envoyés au proxy"

    def test_crawl3_reaches_the_bridge_through_the_same_token(
            self, monkeypatch, tmp_path, bridge):
        mod = _load(monkeypatch, tmp_path, "crawl3.py", port=bridge.port, home=bridge.home)
        assert mod._bridge.check_chrome_running() is True
        assert mod._bridge.create_tab("about:blank") == "9"


# ─────────────────────────────────────────────────────────────────────────────
# FW-01 / FW-07 — install.sh et lanceur (toujours sur une COPIE sous tmp_path)
# ─────────────────────────────────────────────────────────────────────────────

FAKE_NODE = """#!/bin/sh
# Faux node : consigne ses arguments au lieu d'exécuter quoi que ce soit.
if [ "$1" = "--version" ]; then echo "v0.0.0-fake"; exit 0; fi
printf '%s\\n' "$@" > "$FAKE_NODE_OUT"
"""


def _fake_node(directory):
    directory.mkdir(parents=True, exist_ok=True)
    node = directory / "node"
    node.write_text(FAKE_NODE)
    node.chmod(0o755)
    return node


BASH = shutil.which("bash")
_SHELL_TOOLS = ("bash", "sh", "dirname", "basename", "readlink", "cat", "sed",
                "chmod", "mkdir", "head", "env", "which", "tr", "grep")


def _tools_dir(tmp_path):
    """PATH réduit aux outils shell, SANS le vrai node : un lanceur fautif ne
    peut donc jamais démarrer le vrai host (qui écouterait sur le port 9222)."""
    tools = tmp_path / "tools"
    if not tools.exists():
        tools.mkdir()
        for name in _SHELL_TOOLS:
            real = shutil.which(name)
            if real:
                (tools / name).symlink_to(real)
    return tools


def _script_env(tmp_path, **extra):
    """Environnement des scripts lancés : HOME temporaire, port éphémère (au
    cas où un host réel démarrerait malgré tout)."""
    env = {"HOME": str(tmp_path / "home"), "PATH": str(_tools_dir(tmp_path)),
           "CDP_BRIDGE_PORT": str(_free_port())}
    env.update(extra)
    return env


def _tree_digest(root):
    return {rel: hashlib.sha256((Path(root) / rel).read_bytes()).hexdigest()
            for rel in _all_files(root)}


FAKE_CURL = """#!/bin/sh
# Faux curl : aucun réseau. Consigne son argv, et le contenu du fichier
# d'en-têtes reçu par « -H @fichier ».
printf '%s\\n' "$@" > "$FAKE_CURL_ARGV"
: > "$FAKE_CURL_HEADERS"
prev=""
for arg in "$@"; do
    if [ "$prev" = "-H" ] && [ "${arg#@}" != "$arg" ]; then
        cat "${arg#@}" >> "$FAKE_CURL_HEADERS"
    fi
    prev="$arg"
done
"""

_curl_seq = itertools.count()


def _run_with_fake_curl(tmp_path, command, home):
    """Joue `command` dans bash avec un faux curl en tête de PATH.

    Rend (argv reçu par curl, contenu du fichier d'en-têtes). Aucune connexion :
    les exemples des docs, qui visent le port 9222, peuvent être joués tels quels.
    """
    bindir = tmp_path / "fake-curl"
    bindir.mkdir(exist_ok=True)
    curl = bindir / "curl"
    curl.write_text(FAKE_CURL)
    curl.chmod(0o755)
    run = next(_curl_seq)                      # sorties neuves à chaque appel
    argv_out = tmp_path / f"curl-argv-{run}.txt"
    headers_out = tmp_path / f"curl-headers-{run}.txt"
    env = _script_env(tmp_path, HOME=str(home), PATH=f"{bindir}:{_tools_dir(tmp_path)}",
                      FAKE_CURL_ARGV=str(argv_out), FAKE_CURL_HEADERS=str(headers_out))
    proc = subprocess.run([BASH, "-c", command], cwd=str(tmp_path), env=env,
                          capture_output=True, text=True, timeout=20,
                          stdin=subprocess.DEVNULL)
    assert proc.returncode == 0, proc.stderr
    assert argv_out.exists(), f"curl jamais appelé par : {command}"
    return argv_out.read_text().splitlines(), headers_out.read_text()


# « -H "Authorization: … » (ou « -H \"Authorization… » dans un source) : la
# forme qui met le jeton dans l'argv de curl.
_TOKEN_AS_ARGUMENT = re.compile(r"""-H\s*\\?["']\s*Authorization""", re.I)


def _home_with_token(tmp_path, name="home"):
    """HOME temporaire muni d'un fichier jeton valide : (home, valeur)."""
    value = secrets.token_hex(32)
    home = tmp_path / name
    token_file = home / ".config" / "cdp-bridge" / "token"
    token_file.parent.mkdir(parents=True, exist_ok=True)
    token_file.write_text(value + "\n")
    token_file.chmod(0o600)
    return home, value


class TestLauncher:
    """FW-07 — le lanceur versionné se localise seul."""

    def test_tracked_launcher_has_no_machine_specific_path(self):
        src = LAUNCHER.read_text()
        assert "/Users/" not in src and "/home/" not in src
        assert not re.search(r'["\s]/[^\s"]*cdp-bridge-host\.js', src), \
            "chemin absolu vers le host"
        assert subprocess.run([BASH, "-n", str(LAUNCHER)]).returncode == 0

    def _stage(self, tmp_path):
        stage = tmp_path / "moved" / "native host"      # espace volontaire
        stage.mkdir(parents=True)
        shutil.copy(LAUNCHER, stage / "cdp-bridge-launcher.sh")
        (stage / "cdp-bridge-host.js").write_text("// stub\n")
        return stage

    def _run(self, tmp_path, entry, **env_extra):
        out = tmp_path / "node-args.txt"
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir(exist_ok=True)
        env = _script_env(tmp_path, FAKE_NODE_OUT=str(out), **env_extra)
        proc = subprocess.run([BASH, str(entry)], cwd=str(elsewhere), env=env,
                              capture_output=True, text=True, timeout=20,
                              stdin=subprocess.DEVNULL)
        return proc, (out.read_text().splitlines() if out.exists() else None)

    def test_resolves_host_next_to_itself_from_any_cwd(self, tmp_path):
        stage = self._stage(tmp_path)
        node = _fake_node(tmp_path / "bin")
        proc, args = self._run(tmp_path, stage / "cdp-bridge-launcher.sh",
                               CDP_BRIDGE_NODE=str(node))
        assert proc.returncode == 0, proc.stderr
        assert args == [str((stage / "cdp-bridge-host.js").resolve())]

    def test_resolves_through_a_symlink(self, tmp_path):
        stage = self._stage(tmp_path)
        node = _fake_node(tmp_path / "bin")
        link_dir = tmp_path / "links"
        link_dir.mkdir()
        link = link_dir / "launch"
        link.symlink_to(os.path.relpath(stage / "cdp-bridge-launcher.sh", link_dir))
        proc, args = self._run(tmp_path, link, CDP_BRIDGE_NODE=str(node))
        assert proc.returncode == 0, proc.stderr
        assert args == [str((stage / "cdp-bridge-host.js").resolve())]

    def test_finds_node_on_path_without_override(self, tmp_path):
        stage = self._stage(tmp_path)
        node = _fake_node(tmp_path / "bin")
        proc, args = self._run(tmp_path, stage / "cdp-bridge-launcher.sh",
                               PATH=f"{node.parent}:{_tools_dir(tmp_path)}")
        assert proc.returncode == 0, proc.stderr
        assert args == [str((stage / "cdp-bridge-host.js").resolve())]

    def test_missing_node_fails_loudly(self, tmp_path):
        if any(Path(d, "node").exists() for d in ("/opt/homebrew/bin", "/usr/local/bin")):
            pytest.skip("un node existe dans un emplacement de repli du lanceur")
        stage = self._stage(tmp_path)
        proc, args = self._run(tmp_path, stage / "cdp-bridge-launcher.sh")
        assert proc.returncode != 0 and args is None
        assert "node" in proc.stderr


class TestInstaller:
    """install.sh ne réécrit plus de fichier versionné et annonce le jeton."""

    EXT_ID = "a" * 32

    def _install(self, tmp_path, home_name="home"):
        copy = tmp_path / "copy" / "cdp-bridge"
        shutil.copytree(BRIDGE_DIR, copy)
        home = tmp_path / home_name
        home.mkdir(exist_ok=True)
        node = _fake_node(tmp_path / "bin")
        before = _tree_digest(copy)
        env = _script_env(tmp_path, HOME=str(home),
                          PATH=f"{node.parent}:{_tools_dir(tmp_path)}",
                          FAKE_NODE_OUT=str(tmp_path / "unused.txt"))
        proc = subprocess.run([BASH, str(copy / "install.sh"), self.EXT_ID],
                              cwd=str(tmp_path), env=env, capture_output=True,
                              text=True, timeout=30, stdin=subprocess.DEVNULL)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        return copy, home, node, before, proc

    def test_install_leaves_the_tracked_tree_untouched(self, tmp_path):
        copy, _home, _node, before, _proc = self._install(tmp_path)
        assert _tree_digest(copy) == before, \
            "install.sh a écrit dans l'arbre versionné (chemins machine au prochain commit)"
        assert (copy / "native-host" / "cdp-bridge-launcher.sh").read_bytes() == \
            LAUNCHER.read_bytes()

    def test_manifest_points_to_a_working_private_launcher(self, tmp_path):
        copy, home, node, _before, _proc = self._install(tmp_path)
        manifest = json.loads((home / "Library" / "Application Support" / "Google" /
                               "Chrome" / "NativeMessagingHosts" /
                               "com.cdpbridge.host.json").read_text())
        assert manifest["allowed_origins"] == [f"chrome-extension://{self.EXT_ID}/"]
        entry = Path(manifest["path"])
        assert entry.is_absolute() and os.access(entry, os.X_OK)
        assert copy not in entry.parents, "lanceur généré dans l'arbre versionné"
        assert stat.S_IMODE(entry.stat().st_mode) & 0o077 == 0
        assert stat.S_IMODE(entry.parent.stat().st_mode) == 0o700
        # Chrome lance l'entrée avec un PATH minimal, sans node dedans.
        out = tmp_path / "args.txt"
        proc = subprocess.run([str(entry)], cwd="/", capture_output=True, text=True,
                              timeout=20, stdin=subprocess.DEVNULL,
                              env=_script_env(tmp_path, FAKE_NODE_OUT=str(out)))
        assert proc.returncode == 0, proc.stderr
        assert out.read_text().splitlines() == [
            str((copy / "native-host" / "cdp-bridge-host.js").resolve())]
        assert str(node) in entry.read_text()

    def test_chromium_manifest_points_to_the_same_private_launcher(self, tmp_path):
        chromium = tmp_path / "home" / "Library" / "Application Support" / "Chromium"
        chromium.mkdir(parents=True)
        copy, home, _node, _before, _proc = self._install(tmp_path)
        chrome = home / "Library" / "Application Support" / "Google" / "Chrome"
        paths = [json.loads((base / "NativeMessagingHosts" / "com.cdpbridge.host.json")
                            .read_text())["path"] for base in (chrome, chromium)]
        assert paths[0] == paths[1]
        assert copy not in Path(paths[1]).parents

    @pytest.mark.parametrize("home_name", ["home", "home dir"])
    def test_install_hint_keeps_the_token_out_of_argv(self, tmp_path, home_name):
        """La commande de test affichée est jouée telle quelle : le jeton
        arrive par le fichier d'en-têtes (-H @<(...)), jamais dans l'argv de
        curl, lisible dans ps. « home dir » exerce la citation du chemin."""
        _copy, home, _node, _before, proc = self._install(tmp_path, home_name)
        hints = [line.strip() for line in proc.stdout.splitlines() if "curl" in line]
        assert len(hints) == 1 and hints[0].startswith("curl "), proc.stdout
        # Le host crée ce fichier à son premier démarrage ; ici le test le pose
        # dans le répertoire privé que install.sh vient de créer.
        token_file = home / ".config" / "cdp-bridge" / "token"
        value = secrets.token_hex(32)
        token_file.write_text(value + "\n")
        token_file.chmod(0o600)
        argv, headers = _run_with_fake_curl(tmp_path, hints[0], home)
        assert value not in "\n".join(argv), f"jeton dans l'argv de curl : {argv}"
        assert headers == f"Authorization: Bearer {value}\n"
        assert argv[-1] == "http://localhost:9222/json"


class TestCurlHints:
    """FW-01 — messages d'aide des clients : le jeton est remis à curl par un
    descripteur (-H @<(...)), jamais sur sa ligne de commande (ps, /proc)."""

    @staticmethod
    def _check(tmp_path, command, home, value, url):
        assert command.startswith("curl "), command
        argv, headers = _run_with_fake_curl(tmp_path, command, home)
        assert value not in "\n".join(argv), f"jeton dans l'argv de curl : {argv}"
        assert headers == f"Authorization: Bearer {value}\n"
        assert argv[-1] == url

    @pytest.mark.parametrize("name", ["home", "home dir", "o'brien"])
    def test_chrome_bridge_hint_keeps_the_token_out_of_argv(
            self, monkeypatch, tmp_path, capsys, name):
        home, value = _home_with_token(tmp_path, name)
        mod = _load(monkeypatch, tmp_path, "chrome-bridge.py", home=home)
        monkeypatch.setattr(mod, "check_chrome_running", lambda *_a, **_k: False)
        with pytest.raises(SystemExit):
            mod.require_chrome_running()
        err = capsys.readouterr().err
        hints = [line.split("Tester:", 1)[1].strip()
                 for line in err.splitlines() if "Tester:" in line]
        assert len(hints) == 1 and value not in err
        self._check(tmp_path, hints[0], home, value,
                    f"http://127.0.0.1:{mod.BRIDGE_PORT}/health")

    def test_crawl3_hint_keeps_the_token_out_of_argv(self, monkeypatch, tmp_path, capsys):
        home, value = _home_with_token(tmp_path)
        mod = _load(monkeypatch, tmp_path, "crawl3.py", home=home)
        monkeypatch.setattr(mod._bridge, "check_chrome_running", lambda *_a, **_k: False)
        monkeypatch.setattr(sys, "argv", ["crawl3.py", "example.test", "--agent-id=test"])
        mod.main()
        out = capsys.readouterr().out
        hints = [line.split("Tester:", 1)[1].strip()
                 for line in out.splitlines() if "Tester:" in line]
        assert len(hints) == 1 and value not in out
        self._check(tmp_path, hints[0], home, value,
                    f"http://127.0.0.1:{mod._bridge.BRIDGE_PORT}/health")

    def test_witness_the_old_form_exposes_the_token(self, tmp_path):
        """Témoin : l'ancienne forme, jouée dans le même harnais, met bien le
        jeton dans l'argv de curl — les tests ci-dessus ne passent pas à vide."""
        home, value = _home_with_token(tmp_path)
        old = ("curl -H \"Authorization: Bearer $(cat ~/.config/cdp-bridge/token)\" "
               "http://localhost:9222/health")
        argv, headers = _run_with_fake_curl(tmp_path, old, home)
        assert f"Authorization: Bearer {value}" in argv and headers == ""
        for spelling in (old, 'curl -H "Authorization: Bearer $TOKEN" http://x/',
                         "curl -H \\\"Authorization: Bearer \\$(cat 'f')\\\" http://x/"):
            assert _TOKEN_AS_ARGUMENT.search(spelling), spelling

    def test_hint_authenticates_against_the_real_host(self, monkeypatch, tmp_path, bridge):
        """La commande affichée, jouée telle quelle par bash avec le vrai curl,
        contre le vrai host (port éphémère)."""
        curl = shutil.which("curl")
        if curl is None:
            pytest.skip("curl absent")
        mod = _load(monkeypatch, tmp_path, "chrome-bridge.py",
                    port=bridge.port, home=bridge.home)
        hint = mod._bridge_curl_hint()
        assert hint.endswith(f"http://127.0.0.1:{bridge.port}/health")
        proc = subprocess.run(
            [BASH, "-c", hint], capture_output=True, text=True, timeout=15,
            stdin=subprocess.DEVNULL,
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(bridge.home)})
        assert proc.returncode == 0, proc.stderr
        assert json.loads(proc.stdout)["status"] == "ok"


# ─────────────────────────────────────────────────────────────────────────────
# FW-06 — background.js exécuté dans node avec un faux `chrome`
# ─────────────────────────────────────────────────────────────────────────────

HARNESS_JS = r"""
// Charge background.js avec un faux global `chrome`, joue des commandes et
// évalue chaque expression Runtime.evaluate dans une fausse page (vm).
const fs = require("fs");
const vm = require("vm");
const [bgPath, casesPath] = process.argv.slice(2);
const cases = JSON.parse(fs.readFileSync(casesPath, "utf8"));

let runs = [];
let tabCalls = [];
let current = null;

function runInPage(expression) {
  const seen = { selectors: [], attrs: [], includes: [] };
  const text = { includes(v) { seen.includes.push(v); return true; }, trim() { return this; } };
  const el = {
    textContent: text, outerHTML: "<b></b>", value: "", checked: false,
    options: [{ value: current.optionValue, text: "" }],
    click() {}, focus() {}, scrollIntoView() {}, dispatchEvent() {},
    getBoundingClientRect() { return { x: 1, y: 2, width: 10, height: 10 }; },
    getAttribute(name) { seen.attrs.push(name); return "attr"; },
  };
  const found = current.found !== false;
  const sandbox = {
    document: {
      querySelector(sel) { seen.selectors.push(sel); return found ? el : null; },
      querySelectorAll(sel) { seen.selectors.push(sel); return found ? [el] : []; },
      body: { innerText: text },
    },
    window: { scrollX: 0, scrollY: 0 },
    Event: function Event() {},
  };
  let value;
  let error = null;
  try {
    value = vm.runInNewContext(expression, sandbox, { timeout: 2000 });
  } catch (e) {
    error = `${e.name}: ${e.message}`;
  }
  runs.push(Object.assign({
    error,
    pwned: Object.prototype.hasOwnProperty.call(sandbox, "PWNED"),
    selectValue: el.value,
  }, seen));
  return value;
}

const noop = () => {};
const event = { addListener: noop, removeListener: noop };
globalThis.chrome = {
  runtime: {
    lastError: undefined, onInstalled: event, onStartup: event, onMessage: event,
    connectNative: () => ({ onMessage: event, onDisconnect: event, postMessage: noop }),
  },
  alarms: { create: noop, onAlarm: event },
  tabs: {
    onRemoved: event, onUpdated: event,
    query: async (q) => {
      tabCalls.push(["query", q]);
      return [{ id: 111, active: true }, { id: 222, active: false }];
    },
    remove: async (id) => { tabCalls.push(["remove", id]); },
    update: async (id, props) => { tabCalls.push(["update", id, props]); return { id }; },
    reload: async (id) => { tabCalls.push(["reload", id]); },
    create: async (props) => Object.assign({ id: 333, status: "complete" }, props),
    get: (id, cb) => {
      const tab = { id, status: "complete", url: "about:blank", title: "" };
      if (cb) cb(tab);
      return Promise.resolve(tab);
    },
  },
  debugger: {
    attach: (_target, _version, cb) => cb(),
    detach: (_target, cb) => cb(),
    sendCommand: (_target, method, params, cb) => {
      if (method === "Runtime.evaluate") {
        cb({ result: { value: runInPage(params.expression) } });
      } else {
        cb({});
      }
    },
  },
};

vm.runInThisContext(fs.readFileSync(bgPath, "utf8"), { filename: bgPath });

(async () => {
  const out = [];
  for (const c of cases) {
    runs = [];
    tabCalls = [];
    current = c;
    let ok = true;
    let error = null;
    try {
      await handleCommand({ action: c.action, params: c.params });
    } catch (e) {
      ok = false;
      error = (e && e.message) || String(e);
    }
    out.push({ name: c.name, ok, error, runs, tabCalls });
  }
  process.stdout.write(JSON.stringify(out));
})().catch((e) => { console.error(e); process.exit(1); });
"""

# Valeur hostile « tout-en-un » : quotes, antislash, saut de ligne, backtick,
# interpolation, séparateur de ligne Unicode.
NASTY = "a'b\"c\\d\ne</script>`${x} f"
# Charges qui s'exécutaient réellement avec l'échappement manuel d'origine.
INJECT_CLICK_TEXT = "\\')); PWNED = true; //"
INJECT_WAIT_TEXT = "\\'); PWNED = true; //"
INJECT_TAG = "*'), PWNED = true, ('*"

SELECTOR_ACTIONS = [
    ("get_element_html", {}), ("get_attribute", {"attribute": NASTY}),
    ("clear", {}), ("select", {"value": NASTY}), ("check", {}), ("uncheck", {}),
    ("scroll_to", {}), ("click", {}), ("dblclick", {}), ("hover", {}),
    ("type", {"text": "saisie"}), ("wait_element", {"timeout": 1}),
    ("wait_hidden", {"timeout": 1, "_found": False}), ("capture_element", {}),
]


def _extension_cases():
    cases = [
        {"name": "click_text/text", "action": "click_text",
         "params": {"tabId": 1, "text": INJECT_CLICK_TEXT, "tag": "*"}},
        {"name": "click_text/tag", "action": "click_text",
         "params": {"tabId": 1, "text": "Accepter", "tag": INJECT_TAG}},
        {"name": "wait_text/text", "action": "wait_text",
         "params": {"tabId": 1, "text": INJECT_WAIT_TEXT, "timeout": 1}},
        {"name": "click/missing-selector", "action": "click", "params": {"tabId": 1}},
        {"name": "close/no-id", "action": "close_tab", "params": {}},
        {"name": "close/null", "action": "close_tab", "params": {"tabId": None}},
        {"name": "close/string", "action": "close_tab", "params": {"tabId": "222"}},
        {"name": "close/float", "action": "close_tab", "params": {"tabId": 1.5}},
        {"name": "close/ok", "action": "close_tab", "params": {"tabId": 222}},
    ]
    for action, extra in SELECTOR_ACTIONS:
        params = {"tabId": 1, "selector": NASTY}
        params.update({k: v for k, v in extra.items() if not k.startswith("_")})
        cases.append({"name": f"selector/{action}", "action": action, "params": params,
                      "found": extra.get("_found", True), "optionValue": NASTY})
    return cases


@pytest.fixture(scope="module")
def extension_results(tmp_path_factory):
    if NODE is None:
        pytest.skip("node absent")
    work = tmp_path_factory.mktemp("extension")
    (work / "harness.js").write_text(HARNESS_JS)
    (work / "cases.json").write_text(json.dumps(_extension_cases()))
    proc = subprocess.run(
        [NODE, str(work / "harness.js"), str(BACKGROUND_JS), str(work / "cases.json")],
        capture_output=True, text=True, timeout=120, cwd=str(work),
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(work)})
    assert proc.returncode == 0, proc.stderr
    return {entry["name"]: entry for entry in json.loads(proc.stdout)}


class TestExtensionExpressions:
    """FW-06 — aucune valeur reçue ne devient du code dans la page."""

    def test_click_text_payload_is_data_not_code(self, extension_results):
        res = extension_results["click_text/text"]
        assert res["runs"], "aucune expression évaluée"
        assert not any(r["pwned"] for r in res["runs"]), "JS injecté via text"
        assert all(r["error"] is None for r in res["runs"]), res["runs"]
        assert res["runs"][0]["includes"] == [INJECT_CLICK_TEXT]
        assert res["runs"][0]["selectors"] == ["*"]

    def test_click_text_tag_is_data_not_code(self, extension_results):
        res = extension_results["click_text/tag"]
        assert not any(r["pwned"] for r in res["runs"]), "JS injecté via tag"
        assert all(r["error"] is None for r in res["runs"]), res["runs"]
        assert res["runs"][0]["selectors"] == [INJECT_TAG]
        assert res["runs"][0]["includes"] == ["Accepter"]

    def test_wait_text_payload_is_data_not_code(self, extension_results):
        res = extension_results["wait_text/text"]
        assert res["runs"]
        assert not any(r["pwned"] for r in res["runs"]), "JS injecté via text"
        assert all(r["error"] is None for r in res["runs"]), res["runs"]
        assert res["runs"][0]["includes"] == [INJECT_WAIT_TEXT]

    @pytest.mark.parametrize("action", [a for a, _extra in SELECTOR_ACTIONS])
    def test_selector_reaches_the_page_verbatim(self, extension_results, action):
        res = extension_results[f"selector/{action}"]
        assert res["ok"], res["error"]
        assert res["runs"], "aucune expression évaluée"
        for run in res["runs"]:
            assert run["error"] is None, run["error"]
            assert not run["pwned"]
            assert run["selectors"] and set(run["selectors"]) == {NASTY}

    def test_attribute_and_option_value_verbatim(self, extension_results):
        assert extension_results["selector/get_attribute"]["runs"][0]["attrs"] == [NASTY]
        assert extension_results["selector/select"]["runs"][0]["selectValue"] == NASTY

    def test_missing_selector_stays_an_empty_string(self, extension_results):
        """JSON.stringify(undefined) ne doit pas devenir l'identifiant `undefined`."""
        res = extension_results["click/missing-selector"]
        assert res["runs"][0]["error"] is None
        assert res["runs"][0]["selectors"] == [""]

    def test_no_manual_escaping_left_in_source(self):
        src = BACKGROUND_JS.read_text()
        assert not re.search(r"\besc\(", src), "échappement manuel encore appelé"
        assert ".replace(/'/g" not in src
        # Une interpolation collée à une quote = valeur glissée dans un littéral.
        offenders = re.findall(r"""['"]\$\{[^}]*\}|\$\{[^}]*\}['"]""", src)
        assert not offenders, offenders
        assert "JSON.stringify" in src


class TestExtensionCloseTab:
    """FW-01 (e) côté extension — close_tab ne retombe jamais sur l'onglet actif."""

    @pytest.mark.parametrize("case", ["close/no-id", "close/null", "close/string", "close/float"])
    def test_close_without_integer_id_closes_nothing(self, extension_results, case):
        res = extension_results[case]
        assert res["ok"] is False
        assert [c for c in res["tabCalls"] if c[0] == "remove"] == [], \
            "un onglet a été fermé sans identifiant explicite"
        assert not any(c[0] == "query" and c[1].get("active") for c in res["tabCalls"]), \
            "recherche de l'onglet actif"

    def test_close_with_integer_id_closes_that_tab(self, extension_results):
        res = extension_results["close/ok"]
        assert res["ok"], res["error"]
        assert [c for c in res["tabCalls"] if c[0] == "remove"] == [["remove", 222]]


# ─────────────────────────────────────────────────────────────────────────────
# FW-05 / FW-02 / FW-04 — chrome-bridge.py et cdp-direct.py (code dupliqué)
# ─────────────────────────────────────────────────────────────────────────────

DRIVERS = ["chrome-bridge.py", "cdp-direct.py"]


@pytest.fixture(params=DRIVERS)
def driver(request, monkeypatch, tmp_path):
    return _load(monkeypatch, tmp_path, request.param)


class TestSafeOutputPath:
    """FW-05 — confinement par chemin résolu, pas par préfixe de chaîne."""

    def _cwd(self, monkeypatch, tmp_path):
        out = tmp_path / "area" / "out"
        out.mkdir(parents=True)
        monkeypatch.chdir(out)
        return out

    def test_sibling_directory_sharing_the_prefix_is_rejected(self, driver, monkeypatch, tmp_path):
        out = self._cwd(monkeypatch, tmp_path)
        (out.parent / "out-evil").mkdir()
        with pytest.raises(SystemExit):
            driver._safe_output_path("../out-evil/page.html")
        with pytest.raises(SystemExit):
            driver._safe_output_path("../out2.html")

    def test_symlink_escape_is_rejected(self, driver, monkeypatch, tmp_path):
        out = self._cwd(monkeypatch, tmp_path)
        for name in ("outside", "elsewhere"):     # avec et sans préfixe commun
            target = out.parent / name
            target.mkdir()
            (out / f"link-{name}").symlink_to(target, target_is_directory=True)
            with pytest.raises(SystemExit):
                driver._safe_output_path(f"link-{name}/page.html")
        victim = out.parent / "outside" / "victim.txt"
        victim.write_text("x")
        (out / "file-link.html").symlink_to(victim)
        with pytest.raises(SystemExit):
            driver._safe_output_path("file-link.html")

    def test_traversal_and_absolute_are_rejected(self, driver, monkeypatch, tmp_path):
        out = self._cwd(monkeypatch, tmp_path)
        for bad in ("../x.html", "a/../../x.html", str(out.parent / "x.html"), "/etc/passwd"):
            with pytest.raises(SystemExit):
                driver._safe_output_path(bad)

    def test_paths_inside_are_accepted(self, driver, monkeypatch, tmp_path):
        out = self._cwd(monkeypatch, tmp_path)
        (out / "sub").mkdir()
        assert driver._safe_output_path("page.html") == str(out.resolve() / "page.html")
        assert driver._safe_output_path("sub/page.html") == str(out.resolve() / "sub" / "page.html")
        assert driver._safe_output_path("sub/../page.html") == str(out.resolve() / "page.html")
        assert driver._safe_output_path(".") == str(out.resolve())


class _FakeCDP:
    def __init__(self, images):
        self._images = images

    def get_images(self):
        return self._images

    def close(self):
        pass


def _data_uri(mime, payload=PNG):
    return f"data:{mime};base64," + base64.b64encode(payload).decode()


def _download_images(mod, monkeypatch, sandbox, images):
    """Lance la vraie commande `download-images imgs` avec un faux onglet."""
    work = sandbox / "work"
    work.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(work)
    monkeypatch.setattr(mod, "get_cdp", lambda *a, **k: (_FakeCDP(images), "test-agent"))
    monkeypatch.setattr(sys, "argv", [mod.__file__, "download-images", "imgs"])
    mod.main()
    return work / "imgs"


SAFE_IMAGE_NAME = re.compile(
    r"(img|svg|canvas|background|picture)_\d{3}\.(png|jpg|gif|svg|webp|avif|bmp|ico)")


class TestDownloadImagesNaming:
    """FW-02 — le nom du fichier n'est jamais dicté par la page."""

    def test_page_controlled_type_cannot_leave_the_output_directory(
            self, driver, monkeypatch, tmp_path):
        sandbox = tmp_path / "sandbox"
        sandbox.mkdir()
        images = [
            {"type": "../escape", "src": _data_uri("image/png")},
            {"type": "../../escape2", "src": _data_uri("image/png")},
            {"type": str(sandbox / "abs_pwn"), "src": _data_uri("image/png")},
            {"type": "sub/dir", "src": _data_uri("image/png")},
            {"type": "shell.php", "src": _data_uri("image/png")},
            {"type": 12345, "src": _data_uri("image/png")},
            {"type": "svg", "src": _data_uri("image/svg+xml", b"<svg/>")},
            {"type": "canvas", "src": _data_uri("image/png")},
        ]
        imgs = _download_images(driver, monkeypatch, sandbox, images)
        files = _all_files(sandbox)
        outside = [f for f in files if not f.startswith(os.path.join("work", "imgs") + os.sep)]
        assert outside == [], f"écrit hors du dossier de sortie : {outside}"
        names = sorted(os.listdir(imgs))
        assert all(SAFE_IMAGE_NAME.fullmatch(n) for n in names), names
        assert names == ["canvas_007.png", "img_000.png", "img_001.png", "img_002.png",
                         "img_003.png", "img_004.png", "img_005.png", "svg_006.svg"]
        assert (imgs / "img_000.png").read_bytes() == PNG

    def test_extension_comes_from_an_image_mime_allow_list(self, driver, monkeypatch, tmp_path):
        sandbox = tmp_path / "sandbox"
        sandbox.mkdir()
        images = [
            {"type": "img", "src": _data_uri("text/html", b"<script>alert(1)</script>")},
            {"type": "img", "src": _data_uri("application/x-sh", b"#!/bin/sh")},
            {"type": "img", "src": _data_uri("image/png.php")},
            {"type": "img", "src": _data_uri("image/jpeg")},
            {"type": "img", "src": _data_uri("image/gif")},
            {"type": "img", "src": _data_uri("IMAGE/WebP")},
            {"type": "img", "src": "data:image/png;name=x.svg;base64,"
                                   + base64.b64encode(PNG).decode()},
        ]
        imgs = _download_images(driver, monkeypatch, sandbox, images)
        assert sorted(os.listdir(imgs)) == [
            "img_003.jpg", "img_004.gif", "img_005.webp", "img_006.png"]

    def test_other_inert_image_types_keep_a_matching_extension(
            self, driver, monkeypatch, tmp_path):
        """Formats que l'ancien code enregistrait en .png/.jpg : gardés, bien nommés."""
        sandbox = tmp_path / "sandbox"
        sandbox.mkdir()
        mimes = ["image/avif", "image/bmp", "image/x-icon",
                 "image/vnd.microsoft.icon", "image/apng"]
        imgs = _download_images(driver, monkeypatch, sandbox,
                                [{"type": "img", "src": _data_uri(m)} for m in mimes])
        names = sorted(os.listdir(imgs))
        assert names == ["img_000.avif", "img_001.bmp", "img_002.ico",
                         "img_003.ico", "img_004.png"]
        assert all(SAFE_IMAGE_NAME.fullmatch(n) for n in names)

    def test_existing_symlink_in_output_directory_is_not_followed(
            self, driver, monkeypatch, tmp_path):
        sandbox = tmp_path / "sandbox"
        imgs = sandbox / "work" / "imgs"
        imgs.mkdir(parents=True)
        victim = sandbox / "victim.txt"
        victim.write_text("ORIGINAL")
        (imgs / "img_000.png").symlink_to(victim)
        _download_images(driver, monkeypatch, sandbox,
                         [{"type": "img", "src": _data_uri("image/png")}])
        assert victim.read_text() == "ORIGINAL", "écriture à travers un lien symbolique"

    def test_http_extension_follows_content_type_not_the_url(
            self, driver, monkeypatch, tmp_path, fake_public_dns):
        sandbox = tmp_path / "sandbox"
        sandbox.mkdir()
        with _http_server({
            "/pic": (200, {"Content-Type": "image/gif"}, b"GIF89a"),
            "/shell.php": (200, {"Content-Type": "text/html"}, b"<?php ?>"),
            "/lying.png": (200, {"Content-Type": "text/html; charset=utf-8"}, b"<html>"),
            "/photo.jpeg?x=1": (200, {"Content-Type": "image/jpeg"}, b"JPEG"),
            "/raw.webp": (200, {"Content-Type": "application/octet-stream"}, b"WEBP"),
            "/raw.exe": (200, {"Content-Type": "application/octet-stream"}, b"MZ"),
        }) as srv:
            base = f"http://img.public.test:{srv.server_address[1]}"
            images = [{"type": "img", "src": base + path} for path in (
                "/pic", "/shell.php", "/lying.png", "/photo.jpeg?x=1", "/raw.webp", "/raw.exe")]
            imgs = _download_images(driver, monkeypatch, sandbox, images)
        assert sorted(os.listdir(imgs)) == ["img_000.gif", "img_003.jpg", "img_004.webp"]
        assert (imgs / "img_000.gif").read_bytes() == b"GIF89a"
        assert _all_files(sandbox) == sorted(
            os.path.join("work", "imgs", n) for n in os.listdir(imgs))


class TestDownloadImagesRedirects:
    """FW-04 — chaque saut de redirection repasse par la politique SSRF."""

    @pytest.mark.parametrize("target,internal_host", [
        ("http://127.0.0.1:{internal}/secret.png", "127.0.0.1"),
        ("http://localhost:{internal}/secret.png", "127.0.0.1"),
        ("http://[::1]:{internal}/secret.png", "::1"),
        ("ftp://ftp.public.test:{internal}/secret.png", "127.0.0.1"),
        ("file:///etc/hostname", "127.0.0.1"),
    ])
    def test_redirect_to_internal_or_non_http_target_is_refused(
            self, driver, monkeypatch, tmp_path, fake_public_dns, target, internal_host):
        sandbox = tmp_path / "sandbox"
        sandbox.mkdir()
        try:
            internal_cm = _http_server(
                {"/secret.png": (200, {"Content-Type": "image/png"}, PNG)}, host=internal_host)
            internal = internal_cm.__enter__()
        except OSError:
            pytest.skip(f"pas d'écoute possible sur {internal_host}")
        try:
            with _http_server() as public:
                location = target.format(internal=internal.server_address[1])
                public.routes["/go.png"] = (302, {"Location": location}, b"")
                src = f"http://cdn.public.test:{public.server_address[1]}/go.png"
                imgs = _download_images(driver, monkeypatch, sandbox,
                                        [{"type": "img", "src": src}])
                assert [path for path, _h in public.hits] == ["/go.png"], "premier saut non tenté"
            assert internal.connections == 0, "la redirection a joint une adresse interne"
            assert internal.hits == []
        finally:
            internal_cm.__exit__(None, None, None)
        assert os.listdir(imgs) == []

    def test_second_hop_is_checked_too(self, driver, monkeypatch, tmp_path, fake_public_dns):
        sandbox = tmp_path / "sandbox"
        sandbox.mkdir()
        with _http_server({"/secret.png": (200, {"Content-Type": "image/png"}, PNG)}) as internal, \
                _http_server() as public:
            port = public.server_address[1]
            public.routes["/a.png"] = (301, {"Location": f"http://b.public.test:{port}/b.png"}, b"")
            public.routes["/b.png"] = (
                307, {"Location": f"http://127.0.0.1:{internal.server_address[1]}/secret.png"}, b"")
            src = f"http://a.public.test:{port}/a.png"
            imgs = _download_images(driver, monkeypatch, sandbox, [{"type": "img", "src": src}])
            assert [path for path, _h in public.hits] == ["/a.png", "/b.png"]
            assert internal.connections == 0
        assert os.listdir(imgs) == []

    def test_redirect_between_public_hosts_still_works(
            self, driver, monkeypatch, tmp_path, fake_public_dns):
        sandbox = tmp_path / "sandbox"
        sandbox.mkdir()
        with _http_server({"/real": (200, {"Content-Type": "image/png"}, PNG)}) as srv:
            port = srv.server_address[1]
            srv.routes["/moved"] = (302, {"Location": f"http://cdn.public.test:{port}/real"}, b"")
            src = f"http://www.public.test:{port}/moved"
            imgs = _download_images(driver, monkeypatch, sandbox, [{"type": "img", "src": src}])
        assert os.listdir(imgs) == ["img_000.png"]
        assert (imgs / "img_000.png").read_bytes() == PNG

    def test_direct_internal_url_is_still_refused(self, driver, monkeypatch, tmp_path):
        sandbox = tmp_path / "sandbox"
        sandbox.mkdir()
        with _http_server({"/secret.png": (200, {"Content-Type": "image/png"}, PNG)}) as internal:
            src = f"http://127.0.0.1:{internal.server_address[1]}/secret.png"
            imgs = _download_images(driver, monkeypatch, sandbox, [{"type": "img", "src": src}])
            assert internal.connections == 0
        assert os.listdir(imgs) == []

    @pytest.mark.parametrize("url,expected", [
        ("http://127.0.0.1/", False), ("http://10.1.2.3/", False),
        ("http://192.168.1.1/", False), ("http://169.254.169.254/latest/", False),
        ("http://[::1]/", False), ("http://[fd00::1]/", False), ("http://0.0.0.0/", False),
        ("file:///etc/passwd", False), (f"ftp://{PUBLIC_IP}/x", False),
        (f"gopher://{PUBLIC_IP}/", False), ("http:///nohost", False),
        (f"http://{PUBLIC_IP}/x.png", True), (f"https://{PUBLIC_IP}/x.png", True),
    ])
    def test_ssrf_policy_is_unchanged(self, driver, url, expected):
        """Politique existante, figée telle quelle (adresses littérales : aucun DNS)."""
        assert driver._is_safe_url(url) is expected


# ─────────────────────────────────────────────────────────────────────────────
# FW-03 — crawlers : http/https uniquement
# ─────────────────────────────────────────────────────────────────────────────

# Toutes portent le domaine cible : le filtre de domaine ne les écarte pas.
HOSTILE_LINKS = [
    "FILE://www.example.com/etc/passwd",
    "File://www.example.com/etc/passwd",
    "FTP://www.example.com/pub/x",
    "ws://www.example.com/socket",
    "wss://www.example.com/socket",
    "gopher://www.example.com/1",
    "JAVASCRIPT://www.example.com/%0Aalert(document.domain)",
    "chrome-extension://www.example.com/popup.html",
    "view-source://www.example.com/page",
    "intent://www.example.com/x",
]
LEGIT_LINKS = ["https://www.example.com/ok", "https://www.example.com/fr/tarifs"]


def _only_http(urls):
    return all(urlparse(u).scheme in ("http", "https") for u in urls)


class TestCrawlerSchemes:

    def _html(self):
        return "\n".join(f'<a href="{u}">x</a>' for u in HOSTILE_LINKS + LEGIT_LINKS + ["/relatif"])

    def test_crawl2_extracts_only_http_links(self, monkeypatch, tmp_path):
        mod = _load(monkeypatch, tmp_path, "crawl2.py")
        monkeypatch.setattr(mod, "ROOT_DOMAIN", "example.com")
        urls = mod.extract_urls_from_html(
            self._html(), "https://www.example.com/", {"include_patterns": [], "exclude_patterns": []})
        assert _only_http(urls), sorted(urls)
        assert set(LEGIT_LINKS) | {"https://www.example.com/relatif"} == urls

    @pytest.mark.parametrize("url", HOSTILE_LINKS + ["file:///etc/passwd", "about:blank",
                                                     "javascript:alert(1)", "data:text/html,x"])
    def test_crawl2_never_navigates_to_a_non_http_url(self, monkeypatch, tmp_path, url):
        """Les URLs sont relues depuis INDEX/ : le contrôle doit aussi se faire au suivi."""
        mod = _load(monkeypatch, tmp_path, "crawl2.py")
        asked = []

        async def spy_ws_url():
            asked.append(url)
            return None

        monkeypatch.setattr(mod, "get_ws_url", spy_ws_url)
        assert asyncio.run(mod.download_page(url)) == ""
        assert asked == [], "le crawler a préparé une navigation vers un schéma interdit"

    def _crawler(self, monkeypatch, tmp_path):
        mod = _load(monkeypatch, tmp_path, "crawl3.py")
        monkeypatch.setattr(mod.time, "sleep", lambda *_a: None)
        crawler = mod.DomainCrawler("example.com")
        return mod, crawler

    def test_crawl3_js_links_keep_only_http(self, monkeypatch, tmp_path):
        _mod, crawler = self._crawler(monkeypatch, tmp_path)
        urls = crawler._parse_js_links(json.dumps(HOSTILE_LINKS + LEGIT_LINKS))
        assert _only_http(urls), sorted(urls)
        assert urls == set(LEGIT_LINKS)

    def test_crawl3_html_links_keep_only_http(self, monkeypatch, tmp_path):
        _mod, crawler = self._crawler(monkeypatch, tmp_path)
        crawler.config = {"include_patterns": [], "exclude_patterns": []}
        urls = crawler.extract_urls_from_html(self._html(), "https://www.example.com/")
        assert _only_http(urls), sorted(urls)
        assert set(LEGIT_LINKS) | {"https://www.example.com/relatif"} == urls

    @pytest.mark.parametrize("url", HOSTILE_LINKS + ["file:///etc/passwd", "javascript:alert(1)"])
    def test_crawl3_never_navigates_to_a_non_http_url(self, monkeypatch, tmp_path, url):
        mod, crawler = self._crawler(monkeypatch, tmp_path)
        assert crawler.study_dir.is_relative_to(tmp_path), "étude hors du HOME temporaire"
        crawler.validate()
        navigated = []

        class SpyCDP:
            def navigate(self, target):
                navigated.append(target)

            def evaluate(self, _expr, **_kw):
                return "complete"

            def get_html(self):
                return "<html>" + "x" * 600 + "</html>"

        crawler.cdp = SpyCDP()
        sha = mod.url_to_sha(url)
        crawler.pending = [(5, sha, url)]
        crawler.pending_shas = {sha}
        assert crawler.process_one() is True
        assert navigated == [], "navigation vers un schéma interdit"
        assert crawler.is_failed(sha), "l'URL refusée doit sortir de la file"
        assert not (crawler.html_dir / f"{sha}.html").exists() or \
            (crawler.html_dir / f"{sha}.html").stat().st_size == 0


# ─────────────────────────────────────────────────────────────────────────────
# FW-08 — chrome.sh (statique : Chrome n'est JAMAIS lancé)
# ─────────────────────────────────────────────────────────────────────────────

def _capture_upgrade_request(connect):
    """Sert UNE connexion sur un port éphémère et renvoie la requête brute reçue."""
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    srv.settimeout(10)
    captured = {}

    def serve():
        try:
            conn, _addr = srv.accept()
        except OSError:
            return
        with conn:
            conn.settimeout(5)
            data = b""
            try:
                while b"\r\n\r\n" not in data:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                conn.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n"
                             b"Connection: close\r\n\r\n")
            except OSError:
                pass
            captured["raw"] = data.decode("latin-1")

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        connect(srv.getsockname()[1])
    except (Exception, SystemExit):
        pass
    thread.join(10)
    srv.close()
    return captured.get("raw", "")


class TestChromeAllowedOrigins:

    def _origins(self):
        src = CHROME_SH.read_text()
        values = re.findall(r"--remote-allow-origins=(\S+)", src)
        assert len(values) == 1, values
        return src, [o for o in values[0].strip("'\"\\").split(",") if o]

    def test_allowed_origins_are_the_debug_endpoint_itself(self):
        src, origins = self._origins()
        assert origins, "liste vide"
        pattern = re.compile(
            r"http://(127\.0\.0\.1|localhost|\[::1\]):(\$CHROME_PORT|\$\{CHROME_PORT\}|9222)")
        for origin in origins:
            assert "*" not in origin
            assert pattern.fullmatch(origin), (
                f"origine sans port ou non-loopback : {origin} — « http://127.0.0.1 » "
                "est l'origine de toute appli servie sur le port 80 local")
        assert "--remote-debugging-address=127.0.0.1" in src
        assert subprocess.run([BASH, "-n", str(CHROME_SH)]).returncode == 0

    def test_chrome_sh_still_refuses_to_stop_chrome(self):
        assert "INTERDIT" in CHROME_SH.read_text()

    def test_in_repo_clients_never_pass_an_origin(self):
        for name in ("cdp-direct.py", "crawl2.py"):
            src = (FW / name).read_text()
            calls = re.findall(r"(?:ws_connect|websockets\.connect)\(([^)]*)\)", src)
            assert calls, name
            assert all("origin" not in call for call in calls), (name, calls)

    def test_cdp_direct_handshake_carries_no_origin_header(self, monkeypatch, tmp_path):
        """Chrome ne filtre que les upgrades porteurs d'un Origin : nos clients
        n'en envoient pas, la liste restreinte ne peut donc pas les casser."""
        mod = _load(monkeypatch, tmp_path, "cdp-direct.py")
        raw = _capture_upgrade_request(
            lambda port: mod.WSSession(f"ws://127.0.0.1:{port}/devtools/page/X").connect())
        assert "upgrade: websocket" in raw.lower(), raw
        assert not re.search(r"(?im)^origin:", raw), raw

    def test_crawl2_handshake_carries_no_origin_header(self, monkeypatch, tmp_path):
        mod = _load(monkeypatch, tmp_path, "crawl2.py")

        def connect(port):
            async def ws_url():
                return f"ws://127.0.0.1:{port}/devtools/page/X"

            monkeypatch.setattr(mod, "get_ws_url", ws_url)
            asyncio.run(mod.download_page("https://www.example.com/"))

        raw = _capture_upgrade_request(connect)
        assert "upgrade: websocket" in raw.lower(), raw
        assert not re.search(r"(?im)^origin:", raw), raw


# ─────────────────────────────────────────────────────────────────────────────
# FW-09 — mot de passe Redis (faux module redis : aucune connexion)
# ─────────────────────────────────────────────────────────────────────────────

class TestRedisPassword:

    def test_chrome_bridge_passes_redis_password(self, monkeypatch, tmp_path, capsys):
        value = "pw-" + secrets.token_hex(8)
        monkeypatch.setenv("REDIS_PASSWORD", value)
        mod = _load(monkeypatch, tmp_path, "chrome-bridge.py")
        assert len(mod.redis_calls) == 1
        assert mod.redis_calls[0]["kwargs"].get("password") == value
        assert mod.r is not None
        out = capsys.readouterr()
        assert value not in out.out + out.err

    @pytest.mark.parametrize("value", ["", None])
    def test_chrome_bridge_without_password_stays_passwordless(
            self, monkeypatch, tmp_path, value):
        if value is None:
            monkeypatch.delenv("REDIS_PASSWORD", raising=False)
        else:
            monkeypatch.setenv("REDIS_PASSWORD", value)
        mod = _load(monkeypatch, tmp_path, "chrome-bridge.py")
        assert mod.redis_calls[0]["kwargs"].get("password") is None

    def test_crawl2_passes_redis_password(self, monkeypatch, tmp_path, capsys):
        value = "pw-" + secrets.token_hex(8)
        monkeypatch.setenv("REDIS_PASSWORD", value)
        mod = _load(monkeypatch, tmp_path, "crawl2.py")
        assert mod.redis_calls == [], "connexion Redis dès l'import"
        assert mod._get_redis() is not None
        assert len(mod.redis_calls) == 1
        assert mod.redis_calls[0]["kwargs"].get("password") == value
        out = capsys.readouterr()
        assert value not in out.out + out.err

    def test_crawl2_without_password_stays_passwordless(self, monkeypatch, tmp_path):
        monkeypatch.setenv("REDIS_PASSWORD", "")
        mod = _load(monkeypatch, tmp_path, "crawl2.py")
        mod._get_redis()
        assert mod.redis_calls[0]["kwargs"].get("password") is None

    def test_redis_failure_never_prints_the_password(self, monkeypatch, tmp_path, capsys):
        value = "pw-" + secrets.token_hex(8)
        monkeypatch.setenv("REDIS_PASSWORD", value)
        mod = _load(monkeypatch, tmp_path, "crawl2.py")

        def boom(*_args, **kwargs):
            raise RuntimeError(f"auth failed for {kwargs!r}")

        monkeypatch.setattr(sys.modules["redis"], "Redis", boom)
        assert mod._get_redis() is None
        out = capsys.readouterr()
        assert value not in out.out + out.err


# ─────────────────────────────────────────────────────────────────────────────
# Documentation — l'opt-out et le jeton sont décrits là où l'opérateur lit
# ─────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("doc", [BRIDGE_DIR / "README.md", FW / "CHROME-BRIDGE.md"])
def test_docs_describe_token_and_opt_out(doc):
    text = doc.read_text()
    assert "CDP_BRIDGE_ALLOW_NO_TOKEN" in text
    assert "cdp-bridge/token" in text
    assert "Authorization: Bearer" in text
    assert not re.search(r"(?m)^\s*curl http://localhost:9222/(health|json)\s*$", text), \
        "exemple curl sans jeton"


def test_readme_no_longer_documents_get_for_mutating_endpoints():
    text = (BRIDGE_DIR / "README.md").read_text()
    assert not re.search(r"(?m)^GET\s+/(json/close|json/new|screenshot|pdf)", text)


@pytest.mark.parametrize("doc", [BRIDGE_DIR / "README.md", FW / "CHROME-BRIDGE.md"])
def test_doc_curl_examples_keep_the_token_out_of_argv(doc, tmp_path):
    """Chaque exemple « curl … :9222 … » est joué tel quel (faux curl, HOME
    temporaire) : le jeton est lu dans ~/.config/cdp-bridge/token et remis par
    le fichier d'en-têtes — jamais dans l'argv de curl, lisible dans ps."""
    home, value = _home_with_token(tmp_path)
    examples = [line.strip() for line in doc.read_text().splitlines()
                if line.strip().startswith("curl ") and ":9222" in line]
    assert len(examples) >= 2, "exemples curl disparus de la doc"
    for line in examples:
        argv, headers = _run_with_fake_curl(tmp_path, line, home)
        assert value not in "\n".join(argv), f"jeton dans l'argv de curl : {line}"
        assert headers == f"Authorization: Bearer {value}\n", line
        assert re.fullmatch(r"http://(localhost|127\.0\.0\.1):9222/(health|json)", argv[-1])


@pytest.mark.parametrize("path", [BRIDGE_DIR / "README.md", FW / "CHROME-BRIDGE.md",
                                  INSTALL_SH, FW / "chrome-bridge.py", FW / "crawl3.py"],
                         ids=lambda p: p.name)
def test_no_help_text_passes_the_token_as_a_curl_argument(path):
    """Statique : plus de « -H "Authorization: Bearer $TOKEN" » ni de variable
    $TOKEN dans les exemples et les messages d'aide."""
    text = path.read_text()
    assert not _TOKEN_AS_ARGUMENT.search(text), "jeton passé en argument de curl"
    assert not re.search(r"\$\{?TOKEN\b", text), "variable $TOKEN dans un exemple"
