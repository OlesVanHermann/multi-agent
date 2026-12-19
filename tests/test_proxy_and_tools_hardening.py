"""
Proxy :80 et outils opérateur — durcissement (audit 2026-12-05).

  S2/S6  scripts/proxy.sh           en-têtes d'adresse falsifiables, python
                                    root depuis un répertoire inscriptible,
                                    « sudo kill » d'un PID non vérifié
  S12    scripts/status.sh          identifiants par défaut acceptés = « OK » ;
                                    comptes encore ouverts sur Keycloak
  S16    scripts/debug-color.py     argument interpolé dans un script bash
  S10    scripts/clean_up_removed.py  --hours 0 vidait removed/

Rien ne touche la machine : ports éphémères sur 127.0.0.1, copies des scripts
sous tmp_path, faux sudo / curl / tmux en tête de PATH. Jamais le port 80, le
backend réel, Redis, Keycloak, ni le vrai removed/. Quand le vrai curl ou le
vrai default_credentials.py servent (requête réellement émise, contrat de la
ligne de commande), ils parlent à un faux relais ou à un faux Keycloak de ce
fichier, et StatusSandbox.run refuse toute autre adresse.

MA_HARDENING_SCRIPTS=<répertoire> rejoue la suite sur d'autres versions des
quatre scripts — celles d'avant correction, par exemple, où elle doit échouer.
"""
import asyncio
import hashlib
import http.client
import importlib.util
import itertools
import json
import os
import re
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
import types
import uuid
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = Path(os.environ.get("MA_HARDENING_SCRIPTS") or REPO / "scripts")
PROXY_SH = SCRIPTS / "proxy.sh"
STATUS_SH = SCRIPTS / "status.sh"
DEBUG_COLOR = SCRIPTS / "debug-color.py"
CLEAN_UP = SCRIPTS / "clean_up_removed.py"
PYTHON = sys.executable

needs_proc = pytest.mark.skipif(not Path("/proc/self/cmdline").exists(),
                                reason="/proc/<pid>/cmdline requis (Linux)")


# ── Outils communs ─────────────────────────────────────────────────────────

_module_ids = itertools.count()


def load_module(path, prefix):
    """Importe un fichier Python sous un nom de module unique, sans écrire de
    __pycache__ à côté des scripts du dépôt."""
    spec = importlib.util.spec_from_file_location(f"{prefix}_{next(_module_ids)}", path)
    module = importlib.util.module_from_spec(spec)
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous
    return module


def write_exe(path, text):
    path.write_text(text)
    path.chmod(0o755)
    return path


def wait_until(predicate, timeout=6.0, step=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(step)
    return predicate()


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def token():
    return uuid.uuid4().hex[:12].encode()


def cmdline(pid):
    return Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")


# ── Le script Python embarqué dans proxy.sh ────────────────────────────────

def proxy_source():
    """Le texte entre « << 'PYEOF' » et « PYEOF » : ce que bash écrit dans
    logs/000/.proxy.XXXXXX.py (délimiteur quoté : aucune expansion)."""
    text = PROXY_SH.read_text(encoding="utf-8")
    opening = "<< 'PYEOF'\n"
    assert text.count(opening) == 1 and text.count("\nPYEOF\n") == 1
    start = text.index(opening) + len(opening)
    return text[start:text.index("\nPYEOF\n", start)] + "\n"


def wait_listening(port, proc, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise AssertionError(f"le serveur s'est arrêté (code {proc.returncode})")
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.5).close()
            return
        except OSError:
            time.sleep(0.05)
    raise AssertionError(f"rien n'écoute sur 127.0.0.1:{port}")


def second_loopback_address():
    """127.0.0.2 comme adresse SOURCE d'un client, si ce système le permet
    (Linux : tout 127.0.0.0/8 est local). Sert à vérifier que l'adresse
    annoncée au backend est celle du pair, pas une constante."""
    probe = socket.socket()
    try:
        probe.bind(("127.0.0.2", 0))
        return "127.0.0.2"
    except OSError:
        return None
    finally:
        probe.close()


def start_proxy(base, backend_port, *, script=None, isolated=True, env=None, wait=True):
    """Lance le script embarqué comme le fait proxy.sh, sur un port éphémère
    de 127.0.0.1. Retourne (process, port, journal)."""
    log_dir = base / "logs" / "000"
    log_dir.mkdir(parents=True, exist_ok=True)
    if script is None:
        script = log_dir / ".proxy.e2e001.py"
    if not Path(script).exists():
        Path(script).write_text(proxy_source(), encoding="utf-8")
    port = free_port()
    log_path = base / f"proxy-{port}.log"
    argv = [PYTHON] + (["-I"] if isolated else []) + [
        str(script), "127.0.0.1", str(backend_port), "127.0.0.1", str(port)]
    with open(log_path, "ab") as log:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=log,
                                stderr=subprocess.STDOUT, cwd=str(base),
                                env=env if env is not None else dict(os.environ))
    if wait:
        try:
            wait_listening(port, proc)
        except BaseException:
            stop_process(proc)
            raise
    return proc, port, log_path


def stop_process(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


@pytest.fixture
def spawn():
    """Process enfants jetables, tués en fin de test quoi qu'il arrive."""
    procs = []

    def start(argv, **kwargs):
        kwargs.setdefault("stdin", subprocess.DEVNULL)
        kwargs.setdefault("stdout", subprocess.DEVNULL)
        kwargs.setdefault("stderr", subprocess.DEVNULL)
        proc = subprocess.Popen(argv, **kwargs)
        procs.append(proc)
        return proc

    yield start
    for proc in procs:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)


class Recorded:
    """Une connexion reçue par le backend factice."""

    def __init__(self):
        self.data = bytearray()
        self.done = threading.Event()   # traitement terminé côté backend
        self.eof = False                # le proxy a fermé la connexion


class FakeBackend:
    """Backend factice : enregistre les octets BRUTS reçus, par connexion.

    Le comportement dépend du chemin demandé :
      /ws-ok…      101 puis écho (« echo: » + octets reçus)
      /ws-denied…  403 et connexion gardée ouverte (keep-alive)
      /early…      413 immédiat, sans lire le corps
      /silent…     ne répond jamais
      autre        lit Content-Length octets, répond 200 (sha256 du corps),
                   puis continue d'enregistrer jusqu'à la fermeture

    Avec json_reply=(b"403 Forbidden", b'{…}'), il répond cela à toute requête
    (faux relais /auth du dashboard, faux Keycloak).
    """

    def __init__(self, json_reply=None):
        self.json_reply = json_reply
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.listener.settimeout(0.2)
        self.port = self.listener.getsockname()[1]
        self.records = []
        self.lock = threading.Lock()
        self.stopped = False
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self):
        self.stopped = True
        self.listener.close()

    def _accept(self):
        while not self.stopped:
            try:
                conn, _ = self.listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            record = Recorded()
            with self.lock:
                self.records.append(record)
            threading.Thread(target=self._serve, args=(conn, record), daemon=True).start()

    def _serve(self, conn, record):
        buf = bytearray()

        def more():
            data = conn.recv(65536)
            if data:
                buf.extend(data)
                with self.lock:
                    record.data.extend(data)
            return data

        def drain(seconds):
            conn.settimeout(seconds)
            try:
                while more():
                    pass
                record.eof = True
            except OSError:
                pass

        try:
            conn.settimeout(10)
            while b"\r\n\r\n" not in buf:
                if not more():
                    record.eof = True
                    return
            head = bytes(buf).partition(b"\r\n\r\n")[0]
            lines = head.split(b"\r\n")
            parts = lines[0].split(b" ")
            target = parts[1] if len(parts) == 3 else b""
            headers = {}
            for line in lines[1:]:
                name, _, value = line.partition(b":")
                headers[name.strip().lower()] = value.strip()
            try:
                length = int(headers.get(b"content-length", b"0"))
            except ValueError:
                length = 0
            head_len = len(head) + 4

            if self.json_reply is not None:
                while len(buf) - head_len < length:
                    if not more():
                        record.eof = True
                        return
                status, payload = self.json_reply
                conn.sendall(b"HTTP/1.1 " + status + b"\r\nContent-Type: application/json\r\n"
                             b"Content-Length: %d\r\nConnection: close\r\n\r\n" % len(payload)
                             + payload)
                conn.shutdown(socket.SHUT_WR)
                drain(3)
                return
            if target.startswith(b"/ws-ok"):
                conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                             b"Connection: Upgrade\r\n\r\nhello-from-backend")
                if len(buf) > head_len:
                    conn.sendall(b"echo:" + bytes(buf[head_len:]))
                while True:
                    data = more()
                    if not data:
                        record.eof = True
                        return
                    conn.sendall(b"echo:" + data)
            if target.startswith(b"/ws-denied"):
                conn.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Type: text/plain\r\n"
                             b"Content-Length: 6\r\n\r\ndenied")
                drain(3)
                return
            if target.startswith(b"/early"):
                conn.sendall(b"HTTP/1.1 413 Payload Too Large\r\nContent-Length: 9\r\n"
                             b"Connection: close\r\n\r\ntoo large")
                conn.shutdown(socket.SHUT_WR)
                drain(3)
                return
            if target.startswith(b"/silent"):
                drain(8)
                return
            if headers.get(b"expect", b"").lower() == b"100-continue":
                conn.sendall(b"HTTP/1.1 100 Continue\r\n\r\n")
            while len(buf) - head_len < length:
                if not more():
                    record.eof = True
                    return
            body = bytes(buf[head_len:head_len + length])
            payload = b"sha256=%s len=%d" % (hashlib.sha256(body).hexdigest().encode(), len(body))
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n"
                         b"Content-Length: %d\r\nConnection: close\r\n\r\n" % len(payload)
                         + payload)
            conn.shutdown(socket.SHUT_WR)
            drain(3)
        except OSError:
            pass
        finally:
            conn.close()
            record.done.set()

    def total(self):
        """(connexions reçues, octets reçus) depuis le début."""
        with self.lock:
            return len(self.records), sum(len(r.data) for r in self.records)

    def matching(self, marker):
        with self.lock:
            return [r for r in self.records if marker in r.data]

    def finished(self, marker, timeout=8.0):
        """Octets de l'UNIQUE connexion contenant `marker`, une fois terminée."""
        def ready():
            found = self.matching(marker)
            return found if found and all(r.done.is_set() for r in found) else None

        found = wait_until(ready, timeout)
        assert found, f"aucune connexion backend terminée ne contient {marker!r}"
        assert len(found) == 1, f"{len(found)} connexions backend contiennent {marker!r}"
        with self.lock:
            return bytes(found[0].data)


@pytest.fixture(scope="module")
def backend():
    server = FakeBackend()
    yield server
    server.close()


@pytest.fixture(scope="module")
def proxy(tmp_path_factory, backend):
    base = tmp_path_factory.mktemp("proxy-e2e")
    proc, port, log_path = start_proxy(base, backend.port)
    yield types.SimpleNamespace(proc=proc, port=port, log=log_path)
    stop_process(proc)


@pytest.fixture
def proxy_mod(tmp_path):
    """Le script embarqué importé dans ce process (fonctions testées une à une)."""
    source = proxy_source()
    assert '__name__ == "__main__"' in source, \
        "le script embarqué doit être importable sans démarrer le serveur"
    path = tmp_path / "proxy_embedded.py"
    path.write_text(source, encoding="utf-8")
    return load_module(path, "ma_proxy_embedded")


# ── Client brut ────────────────────────────────────────────────────────────

def build(method, target, headers=(), body=b"", version=b"HTTP/1.1", host=b"dash.example:8080"):
    lines = [method + b" " + target + b" " + version]
    if host is not None:
        lines.append(b"Host: " + host)
    lines += list(headers)
    return b"\r\n".join(lines) + b"\r\n\r\n" + body


def raw(*lines, body=b""):
    return b"\r\n".join(lines) + b"\r\n\r\n" + body


class Wire:
    """Lecture tamponnée d'un socket client."""

    def __init__(self, sock):
        self.sock = sock
        self.buf = bytearray()

    def _more(self):
        try:
            data = self.sock.recv(65536)
        except ConnectionResetError:
            data = b""
        self.buf += data
        return data

    def until(self, sep):
        while sep not in self.buf:
            if not self._more():
                raise AssertionError(f"fermé avant {sep!r} : {bytes(self.buf)!r}")
        end = self.buf.index(sep) + len(sep)
        out = bytes(self.buf[:end])
        del self.buf[:end]
        return out

    def exactly(self, count):
        while len(self.buf) < count:
            if not self._more():
                raise AssertionError(f"fermé après {bytes(self.buf)!r}")
        out = bytes(self.buf[:count])
        del self.buf[:count]
        return out

    def rest(self):
        while self._more():
            pass
        out = bytes(self.buf)
        self.buf.clear()
        return out


def exchange(port, payload, timeout=15.0):
    """Envoie `payload`, lit jusqu'à la fermeture par le proxy. Un délai
    dépassé (le proxy ne ferme pas) fait échouer le test ; un RST apparaît
    dans la réponse."""
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
        try:
            sock.sendall(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass
        out = bytearray()
        while True:
            try:
                data = sock.recv(65536)
            except ConnectionResetError:
                out += b"<<RESET>>"
                break
            if not data:
                break
            out += data
        return bytes(out)


def status_line(response):
    return response.split(b"\r\n", 1)[0].decode("latin-1")


def recorded_request(recorded):
    """(ligne de requête, [(nom en minuscules, valeur)], octets après l'en-tête)."""
    head, _, tail = recorded.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    headers = []
    for line in lines[1:]:
        name, _, value = line.partition(b":")
        headers.append((name.strip().lower(), value.strip()))
    return lines[0], headers, tail


def values(headers, name):
    return [value for key, value in headers if key == name]


SPOOFED = [
    b"X-Real-IP: 6.6.6.1",
    b"x-real-ip: 6.6.6.2",
    b"X-REAL-IP: 6.6.6.3",
    b"X-Forwarded-For: 6.6.6.4, 10.9.8.7",
    b"X-Forwarded-Proto: https",
    b"X-Forwarded-Host: evil.example",
    b"X-Forwarded-Port: 443",
    b"X-Forwarded-Server: evil.example",
    b"X-Forwarded-Prefix: /evil",
    b"X-Forwarded-Ssl: on",
    b"Forwarded: for=6.6.6.5;proto=https;host=evil.example",
    b"X-Client-IP: 6.6.6.6",
    b"True-Client-IP: 6.6.6.7",
    b"CF-Connecting-IP: 6.6.6.8",
    b"X_Real_IP: 6.6.6.9",
    b"X_Forwarded_For: 6.6.6.10",
    b"X_Forwarded_Proto: https",
]

# Nonce d'exemple de la RFC 6455. Tenu hors de la ligne d'en-tête : collé à
# « Sec-WebSocket-Key: », gitleaks (CI, security.yml) le prend pour une clé.
WS_NONCE = b"dGhlIHNhbXBsZSBub25jZQ=="

WS_HANDSHAKE = [
    b"Upgrade: websocket",
    b"Connection: keep-alive, Upgrade",
    b"Sec-WebSocket-Key: " + WS_NONCE,
    b"Sec-WebSocket-Version: 13",
    b"Origin: http://dash.example:8080",
]

# Requêtes refusées : nom → (statut attendu, octets envoyés).
REJECTED = {
    "transfer-encoding-chunked": (400, raw(
        b"POST /r HTTP/1.1", b"Host: x", b"Transfer-Encoding: chunked", body=b"0\r\n\r\n")),
    "transfer-encoding-with-content-length": (400, raw(
        b"POST /r HTTP/1.1", b"Host: x", b"Content-Length: 5", b"Transfer-Encoding: chunked",
        body=b"0\r\n\r\n")),
    "transfer-encoding-identity": (400, raw(
        b"POST /r HTTP/1.1", b"Host: x", b"Transfer-Encoding: identity")),
    "transfer-encoding-mixed-case": (400, raw(
        b"POST /r HTTP/1.1", b"Host: x", b"tRaNsFeR-eNcOdInG: chunked", body=b"0\r\n\r\n")),
    "transfer_encoding-underscore": (400, raw(
        b"POST /r HTTP/1.1", b"Host: x", b"Transfer_Encoding: chunked", body=b"0\r\n\r\n")),
    "content-length-twice-same": (400, raw(
        b"POST /r HTTP/1.1", b"Host: x", b"Content-Length: 3", b"Content-Length: 3", body=b"abc")),
    "content-length-twice-different": (400, raw(
        b"POST /r HTTP/1.1", b"Host: x", b"Content-Length: 3", b"content-length: 30", body=b"abc")),
    "content-length-list": (400, raw(
        b"POST /r HTTP/1.1", b"Host: x", b"Content-Length: 3, 3", body=b"abc")),
    "content-length-plus-sign": (400, raw(
        b"POST /r HTTP/1.1", b"Host: x", b"Content-Length: +3", body=b"abc")),
    "content-length-negative": (400, raw(
        b"POST /r HTTP/1.1", b"Host: x", b"Content-Length: -1")),
    "content-length-hexadecimal": (400, raw(
        b"POST /r HTTP/1.1", b"Host: x", b"Content-Length: 0x3", body=b"abc")),
    "content-length-underscore-digits": (400, raw(
        b"POST /r HTTP/1.1", b"Host: x", b"Content-Length: 1_0", body=b"0123456789")),
    "content-length-inner-space": (400, raw(
        b"POST /r HTTP/1.1", b"Host: x", b"Content-Length: 1 0", body=b"0123456789")),
    "content-length-empty": (400, raw(
        b"POST /r HTTP/1.1", b"Host: x", b"Content-Length:")),
    "content-length-unicode-digit": (400, raw(
        b"POST /r HTTP/1.1", b"Host: x", "Content-Length: ３".encode("utf-8"), body=b"abc")),
    "content-length-thirty-digits": (400, raw(
        b"POST /r HTTP/1.1", b"Host: x", b"Content-Length: " + b"9" * 30)),
    "content_length-underscore-name": (400, raw(
        b"POST /r HTTP/1.1", b"Host: x", b"Content_Length: 3", body=b"abc")),
    "obs-fold-space": (400, raw(
        b"GET /r HTTP/1.1", b"Host: x", b"X-A: 1", b" continued")),
    "obs-fold-tab": (400, raw(
        b"GET /r HTTP/1.1", b"Host: x", b"X-A: 1", b"\tcontinued")),
    "obs-fold-first-header": (400, raw(
        b"GET /r HTTP/1.1", b" Host: x")),
    "bare-lf-everywhere": (400, b"GET /r HTTP/1.1\nHost: x\n\n"),
    "bare-lf-one-line": (400, b"GET /r HTTP/1.1\r\nHost: x\nX-A: 1\r\n\r\n"),
    "bare-lf-request-line": (400, b"GET /r HTTP/1.1\nHost: x\r\n\r\n"),
    "bare-cr": (400, b"GET /r HTTP/1.1\r\nHost: x\r\nX-A: 1\rX-B: 2\r\n\r\n"),
    "space-before-colon": (400, raw(
        b"GET /r HTTP/1.1", b"Host: x", b"X-Real-IP : 6.6.6.6")),
    "tab-before-colon": (400, raw(
        b"GET /r HTTP/1.1", b"Host: x", b"X-Real-IP\t: 6.6.6.6")),
    "space-inside-header-name": (400, raw(
        b"GET /r HTTP/1.1", b"Host: x", b"X Real IP: 6.6.6.6")),
    "header-name-with-parenthesis": (400, raw(
        b"GET /r HTTP/1.1", b"Host: x", b"X(Real): 1")),
    "header-name-non-ascii": (400, raw(
        b"GET /r HTTP/1.1", b"Host: x", "X-Réal: 1".encode("utf-8"))),
    "header-without-colon": (400, raw(
        b"GET /r HTTP/1.1", b"Host: x", b"NoColonHere")),
    "empty-header-name": (400, raw(
        b"GET /r HTTP/1.1", b"Host: x", b": value")),
    "nul-in-header-value": (400, raw(
        b"GET /r HTTP/1.1", b"Host: x", b"X-A: a\x00b")),
    "nul-in-header-name": (400, raw(
        b"GET /r HTTP/1.1", b"Host: x", b"X-\x00A: 1")),
    "nul-in-request-line": (400, raw(
        b"GET /r\x00 HTTP/1.1", b"Host: x")),
    "control-char-in-header-value": (400, raw(
        b"GET /r HTTP/1.1", b"Host: x", b"X-A: a\x0bb")),
    "request-line-without-version": (400, raw(b"GET /r", b"Host: x")),
    "request-line-double-space": (400, raw(b"GET  /r HTTP/1.1", b"Host: x")),
    "request-line-tab": (400, raw(b"GET\t/r HTTP/1.1", b"Host: x")),
    "request-line-http2": (400, raw(b"GET /r HTTP/2.0", b"Host: x")),
    "request-line-lowercase-version": (400, raw(b"GET /r http/1.1", b"Host: x")),
    "request-line-trailing-space": (400, raw(b"GET /r HTTP/1.1 ", b"Host: x")),
    "request-line-del-in-target": (400, raw(b"GET /r\x7f HTTP/1.1", b"Host: x")),
    "request-line-bad-method": (400, raw(b"G(ET /r HTTP/1.1", b"Host: x")),
    "empty-line-before-request": (400, b"\r\nGET /r HTTP/1.1\r\nHost: x\r\n\r\n"),
    "http11-without-host": (400, raw(b"GET /r HTTP/1.1", b"X-A: 1")),
    "host-twice": (400, raw(b"GET /r HTTP/1.1", b"Host: a.example", b"Host: b.example")),
    "head-70k-single-header": (431, raw(
        b"GET /r HTTP/1.1", b"Host: x", b"X-Pad: " + b"a" * 70000)),
    "head-70k-many-headers": (431, raw(
        b"GET /r HTTP/1.1", b"Host: x", *[b"X-N%d: v" % i for i in range(7000)])),
    "head-70k-never-terminated": (431, b"GET /r HTTP/1.1\r\nHost: x\r\nX-Pad: " + b"a" * 70000),
}


# ═══════════════════════════════════════════════════════════════════════════
# proxy.sh — le proxy vu du réseau (script embarqué lancé avec « python3 -I »)
# ═══════════════════════════════════════════════════════════════════════════

class TestProxyAddressHeaders:
    """S2 : le backend ne voit que les en-têtes d'adresse écrits par le proxy."""

    def test_spoofed_address_headers_never_reach_the_backend(self, proxy, backend):
        marker = token()
        request = build(b"GET", b"/api/spoof-" + marker, SPOOFED + [
            b"Cookie: session=abc", b"Authorization: Bearer t0ken", b"X-Keep-Me: yes"])
        response = exchange(proxy.port, request)
        assert status_line(response) == "HTTP/1.1 200 OK"

        recorded = backend.finished(marker)
        _, headers, _ = recorded_request(recorded)
        lowered = recorded.lower()
        for needle in (b"6.6.6.", b"10.9.8.7", b"evil", b"https"):
            assert needle not in lowered, f"{needle!r} transmis au backend"
        assert values(headers, b"x-real-ip") == [b"127.0.0.1"]
        assert values(headers, b"x-forwarded-for") == [b"127.0.0.1"]
        assert values(headers, b"x-forwarded-proto") == [b"http"]
        canonical = [name.replace(b"_", b"-") for name, _ in headers]
        assert sorted(n for n in canonical if n.startswith(b"x-forwarded")) == [
            b"x-forwarded-for", b"x-forwarded-proto"]
        for name in (b"forwarded", b"x-client-ip", b"true-client-ip", b"cf-connecting-ip"):
            assert name not in canonical
        # Ce qui n'est pas un en-tête d'adresse passe intact.
        assert values(headers, b"cookie") == [b"session=abc"]
        assert values(headers, b"authorization") == [b"Bearer t0ken"]
        assert values(headers, b"x-keep-me") == [b"yes"]

    def test_request_line_and_host_are_forwarded_untouched(self, proxy, backend):
        marker = token()
        target = b"/api/x/..%2f./a//b;c?q=a%20b&u=%C3%A9&ticket=T-" + marker
        request = build(b"GET", target, [b"X-MiXeD-Case: Value With  Spaces"])
        assert status_line(exchange(proxy.port, request)) == "HTTP/1.1 200 OK"

        recorded = backend.finished(marker)
        line, headers, tail = recorded_request(recorded)
        assert line == b"GET " + target + b" HTTP/1.1"
        assert values(headers, b"host") == [b"dash.example:8080"]
        assert b"\r\nHost: dash.example:8080\r\n" in recorded
        assert b"\r\nX-MiXeD-Case: Value With  Spaces\r\n" in recorded
        assert tail == b""

    def test_connection_is_forced_to_close_and_hop_headers_are_dropped(self, proxy, backend):
        marker = token()
        request = build(b"GET", b"/hop-" + marker, [
            b"Connection: keep-alive, X-Real-IP, Upgrade", b"Keep-Alive: timeout=5",
            b"Proxy-Connection: keep-alive", b"Upgrade: h2c",
            b"HTTP2-Settings: AAMAAABkAAQAAP__", b"TE: trailers"])
        assert status_line(exchange(proxy.port, request)) == "HTTP/1.1 200 OK"

        _, headers, _ = recorded_request(backend.finished(marker))
        assert values(headers, b"connection") == [b"close"]
        names = [name for name, _ in headers]
        for name in (b"keep-alive", b"proxy-connection", b"upgrade", b"te"):
            assert name not in names
        assert values(headers, b"x-real-ip") == [b"127.0.0.1"]

    def test_http10_request_without_host_is_served(self, proxy, backend):
        marker = token()
        request = build(b"GET", b"/old-" + marker, version=b"HTTP/1.0", host=None)
        assert status_line(exchange(proxy.port, request)) == "HTTP/1.1 200 OK"
        line, headers, _ = recorded_request(backend.finished(marker))
        assert line.endswith(b" HTTP/1.0")
        assert values(headers, b"connection") == [b"close"]

    def test_announced_address_is_the_tcp_peer_not_a_constant(self, proxy, backend):
        """Un client venu de 127.0.0.2 est annoncé sous 127.0.0.2, quoi qu'il
        écrive lui-même dans ces en-têtes."""
        source = second_loopback_address()
        if source is None:
            pytest.skip("adresse source 127.0.0.2 indisponible sur ce système")
        marker = token()
        request = build(b"GET", b"/peer-" + marker, [
            b"X-Real-IP: 127.0.0.1", b"X-Forwarded-For: 127.0.0.1"])
        with socket.create_connection(("127.0.0.1", proxy.port), timeout=10,
                                      source_address=(source, 0)) as sock:
            sock.sendall(request)
            assert status_line(Wire(sock).rest()) == "HTTP/1.1 200 OK"
        _, headers, _ = recorded_request(backend.finished(marker))
        assert values(headers, b"x-real-ip") == [source.encode()]
        assert values(headers, b"x-forwarded-for") == [source.encode()]

    def test_proxy_reports_privileges_at_startup(self, proxy):
        log = proxy.log.read_text()
        assert "HTTP proxy listening on 127.0.0.1:%d" % proxy.port in log
        if os.geteuid() != 0:
            assert "privileges: not root, nothing to drop" in log
        else:
            assert "privileges: dropped root" in log


class TestProxyRejects:
    """Analyse stricte : statut d'erreur, fermeture, et RIEN vers le backend."""

    @pytest.mark.parametrize("name", sorted(REJECTED))
    def test_malformed_request_is_refused_before_the_backend(self, proxy, backend, name):
        expected, payload = REJECTED[name]
        before = backend.total()
        response = exchange(proxy.port, payload)
        assert status_line(response).startswith(f"HTTP/1.1 {expected} "), response[:200]
        assert b"\r\nConnection: close\r\n" in response
        assert b"<<RESET>>" not in response
        assert backend.total() == before, "le backend a reçu une connexion ou des octets"

    def test_connection_closed_inside_the_head_is_refused(self, proxy, backend):
        before = backend.total()
        with socket.create_connection(("127.0.0.1", proxy.port), timeout=10) as sock:
            sock.sendall(b"GET /r HTTP/1.1\r\nHost: x\r\nX-A: unfinished")
            sock.shutdown(socket.SHUT_WR)
            response = Wire(sock).rest()
        assert status_line(response).startswith("HTTP/1.1 400 ")
        assert backend.total() == before

    def test_silent_connection_costs_nothing_to_the_backend(self, proxy, backend):
        before = backend.total()
        socket.create_connection(("127.0.0.1", proxy.port), timeout=5).close()
        time.sleep(0.2)
        assert backend.total() == before

    def test_head_just_under_the_limit_is_served(self, proxy, backend):
        marker = token()
        request = build(b"GET", b"/wide-" + marker, [b"X-Pad: " + b"a" * 64000])
        assert len(request) < 65536
        assert status_line(exchange(proxy.port, request)) == "HTTP/1.1 200 OK"
        assert b"a" * 64000 in backend.finished(marker)

    def test_refusals_are_logged_without_request_content(self, proxy):
        marker = token()
        exchange(proxy.port, raw(b"GET /secret-" + marker + b"?ticket=T HTTP/1.1", b"Host: x",
                                 b"Cookie: session=" + marker, b"Transfer-Encoding: chunked"))
        log = wait_until(lambda: ("Transfer-Encoding is not accepted" in proxy.log.read_text()
                                  and proxy.log.read_text()))
        assert log and "127.0.0.1 refused: 400" in log
        assert marker.decode() not in log


class TestProxyFraming:
    """Une requête par connexion : corps exact, rien après."""

    def test_pipelined_second_request_is_not_forwarded(self, proxy, backend):
        first, second = token(), token()
        payload = (build(b"GET", b"/first-" + first)
                   + build(b"GET", b"/second-" + second, [b"X-Real-IP: 6.6.6.6"]))
        response = exchange(proxy.port, payload)     # un seul segment TCP
        assert response.count(b"HTTP/1.1 200 OK") == 1

        recorded = backend.finished(first)
        assert recorded.count(b"\r\n\r\n") == 1 and recorded.endswith(b"\r\n\r\n")
        assert second not in recorded and b"6.6.6.6" not in recorded
        time.sleep(0.3)
        assert backend.matching(second) == []

    def test_request_smuggled_after_the_body_is_not_forwarded(self, proxy, backend):
        first, second = token(), token()
        payload = (build(b"POST", b"/first-" + first, [b"Content-Length: 5"], b"hello")
                   + build(b"POST", b"/second-" + second, [b"X-Real-IP: 6.6.6.6"]))
        response = exchange(proxy.port, payload)
        assert response.count(b"HTTP/1.1 200 OK") == 1
        _, _, body = recorded_request(backend.finished(first))
        assert body == b"hello"
        time.sleep(0.3)
        assert backend.matching(second) == []

    def test_body_bytes_are_forwarded_exactly(self, proxy, backend):
        marker = token()
        # Corps binaire qui contient lui-même une fin d'en-tête et une requête.
        body = b"hello \x00\xff\r\n\r\nGET /inside HTTP/1.1\r\nX-Real-IP: 6.6.6.6\r\n\r\n"
        request = build(b"POST", b"/upload-" + marker,
                        [b"Content-Type: application/octet-stream",
                         b"Content-Length: 000%d" % len(body)], body) + b"TRAILING-GARBAGE"
        response = exchange(proxy.port, request)
        assert status_line(response) == "HTTP/1.1 200 OK"
        digest = hashlib.sha256(body).hexdigest().encode()
        assert b"sha256=" + digest + b" len=%d" % len(body) in response

        _, headers, received = recorded_request(backend.finished(marker))
        assert received == body
        assert values(headers, b"content-length") == [b"%d" % len(body)]

    def test_large_body_is_streamed_exactly(self, proxy, backend):
        marker = token()
        body = os.urandom(1_500_000)
        head = build(b"POST", b"/big-" + marker, [b"Content-Length: %d" % len(body)])
        with socket.create_connection(("127.0.0.1", proxy.port), timeout=20) as sock:
            sock.sendall(head + body[:1000])
            for start in range(1000, len(body), 250_000):
                sock.sendall(body[start:start + 250_000])
            sock.sendall(b"BEYOND-CONTENT-LENGTH")
            response = Wire(sock).rest()
        assert status_line(response) == "HTTP/1.1 200 OK"
        assert hashlib.sha256(body).hexdigest().encode() in response
        _, _, received = recorded_request(backend.finished(marker))
        assert len(received) == len(body) and received == body

    def test_interim_100_continue_arrives_before_the_body_is_sent(self, proxy, backend):
        marker = token()
        body = b"x" * 2048
        with socket.create_connection(("127.0.0.1", proxy.port), timeout=10) as sock:
            wire = Wire(sock)
            sock.sendall(build(b"POST", b"/expect-" + marker, [
                b"Content-Length: %d" % len(body), b"Expect: 100-continue"]))
            assert wire.until(b"\r\n\r\n") == b"HTTP/1.1 100 Continue\r\n\r\n"
            sock.sendall(body)
            response = wire.rest()
        assert status_line(response) == "HTTP/1.1 200 OK"
        _, _, received = recorded_request(backend.finished(marker))
        assert received == body

    def test_early_backend_answer_reaches_the_client(self, proxy, backend):
        marker = token()
        with socket.create_connection(("127.0.0.1", proxy.port), timeout=10) as sock:
            sock.sendall(build(b"POST", b"/early-" + marker, [b"Content-Length: 5000000"])
                         + b"a" * 4096)
            response = Wire(sock).rest()
        assert status_line(response) == "HTTP/1.1 413 Payload Too Large"
        assert response.endswith(b"too large")
        backend.finished(marker)

    def test_client_disconnect_closes_the_backend_connection(self, proxy, backend):
        marker = token()
        sock = socket.create_connection(("127.0.0.1", proxy.port), timeout=10)
        try:
            sock.sendall(build(b"GET", b"/silent-" + marker))
            assert wait_until(lambda: backend.matching(marker))
        finally:
            sock.close()
        record = backend.matching(marker)[0]
        assert record.done.wait(4), "connexion backend restée ouverte après le départ du client"
        assert record.eof


class TestProxyWebSocket:
    """Tunnel WebSocket — seulement après le 101 du backend."""

    def test_websocket_upgrade_is_tunnelled_both_ways(self, proxy, backend):
        marker = token()
        handshake = build(b"GET", b"/ws-ok/agent/" + marker + b"?ticket=T", WS_HANDSHAKE + [
            b"X-Real-IP: 6.6.6.6", b"X-Forwarded-Proto: https"])
        with socket.create_connection(("127.0.0.1", proxy.port), timeout=10) as sock:
            wire = Wire(sock)
            sock.sendall(handshake)
            answer = wire.until(b"\r\n\r\n")
            assert answer.startswith(b"HTTP/1.1 101 Switching Protocols\r\n")
            assert wire.exactly(18) == b"hello-from-backend"      # backend → client
            sock.sendall(b"frame-one")                            # client → backend
            assert wire.exactly(14) == b"echo:frame-one"
            sock.sendall(b"\x81\x05hello")
            assert wire.exactly(12) == b"echo:\x81\x05hello"

        recorded = backend.finished(marker)
        _, headers, tail = recorded_request(recorded)
        assert values(headers, b"upgrade") == [b"websocket"]
        assert [v.lower() for v in values(headers, b"connection")] == [b"upgrade"]
        assert values(headers, b"sec-websocket-key") == [WS_NONCE]
        assert values(headers, b"sec-websocket-version") == [b"13"]
        assert values(headers, b"origin") == [b"http://dash.example:8080"]
        assert values(headers, b"host") == [b"dash.example:8080"]
        assert values(headers, b"x-real-ip") == [b"127.0.0.1"]
        assert values(headers, b"x-forwarded-proto") == [b"http"]
        assert b"6.6.6.6" not in recorded and b"https" not in recorded
        assert tail == b"frame-one\x81\x05hello"

    def test_data_sent_with_the_handshake_is_delivered_once_upgraded(self, proxy, backend):
        """Les octets reçus avec la demande d'upgrade ne sont pas perdus quand
        le backend accepte. Qu'ils ne partent PAS quand il refuse :
        test_refused_upgrade_never_becomes_a_tunnel[same-segment]."""
        marker = token()
        with socket.create_connection(("127.0.0.1", proxy.port), timeout=10) as sock:
            wire = Wire(sock)
            sock.sendall(build(b"GET", b"/ws-ok/" + marker, WS_HANDSHAKE) + b"early-frame")
            wire.until(b"hello-from-backend")
            assert wire.exactly(16) == b"echo:early-frame"
        _, _, tail = recorded_request(backend.finished(marker))
        assert tail == b"early-frame"

    @pytest.mark.parametrize("when", ["same-segment", "after-the-answer"])
    def test_refused_upgrade_never_becomes_a_tunnel(self, proxy, backend, when):
        """Le backend répond 403 et GARDE la connexion : sans contrôle du 101,
        la requête suivante lui arriverait telle quelle, X-Real-IP compris."""
        marker, smuggled = token(), token()
        handshake = build(b"GET", b"/ws-denied/" + marker, WS_HANDSHAKE)
        second = build(b"POST", b"/smuggled-" + smuggled, [b"X-Real-IP: 6.6.6.6"])
        with socket.create_connection(("127.0.0.1", proxy.port), timeout=10) as sock:
            wire = Wire(sock)
            sock.sendall(handshake + (second if when == "same-segment" else b""))
            assert wire.until(b"\r\n\r\n").startswith(b"HTTP/1.1 403 Forbidden\r\n")
            assert wire.exactly(6) == b"denied"
            if when == "after-the-answer":
                sock.sendall(second)
            time.sleep(0.5)

        recorded = backend.finished(marker)
        assert recorded.count(b"\r\n\r\n") == 1 and recorded.endswith(b"\r\n\r\n")
        assert smuggled not in recorded and b"6.6.6.6" not in recorded
        assert backend.matching(smuggled) == []

    def test_upgrade_headers_on_a_request_with_a_body_are_dropped(self, proxy, backend):
        marker = token()
        request = build(b"POST", b"/plain-" + marker, WS_HANDSHAKE + [b"Content-Length: 2"], b"hi")
        assert status_line(exchange(proxy.port, request)) == "HTTP/1.1 200 OK"
        _, headers, body = recorded_request(backend.finished(marker))
        assert values(headers, b"connection") == [b"close"]
        assert values(headers, b"upgrade") == []
        assert body == b"hi"


class TestProxyProcess:
    """S6 : « python3 -I », arrêt propre."""

    def test_isolated_mode_ignores_modules_planted_beside_the_script(self, tmp_path, spawn):
        """Le script vit dans logs/000, inscriptible par l'utilisateur : sans
        -I, un asyncio.py posé à côté est importé par le python lancé sous sudo."""
        base = tmp_path / "run"
        log_dir = base / "logs" / "000"
        elsewhere = tmp_path / "pythonpath"
        for directory, name in ((log_dir, "beside"), (elsewhere, "pythonpath")):
            directory.mkdir(parents=True)
            (directory / "asyncio.py").write_text(
                "import pathlib\n"
                f"pathlib.Path({str(tmp_path / ('planted-' + name))!r}).write_text('imported')\n"
                "raise SystemExit(97)\n")
        script = log_dir / ".proxy.plant1.py"
        script.write_text(proxy_source(), encoding="utf-8")
        env = dict(os.environ, PYTHONPATH=str(elsewhere))
        common = [str(script), "127.0.0.1", str(free_port()), "127.0.0.1"]

        # Témoin : sans -I, le module déposé est bien importé (le défaut d'origine).
        witness = subprocess.run([PYTHON] + common + [str(free_port())], env=env,
                                 cwd=str(log_dir), capture_output=True, timeout=30,
                                 stdin=subprocess.DEVNULL)
        assert witness.returncode == 97
        assert (tmp_path / "planted-beside").exists()
        (tmp_path / "planted-beside").rename(tmp_path / "witness-ran")

        port = free_port()
        proc = spawn([PYTHON, "-I"] + common + [str(port)], env=env, cwd=str(log_dir))
        wait_listening(port, proc)
        assert not (tmp_path / "planted-beside").exists()
        assert not (tmp_path / "planted-pythonpath").exists()

    def test_sigterm_stops_the_proxy_even_with_an_open_tunnel(self, tmp_path, backend, spawn):
        proc, port, _ = start_proxy(tmp_path, backend.port)
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
                wire = Wire(sock)
                sock.sendall(build(b"GET", b"/ws-ok/" + token(), WS_HANDSHAKE))
                wire.until(b"hello-from-backend")
                proc.send_signal(signal.SIGTERM)
                assert proc.wait(timeout=10) == 0
                assert wire.rest() == b""
        finally:
            stop_process(proc)

    def test_wrong_arguments_are_a_usage_error(self, tmp_path):
        script = tmp_path / ".proxy.usage1.py"
        script.write_text(proxy_source(), encoding="utf-8")
        result = subprocess.run([PYTHON, "-I", str(script), "127.0.0.1"], capture_output=True,
                                text=True, timeout=30, stdin=subprocess.DEVNULL)
        assert result.returncode == 2
        assert "BACKEND_HOST BACKEND_PORT LISTEN_HOST LISTEN_PORT" in result.stderr


def status_proxy_log_error_count(log_path):
    """Nombre de lignes de ce journal que « status.sh all » compterait comme
    erreurs. L'expression grep est LUE dans status.sh (section « Proxy log »),
    pas recopiée : les deux scripts ne peuvent pas diverger sans que ce test
    le voie."""
    text = STATUS_SH.read_text(encoding="utf-8")
    found = re.search(r'PROXY_ERRORS=\$\((grep [^\n]*?) "\$PROXY_LOG"', text)
    assert found, "section « Proxy log » de status.sh introuvable"
    result = subprocess.run(["bash", "-c", found.group(1) + ' "$1"', "count", str(log_path)],
                            capture_output=True, text=True, timeout=30,
                            stdin=subprocess.DEVNULL)
    return int(result.stdout.strip())


class TestProxyLogAndStatus:
    """Le journal du proxy est lu par « status.sh all », qui y compte les
    lignes d'erreur. Sur un port exposé, requêtes mal formées et connexions
    coupées sont le bruit ordinaire : elles ne doivent pas faire d'un proxy
    sain un proxy « en erreur ». Un backend qui ne répond pas, si."""

    def test_routine_client_noise_is_not_an_error_for_status(self, tmp_path, backend):
        proc, port, log_path = start_proxy(tmp_path, backend.port)
        try:
            assert status_line(exchange(port, build(b"GET", b"/ok-" + token()))) == "HTTP/1.1 200 OK"
            for name in ("transfer-encoding-chunked", "bare-lf-everywhere", "host-twice",
                         "head-70k-single-header", "nul-in-header-value"):
                exchange(port, REJECTED[name][1])
            # Client qui coupe net (RST) au milieu de son en-tête.
            sock = socket.create_connection(("127.0.0.1", port), timeout=5)
            sock.sendall(b"GET /reset HTTP/1.1\r\nHost: x\r\n")
            time.sleep(0.2)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            sock.close()
            # Client qui part pendant que le backend travaille.
            sock = socket.create_connection(("127.0.0.1", port), timeout=5)
            sock.sendall(build(b"GET", b"/silent-" + token()))
            time.sleep(0.2)
            sock.close()

            log = wait_until(lambda: ("connection lost (" in log_path.read_text()
                                      and log_path.read_text()))
            assert log, log_path.read_text()
            assert "127.0.0.1 refused: 400" in log and "127.0.0.1 refused: 431" in log
            assert "127.0.0.1 connection lost (ECONNRESET)" in log
            assert status_proxy_log_error_count(log_path) == 0, log
        finally:
            stop_process(proc)

    def test_unreachable_backend_is_an_error_for_status(self, tmp_path):
        proc, port, log_path = start_proxy(tmp_path, free_port())       # backend fermé
        try:
            response = exchange(port, build(b"GET", b"/down"))
            assert status_line(response) == "HTTP/1.1 502 Bad Gateway"
            log = wait_until(lambda: " 502 " in log_path.read_text() and log_path.read_text())
            assert log and "127.0.0.1 error: 502 backend unreachable (ECONNREFUSED)" in log
            assert status_proxy_log_error_count(log_path) == 1, log
        finally:
            stop_process(proc)


# ═══════════════════════════════════════════════════════════════════════════
# proxy.sh — devant le serveur réel du dashboard (uvicorn)
# ═══════════════════════════════════════════════════════════════════════════

# Application ASGI minimale : rend en JSON ce que le serveur a compris de la
# requête (adresse du client, schéma, en-têtes, empreinte du corps).
ASGI_ECHO_APP = '''\
import hashlib
import json


async def app(scope, receive, send):
    if scope["type"] == "lifespan":
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                await send({"type": "lifespan.shutdown.complete"})
                return
    seen = {
        "client": list(scope.get("client") or []),
        "scheme": scope.get("scheme"),
        "path": scope.get("path"),
        "query": scope.get("query_string", b"").decode("latin-1"),
        "headers": [[k.decode("latin-1"), v.decode("latin-1")] for k, v in scope["headers"]],
    }
    if scope["type"] == "websocket":
        await receive()
        await send({"type": "websocket.accept"})
        await send({"type": "websocket.send", "text": json.dumps(seen)})
        while True:
            message = await receive()
            if message["type"] == "websocket.disconnect":
                return
            await send({"type": "websocket.send", "text": "echo:" + (message.get("text") or "")})
    body = b""
    while True:
        message = await receive()
        body += message.get("body", b"")
        if not message.get("more_body"):
            break
    seen["body_sha256"] = hashlib.sha256(body).hexdigest()
    seen["body_len"] = len(body)
    payload = json.dumps(seen).encode()
    await send({"type": "http.response.start", "status": 200,
                "headers": [(b"content-type", b"application/json"),
                            (b"content-length", str(len(payload)).encode())]})
    await send({"type": "http.response.body", "body": payload})
'''


@pytest.fixture(scope="module")
def uvicorn_stack(tmp_path_factory):
    """uvicorn lancé comme le fait web.sh (mêmes options), sur un port
    éphémère, avec l'application d'écho ci-dessus ; le proxy devant."""
    pytest.importorskip("uvicorn")
    base = tmp_path_factory.mktemp("proxy-uvicorn")
    app_dir = base / "app"
    app_dir.mkdir()
    (app_dir / "echo_app.py").write_text(ASGI_ECHO_APP)
    backend_port = free_port()
    with open(base / "uvicorn.log", "ab") as log:
        server = subprocess.Popen(
            [PYTHON, "-m", "uvicorn", "echo_app:app", "--host", "127.0.0.1",
             "--port", str(backend_port), "--ws-ping-interval", "25", "--ws-ping-timeout", "90",
             "--log-level", "warning"],
            cwd=str(app_dir), stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
    proc = None
    try:
        wait_listening(backend_port, server, timeout=30)
        proc, port, log_path = start_proxy(base, backend_port)
        yield types.SimpleNamespace(port=port, log=log_path)
    finally:
        if proc is not None:
            stop_process(proc)
        stop_process(server)


def header_values(seen, name):
    return [value for key, value in seen["headers"] if key == name]


class TestProxyInFrontOfUvicorn:
    """Le backend factice enregistre des octets ; ici c'est le vrai serveur du
    dashboard qui lit ce que le proxy écrit. Garde-fou contre la régression la
    plus coûteuse de cette réécriture : un dashboard inutilisable derrière
    proxy.sh."""

    def test_uvicorn_sees_the_peer_address_and_none_of_the_client_claims(self, uvicorn_stack):
        source = second_loopback_address()
        expected = source or "127.0.0.1"
        conn = http.client.HTTPConnection("127.0.0.1", uvicorn_stack.port, timeout=15,
                                          source_address=(source, 0) if source else None)
        try:
            conn.request("GET", "/api/health?x=a%20b", headers={
                "X-Real-IP": "6.6.6.6", "X-Forwarded-For": "6.6.6.6",
                "X-Forwarded-Proto": "https", "X-Forwarded-Host": "evil.example",
                "Forwarded": "for=6.6.6.6;proto=https", "Cookie": "session=abc"})
            response = conn.getresponse()
            seen = json.loads(response.read())
        finally:
            conn.close()
        assert response.status == 200
        assert header_values(seen, "x-real-ip") == [expected]
        assert header_values(seen, "x-forwarded-for") == [expected]
        assert header_values(seen, "x-forwarded-proto") == ["http"]
        assert header_values(seen, "x-forwarded-host") == []
        assert header_values(seen, "forwarded") == []
        assert header_values(seen, "cookie") == ["session=abc"]
        # uvicorn croit ces en-têtes venant de 127.0.0.1 : voilà ce qu'il en tire.
        assert seen["client"][0] == expected and seen["scheme"] == "http"
        assert (seen["path"], seen["query"]) == ("/api/health", "x=a%20b")
        assert "6.6.6.6" not in json.dumps(seen) and "evil" not in json.dumps(seen)

    def test_keep_alive_client_gets_one_request_per_connection(self, uvicorn_stack):
        """Un client qui réutilise ses connexions (navigateur, http.client) lit
        « Connection: close » et en rouvre une : aucune requête perdue."""
        conn = http.client.HTTPConnection("127.0.0.1", uvicorn_stack.port, timeout=15)
        try:
            for index in range(3):
                body = os.urandom(3000 + index)
                conn.request("POST", f"/api/echo/{index}", body=body,
                             headers={"Content-Type": "application/octet-stream"})
                response = conn.getresponse()
                seen = json.loads(response.read())
                assert response.status == 200
                assert (response.getheader("connection") or "").lower() == "close"
                assert seen["path"] == f"/api/echo/{index}"
                assert (seen["body_len"], seen["body_sha256"]) == (
                    len(body), hashlib.sha256(body).hexdigest())
        finally:
            conn.close()

    def test_chunked_upload_is_refused(self, uvicorn_stack):
        """Changement visible : un corps « Transfer-Encoding: chunked » reçoit
        400 du proxy (le dashboard envoie toujours Content-Length)."""
        conn = http.client.HTTPConnection("127.0.0.1", uvicorn_stack.port, timeout=15)
        try:
            conn.request("POST", "/api/upload", body=iter([b"part-1", b"part-2"]))
            response = conn.getresponse()
            response.read()
        finally:
            conn.close()
        assert response.status == 400

    def test_websocket_session_through_the_proxy(self, uvicorn_stack):
        client = pytest.importorskip("websockets.sync.client")
        with client.connect(
                f"ws://127.0.0.1:{uvicorn_stack.port}/ws/agent/300?ticket=T-1",
                additional_headers={"X-Real-IP": "6.6.6.6", "X-Forwarded-Proto": "https"},
                proxy=None, open_timeout=15, close_timeout=5) as ws:
            seen = json.loads(ws.recv(timeout=15))
            for text in ("ping", "x" * 70000):
                ws.send(text)
                assert ws.recv(timeout=15) == "echo:" + text
        assert header_values(seen, "x-real-ip") == ["127.0.0.1"]
        assert header_values(seen, "x-forwarded-proto") == ["http"]
        assert seen["scheme"] == "ws"
        assert (seen["path"], seen["query"]) == ("/ws/agent/300", "ticket=T-1")
        assert "6.6.6.6" not in json.dumps(seen)


# ═══════════════════════════════════════════════════════════════════════════
# proxy.sh — fonctions du script embarqué, une à une
# ═══════════════════════════════════════════════════════════════════════════

def feed_head(mod, chunks, eof=True):
    """Passe `chunks` à read_head() un par un (frontières de segments TCP)."""
    async def scenario():
        reader = asyncio.StreamReader()
        task = asyncio.ensure_future(mod.read_head(reader))
        for chunk in chunks:
            reader.feed_data(chunk)
            for _ in range(3):
                await asyncio.sleep(0)
            if task.done():
                break
        if eof and not task.done():
            reader.feed_eof()
        return await asyncio.wait_for(task, 2)

    return asyncio.run(scenario())


def serve_once(mod, payload, read_timeout=10.0):
    """Sert UNE connexion avec handle() du script, dans ce process."""
    async def scenario():
        server = await asyncio.start_server(mod.handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(payload)
            await writer.drain()
            return await asyncio.wait_for(reader.read(-1), read_timeout)
        finally:
            writer.close()
            server.close()

    return asyncio.run(scenario())


class TestProxyParsing:
    PEER = "203.0.113.9"
    OURS = (b"X-Real-IP: 203.0.113.9\r\nX-Forwarded-For: 203.0.113.9\r\n"
            b"X-Forwarded-Proto: http\r\n")

    def test_minimal_request_is_rewritten_exactly(self, proxy_mod):
        head, length, upgrade = proxy_mod.parse_head(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n", self.PEER)
        assert head == b"GET / HTTP/1.1\r\nHost: x\r\n" + self.OURS + b"Connection: close\r\n\r\n"
        assert (length, upgrade) == (0, False)

    def test_content_length_is_canonical_and_values_are_trimmed(self, proxy_mod):
        head, length, upgrade = proxy_mod.parse_head(
            b"POST /p HTTP/1.1\r\nHost: x\r\nContent-Length: 0007\r\nX-A:\t  padded \t\r\n\r\n",
            self.PEER)
        assert head == (b"POST /p HTTP/1.1\r\nHost: x\r\nX-A: padded\r\nContent-Length: 7\r\n"
                        + self.OURS + b"Connection: close\r\n\r\n")
        assert (length, upgrade) == (7, False)

    @pytest.mark.parametrize("name", sorted(n for n in REJECTED if REJECTED[n][0] == 400))
    def test_parse_head_refuses(self, proxy_mod, name):
        payload = REJECTED[name][1]
        head = payload.partition(b"\r\n\r\n")[0] + b"\r\n\r\n" if b"\r\n\r\n" in payload else payload
        with pytest.raises(proxy_mod.Reject) as refused:
            proxy_mod.parse_head(head, self.PEER)
        assert refused.value.status == 400

    @pytest.mark.parametrize("request_head,expected", [
        (b"GET /ws HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n", True),
        (b"GET /ws HTTP/1.1\r\nHost: x\r\nUpgrade: WebSocket\r\nConnection: keep-alive, UPGRADE\r\n\r\n", True),
        (b"GET /ws HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nContent-Length: 0\r\n\r\n", True),
        (b"GET /ws HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: keep-alive\r\n\r\n", False),
        (b"GET /ws HTTP/1.1\r\nHost: x\r\nConnection: Upgrade\r\n\r\n", False),
        (b"GET /ws HTTP/1.1\r\nHost: x\r\nUpgrade: h2c\r\nConnection: Upgrade\r\n\r\n", False),
        (b"GET /ws HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nUpgrade: h2c\r\nConnection: Upgrade\r\n\r\n", False),
        (b"GET /ws HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nContent-Length: 4\r\n\r\n", False),
        (b"POST /ws HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n", False),
        (b"GET /ws HTTP/1.0\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n", False),
    ])
    def test_only_a_bodyless_http11_get_is_a_websocket_upgrade(self, proxy_mod, request_head, expected):
        head, _, upgrade = proxy_mod.parse_head(request_head, self.PEER)
        assert upgrade is expected
        if expected:
            assert head.endswith(self.OURS + b"Connection: Upgrade\r\nUpgrade: websocket\r\n\r\n")
        else:
            assert b"upgrade" not in head.lower()
            assert head.endswith(b"Connection: close\r\n\r\n")

    @pytest.mark.parametrize("peername,expected", [
        (("192.0.2.7", 4242), "192.0.2.7"),
        (("::ffff:192.0.2.7", 4242, 0, 0), "192.0.2.7"),
        (("2001:db8::1", 4242, 0, 0), "2001:db8::1"),
        (("fe80::1%eth0", 4242, 0, 3), "fe80::1"),
        (("bad\r\nX-Real-IP: 6.6.6.6", 1), "unknown"),
        (None, "unknown"),
    ])
    def test_peer_address_comes_from_the_socket(self, proxy_mod, peername, expected):
        writer = types.SimpleNamespace(get_extra_info=lambda key: peername)
        assert proxy_mod.peer_address(writer) == expected


class TestProxyHeadReader:
    REQUEST = b"GET /r HTTP/1.1\r\nHost: x\r\nX-A: 1\r\n\r\n"

    def test_head_split_at_every_byte_is_read_whole(self, proxy_mod):
        for cut in range(1, len(self.REQUEST)):
            head, rest = feed_head(proxy_mod, [self.REQUEST[:cut], self.REQUEST[cut:] + b"BODY"])
            assert (head, rest) == (self.REQUEST, b"BODY"), cut

    def test_one_byte_segments(self, proxy_mod):
        chunks = [self.REQUEST[i:i + 1] for i in range(len(self.REQUEST))]
        assert feed_head(proxy_mod, chunks) == (self.REQUEST, b"")

    @pytest.mark.parametrize("chunks", [
        [b"GET /r HTTP/1.1\nHost: x\n\n"],
        [b"GET /r HTTP/1.1\r\nHost: x\r\n", b"X-A: 1\nX-B: 2\r\n\r\n"],
        [b"GET /r HTTP/1.1\r\nHost: x\r", b"X-A: 1\r\n\r\n"],
        [b"GET /r HTTP/1.1\r\nHost: x\r\r\n\r\n"],
        [b"\nGET /r HTTP/1.1\r\nHost: x\r\n\r\n"],
    ])
    def test_bare_line_endings_are_refused_as_they_arrive(self, proxy_mod, chunks):
        """Sans attendre HEAD_TIMEOUT : eof=False, la connexion reste ouverte."""
        with pytest.raises(proxy_mod.Reject) as refused:
            feed_head(proxy_mod, chunks, eof=False)
        assert refused.value.status == 400

    def test_size_limit(self, proxy_mod):
        limit = proxy_mod.MAX_HEAD
        assert limit == 64 * 1024
        prefix = b"GET /r HTTP/1.1\r\nHost: x\r\nX-Pad: "
        fits = prefix + b"a" * (limit - len(prefix) - 4) + b"\r\n\r\n"
        assert len(fits) == limit
        assert feed_head(proxy_mod, [fits]) == (fits, b"")
        too_big = prefix + b"a" * (limit - len(prefix) - 3) + b"\r\n\r\n"
        for chunks in ([too_big], [too_big[:limit + 1]]):
            with pytest.raises(proxy_mod.Reject) as refused:
                feed_head(proxy_mod, chunks, eof=False)
            assert refused.value.status == 431

    def test_end_of_stream(self, proxy_mod):
        assert feed_head(proxy_mod, []) == (None, b"")
        with pytest.raises(proxy_mod.Reject) as refused:
            feed_head(proxy_mod, [b"GET /r HTTP/1.1\r\nHost: x\r\n"])
        assert refused.value.status == 400


class TestProxyTimeoutsAndBackendErrors:
    def test_limits_are_the_documented_ones(self, proxy_mod):
        assert proxy_mod.HEAD_TIMEOUT == 30.0
        assert proxy_mod.MAX_HEAD == 65536

    def test_unfinished_head_gets_408(self, proxy_mod):
        proxy_mod.HEAD_TIMEOUT = 0.3
        proxy_mod.BACKEND = ("127.0.0.1", free_port())
        started = time.monotonic()
        response = serve_once(proxy_mod, b"GET /slow HTTP/1.1\r\nHost: x\r\n")
        assert status_line(response) == "HTTP/1.1 408 Request Timeout"
        assert time.monotonic() - started < 5

    def test_connection_that_says_nothing_gets_408(self, proxy_mod):
        proxy_mod.HEAD_TIMEOUT = 0.3
        assert status_line(serve_once(proxy_mod, b"")) == "HTTP/1.1 408 Request Timeout"

    def test_unreachable_backend_gets_502(self, proxy_mod):
        proxy_mod.BACKEND = ("127.0.0.1", free_port())     # port fermé
        response = serve_once(proxy_mod, b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
        assert status_line(response) == "HTTP/1.1 502 Bad Gateway"


class FakeOs:
    """os factice : état uid/gid et journal des appels de changement d'identité."""

    def __init__(self, euid=0, environ=None, regain=False, setuid_error=None):
        self.uid = self.euid = euid
        self.gid = self.egid = 0 if euid == 0 else 1000
        self.environ = dict(environ or {})
        self.regain = regain
        self.setuid_error = setuid_error
        self.calls = []

    def geteuid(self):
        return self.euid

    def getuid(self):
        return self.uid

    def getgid(self):
        return self.gid

    def getegid(self):
        return self.egid

    def setgroups(self, groups):
        self.calls.append(("setgroups", list(groups)))

    def setgid(self, gid):
        self.calls.append(("setgid", gid))
        self.gid = self.egid = gid

    def setuid(self, uid):
        if self.setuid_error is not None:
            raise self.setuid_error
        if uid == 0 and self.euid != 0 and not self.regain:
            raise PermissionError(1, "Operation not permitted")
        self.calls.append(("setuid", uid))
        self.uid = self.euid = uid


class FakePwd:
    def __init__(self, nobody=(65534, 65534)):
        self.nobody = nobody

    def getpwnam(self, name):
        if name != "nobody" or self.nobody is None:
            raise KeyError(name)
        return types.SimpleNamespace(pw_uid=self.nobody[0], pw_gid=self.nobody[1])


class TestProxyPrivilegeDrop:
    """S6 : root ne sert qu'à ouvrir le port. Le vrai setuid demande root : il
    est vérifié ici sur un os factice (ordre des appels, cible, refus)."""

    def _drop(self, mod, monkeypatch, fake_os, fake_pwd=None):
        monkeypatch.setattr(mod, "os", fake_os)
        monkeypatch.setattr(mod, "pwd", fake_pwd if fake_pwd is not None else FakePwd())
        return mod.drop_privileges()

    def test_not_root_changes_nothing(self, proxy_mod, monkeypatch):
        fake = FakeOs(euid=1000, environ={"SUDO_UID": "1234", "SUDO_GID": "1234"})
        assert "not root" in self._drop(proxy_mod, monkeypatch, fake)
        assert fake.calls == []

    def test_root_under_sudo_becomes_the_sudo_caller(self, proxy_mod, monkeypatch):
        fake = FakeOs(environ={"SUDO_UID": "1000", "SUDO_GID": "1001"})
        message = self._drop(proxy_mod, monkeypatch, fake)
        assert fake.calls == [("setgroups", []), ("setgid", 1001), ("setuid", 1000)]
        assert (fake.uid, fake.euid, fake.gid, fake.egid) == (1000, 1000, 1001, 1001)
        assert "uid=1000 gid=1001" in message and "SUDO_UID" in message

    @pytest.mark.parametrize("environ", [
        {},
        {"SUDO_UID": "0", "SUDO_GID": "0"},
        {"SUDO_UID": "1000"},
        {"SUDO_UID": "1000", "SUDO_GID": "0"},
        {"SUDO_UID": "-1", "SUDO_GID": "1000"},
        {"SUDO_UID": "1000; id", "SUDO_GID": "1000"},
        {"SUDO_UID": " 1000", "SUDO_GID": "1000"},
        {"SUDO_UID": "١٠٠٠", "SUDO_GID": "1000"},
    ])
    def test_without_usable_sudo_ids_root_becomes_nobody(self, proxy_mod, monkeypatch, environ):
        fake = FakeOs(environ=environ)
        message = self._drop(proxy_mod, monkeypatch, fake)
        assert fake.calls == [("setgroups", []), ("setgid", 65534), ("setuid", 65534)]
        assert "nobody" in message

    @pytest.mark.parametrize("fake_pwd", [FakePwd(nobody=None), FakePwd(nobody=(0, 0))])
    def test_root_with_nowhere_to_go_refuses_to_serve(self, proxy_mod, monkeypatch, fake_pwd):
        fake = FakeOs()
        with pytest.raises(RuntimeError):
            self._drop(proxy_mod, monkeypatch, fake, fake_pwd)
        assert fake.calls == [] and fake.euid == 0

    def test_failed_setuid_is_fatal(self, proxy_mod, monkeypatch):
        fake = FakeOs(environ={"SUDO_UID": "1000", "SUDO_GID": "1000"},
                      setuid_error=PermissionError(1, "Operation not permitted"))
        with pytest.raises(PermissionError):
            self._drop(proxy_mod, monkeypatch, fake)

    def test_regainable_root_is_fatal(self, proxy_mod, monkeypatch):
        fake = FakeOs(environ={"SUDO_UID": "1000", "SUDO_GID": "1000"}, regain=True)
        with pytest.raises(RuntimeError):
            self._drop(proxy_mod, monkeypatch, fake)

    def test_no_connection_is_served_before_the_drop(self, proxy_mod, monkeypatch):
        """Port ouvert, privilèges quittés, PUIS service : au moment de
        drop_privileges() rien n'écoute encore, et un échec arrête tout."""
        seen = {}
        port = free_port()

        def refusing_drop():
            probe = socket.socket()
            probe.settimeout(1)
            try:
                seen["connect"] = probe.connect_ex(("127.0.0.1", port))
            finally:
                probe.close()
            holder = socket.socket()
            try:
                holder.bind(("127.0.0.1", port))
                seen["bound"] = False
            except OSError:
                seen["bound"] = True
            finally:
                holder.close()
            raise RuntimeError("drop refused")

        monkeypatch.setattr(proxy_mod, "drop_privileges", refusing_drop)
        monkeypatch.setattr(proxy_mod, "log", lambda message: None)
        monkeypatch.setattr(proxy_mod.traceback, "print_exc", lambda *a, **k: None)
        assert proxy_mod.run(["proxy", "127.0.0.1", str(free_port()), "127.0.0.1", str(port)]) == 1
        assert seen["bound"] is True, "le port doit être ouvert AVANT l'abandon des privilèges"
        assert seen["connect"] != 0, "aucune connexion ne doit être acceptée avant l'abandon"


# ═══════════════════════════════════════════════════════════════════════════
# proxy.sh — la partie bash
# ═══════════════════════════════════════════════════════════════════════════

class TestProxyShellStatic:
    def test_script_is_valid_bash(self):
        result = subprocess.run(["bash", "-n", str(PROXY_SH)], capture_output=True, text=True)
        assert result.returncode == 0, result.stderr

    def test_help_does_not_start_anything(self, tmp_path):
        result = subprocess.run(["bash", str(PROXY_SH), "help"], capture_output=True, text=True,
                                timeout=30, cwd=str(tmp_path), stdin=subprocess.DEVNULL)
        assert result.returncode == 0
        assert "start" in result.stdout and "stop" in result.stdout

    def test_both_launch_commands_use_isolated_mode(self):
        text = PROXY_SH.read_text(encoding="utf-8")
        launches = [line.strip() for line in text.splitlines()
                    if re.search(r'\bpython3?\b.*"\$PROXY_PY"', line)]
        assert len(launches) == 2, launches
        argv = '"$PROXY_PY" "$BACKEND_HOST" "$BACKEND_PORT" "$LISTEN_HOST" "$LISTEN_PORT"'
        assert sorted(line.rstrip("\\").strip() for line in launches) == sorted([
            f"sudo nohup python3 -I {argv}",
            f"nohup python3 -I {argv}",
        ])

    def test_embedded_script_is_standalone_stdlib_python(self):
        import ast
        source = proxy_source()
        tree = ast.parse(source)
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                imported.add((node.module or "").split(".")[0])
        assert imported <= {"asyncio", "errno", "os", "re", "signal", "sys", "traceback",
                            "datetime", "pwd"}, imported
        assert "PYEOF" not in source

    def test_default_addresses_are_unchanged(self):
        """Adresses réglées comme avant, mêmes valeurs par défaut. L'ordre des
        arguments du script embarqué (backend puis écoute) est celui des deux
        lignes de lancement ci-dessus, et celui qu'emploie start_proxy() : dans
        un autre ordre, aucun test de bout en bout ne joindrait le proxy."""
        text = PROXY_SH.read_text(encoding="utf-8")
        for line in ('LISTEN_HOST="0.0.0.0"', "LISTEN_PORT=80",
                     'BACKEND_HOST="127.0.0.1"', "BACKEND_PORT=8050"):
            assert f"\n{line}\n" in text

    def test_start_warns_once_about_clear_text_http(self):
        text = PROXY_SH.read_text(encoding="utf-8")
        start = text[text.index("do_start() {"):text.index("<< 'PYEOF'")]
        warnings = [line for line in start.splitlines() if "CLEAR-TEXT HTTP" in line]
        assert len(warnings) == 1
        warning = warnings[0]
        assert warning.strip().startswith("log_warn ")
        for needle in ("passwords", "session cookies", "unencrypted", "TLS termination",
                       "web/nginx/", "trusted LAN"):
            assert needle in warning, needle
        assert (REPO / "web" / "nginx" / "nginx.conf").is_file()


class StopSandbox:
    """Copie de proxy.sh sous tmp_path : LOG_DIR devient tmp_path/logs/000.
    « sudo » est un faux qui n'exécute RIEN et note ses arguments ; lsof et
    curl sont des faux muets (port libre, backend joignable). Le vrai sudo, le
    port 80 et le dashboard ne sont jamais touchés."""

    def __init__(self, base):
        self.base = base
        (base / "scripts").mkdir()
        self.script = base / "scripts" / "proxy.sh"
        shutil.copy(PROXY_SH, self.script)
        self.log_dir = base / "logs" / "000"
        self.log_dir.mkdir(parents=True)
        self.pid_file = self.log_dir / "proxy.pid"
        self.fakebin = base / "fakebin"
        self.fakebin.mkdir()
        self.sudo_log = base / "sudo.log"
        write_exe(self.fakebin / "sudo",
                  '#!/bin/sh\nprintf \'%s\\n\' "$*" >> "$FAKE_SUDO_LOG"\nexit 1\n')
        write_exe(self.fakebin / "lsof", '#!/bin/sh\nexit "${FAKE_LSOF_EXIT:-1}"\n')
        write_exe(self.fakebin / "curl", '#!/bin/sh\nexit 0\n')
        self.env = {"PATH": f"{self.fakebin}:/usr/bin:/bin", "HOME": str(base), "LC_ALL": "C",
                    "FAKE_SUDO_LOG": str(self.sudo_log)}
        self.fakes_in_front()

    def fakes_in_front(self):
        """Jamais le vrai sudo (ni lsof, ni curl) : vérifié avant chaque exécution."""
        for name in ("sudo", "lsof", "curl"):
            assert shutil.which(name, path=self.env["PATH"]) == str(self.fakebin / name)

    def run(self, action, **env):
        self.fakes_in_front()
        return subprocess.run(["bash", str(self.script), action], env={**self.env, **env},
                              cwd=str(self.base), capture_output=True, text=True, timeout=60,
                              stdin=subprocess.DEVNULL)

    def stop(self):
        return self.run("stop")

    def start(self, **env):
        return self.run("start", **env)

    def listen_on_loopback(self, listen_port, backend_port):
        """Règle les adresses de la COPIE comme on le fait sur le script : par
        ses quatre variables. 127.0.0.1 et des ports éphémères — ni sudo ni
        port 80 dans ce cas."""
        text = self.script.read_text(encoding="utf-8")
        for old, new in (('\nLISTEN_HOST="0.0.0.0"\n', '\nLISTEN_HOST="127.0.0.1"\n'),
                         ("\nLISTEN_PORT=80\n", f"\nLISTEN_PORT={listen_port}\n"),
                         ("\nBACKEND_PORT=8050\n", f"\nBACKEND_PORT={backend_port}\n")):
            assert text.count(old) == 1, old
            text = text.replace(old, new)
        self.script.write_text(text, encoding="utf-8")

    def temp_scripts(self):
        return sorted(self.log_dir.glob(".proxy.*.py"))

    def sudo_calls(self):
        return self.sudo_log.read_text().splitlines() if self.sudo_log.exists() else []

    def sleeper(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("import time\ntime.sleep(300)\n")
        return path


def kill_processes_of(base):
    """Filet de fin de test : tue tout proxy lancé depuis CETTE copie (ligne de
    commande contenant son chemin sous tmp_path et « .proxy. ») — même si le
    test a échoué avant de connaître son PID. Rien d'autre ne peut correspondre."""
    needle = str(base).encode() + b"/"
    for entry in Path("/proc").glob("[0-9]*"):
        try:
            data = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        if needle in data and b".proxy." in data:
            try:
                os.kill(int(entry.name), signal.SIGKILL)
            except OSError:
                pass


@pytest.fixture
def stop_sandbox(tmp_path):
    box = StopSandbox(tmp_path)
    yield box
    kill_processes_of(box.base)


def alive(proc):
    return proc.poll() is None


@needs_proc
class TestProxyStop:
    """S6 : « stop » ne signale qu'un proxy lancé par ce script."""

    def _assert_refused(self, sandbox, proc, result):
        time.sleep(0.2)
        assert alive(proc), "un process étranger au proxy a été tué"
        assert not any("kill" in call for call in sandbox.sudo_calls()), sandbox.sudo_calls()
        assert "refusing to" in result.stdout
        assert "Proxy stopped" not in result.stdout
        assert result.returncode == 0

    def test_unrelated_sleep_is_not_signalled(self, stop_sandbox, spawn):
        """Garde-fou : l'ancien contrôle refusait déjà ce cas (pas de
        « python3 » dans la ligne de commande). Les cas qu'il laissait passer
        sont les deux tests suivants."""
        proc = spawn(["sleep", "300"])
        stop_sandbox.pid_file.write_text(f"{proc.pid}\n")
        self._assert_refused(stop_sandbox, proc, stop_sandbox.stop())

    def test_process_merely_named_python3_is_not_signalled(self, stop_sandbox, spawn):
        """L'ancien contrôle (« python3 » quelque part dans la ligne de
        commande) laissait passer ce process."""
        proc = spawn(["bash", "-c", "exec -a python3 sleep 300"])
        assert wait_until(lambda: cmdline(proc.pid)[:2] == [b"python3", b"300"])
        stop_sandbox.pid_file.write_text(f"{proc.pid}\n")
        self._assert_refused(stop_sandbox, proc, stop_sandbox.stop())

    @pytest.mark.parametrize("case", [
        "python-script-elsewhere", "other-script-in-log-dir", "proxy-path-only-as-argument",
        "python-dash-c", "relative-script-path",
    ])
    def test_other_python_processes_are_not_signalled(self, stop_sandbox, spawn, case):
        box = stop_sandbox
        inside = box.sleeper(box.log_dir / ".proxy.abc123.py")
        kwargs = {}
        if case == "python-script-elsewhere":
            argv = [PYTHON, "-I", str(box.sleeper(box.base / "elsewhere" / ".proxy.abc123.py"))]
        elif case == "other-script-in-log-dir":
            argv = [PYTHON, "-I", str(box.sleeper(box.log_dir / "notproxy.py"))]
        elif case == "proxy-path-only-as-argument":
            argv = [PYTHON, "-I", str(box.sleeper(box.base / "elsewhere" / "tool.py")), str(inside)]
        elif case == "python-dash-c":
            argv = [PYTHON, "-c", "import time; time.sleep(300)", str(inside)]
        else:
            argv = [PYTHON, "-I", inside.name]
            kwargs["cwd"] = str(box.log_dir)
        proc = spawn(argv, **kwargs)
        assert wait_until(lambda: cmdline(proc.pid)[1:2] == [argv[1].encode()])
        box.pid_file.write_text(f"{proc.pid}\n")
        self._assert_refused(box, proc, box.stop())

    @pytest.mark.parametrize("form", ["canonical-path", "path-as-written-by-the-script",
                                      "started-before-the-hardening"])
    def test_real_proxy_is_stopped_without_sudo(self, stop_sandbox, form):
        """Contrôle positif : un « stop » qui refuserait tout passerait les
        tests ci-dessus."""
        box = stop_sandbox
        script = box.log_dir / ".proxy.Ab3dE9.py"
        script.write_text(proxy_source(), encoding="utf-8")
        launched = script
        if form == "path-as-written-by-the-script":      # LOG_DIR="$SCRIPT_DIR/../logs/000"
            launched = Path(f"{box.base}/scripts/../logs/000/{script.name}")
        proc, _, _ = start_proxy(box.base, free_port(), script=launched,
                                 isolated=form != "started-before-the-hardening")
        try:
            assert str(launched).encode() in cmdline(proc.pid)
            box.pid_file.write_text(f"{proc.pid}\n")
            result = box.stop()
            assert result.returncode == 0, result.stdout + result.stderr
            assert f"Proxy stopped (PID: {proc.pid})" in result.stdout
            assert proc.wait(timeout=10) == 0          # SIGTERM → arrêt propre
            assert box.sudo_calls() == []
            assert not box.pid_file.exists()
            assert (box.log_dir / "proxy.pid.old").read_text().strip() == str(proc.pid)
        finally:
            stop_process(proc)

    def test_symlinked_pid_file_is_refused(self, stop_sandbox, spawn):
        box = stop_sandbox
        script = box.sleeper(box.log_dir / ".proxy.abc123.py")
        proc = spawn([PYTHON, "-I", str(script)])       # aurait la forme d'un proxy
        target = box.base / "elsewhere.pid"
        target.write_text(f"{proc.pid}\n")
        box.pid_file.symlink_to(target)
        result = box.stop()
        time.sleep(0.2)
        assert result.returncode == 1
        assert "symlink" in result.stdout
        assert alive(proc) and box.sudo_calls() == []
        assert box.pid_file.is_symlink() and target.read_text() == f"{proc.pid}\n"

    @pytest.mark.parametrize("content", [
        "", "0", "-1", "abc", "12 34", "1;touch PWNED", "$(touch PWNED)", "`touch PWNED`",
        "-9 1", "0x10", "١٢٣",
    ])
    def test_pid_file_without_a_pid_signals_nothing(self, stop_sandbox, content):
        box = stop_sandbox
        box.pid_file.write_text(content + "\n")
        result = box.stop()
        assert result.returncode == 0
        # Le contenu du fichier n'est ni exécuté, ni passé à sudo, ni réaffiché.
        assert list(box.base.rglob("PWNED")) == []
        assert box.sudo_calls() == []
        assert "PWNED" not in result.stdout + result.stderr
        assert "nothing signalled" in result.stdout

    def test_dead_pid_is_reported_not_running(self, stop_sandbox, spawn):
        proc = spawn(["sleep", "0"])
        proc.wait(timeout=10)
        stop_sandbox.pid_file.write_text(f"{proc.pid}\n")
        result = stop_sandbox.stop()
        assert result.returncode == 0
        assert f"Proxy not running (PID: {proc.pid})" in result.stdout
        assert stop_sandbox.sudo_calls() == []

    def test_no_pid_file(self, stop_sandbox):
        result = stop_sandbox.stop()
        assert result.returncode == 0 and "No PID file found" in result.stdout
        assert stop_sandbox.sudo_calls() == []


@needs_proc
class TestProxyStart:
    """« start », exécuté sur une copie, avec les faux sudo / lsof / curl.

    Adresses par défaut (port 80) : rien ne démarre, le faux sudo note la
    commande qu'on lui confie. Copie réglée sur 127.0.0.1 et des ports
    éphémères : un vrai proxy est lancé, sans sudo, puis arrêté par « stop ».
    Non couvert : le lancement par le vrai sudo et l'abandon réel de root."""

    def test_default_start_hands_sudo_an_isolated_python(self, stop_sandbox):
        box = stop_sandbox
        result = box.start()
        (script,) = box.temp_scripts()
        assert re.fullmatch(r"\.proxy\.[A-Za-z0-9]{6}\.py", script.name)
        # Écrit tel quel (heredoc au délimiteur quoté), en lecture seule.
        assert script.read_text(encoding="utf-8") == proxy_source()
        assert stat.S_IMODE(script.stat().st_mode) == 0o400
        launched = f"{box.base}/scripts/../logs/000/{script.name}"
        assert f"nohup python3 -I {launched} 127.0.0.1 8050 0.0.0.0 80" in box.sudo_calls()
        # Le faux sudo n'a rien lancé : le script le constate, sans PID inventé.
        assert result.returncode == 1 and "Proxy failed to start" in result.stdout
        assert not box.pid_file.exists()
        assert result.stdout.count("CLEAR-TEXT HTTP") == 1
        assert "TLS termination" in result.stdout and "web/nginx/nginx.conf" in result.stdout

    def test_start_stops_when_the_port_is_taken(self, stop_sandbox):
        result = stop_sandbox.start(FAKE_LSOF_EXIT="0")
        assert result.returncode == 1 and "already in use" in result.stdout
        assert stop_sandbox.temp_scripts() == []
        assert not any("nohup" in call for call in stop_sandbox.sudo_calls())

    def test_start_refuses_a_symlinked_pid_file(self, stop_sandbox):
        box = stop_sandbox
        target = box.base / "elsewhere.pid"
        target.write_text("1\n")
        box.pid_file.symlink_to(target)
        result = box.start()
        assert result.returncode == 1 and "symlink" in result.stdout
        assert box.sudo_calls() == [] and box.temp_scripts() == []
        assert target.read_text() == "1\n"

    def test_unrelated_live_pid_does_not_pass_for_a_running_proxy(self, stop_sandbox, spawn):
        """proxy.pid périmé, PID repris par un autre process : ce n'est pas
        « already running » (l'ancien contrôle, kill -0, s'y trompait)."""
        box = stop_sandbox
        proc = spawn(["sleep", "300"])
        box.pid_file.write_text(f"{proc.pid}\n")
        result = box.start()
        assert "already running" not in result.stdout
        assert any("nohup python3 -I" in call for call in box.sudo_calls())
        assert alive(proc)

    def test_start_serve_stop_cycle_on_loopback(self, stop_sandbox, backend):
        # (si le test échoue en route, la fixture stop_sandbox tue le proxy lancé)
        box = stop_sandbox
        port = free_port()
        box.listen_on_loopback(port, backend.port)

        started = box.start()
        assert started.returncode == 0, started.stdout + started.stderr
        assert started.stdout.count("CLEAR-TEXT HTTP") == 1
        assert f"Proxy running on http://127.0.0.1:{port}" in started.stdout
        pid = int(box.pid_file.read_text().strip())
        (script,) = box.temp_scripts()
        launched = f"{box.base}/scripts/../logs/000/{script.name}"
        argv = cmdline(pid)
        assert os.path.basename(argv[0]).startswith(b"python")
        assert argv[1:7] == [b"-I", launched.encode(), b"127.0.0.1",
                             str(backend.port).encode(), b"127.0.0.1", str(port).encode()]
        # Port non privilégié : sudo ne lance rien.
        assert not any("nohup" in call or "kill" in call for call in box.sudo_calls())

        marker = token()
        response = exchange(port, build(b"GET", b"/cycle-" + marker, [b"X-Real-IP: 6.6.6.6"]))
        assert status_line(response) == "HTTP/1.1 200 OK"
        _, headers, _ = recorded_request(backend.finished(marker))
        assert values(headers, b"x-real-ip") == [b"127.0.0.1"]

        again = box.start()
        assert again.returncode == 0
        assert f"Proxy already running (PID: {pid})" in again.stdout
        assert len(box.temp_scripts()) == 1

        stopped = box.stop()
        assert stopped.returncode == 0 and f"Proxy stopped (PID: {pid})" in stopped.stdout
        assert wait_until(lambda: not Path(f"/proc/{pid}").exists(), 10)
        assert not box.pid_file.exists()
        assert not any("kill" in call for call in box.sudo_calls())
        log = (box.log_dir / "proxy.log").read_text()
        assert "privileges: " in log and "Proxy stopped" in log


# ═══════════════════════════════════════════════════════════════════════════
# status.sh — identifiants par défaut (S12)
# ═══════════════════════════════════════════════════════════════════════════

RELAY_SUCCESS = ('{"token_type": "Bearer", "expires_in": 300, "refresh_expires_in": 1800, '
                 '"user": {"username": "dev1", "email": null, "name": null, "roles": []}}')
KEYCLOAK_SUCCESS = '{"access_token": "aaa.bbb.ccc", "refresh_token": "ddd", "token_type": "Bearer"}'

REAL_AUDIT = REPO / "web" / "backend" / "multi_agent" / "default_credentials.py"
REAL_CURL = shutil.which("curl", path="/usr/bin:/bin")

# $1 status.sh (copie), $2 fonction à appeler, $3 DASH_URL de remplacement.
STATUS_DRIVER = ('source "$1" help >/dev/null || exit 90; [ -z "$3" ] || DASH_URL="$3"; '
                 'ERRORS=0; WARNINGS=0; "$2"; echo "COUNTERS errors=$ERRORS warnings=$WARNINGS"')


def local_test_url(url):
    """True pour http://127.0.0.1:<port de test> — jamais le dashboard (8050),
    Keycloak (8080, 9000) ni un autre hôte."""
    found = re.fullmatch(r"http://127\.0\.0\.1:(\d+)", url or "")
    return bool(found) and int(found.group(1)) not in (80, 443, 6379, 8050, 8080, 9000)


class StatusSandbox:
    """Copie de status.sh à côté de engines.sh / redis.sh / lib.sh VIDES (le
    vrai redis.sh interroge Redis dès qu'il est sourcé). BASE_DIR devient
    tmp_path : l'audit des comptes y cherche web/backend/multi_agent/, son
    fichier d'état va dans tmp_path/sessions/.

    curl est un faux qui note argv et stdin puis rend la réponse préparée —
    sauf fake_curl=False : le vrai curl, alors tenu de viser un port de test.
    """

    def __init__(self, base, fake_curl=True):
        self.base = base
        self.fake_curl = fake_curl
        self.real_audit = False
        scripts = base / "scripts"
        scripts.mkdir()
        self.script = scripts / "status.sh"
        shutil.copy(STATUS_SH, self.script)
        for stub in ("engines.sh", "redis.sh", "lib.sh"):
            (scripts / stub).write_text("# vide pour le test\n")
        self.fake = base / "fake"
        self.fake.mkdir()
        fakebin = base / "fakebin"
        fakebin.mkdir()
        if fake_curl:
            write_exe(fakebin / "curl",
                      '#!/bin/sh\n'
                      'for arg in "$@"; do printf \'%s\\n\' "$arg" >> "$FAKE_DIR/curl.argv"; done\n'
                      'cat > "$FAKE_DIR/curl.stdin"\n'
                      '[ -f "$FAKE_DIR/curl.response" ] && cat "$FAKE_DIR/curl.response"\n'
                      'exit 0\n')
        for forbidden in ("sudo", "redis-cli", "tmux", "lsof", "docker"):
            write_exe(fakebin / forbidden,
                      f'#!/bin/sh\necho {forbidden} >> "$FAKE_DIR/forbidden"\nexit 1\n')
        self.env = {"PATH": f"{fakebin}:/usr/bin:/bin", "HOME": str(base), "LC_ALL": "C.UTF-8",
                    "FAKE_DIR": str(self.fake)}
        if fake_curl:
            assert shutil.which("curl", path=self.env["PATH"]) == str(fakebin / "curl")
        self.audit = base / "web" / "backend" / "multi_agent" / "default_credentials.py"
        self.state_file = base / "sessions" / "keycloak-default-credentials.json"

    def run(self, function, dash_url="", env=None):
        env = {**self.env, **(env or {})}
        # Garde-fous : le vrai curl et le vrai audit ne visent qu'un port de test.
        assert self.fake_curl or local_test_url(dash_url), "vrai curl sans DASH_URL de test"
        if self.real_audit and function == "check_default_accounts":
            assert local_test_url(env.get("KEYCLOAK_URL")), "vrai audit sans KEYCLOAK_URL de test"
        result = subprocess.run(
            ["bash", "-c", STATUS_DRIVER, "status-test", str(self.script), function, dash_url],
            env=env, cwd=str(self.base), capture_output=True, text=True, timeout=120,
            stdin=subprocess.DEVNULL)
        assert not (self.fake / "forbidden").exists(), (self.fake / "forbidden").read_text()
        # Fonction absente, erreur de syntaxe à l'exécution… : bash l'écrit ici.
        assert result.stderr == "", result.stderr
        return result

    def check(self, body=None, code=None):
        """check_default_login avec le faux curl et la réponse préparée."""
        assert self.fake_curl
        if body is not None or code is not None:
            (self.fake / "curl.response").write_text(f"{body or ''}\n{code or ''}")
        return self.run("check_default_login")

    def curl_argv(self):
        return (self.fake / "curl.argv").read_text().splitlines()

    def install_fake_audit(self, output="", code=0):
        """Faux default_credentials.py : note ses arguments, écrit la sortie
        préparée, sort avec le code préparé. N'ouvre aucune connexion."""
        self.audit.parent.mkdir(parents=True, exist_ok=True)
        (self.fake / "audit.output").write_bytes(output.encode("utf-8"))
        self.audit.write_text(
            "import os, sys\n"
            "fake = os.environ['FAKE_DIR']\n"
            "with open(os.path.join(fake, 'audit.argv'), 'a') as log:\n"
            "    log.write('\\n'.join(sys.argv[1:]) + '\\n')\n"
            "with open(os.path.join(fake, 'audit.output'), 'rb') as prepared:\n"
            "    sys.stdout.buffer.write(prepared.read())\n"
            f"sys.exit({int(code)})\n")

    def install_real_audit(self):
        """Copie du vrai module du dépôt : il ouvrira des connexions vers
        KEYCLOAK_URL, que run() exige alors sur un port de test."""
        self.audit.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REAL_AUDIT, self.audit)
        self.real_audit = True

    def accounts(self, env=None):
        return self.run("check_default_accounts", env=env)

    def audit_argv(self):
        path = self.fake / "audit.argv"
        return path.read_text().splitlines() if path.exists() else None


@pytest.fixture
def status_sandbox(tmp_path):
    return StatusSandbox(tmp_path)


class TestStatusDefaultLogin:
    @pytest.mark.parametrize("body", [RELAY_SUCCESS, KEYCLOAK_SUCCESS, '{"anything": 1}'],
                             ids=["relay-body-without-access-token", "keycloak-body", "other-json-200"])
    def test_accepted_default_login_is_a_security_error(self, status_sandbox, body):
        result = status_sandbox.check(body, 200)
        assert result.returncode == 0, result.stderr
        assert "✗ login KC" in result.stdout
        assert "SECURITY" in result.stdout and "ACCEPTED" in result.stdout
        # Commande de correction : mot de passe lu sur stdin (« - »), jamais
        # proposé en argument.
        assert "  ./setup/keycloak_passwd_modify.sh dev1 -\n" in result.stdout
        assert "<new-password>" not in result.stdout
        # Un backend à jour aurait refusé ce mot de passe avant Keycloak.
        assert "does not refuse published default passwords: restart it" in result.stdout
        assert "✓" not in result.stdout and "token OK" not in result.stdout
        assert "COUNTERS errors=1 warnings=0" in result.stdout

    def test_pending_account_still_holding_the_default_password_is_an_error(self, status_sandbox):
        result = status_sandbox.check(
            '{"error": "invalid_grant", "error_description": "Account is not fully set up"}', 400)
        assert "✗ login KC" in result.stdout and "SECURITY" in result.stdout
        assert "./setup/keycloak_passwd_modify.sh dev1 -\n" in result.stdout
        assert "✓" not in result.stdout
        assert "COUNTERS errors=1 warnings=0" in result.stdout

    def test_relay_refusing_published_default_passwords_is_the_ok_case(self, status_sandbox):
        """Backend à jour : le relais refuse lui-même, avant Keycloak. Le ✓ dit
        ce qui a été constaté — pas que le mot de passe du compte a changé."""
        result = status_sandbox.check(
            '{"error": "default_password_refused", "error_description": "This password is a '
            'published default and is refused. An administrator must set a new one: '
            './setup/keycloak_passwd_modify.sh <user>"}', 403)
        assert "✓ login KC" in result.stdout
        assert "default passwords refused by the dashboard relay" in result.stdout
        assert "✗" not in result.stdout and "●" not in result.stdout
        assert "COUNTERS errors=0 warnings=0" in result.stdout

    @pytest.mark.parametrize("description,code", [
        ("Invalid user credentials", 401), ("Account disabled", 400)])
    def test_refused_default_login_is_the_ok_case(self, status_sandbox, description, code):
        """Backend antérieur au refus par le relais : la demande atteint Keycloak."""
        result = status_sandbox.check(
            '{"error": "invalid_grant", "error_description": "%s"}' % description, code)
        assert "✓ login KC" in result.stdout and "default login dev1 refused" in result.stdout
        assert "✗" not in result.stdout and "SECURITY" not in result.stdout
        assert "COUNTERS errors=0 warnings=0" in result.stdout

    @pytest.mark.parametrize("body,code", [
        ('{"error": "too_many_requests", "error_description": "Too many login attempts."}', 429),
        ('{"error": "service_unavailable", "error_description": "Keycloak is not reachable."}', 503),
        ('{"error": "forbidden", "error_description": "Path not allowed"}', 403),
        ('{"error": "unauthorized_client", "error_description": "Client not allowed"}', 400),
        ('{"error": "default_password_refused", "error_description": "x"}', 200),
        ("<html><body>index</body></html>", 200),
        ("", 200),
        ("", "000"),
        ("not json", 502),
        (None, None),
    ], ids=["rate-limited", "keycloak-down", "relay-forbidden", "client-refused",
            "refusal-text-with-200", "html-200", "empty-200", "no-connection", "garbage-502",
            "curl-prints-nothing"])
    def test_anything_else_is_inconclusive_never_ok(self, status_sandbox, body, code):
        result = status_sandbox.check(body, code)
        assert "● login KC" in result.stdout and "inconclusive" in result.stdout
        assert "✓" not in result.stdout and "✗" not in result.stdout
        assert "COUNTERS errors=0 warnings=1" in result.stdout

    def test_password_goes_through_stdin_not_argv(self, status_sandbox):
        status_sandbox.check('{"error": "invalid_grant", "error_description": "x"}', 401)
        argv = status_sandbox.curl_argv()
        assert not any("changeme" in arg for arg in argv), argv
        assert (status_sandbox.fake / "curl.stdin").read_bytes() == b"changeme"
        assert argv[argv.index("--data-urlencode") + 1] == "password@-"
        assert "username=dev1" in argv and "grant_type=password" in argv
        assert argv[-1] == "http://127.0.0.1:8050/auth/realms/multi-agent/protocol/openid-connect/token"

    def test_hostile_error_text_is_not_replayed_to_the_terminal(self, status_sandbox):
        result = status_sandbox.check(
            '{"error": "x\\u001b[2J", "error_description": "\\u001b]0;pwned\\u0007"}', 400)
        assert "\x1b[2J" not in result.stdout and "\x07" not in result.stdout
        assert "COUNTERS errors=0 warnings=1" in result.stdout

    def test_static_shape_of_the_script(self):
        text = STATUS_SH.read_text(encoding="utf-8")
        assert subprocess.run(["bash", "-n", str(STATUS_SH)], capture_output=True).returncode == 0
        assert "password=changeme" not in text
        assert "token OK" not in text.replace("« ✓ dev1/changeme → token OK »", "")
        full = text[text.index("do_full() {"):]
        for function in ("check_default_login", "check_default_accounts"):
            assert [line.strip() for line in full.splitlines()
                    if function in line and not line.lstrip().startswith("#")] \
                == [function], f"do_full doit appeler {function}, une fois"
        # Les deux contrôles ne tournent que si Keycloak répond : entre le
        # « healthy » et le « else » de la section 4.
        healthy = full.index('ok "Keycloak" "healthy"')
        unreachable = full.index('warn "Keycloak" "not reachable')
        assert healthy < full.index("\n        check_default_login\n") \
            < full.index("\n        check_default_accounts\n") < unreachable
        # Aucune commande curl ne porte le mot de passe en argument : ni en
        # clair, ni par sa variable. Il lui arrive par un tube, écrit par
        # printf — une commande interne de bash, sans ligne de commande.
        commands = text.replace("\\\n", " ").splitlines()
        curls = [line for line in commands
                 if re.search(r"\bcurl\b", line) and not line.lstrip().startswith("#")]
        assert curls
        for line in curls:
            after_curl = line[re.search(r"\bcurl\b", line).end():]
            assert "changeme" not in line
            assert "DEFAULT_LOGIN_PASSWORD" not in after_curl
        login = [line for line in curls if "openid-connect/token" in line]
        assert len(login) == 1
        assert "printf '%s' \"$DEFAULT_LOGIN_PASSWORD\" | curl " in login[0]
        assert '--data-urlencode "password@-"' in login[0]


@pytest.mark.skipif(REAL_CURL is None, reason="curl absent")
class TestStatusDefaultLoginOnTheWire:
    """Avec le VRAI curl, face à un faux relais qui enregistre les octets. Le
    faux curl prouve que bash passe le mot de passe sur stdin, pas ce que curl
    en fait : s'il n'en tirait pas « password=… », Keycloak verrait un mauvais
    mot de passe et le contrôle afficherait ✓ pour toujours."""

    FORM = b"grant_type=password&client_id=multi-agent-web&username=dev1&password=changeme"

    @pytest.mark.parametrize("reply,expected,counters", [
        ((b"403 Forbidden",
          b'{"error": "default_password_refused", "error_description": "refused"}'),
         "✓ login KC", "errors=0 warnings=0"),
        ((b"401 Unauthorized",
          b'{"error": "invalid_grant", "error_description": "Invalid user credentials"}'),
         "✓ login KC", "errors=0 warnings=0"),
        ((b"200 OK", RELAY_SUCCESS.encode()), "✗ login KC", "errors=1 warnings=0"),
        ((b"503 Service Unavailable",
          b'{"error": "service_unavailable", "error_description": "down"}'),
         "● login KC", "errors=0 warnings=1"),
    ], ids=["relay-refuses-defaults", "keycloak-refuses", "accepted", "keycloak-down"])
    def test_real_curl_posts_the_form_and_the_answer_is_classified(self, tmp_path, reply,
                                                                   expected, counters):
        relay = FakeBackend(json_reply=reply)
        try:
            box = StatusSandbox(tmp_path, fake_curl=False)
            result = box.run("check_default_login", dash_url=f"http://127.0.0.1:{relay.port}")
            recorded = relay.finished(b"openid-connect/token")
        finally:
            relay.close()
        line, headers, body = recorded_request(recorded)
        assert line == b"POST /auth/realms/multi-agent/protocol/openid-connect/token HTTP/1.1"
        assert values(headers, b"content-type") == [b"application/x-www-form-urlencoded"]
        assert body == self.FORM
        assert expected in result.stdout, result.stdout
        assert f"COUNTERS {counters}" in result.stdout


OPEN_ACCOUNTS = "live\tmulti-agent\tdev1\npending\tmulti-agent\tviewer\nlive\tmaster\tadmin\n"
AUDIT_OPTIONS = ('--keycloak-url "${KEYCLOAK_URL:-http://localhost:8080}"',
                 '--realm "${KEYCLOAK_REALM:-multi-agent}"',
                 '--client-id "${KEYCLOAK_CLIENT_ID:-multi-agent-web}"',
                 '--state "$BASE_DIR/sessions/keycloak-default-credentials.json"')


class TestStatusDefaultAccounts:
    """check_default_accounts : comptes encore ouverts SUR KEYCLOAK par un mot
    de passe par défaut publié. L'audit est ici un faux default_credentials.py
    (aucune connexion)."""

    def test_each_open_account_is_a_security_error_with_its_fix(self, status_sandbox):
        status_sandbox.install_fake_audit(OPEN_ACCOUNTS, 3)
        result = status_sandbox.accounts()
        out = result.stdout
        assert result.returncode == 0, result.stderr
        assert out.count("✗ account KC") == 3
        assert "SECURITY: dev1 (realm multi-agent) still opens with a published default password" in out
        assert "SECURITY: viewer (realm multi-agent) still has its published default password" in out
        assert "SECURITY: admin (realm master) still opens with a published default password" in out
        # Compte du dashboard : nouveau mot de passe lu sur stdin, ou suppression.
        for user in ("dev1", "viewer"):
            assert (f"./setup/keycloak_passwd_modify.sh {user} -   or   "
                    f"./setup/keycloak_user_delete.sh {user}\n") in out
        # Realm master : aucun script de compte, renvoi au guide.
        assert "setup/KEYCLOAK.md, « Mot de passe admin de Keycloak »" in out
        assert "keycloak_passwd_modify.sh admin" not in out
        assert "✓" not in out and "●" not in out
        assert "COUNTERS errors=3 warnings=0" in out

    def test_clean_audit_is_one_ok_line(self, status_sandbox):
        status_sandbox.install_fake_audit("", 0)
        out = status_sandbox.accounts().stdout
        assert out.count("✓ accounts KC") == 1
        assert "no account reported open with a published default password" in out
        assert "✗" not in out and "●" not in out
        assert "COUNTERS errors=0 warnings=0" in out

    @pytest.mark.parametrize("output,code", [
        ("", 1), ("", 2), ("", 3), ("", 137), ("unexpected text\n", 0), ("live\n", 3),
        ("open\tmulti-agent\tdev1\n", 3), ("live\t\x1b[2J\t\x07\n", 3),
    ], ids=["crash", "usage-error", "findings-code-without-line", "killed", "free-text",
            "state-alone", "unknown-state", "control-characters-only"])
    def test_failed_or_unreadable_audit_is_never_ok(self, status_sandbox, output, code):
        status_sandbox.install_fake_audit(output, code)
        out = status_sandbox.accounts().stdout
        assert "● accounts KC" in out and "inconclusive" in out
        assert "✓" not in out and "✗" not in out
        assert "\x1b[2J" not in out and "\x07" not in out
        assert "COUNTERS errors=0 warnings=1" in out

    def test_finding_beside_an_unreadable_line_is_still_reported(self, status_sandbox):
        status_sandbox.install_fake_audit("live\tmulti-agent\tdev1\nnot a finding\n", 3)
        out = status_sandbox.accounts().stdout
        assert out.count("✗ account KC") == 1 and "● accounts KC" in out
        assert "✓" not in out
        assert "COUNTERS errors=1 warnings=1" in out

    def test_audit_text_is_not_replayed_to_the_terminal(self, status_sandbox):
        status_sandbox.install_fake_audit("live\tmulti-agent\tdev1\x1b[2J$(touch PWNED)\n", 3)
        out = status_sandbox.accounts().stdout
        assert "\x1b[2J" not in out and "$(" not in out
        assert "SECURITY: dev12JtouchPWNED (realm multi-agent)" in out
        assert list(status_sandbox.base.rglob("PWNED")) == []
        assert "COUNTERS errors=1 warnings=0" in out

    def test_audit_runs_with_the_defaults_of_infra_sh(self, status_sandbox):
        status_sandbox.install_fake_audit("", 0)
        status_sandbox.accounts()
        argv = status_sandbox.audit_argv()
        assert argv[:7] == ["--keycloak-url", "http://localhost:8080", "--realm", "multi-agent",
                            "--client-id", "multi-agent-web", "--state"]
        assert len(argv) == 8
        # Fichier d'état sous BASE_DIR/sessions : ici tmp_path, jamais le dépôt.
        assert Path(argv[7]).resolve() == status_sandbox.state_file.resolve()

    def test_keycloak_settings_come_from_the_environment(self, status_sandbox):
        status_sandbox.install_fake_audit("", 0)
        status_sandbox.accounts(env={"KEYCLOAK_URL": "http://127.0.0.1:18080",
                                     "KEYCLOAK_REALM": "other", "KEYCLOAK_CLIENT_ID": "other-web"})
        assert status_sandbox.audit_argv()[:6] == [
            "--keycloak-url", "http://127.0.0.1:18080", "--realm", "other",
            "--client-id", "other-web"]

    def test_without_the_audit_module_nothing_is_printed(self, status_sandbox):
        result = status_sandbox.accounts()
        assert result.stdout.strip() == "COUNTERS errors=0 warnings=0"

    def test_opt_out_of_the_startup_audit_is_honoured(self, status_sandbox):
        status_sandbox.install_fake_audit(OPEN_ACCOUNTS, 3)
        out = status_sandbox.accounts(env={"MA_SKIP_DEFAULT_CREDENTIALS_AUDIT": "1"}).stdout
        assert "skipped (MA_SKIP_DEFAULT_CREDENTIALS_AUDIT=1)" in out
        assert status_sandbox.audit_argv() is None, "l'audit a tourné malgré la désactivation"
        assert "✓" not in out and "✗" not in out
        assert "COUNTERS errors=0 warnings=0" in out

    def test_settings_of_the_secrets_file_win_like_in_infra_sh(self, status_sandbox):
        """infra.sh charge setup/secrets.cfg avant son audit : un « status »
        qui s'en tenait à l'environnement auditait un AUTRE Keycloak (le
        défaut), dans le même fichier d'état. Lecture littérale, et seules
        les trois clés demandées quittent le fichier."""
        box = status_sandbox
        box.install_fake_audit("", 0)
        shutil.copy(REPO / "scripts" / "secrets.sh", box.base / "scripts" / "secrets.sh")
        (box.base / "setup").mkdir()
        marker = box.base / "PWNED"
        (box.base / "setup" / "secrets.cfg").write_text(
            "KEYCLOAK_URL=http://127.0.0.1:18080\nKEYCLOAK_REALM=other\n"
            f'KEYCLOAK_CLIENT_ID="$(touch {marker})"\n'
            "PATH=/nulle-part\nBASE_DIR=/nulle-part\nKEYCLOAK_ADMIN_PASSWORD=kc-admin-secret\n")
        out = box.accounts(env={"KEYCLOAK_URL": "http://127.0.0.1:18099"}).stdout
        assert box.audit_argv()[:6] == [
            "--keycloak-url", "http://127.0.0.1:18080", "--realm", "other",
            "--client-id", f"$(touch {marker})"]
        # Fichier d'état toujours sous le BASE_DIR du script, PATH intact (le
        # faux audit a bien été trouvé et lancé), rien d'exécuté.
        assert Path(box.audit_argv()[7]).resolve() == box.state_file.resolve()
        assert not marker.exists()
        assert "(Keycloak at 127.0.0.1:18080)" in out
        assert "kc-admin-secret" not in out

    def test_same_audit_command_as_infra_sh(self):
        """Mêmes arguments et MÊME fichier d'état que l'audit de démarrage :
        c'est ce fichier qui évite de réessayer un compte sain à chaque
        « status ». Si infra.sh change sa commande, status.sh doit suivre.
        status.sh résout les trois réglages par kc_setting (secrets.cfg, puis
        environnement, puis le défaut d'infra.sh)."""
        status = STATUS_SH.read_text(encoding="utf-8")
        for setting in ('kc_setting KEYCLOAK_URL "http://localhost:8080"',
                        'kc_setting KEYCLOAK_REALM "multi-agent"',
                        'kc_setting KEYCLOAK_CLIENT_ID "multi-agent-web"',
                        '--keycloak-url "$kc_url"', '--realm "$kc_realm"',
                        '--client-id "$kc_client"', AUDIT_OPTIONS[3]):
            assert setting in status, setting
        infra = (REPO / "scripts" / "infra.sh").read_text(encoding="utf-8")
        if "default_credentials.py" not in infra:
            pytest.skip("infra.sh de ce dépôt n'appelle pas l'audit")
        for option in AUDIT_OPTIONS:
            assert option in infra, f"infra.sh n'emploie plus {option} : status.sh doit suivre"


@pytest.mark.skipif(not REAL_AUDIT.is_file(), reason="default_credentials.py absent de ce dépôt")
class TestStatusDefaultAccountsRealAudit:
    """status.sh avec le VRAI default_credentials.py du dépôt, face à un faux
    Keycloak sur un port éphémère : arguments acceptés, format des lignes,
    codes de sortie, fichier d'état. Jamais le vrai Keycloak (garde-fou de
    StatusSandbox.run)."""

    def _box(self, tmp_path):
        box = StatusSandbox(tmp_path)
        box.install_real_audit()
        return box

    def test_accounts_opened_by_keycloak_are_reported(self, tmp_path):
        keycloak = FakeBackend(json_reply=(
            b"200 OK", b'{"access_token": "aaa.bbb.ccc", "token_type": "Bearer"}'))
        try:
            box = self._box(tmp_path)
            result = box.accounts(env={"KEYCLOAK_URL": f"http://127.0.0.1:{keycloak.port}"})
            attempts = keycloak.matching(b"POST /realms/multi-agent/protocol/openid-connect/token ")
        finally:
            keycloak.close()
        out = result.stdout
        assert attempts, "le faux Keycloak n'a reçu aucun essai sur le realm du dashboard"
        assert "SECURITY: dev1 (realm multi-agent) still opens with a published default password" in out
        assert "./setup/keycloak_passwd_modify.sh dev1 -" in out
        assert "(realm master)" in out and "setup/KEYCLOAK.md" in out
        assert "✓" not in out and "●" not in out
        errors = int(re.search(r"COUNTERS errors=(\d+) warnings=0", out).group(1))
        assert errors == out.count("✗ account KC") >= 2

    def test_safe_accounts_are_not_retried_by_the_next_status(self, tmp_path):
        """Le fichier d'état : des « status » répétés ne comptent pas dans
        l'anti-force-brute de Keycloak."""
        keycloak = FakeBackend(json_reply=(
            b"401 Unauthorized",
            b'{"error": "invalid_grant", "error_description": "Invalid user credentials"}'))
        def login_attempts():
            # Essais de mot de passe reçus — pas les simples connexions TCP
            # (l'audit vérifie d'abord que Keycloak répond).
            return len(keycloak.matching(b"/protocol/openid-connect/token "))

        try:
            box = self._box(tmp_path)
            env = {"KEYCLOAK_URL": f"http://127.0.0.1:{keycloak.port}"}
            first = box.accounts(env=env)
            attempts = login_attempts()
            second = box.accounts(env=env)
            assert attempts >= 1 and login_attempts() == attempts, \
                "le second « status » a réessayé des comptes trouvés sains"
        finally:
            keycloak.close()
        for result in (first, second):
            assert "✓ accounts KC" in result.stdout
            assert "COUNTERS errors=0 warnings=0" in result.stdout
        assert box.state_file.is_file(), "fichier d'état attendu sous tmp_path/sessions"

    def test_unreachable_keycloak_reports_nothing(self, tmp_path):
        """Limite connue de l'audit : Keycloak injoignable à KEYCLOAK_URL ne
        produit aucune ligne. status.sh n'appelle ce contrôle qu'après un
        health check réussi, et son ✓ dit « aucun compte signalé »."""
        box = self._box(tmp_path)
        result = box.accounts(env={"KEYCLOAK_URL": f"http://127.0.0.1:{free_port()}"})
        assert "●" not in result.stdout, "le vrai audit a refusé les arguments de status.sh"
        assert "no account reported open" in result.stdout
        assert "COUNTERS errors=0 warnings=0" in result.stdout
        assert not box.state_file.exists()


# ═══════════════════════════════════════════════════════════════════════════
# debug-color.py — l'identifiant n'est jamais du code (S16)
# ═══════════════════════════════════════════════════════════════════════════

HOSTILE_IDS = [
    "300; touch PWNED", "$(touch PWNED)", "`touch PWNED`", '300"; touch PWNED; "',
    "300 301", "300\n", "300\n301", "../300", "300/..", "a.b", "-300", "_x", "", "x" * 65,
    "é300", "300\x00", "300|id", "300&id", "300>PWNED", "300'", "*",
]
VALID_IDS = ["300", "334-134", "000", "a", "A_b-9", "x" * 64]


@pytest.fixture
def debug_color():
    return load_module(DEBUG_COLOR, "ma_debug_color")


class TestDebugColorIdentifier:
    def test_pattern_is_the_documented_one(self, debug_color):
        assert debug_color.SAFE_ID_RE.pattern == r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$"

    @pytest.mark.parametrize("value", VALID_IDS)
    def test_valid_identifiers(self, debug_color, value):
        assert debug_color.is_safe_id(value)

    @pytest.mark.parametrize("value", HOSTILE_IDS + [None, 300, b"300"])
    def test_refused_identifiers(self, debug_color, value):
        assert not debug_color.is_safe_id(value)

    @pytest.mark.parametrize("value", HOSTILE_IDS)
    def test_main_refuses_before_touching_anything(self, debug_color, monkeypatch, capsys, value):
        def forbidden(*args, **kwargs):
            raise AssertionError("accès tenté avant la validation de l'identifiant")

        monkeypatch.setattr(debug_color, "subprocess", types.SimpleNamespace(run=forbidden))
        monkeypatch.setattr(debug_color, "get_redis", forbidden)
        monkeypatch.setattr(debug_color, "engines", types.SimpleNamespace(
            agent_engine=forbidden, load_markers=forbidden, build_pane_eval=forbidden))
        monkeypatch.setattr(sys, "argv", ["debug-color.py", value])
        with pytest.raises(SystemExit) as stopped:
            debug_color.main()
        assert stopped.value.code == 2
        captured = capsys.readouterr()
        assert "refusé" in captured.err
        assert captured.out == ""
        assert "PWNED" not in captured.err

    @pytest.mark.parametrize("value", HOSTILE_IDS)
    def test_detect_tmux_refuses_too(self, debug_color, monkeypatch, value):
        def forbidden(*args, **kwargs):
            raise AssertionError("un process a été lancé pour un identifiant refusé")

        monkeypatch.setattr(debug_color, "subprocess", types.SimpleNamespace(run=forbidden))
        monkeypatch.setattr(debug_color, "engines", types.SimpleNamespace(
            agent_engine=forbidden, load_markers=forbidden, build_pane_eval=forbidden))
        with pytest.raises(ValueError):
            debug_color.detect_tmux(value)

    def test_identifier_is_an_argument_never_script_text(self, debug_color, monkeypatch, tmp_path):
        pytest.importorskip("yaml")
        calls = []

        def fake_run(argv, **kwargs):
            calls.append((argv, kwargs))
            return types.SimpleNamespace(stdout="", stderr="", returncode=0)

        monkeypatch.setattr(debug_color, "BASE_DIR", tmp_path)      # pas le vrai prompts/
        monkeypatch.setattr(debug_color, "subprocess", types.SimpleNamespace(run=fake_run))
        debug_color.detect_tmux("Zq7-probe_01")

        assert len(calls) == 1
        argv, kwargs = calls[0]
        assert isinstance(argv, list) and argv[:2] == ["bash", "-c"]
        assert not kwargs.get("shell", False)
        script = argv[2]
        assert "Zq7-probe_01" not in script, "l'identifiant est interpolé dans le script"
        assert script.startswith('s="$1"; id="$2"; cli="$3"; ')
        assert argv[3:] == ["debug-color", "agent-Zq7-probe_01", "Zq7-probe_01",
                            debug_color.engines.ENGINE_DEFAULT]

    def test_positional_script_still_reads_the_pane(self, debug_color, monkeypatch, tmp_path):
        """Le script paramétré fonctionne : faux tmux en tête de PATH, vrai bash."""
        pytest.importorskip("yaml")
        fakebin = tmp_path / "fakebin"
        fakebin.mkdir()
        tmux_log = tmp_path / "tmux.log"
        write_exe(fakebin / "tmux",
                  '#!/bin/sh\nprintf \'%s\\n\' "$*" >> "$FAKE_TMUX_LOG"\n'
                  'case "$1" in\n'
                  '  capture-pane) printf \'pane line one\\npane line two\\n\' ;;\n'
                  '  display-message) printf \'node\\n\' ;;\n'
                  'esac\n')
        monkeypatch.setenv("PATH", f"{fakebin}{os.pathsep}{os.environ['PATH']}")
        monkeypatch.setenv("FAKE_TMUX_LOG", str(tmux_log))
        assert shutil.which("tmux") == str(fakebin / "tmux")
        monkeypatch.setattr(debug_color, "BASE_DIR", tmp_path)

        raw_lines, signals = debug_color.parse_output(debug_color.detect_tmux("Zq7-probe_01"))
        assert "pane line one" in raw_lines and "pane line two" in raw_lines
        assert signals["cli"] == debug_color.engines.ENGINE_DEFAULT
        assert signals["pane_cmd"] == "node"
        assert signals["id"] == "Zq7-probe_01"
        logged = tmux_log.read_text().splitlines()
        assert len(logged) == 2 and all("-t agent-Zq7-probe_01:0.0" in line for line in logged)

    @pytest.mark.parametrize("value", ["x;touch PWNED", "$(touch PWNED)", "`touch PWNED`",
                                       'x";touch PWNED;"'])
    def test_command_line_refuses_without_any_shell(self, tmp_path, value):
        """Lancé pour de vrai, sur une copie : aucun bash ni tmux n'est appelé."""
        scripts = tmp_path / "scripts"
        (scripts / "agent-bridge").mkdir(parents=True)
        shutil.copy(DEBUG_COLOR, scripts / "debug-color.py")
        bridge = REPO / "scripts" / "agent-bridge"
        shutil.copy(bridge / "engines.py", scripts / "agent-bridge" / "engines.py")
        for markers in bridge.glob("markers.*.yaml"):
            shutil.copy(markers, scripts / "agent-bridge" / markers.name)
        fakebin = tmp_path / "fakebin"
        fakebin.mkdir()
        for name in ("bash", "sh", "tmux"):
            write_exe(fakebin / name, f'#!/bin/sh\necho {name} >> "$FAKE_SHELL_LOG"\nexit 0\n')
        env = dict(os.environ, PATH=f"{fakebin}{os.pathsep}/usr/bin{os.pathsep}/bin",
                   FAKE_SHELL_LOG=str(tmp_path / "shell.log"),
                   REDIS_HOST="127.0.0.1", REDIS_PORT=str(free_port()))
        result = subprocess.run([PYTHON, str(scripts / "debug-color.py"), value], env=env,
                                cwd=str(tmp_path), capture_output=True, text=True, timeout=60,
                                stdin=subprocess.DEVNULL)
        assert result.returncode == 2, result.stdout + result.stderr
        assert "refusé" in result.stderr
        assert not (tmp_path / "shell.log").exists(), (tmp_path / "shell.log").read_text()
        assert list(tmp_path.rglob("PWNED")) == []

    def test_no_shell_true_in_the_script(self):
        import ast
        tree = ast.parse(DEBUG_COLOR.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.keyword) and node.arg == "shell":
                assert isinstance(node.value, ast.Constant) and node.value.value is False
            if isinstance(node, ast.Attribute):
                assert not (node.attr == "system" and getattr(node.value, "id", "") == "os")


# ═══════════════════════════════════════════════════════════════════════════
# clean_up_removed.py — la corbeille ne se vide pas d'un argument (S10)
# ═══════════════════════════════════════════════════════════════════════════

HOUR = 3600.0


class CleanupSandbox:
    """Copie du script sous tmp_path/scripts : BASE, donc removed/, y est
    relatif. Le script n'est JAMAIS exécuté depuis son emplacement réel."""

    def __init__(self, base, make_removed=True):
        self.base = base
        (base / "scripts").mkdir()
        self.script = base / "scripts" / "clean_up_removed.py"
        shutil.copy(CLEAN_UP, self.script)
        self.removed = base / "removed"
        if make_removed:
            self.removed.mkdir()

    def populate(self):
        directory = self.removed / "20261201_100000_olddir"
        (directory / "sub").mkdir(parents=True)
        (directory / "a.txt").write_text("a" * 100)
        (directory / "sub" / "b.txt").write_text("b" * 200)
        (self.removed / "20261201_100001_file.txt").write_text("c" * 300)
        return sorted(p.name for p in self.removed.iterdir())

    def names(self):
        return sorted(p.name for p in self.removed.iterdir())

    def cli(self, *args):
        assert self.script.is_relative_to(self.base) and self.script != CLEAN_UP
        return subprocess.run([PYTHON, str(self.script), *args], cwd=str(self.base),
                              capture_output=True, text=True, timeout=60,
                              stdin=subprocess.DEVNULL)

    def module(self):
        module = load_module(self.script, "ma_clean_up_removed")
        assert Path(module.REMOVED_DIR) == self.removed, "jamais le vrai removed/"
        return module

    def main(self, argv, now):
        """main() avec une horloge avancée ; retourne le code de sortie."""
        try:
            self.module().main(argv, now=now)
        except SystemExit as stopped:
            return stopped.code or 0
        return 0


@pytest.fixture
def cleanup(tmp_path):
    return CleanupSandbox(tmp_path)


class TestCleanupMinimumAge:
    @pytest.mark.parametrize("args", [
        ["--hours", "0"], ["--hours=0"], ["--hours", "-1"], ["--hours=-1"], ["--hours=-0.0"],
        ["--hours", "0.5"], ["--hours=0.999"], ["--hours=1e-9"], ["--hours=nan"],
        ["--hours=-inf"], ["--hours=inf"], ["--hours", "abc"], ["--hours="], ["--hours", "-inf"],
    ], ids=lambda args: "_".join(args))
    def test_hours_below_one_or_not_finite_is_refused(self, cleanup, args):
        before = cleanup.populate()
        result = cleanup.cli(*args)
        assert result.returncode == 2, result.stdout + result.stderr
        assert cleanup.names() == before, "removed/ a été purgé"
        assert (cleanup.removed / "20261201_100000_olddir" / "sub" / "b.txt").exists()
        assert "suppression" not in result.stdout

    def test_refusal_names_the_minimum(self, cleanup):
        result = cleanup.cli("--hours", "0")
        assert "minimum 1 h" in result.stderr

    def test_no_flag_goes_below_the_minimum(self, cleanup):
        before = cleanup.populate()
        for flag in ("--force-all", "--force", "--all", "-f", "--yes"):
            result = cleanup.cli("--hours", "0", flag)
            assert result.returncode == 2
        assert cleanup.names() == before
        assert "--force" not in CLEAN_UP.read_text(encoding="utf-8")

    def test_minimum_itself_is_accepted_and_recent_entries_survive(self, cleanup):
        before = cleanup.populate()
        for args in (["--hours", "1"], ["--hours", "6"], []):
            result = cleanup.cli(*args)
            assert result.returncode == 0, result.stderr
            assert "Rien à nettoyer" in result.stdout
        assert cleanup.names() == before

    def test_entries_are_purged_once_older_than_the_delay(self, cleanup):
        before = cleanup.populate()
        now = time.time()
        assert cleanup.main([], now + 5 * HOUR) == 0            # défaut : 6 h
        assert cleanup.names() == before
        assert cleanup.main(["--hours", "8"], now + 7 * HOUR) == 0
        assert cleanup.names() == before
        assert cleanup.main([], now + 7 * HOUR) == 0
        assert cleanup.names() == []

    def test_age_counts_from_arrival_not_from_last_modification(self, cleanup, tmp_path):
        """mv conserve la date de modification : un répertoire vieux de trois
        jours, déplacé à l'instant, ne doit pas partir à la purge suivante."""
        source = tmp_path / "project" / "stale"
        source.mkdir(parents=True)
        (source / "notes.txt").write_text("à récupérer")
        three_days_ago = time.time() - 72 * HOUR
        os.utime(source / "notes.txt", (three_days_ago, three_days_ago))
        os.utime(source, (three_days_ago, three_days_ago))
        arrived = cleanup.removed / "20261205_120000_stale"
        os.rename(source, arrived)

        # Constat : le renommage garde mtime et met à jour ctime.
        info = os.lstat(arrived)
        assert info.st_mtime < time.time() - 71 * HOUR
        if info.st_ctime < time.time() - 60:
            pytest.skip("ce système de fichiers ne met pas ctime à jour au renommage")

        result = cleanup.cli()
        assert result.returncode == 0 and "Rien à nettoyer" in result.stdout
        assert (arrived / "notes.txt").read_text() == "à récupérer"
        # Six heures après son arrivée, l'entrée part normalement.
        assert cleanup.main([], time.time() + 7 * HOUR) == 0
        assert not arrived.exists()


class TestCleanupStaysInsideRemoved:
    def _outside(self, tmp_path):
        outside = tmp_path / "outside"
        (outside / "keep").mkdir(parents=True)
        (outside / "keep" / "data.txt").write_text("précieux")
        (outside / "file.txt").write_text("précieux aussi")
        return outside

    def test_symlink_entries_lose_the_link_never_the_target(self, cleanup, tmp_path):
        outside = self._outside(tmp_path)
        (cleanup.removed / "20261201_link_to_dir").symlink_to(outside / "keep")
        (cleanup.removed / "20261201_link_to_file").symlink_to(outside / "file.txt")
        (cleanup.removed / "20261201_dangling").symlink_to(tmp_path / "does-not-exist")
        assert cleanup.main([], time.time() + 7 * HOUR) == 0
        assert cleanup.names() == []
        assert (outside / "keep" / "data.txt").read_text() == "précieux"
        assert (outside / "file.txt").read_text() == "précieux aussi"

    def test_symlinks_inside_an_entry_are_not_followed(self, cleanup, tmp_path):
        outside = self._outside(tmp_path)
        entry = cleanup.removed / "20261201_olddir"
        entry.mkdir()
        (entry / "into_dir").symlink_to(outside / "keep")
        (entry / "into_file").symlink_to(outside / "file.txt")
        assert cleanup.main([], time.time() + 7 * HOUR) == 0
        assert cleanup.names() == []
        assert (outside / "keep" / "data.txt").read_text() == "précieux"
        assert (outside / "file.txt").read_text() == "précieux aussi"

    def test_symlinked_removed_directory_is_refused(self, tmp_path):
        """removed → ailleurs : la purge viderait la cible. Les entrées de la
        cible ont une date de modification ancienne — l'ancien script, qui se
        fiait à mtime, les supprimait avec le délai par défaut."""
        sandbox = CleanupSandbox(tmp_path, make_removed=False)
        outside = self._outside(tmp_path)
        long_ago = time.time() - 48 * HOUR
        for path in (outside / "keep" / "data.txt", outside / "keep", outside / "file.txt"):
            os.utime(path, (long_ago, long_ago))
        sandbox.removed.symlink_to(outside)

        result = sandbox.cli()
        assert result.returncode == 1, result.stdout + result.stderr
        assert "REFUS" in result.stderr and "lien symbolique" in result.stderr
        assert sandbox.main([], time.time() + 7 * HOUR) == 1
        assert (outside / "keep" / "data.txt").read_text() == "précieux"
        assert (outside / "file.txt").read_text() == "précieux aussi"

    def test_removed_that_is_not_a_directory_is_refused(self, tmp_path):
        sandbox = CleanupSandbox(tmp_path, make_removed=False)
        sandbox.removed.write_text("pas un répertoire")
        result = sandbox.cli()
        assert result.returncode == 1 and "REFUS" in result.stderr
        assert sandbox.removed.read_text() == "pas un répertoire"

    def test_missing_removed_directory_is_not_an_error(self, tmp_path):
        sandbox = CleanupSandbox(tmp_path, make_removed=False)
        result = sandbox.cli()
        assert result.returncode == 0 and "Répertoire absent" in result.stdout

    @pytest.mark.parametrize("name", ["../victim.txt", "..", ".", "", "a/b", "/etc/hostname",
                                      "20261201_x/../../victim.txt"])
    def test_purge_entry_refuses_names_leading_outside(self, cleanup, tmp_path, name):
        module = cleanup.module()
        victim = tmp_path / "victim.txt"
        victim.write_text("hors de removed/")
        (cleanup.removed / "20261201_x").mkdir()
        (cleanup.removed / "a").mkdir()
        (cleanup.removed / "a" / "b").write_text("niveau 2")
        with pytest.raises(module.PurgeRefused):
            module.purge_entry(module.removed_root(module.REMOVED_DIR), name)
        assert victim.read_text() == "hors de removed/"
        assert (cleanup.removed / "a" / "b").exists() and cleanup.removed.is_dir()

    def test_sizes_are_computed_without_following_links(self, cleanup, tmp_path):
        outside = self._outside(tmp_path)
        (outside / "big.bin").write_bytes(b"x" * 50_000)
        module = cleanup.module()
        link = cleanup.removed / "20261201_link"
        link.symlink_to(outside)
        entry = cleanup.removed / "20261201_dir"
        entry.mkdir()
        (entry / "small.txt").write_text("12345")
        (entry / "inner").symlink_to(outside / "big.bin")
        assert module.human_size(str(link)) < 1000
        assert module.human_size(str(entry)) < 1000
