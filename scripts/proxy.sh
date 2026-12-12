#!/bin/bash
# proxy.sh - Reverse proxy 0.0.0.0:80 → 127.0.0.1:8050
# Usage: ./scripts/proxy.sh start   # Start proxy (needs sudo on Linux for port 80)
#        ./scripts/proxy.sh stop    # Stop proxy
#
# Ce proxy sert du HTTP EN CLAIR. Pour exposer le dashboard au-delà d'un réseau
# de confiance, terminer TLS devant le backend (web/nginx/nginx.conf).
#
# Durcissement (audit 2026-12-05, S2 et S6) :
#   - le backend croit les en-têtes X-Real-IP / X-Forwarded-* reçus de
#     127.0.0.1 (limites de débit par adresse, détection https) : le proxy est
#     le SEUL à les écrire, ceux du client ne passent jamais ;
#   - une requête par connexion, en-tête analysé strictement : rien de ce qu'un
#     client envoie après sa requête n'atteint le backend ;
#   - root ne sert qu'à ouvrir un port < 1024 : « python3 -I », puis abandon
#     des privilèges avant la première connexion ;
#   - « stop » ne signale qu'un proxy lancé par ce script.

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BASE_DIR="$SCRIPT_DIR/.."
LOG_DIR="$BASE_DIR/logs/000"
PID_FILE="$LOG_DIR/proxy.pid"

LISTEN_HOST="0.0.0.0"
LISTEN_PORT=80
BACKEND_HOST="127.0.0.1"
BACKEND_PORT=8050

# Colors
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'
BLUE='\033[0;34m'; NC='\033[0m'

log_info() { echo -e "${BLUE}[INFO]${NC} $1"; }
log_ok() { echo -e "${GREEN}[OK]${NC} $1"; }
log_warn() { echo -e "${YELLOW}[WARN]${NC} $1"; }
log_error() { echo -e "${RED}[ERROR]${NC} $1"; }

# Formes attendues d'un PID et du script temporaire créé par do_start
# (mktemp "$LOG_DIR/.proxy.XXXXXX.py").
PROXY_PID_RE='^[1-9][0-9]*$'
PROXY_INTERPRETER_RE='^python[0-9.]*$'
PROXY_SCRIPT_RE='^\.proxy\.[A-Za-z0-9]{6}\.py$'

# Vrai si $1 est le PID d'un proxy lancé par CE script : un interpréteur python
# dont le script est un fichier .proxy.XXXXXX.py du répertoire $LOG_DIR.
# « -I » est absent d'un proxy lancé avant le durcissement : il doit rester
# arrêtable. proxy.pid est inscriptible par l'utilisateur, donc par tout agent :
# sans ce contrôle, « stop » envoyait « sudo kill » à n'importe quel process
# dont la ligne de commande contenait « python3 ».
is_proxy_pid() {
    local pid="$1" arg script script_dir log_dir
    local -a argv=()
    [[ "$pid" =~ $PROXY_PID_RE ]] || return 1
    [ -r "/proc/$pid/cmdline" ] || return 1
    # cmdline : arguments séparés par des octets NUL.
    {
        while IFS= read -r -d '' arg; do
            argv+=("$arg")
        done < "/proc/$pid/cmdline"
    } 2>/dev/null
    [ "${#argv[@]}" -ge 2 ] || return 1
    [[ "${argv[0]##*/}" =~ $PROXY_INTERPRETER_RE ]] || return 1
    script="${argv[1]}"
    if [ "$script" = "-I" ]; then
        script="${argv[2]:-}"
    fi
    [[ "$script" == /* ]] || return 1
    [[ "${script##*/}" =~ $PROXY_SCRIPT_RE ]] || return 1
    # Comparaison sur les chemins réels : $LOG_DIR s'écrit « …/scripts/../logs/000 ».
    script_dir=$(cd "${script%/*}" 2>/dev/null && pwd -P) || return 1
    log_dir=$(cd "$LOG_DIR" 2>/dev/null && pwd -P) || return 1
    [ "$script_dir" = "$log_dir" ]
}

# Le PID est-il vivant et — là où /proc permet de le vérifier — bien celui d'un
# proxy de ce script ? Sans /proc (macOS), seule la vivacité est testable.
proxy_pid_alive() {
    if [ -r /proc/self/cmdline ]; then
        is_proxy_pid "$1"
    else
        [[ "$1" =~ $PROXY_PID_RE ]] && { kill -0 "$1" 2>/dev/null || sudo kill -0 "$1" 2>/dev/null; }
    fi
}

# logs/000 est inscriptible par l'utilisateur : un proxy.pid lien symbolique
# ferait lire, ou écraser, un fichier choisi par un autre.
refuse_symlinked_pid_file() {
    if [ -L "$PID_FILE" ]; then
        log_error "PID file is a symlink, refusing to use it: $PID_FILE"
        exit 1
    fi
}

do_start() {
    mkdir -p "$LOG_DIR"
    refuse_symlinked_pid_file

    # Check if already running
    if [ -f "$PID_FILE" ]; then
        IFS= read -r PID < "$PID_FILE" || true
        if proxy_pid_alive "$PID"; then
            log_warn "Proxy already running (PID: $PID)"
            return
        fi
    fi

    # Check if port is already in use
    if lsof -i :$LISTEN_PORT &>/dev/null 2>&1 || sudo lsof -i :$LISTEN_PORT &>/dev/null 2>&1; then
        log_error "Port $LISTEN_PORT already in use:"
        sudo lsof -i :$LISTEN_PORT 2>/dev/null | head -3
        exit 1
    fi

    # Check backend is reachable
    if ! curl -s -o /dev/null --max-time 2 "http://$BACKEND_HOST:$BACKEND_PORT" 2>/dev/null; then
        log_warn "Backend http://$BACKEND_HOST:$BACKEND_PORT not reachable — proxy will start anyway"
    fi

    log_info "Starting proxy $LISTEN_HOST:$LISTEN_PORT → $BACKEND_HOST:$BACKEND_PORT..."
    log_warn "CLEAR-TEXT HTTP: passwords and session cookies cross the network unencrypted. Beyond a trusted LAN, expose the dashboard through TLS termination instead (nginx config: web/nginx/nginx.conf)."

    # Write proxy script to a secure temp file (unpredictable name, read-only)
    # Proxy HTTP asyncio : mono-thread, non bloquant, bibliothèque standard seule.
    # HTTP/1.x (une requête par connexion) et WebSocket ; voir le docstring.
    PROXY_PY=$(mktemp "$LOG_DIR/.proxy.XXXXXX.py")
    cat > "$PROXY_PY" << 'PYEOF'
"""Reverse proxy HTTP du dashboard — écrit par scripts/proxy.sh, lancé avec
« python3 -I » (bibliothèque standard seule).

argv : BACKEND_HOST BACKEND_PORT LISTEN_HOST LISTEN_PORT

Le backend croit les en-têtes X-Real-IP / X-Forwarded-* reçus de 127.0.0.1 :
ses limites de débit (tentatives de mot de passe comprises) sont comptées par
X-Real-IP, et X-Forwarded-Proto lui dit si la requête est arrivée en https.
Ce proxy est donc le seul à les écrire.

  - Une requête par connexion. L'en-tête est lu en entier (MAX_HEAD,
    HEAD_TIMEOUT), analysé strictement, puis réécrit : en-têtes d'adresse du
    client retirés, ceux du proxy ajoutés, « Connection: close ».
  - Après l'en-tête, seuls les Content-Length octets du corps partent vers le
    backend. Ce que le client envoie ensuite est lu et jeté.
  - Tunnel bidirectionnel uniquement après le 101 du backend à une demande
    d'upgrade WebSocket.
"""
import asyncio
import errno
import os
import re
import signal
import sys
import traceback
from datetime import datetime

try:
    import pwd
except ImportError:          # hors Unix : pas de privilèges à quitter
    pwd = None

MAX_HEAD = 64 * 1024          # en-tête de requête (ou de réponse à un upgrade)
HEAD_TIMEOUT = 30.0           # secondes pour recevoir l'en-tête complet
CONNECT_TIMEOUT = 10.0        # connexion au backend
UPGRADE_TIMEOUT = 30.0        # réponse du backend à une demande d'upgrade
REFUSED_UPGRADE_IDLE = 5.0    # upgrade refusé : silence toléré du backend
LINGER_TIMEOUT = 2.0          # fermeture : délai laissé au client pour lire
MAX_IGNORED = 1024 * 1024     # octets hors requête lus et jetés avant coupure
CHUNK = 65536

BACKEND = ("127.0.0.1", 8050)   # remplacé par argv dans run()
CONNECTIONS = set()             # tâches handle() en cours

CLIENT_GONE = "client"
BACKEND_GONE = "backend"

_TCHAR = rb"[!#$%&'*+\-.^_`|~0-9A-Za-z]"
_TOKEN_RE = re.compile(_TCHAR + rb"+")
_REQUEST_LINE_RE = re.compile(rb"(" + _TCHAR + rb"+) ([\x21-\x7e]+) (HTTP/1\.[01])")
_BARE_EOL_RE = re.compile(rb"\r(?!\n)|(?<!\r)\n")
_CTL_RE = re.compile(rb"[\x00-\x08\x0a-\x1f\x7f]")
_LENGTH_RE = re.compile(rb"[0-9]{1,18}")
_STATUS_RE = re.compile(rb"HTTP/1\.[01] (\d\d\d)[ \r]")
_PEER_RE = re.compile(r"[0-9A-Fa-f:.]{2,45}")
_ID_RE = re.compile(r"[0-9]{1,10}")

# En-têtes par lesquels un client se ferait passer pour une autre adresse ou
# pour une connexion https. Comparés en minuscules, « _ » lu comme « - » :
# certains serveurs confondent les deux écritures.
_SPOOFABLE = frozenset((b"x-real-ip", b"forwarded", b"x-client-ip",
                        b"true-client-ip", b"cf-connecting-ip"))
_SPOOFABLE_PREFIX = b"x-forwarded"
# Propres à la connexion client ↔ proxy : jamais transmis tels quels.
_HOP_BY_HOP = frozenset((b"connection", b"keep-alive", b"proxy-connection",
                         b"te", b"trailer", b"upgrade"))

_REASONS = {
    400: "Bad Request",
    408: "Request Timeout",
    431: "Request Header Fields Too Large",
    502: "Bad Gateway",
    504: "Gateway Timeout",
}


def log(msg):
    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


# Vocabulaire du journal — « status.sh all » compte dans proxy.log les lignes
# qui contiennent « error », « traceback » ou « exception » :
#   « refused: 4xx … »      requête fautive, bruit ordinaire d'un port exposé
#   « connection lost (…) » connexion coupée en route (ECONNRESET, EPIPE…)
#   « error: 5xx … »        le backend n'a pas répondu : à signaler
#   « handler error … », « FATAL … »   défaut du proxy lui-même
def os_reason(exc):
    """Nom court d'une erreur réseau (« ECONNRESET »), sans le mot « error »."""
    return (errno.errorcode.get(exc.errno)
            or type(exc).__name__.replace("Error", "") or "OS")


class Reject(Exception):
    """Requête refusée : statut HTTP à renvoyer, motif pour le journal."""

    def __init__(self, status, why):
        super().__init__(why)
        self.status = status
        self.why = why


def peer_address(writer):
    """Adresse du pair TCP telle que la voit le noyau — jamais un en-tête."""
    peer = writer.get_extra_info("peername")
    host = str(peer[0]) if isinstance(peer, tuple) and peer else ""
    host = host.split("%", 1)[0]                 # fe80::1%eth0 → fe80::1
    if host.lower().startswith("::ffff:") and "." in host:
        host = host[7:]                          # IPv4 reçue sur un socket IPv6
    return host if _PEER_RE.fullmatch(host) else "unknown"


def parse_head(raw, peer_ip):
    """Valide l'en-tête reçu et construit celui transmis au backend.

    Retourne (head, body_length, upgrade). Lève Reject(400) au moindre écart :
    le proxy et le backend doivent lire la MÊME requête, sinon ce que l'un
    prend pour un corps devient une seconde requête pour l'autre.
    """
    if b"\x00" in raw:
        raise Reject(400, "NUL byte in request head")
    if not raw.endswith(b"\r\n\r\n") or _BARE_EOL_RE.search(raw):
        raise Reject(400, "bare CR or LF in request head")
    lines = raw[:-4].split(b"\r\n")
    match = _REQUEST_LINE_RE.fullmatch(lines[0])
    if not match:
        raise Reject(400, "malformed request line")
    method, version = match.group(1), match.group(3)

    kept = []
    content_length = None
    hosts = 0
    connection = []
    upgrades = []
    for line in lines[1:]:
        if line[:1] in (b" ", b"\t"):
            raise Reject(400, "folded header line (obs-fold)")
        name, colon, value = line.partition(b":")
        # Nom vide, espace avant « : », caractère hors « token » : refusés.
        if not colon or not _TOKEN_RE.fullmatch(name):
            raise Reject(400, "malformed header name")
        value = value.strip(b" \t")
        if _CTL_RE.search(value):
            raise Reject(400, "control character in header value")
        lower = name.lower()
        canon = lower.replace(b"_", b"-")
        if canon == b"transfer-encoding":
            raise Reject(400, "Transfer-Encoding is not accepted")
        if canon == b"content-length":
            # Une seule fois, en chiffres ASCII, sous son nom exact : int()
            # accepterait « +5 », « 5 » entouré d'espaces ou « 1_0 ».
            if lower != canon or content_length is not None \
                    or not _LENGTH_RE.fullmatch(value):
                raise Reject(400, "invalid or repeated Content-Length")
            content_length = int(value)
            continue
        if canon in _SPOOFABLE or canon.startswith(_SPOOFABLE_PREFIX):
            continue
        if lower == b"connection":
            connection += [token.strip(b" \t").lower() for token in value.split(b",")]
            continue
        if lower == b"upgrade":
            upgrades.append(value.lower())
            continue
        if lower in _HOP_BY_HOP:
            continue
        if lower == b"host":
            hosts += 1
        kept.append(name + b": " + value)
    if hosts > 1 or (hosts == 0 and version == b"HTTP/1.1"):
        raise Reject(400, "Host header missing or repeated")

    # Une demande d'upgrade WebSocket est un GET HTTP/1.1 sans corps. Toute
    # autre requête perd ses en-têtes Upgrade / Connection.
    upgrade = (method == b"GET" and version == b"HTTP/1.1" and not content_length
               and b"upgrade" in connection and upgrades == [b"websocket"])

    out = [lines[0]] + kept      # ligne de requête transmise à l'octet près
    if content_length is not None:
        out.append(b"Content-Length: %d" % content_length)
    address = peer_ip.encode("ascii")
    out += [b"X-Real-IP: " + address,
            b"X-Forwarded-For: " + address,
            b"X-Forwarded-Proto: http"]
    if upgrade:
        out += [b"Connection: Upgrade", b"Upgrade: websocket"]
    else:
        out.append(b"Connection: close")
    return b"\r\n".join(out) + b"\r\n\r\n", content_length or 0, upgrade


async def read_head(reader):
    """Lit l'en-tête de requête. Retourne (head, reste déjà reçu), ou
    (None, b"") si le client ferme sans avoir rien envoyé.

    Les fins de ligne nues sont refusées au fil de l'arrivée des octets : un
    en-tête terminé par « \\n\\n » ne contient jamais « \\r\\n\\r\\n » et ferait
    sinon attendre HEAD_TIMEOUT.
    """
    buf = bytearray()
    checked = 0                  # buf[:checked] : fins de ligne déjà contrôlées
    while True:
        chunk = await reader.read(CHUNK)
        if not chunk:
            if not buf:
                return None, b""
            raise Reject(400, "connection closed inside the request head")
        buf += chunk
        end = buf.find(b"\r\n\r\n", max(0, checked - 3))
        stop = end + 4 if end != -1 else len(buf)
        if end == -1 and buf[stop - 1] == 0x0D:
            stop -= 1            # CR final : son LF est peut-être en route
        if _BARE_EOL_RE.search(buf, checked, stop):
            raise Reject(400, "bare CR or LF in request head")
        checked = stop
        if end != -1:
            if end + 4 > MAX_HEAD:
                raise Reject(431, "request head too large")
            return bytes(buf[:end + 4]), bytes(buf[end + 4:])
        if len(buf) > MAX_HEAD:
            raise Reject(431, "request head too large")


async def read_response_head(reader):
    """En-tête de la réponse du backend à une demande d'upgrade."""
    buf = bytearray()
    while True:
        chunk = await reader.read(CHUNK)
        if not chunk:
            raise Reject(502, "backend closed before answering the upgrade request")
        buf += chunk
        end = buf.find(b"\r\n\r\n")
        if end != -1:
            return bytes(buf[:end + 4]), bytes(buf[end + 4:])
        if len(buf) > MAX_HEAD:
            raise Reject(502, "oversized answer to the upgrade request")


async def discard(reader, limit):
    """Lit et jette jusqu'à la fin du flux ; s'arrête au-delà de `limit`."""
    seen = 0
    while seen <= limit:
        data = await reader.read(CHUNK)
        if not data:
            return
        seen += len(data)


async def close_gracefully(reader, writer):
    """Ferme en laissant au client le temps de lire la réponse.

    Fermer un socket dont le tampon de réception n'est pas vide envoie un RST,
    qui peut détruire la réponse avant sa lecture : on ferme d'abord
    l'écriture, puis on vide ce que le client envoie encore, dans la limite
    de LINGER_TIMEOUT et de MAX_IGNORED.
    """
    try:
        await asyncio.wait_for(writer.drain(), LINGER_TIMEOUT)
        if writer.can_write_eof():
            writer.write_eof()
        await asyncio.wait_for(discard(reader, MAX_IGNORED), LINGER_TIMEOUT)
    except (asyncio.TimeoutError, OSError):
        pass
    finally:
        writer.close()


async def refuse(reader, writer, status, why, peer_ip):
    """Répond par une erreur et ferme. Le motif va au journal, pas au client."""
    log(f"{peer_ip} {'refused' if status < 500 else 'error'}: {status} {why}")
    reason = _REASONS[status]
    body = f"{status} {reason}\n".encode("ascii")
    writer.write(b"HTTP/1.1 %d %s\r\nContent-Type: text/plain; charset=utf-8\r\n"
                 b"Content-Length: %d\r\nConnection: close\r\n\r\n"
                 % (status, reason.encode("ascii"), len(body)) + body)
    await close_gracefully(reader, writer)


async def send_body(client_reader, backend_writer, rest, body_length):
    """Transmet exactement body_length octets de corps, puis surveille le client.

    Rien d'autre ne part vers le backend : ce que le client envoie après sa
    requête (requête suivante en pipeline, tentative de contrebande) est lu
    et jeté. Retourne CLIENT_GONE si le client a coupé ou insiste hors
    requête, BACKEND_GONE si le backend n'accepte plus de données.
    """
    remaining = body_length
    data = rest
    while remaining > 0:
        if not data:
            try:
                data = await client_reader.read(CHUNK)
            except OSError:
                return CLIENT_GONE
            if not data:
                return CLIENT_GONE           # corps tronqué
        part, data = data[:remaining], data[remaining:]
        remaining -= len(part)
        try:
            backend_writer.write(part)
            await backend_writer.drain()
        except OSError:
            return BACKEND_GONE
    ignored = len(data)
    while ignored <= MAX_IGNORED:
        try:
            data = await client_reader.read(CHUNK)
        except OSError:
            return CLIENT_GONE
        if not data:
            return CLIENT_GONE
        ignored += len(data)
    return CLIENT_GONE


async def copy_stream(reader, writer, idle=None):
    """Copie reader → writer jusqu'à la fin du flux (ou `idle` s de silence)."""
    while True:
        try:
            data = await asyncio.wait_for(reader.read(CHUNK), idle)
        except asyncio.TimeoutError:
            return
        if not data:
            return
        writer.write(data)
        await writer.drain()


async def relay_request(client_reader, client_writer, backend_reader,
                        backend_writer, rest, body_length, idle=None):
    """Requête ordinaire : le corps monte pendant que la réponse descend
    (100 Continue, réponse anticipée 401/413), jusqu'à la fermeture par le
    backend."""
    upload = asyncio.ensure_future(
        send_body(client_reader, backend_writer, rest, body_length))
    download = asyncio.ensure_future(
        copy_stream(backend_reader, client_writer, idle))
    try:
        await asyncio.wait({upload, download}, return_when=asyncio.FIRST_COMPLETED)
        if not download.done() and upload.result() == BACKEND_GONE:
            # Le backend ne lit plus le corps : sa réponse reste à transmettre.
            await asyncio.wait({download}, timeout=LINGER_TIMEOUT)
        answered = (download.done() and not download.cancelled()
                    and download.exception() is None)
    finally:
        upload.cancel()
        download.cancel()
        await asyncio.gather(upload, download, return_exceptions=True)
    if answered:
        await close_gracefully(client_reader, client_writer)


async def pipe(reader, writer):
    """Tunnel WebSocket : copie un sens jusqu'à la fin, puis ferme l'autre côté."""
    try:
        while True:
            data = await reader.read(CHUNK)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except OSError:
        pass
    finally:
        try:
            writer.close()
            await writer.wait_closed()
        except Exception:
            pass


async def relay_upgrade(client_reader, client_writer, backend_reader,
                        backend_writer, rest, peer_ip):
    """Demande d'upgrade WebSocket : tunnel seulement si le backend répond 101.

    Sans cette vérification, ajouter « Upgrade: websocket » à une requête
    quelconque suffirait à obtenir un tunnel brut vers le backend, puis à y
    envoyer des requêtes portant leur propre X-Real-IP.
    """
    await backend_writer.drain()
    try:
        raw, extra = await asyncio.wait_for(
            read_response_head(backend_reader), UPGRADE_TIMEOUT)
    except asyncio.TimeoutError:
        await refuse(client_reader, client_writer, 504,
                     "no answer to the upgrade request", peer_ip)
        return
    except Reject as exc:
        await refuse(client_reader, client_writer, exc.status, exc.why, peer_ip)
        return
    client_writer.write(raw + extra)
    status = _STATUS_RE.match(raw)
    if status and status.group(1) == b"101":
        if rest:
            backend_writer.write(rest)
        await asyncio.gather(pipe(client_reader, backend_writer),
                             pipe(backend_reader, client_writer))
        return
    # Upgrade refusé : une réponse HTTP ordinaire, sur une connexion que le
    # backend peut garder ouverte. Elle est relayée tant qu'il parle ; plus
    # rien ne lui est transmis.
    await relay_request(client_reader, client_writer, backend_reader,
                        backend_writer, b"", 0, idle=REFUSED_UPGRADE_IDLE)


async def handle(client_reader, client_writer):
    task = asyncio.current_task()
    CONNECTIONS.add(task)
    peer_ip = peer_address(client_writer)
    backend_writer = None
    try:
        client_writer.transport.set_write_buffer_limits(high=262144)
        try:
            raw, rest = await asyncio.wait_for(read_head(client_reader), HEAD_TIMEOUT)
            if raw is None:
                return               # connexion fermée sans requête
            head, body_length, upgrade = parse_head(raw, peer_ip)
        except asyncio.TimeoutError:
            await refuse(client_reader, client_writer, 408,
                         "request head not received in time", peer_ip)
            return
        except Reject as exc:
            await refuse(client_reader, client_writer, exc.status, exc.why, peer_ip)
            return
        try:
            backend_reader, backend_writer = await asyncio.wait_for(
                asyncio.open_connection(*BACKEND), CONNECT_TIMEOUT)
        except asyncio.TimeoutError:
            await refuse(client_reader, client_writer, 504,
                         "backend connection timed out", peer_ip)
            return
        except OSError as exc:
            await refuse(client_reader, client_writer, 502,
                         f"backend unreachable ({os_reason(exc)})", peer_ip)
            return
        backend_writer.transport.set_write_buffer_limits(high=262144)
        backend_writer.write(head)
        if upgrade:
            await relay_upgrade(client_reader, client_writer, backend_reader,
                                backend_writer, rest, peer_ip)
        else:
            await relay_request(client_reader, client_writer, backend_reader,
                                backend_writer, rest, body_length)
    except asyncio.CancelledError:
        raise
    except OSError as exc:
        log(f"{peer_ip} connection lost ({os_reason(exc)})")
    except Exception as exc:
        log(f"{peer_ip} handler error: {type(exc).__name__}: {exc}")
        traceback.print_exc()
    finally:
        CONNECTIONS.discard(task)
        for writer in (backend_writer, client_writer):
            if writer is not None:
                try:
                    writer.close()
                except Exception:
                    pass


def _env_id(name):
    """Identifiant numérique non nul lu dans l'environnement, sinon 0."""
    value = os.environ.get(name, "")
    return int(value) if _ID_RE.fullmatch(value) else 0


def drop_privileges():
    """Quitte root une fois le port ouvert ; retourne la ligne à journaliser.

    Cible : le compte qui a lancé sudo (SUDO_UID / SUDO_GID), sinon « nobody ».
    Lève RuntimeError si le process resterait root : mieux vaut ne pas
    démarrer que d'analyser du HTTP venu du réseau avec tous les droits.
    """
    if not hasattr(os, "geteuid") or os.geteuid() != 0:
        return "privileges: not root, nothing to drop"
    uid, gid = _env_id("SUDO_UID"), _env_id("SUDO_GID")
    origin = "SUDO_UID/SUDO_GID"
    if not uid or not gid:
        try:
            entry = pwd.getpwnam("nobody")
        except (AttributeError, KeyError):
            entry = None
        if entry is None or not entry.pw_uid or not entry.pw_gid:
            raise RuntimeError(
                "running as root with no account to drop to "
                "(SUDO_UID/SUDO_GID absent or 0, no usable 'nobody' account)")
        uid, gid, origin = entry.pw_uid, entry.pw_gid, "nobody"
    os.setgroups([])
    os.setgid(gid)
    os.setuid(uid)
    if os.getuid() != uid or os.geteuid() != uid \
            or os.getgid() != gid or os.getegid() != gid:
        raise RuntimeError("privilege drop did not take effect")
    try:
        os.setuid(0)
    except OSError:
        pass
    else:
        raise RuntimeError("root could be regained after the privilege drop")
    return f"privileges: dropped root -> uid={uid} gid={gid} ({origin})"


def _address(sockname):
    host, port = sockname[0], sockname[1]
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


async def serve(listen_host, listen_port):
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    # Port ouvert (bind) mais pas encore servi : root n'est plus nécessaire,
    # et aucune connexion n'est acceptée avant start_serving().
    server = await asyncio.start_server(handle, listen_host, listen_port,
                                        backlog=256, start_serving=False)
    try:
        log(drop_privileges())
        await server.start_serving()
        bound = ", ".join(_address(sock.getsockname()) for sock in server.sockets)
        log(f"HTTP proxy listening on {bound} -> {BACKEND[0]}:{BACKEND[1]}")
        await stop.wait()
        log("Shutting down server...")
    finally:
        server.close()
        # Les WebSockets vivent longtemps : on coupe les connexions en cours
        # plutôt que d'attendre que chaque client parte.
        pending = list(CONNECTIONS)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.wait(pending, timeout=5)


def run(argv):
    global BACKEND
    if len(argv) != 5:
        print("usage: proxy BACKEND_HOST BACKEND_PORT LISTEN_HOST LISTEN_PORT",
              file=sys.stderr)
        return 2
    BACKEND = (argv[1], int(argv[2]))
    try:
        asyncio.run(serve(argv[3], int(argv[4])))
    except KeyboardInterrupt:
        log("Interrupted by user")
    except Exception as exc:
        log(f"FATAL: {type(exc).__name__}: {exc}")
        traceback.print_exc()
        return 1
    log("Proxy stopped")
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.argv))
PYEOF
    chmod 0400 "$PROXY_PY"

    # « -I » (mode isolé) : ni le répertoire du script — logs/000, inscriptible
    # par l'utilisateur —, ni le site utilisateur, ni PYTHONPATH n'entrent dans
    # sys.path. Sans lui, un « asyncio.py » déposé à côté du script était
    # importé par le python lancé sous sudo.
    if [ "$LISTEN_PORT" -lt 1024 ] && [ "$(uname)" = "Linux" ]; then
        sudo nohup python3 -I "$PROXY_PY" "$BACKEND_HOST" "$BACKEND_PORT" "$LISTEN_HOST" "$LISTEN_PORT" \
            >> "$LOG_DIR/proxy.log" 2>&1 &
        sleep 1
        # Find the actual python3 PID (sudo forks)
        PROXY_PID=$(sudo lsof -ti :$LISTEN_PORT 2>/dev/null | head -1)
    else
        nohup python3 -I "$PROXY_PY" "$BACKEND_HOST" "$BACKEND_PORT" "$LISTEN_HOST" "$LISTEN_PORT" \
            >> "$LOG_DIR/proxy.log" 2>&1 &
        PROXY_PID=$!
        sleep 1
    fi

    if [ -n "$PROXY_PID" ] && proxy_pid_alive "$PROXY_PID"; then
        echo "$PROXY_PID" > "$PID_FILE"
        log_ok "Proxy running on http://$LISTEN_HOST:$LISTEN_PORT (PID: $PROXY_PID)"
    else
        log_error "Proxy failed to start. Check $LOG_DIR/proxy.log"
        exit 1
    fi
}

do_stop() {
    local pid=""
    refuse_symlinked_pid_file
    if [ ! -f "$PID_FILE" ]; then
        log_warn "No PID file found"
        return
    fi
    IFS= read -r pid < "$PID_FILE" || true
    if ! [[ "$pid" =~ $PROXY_PID_RE ]]; then
        log_warn "PID file does not contain a PID — nothing signalled"
    elif is_proxy_pid "$pid"; then
        # Le proxy a quitté root après l'ouverture du port : kill suffit. sudo
        # ne sert qu'à un proxy resté root (lancé avant le durcissement) ou
        # passé sous « nobody ».
        if kill "$pid" 2>/dev/null || sudo kill "$pid" 2>/dev/null; then
            log_ok "Proxy stopped (PID: $pid)"
        else
            log_warn "Proxy not running (PID: $pid)"
        fi
    elif [ ! -r /proc/self/cmdline ]; then
        log_warn "Cannot verify PID $pid without /proc — refusing to signal it (check it, then stop it by hand)"
    elif [ -e "/proc/$pid" ]; then
        log_warn "PID $pid is not a proxy started by this script (python running $LOG_DIR/.proxy.*.py) — refusing to signal it"
    else
        log_warn "Proxy not running (PID: $pid)"
    fi
    mv "$PID_FILE" "$PID_FILE.old" 2>/dev/null || true
}

show_help() {
    echo "Usage: $0 <start|stop>"
    echo ""
    echo "  Reverse proxy $LISTEN_HOST:$LISTEN_PORT → $BACKEND_HOST:$BACKEND_PORT"
    echo "  Clear-text HTTP — for TLS, use the nginx config under web/nginx/"
    echo ""
    echo "  $0 start   Start the proxy"
    echo "  $0 stop    Stop the proxy"
}

case "$1" in
    start)  do_start ;;
    stop)   do_stop ;;
    -h|--help|help|"") show_help ;;
    *)      log_error "Unknown action: $1"; show_help; exit 1 ;;
esac
