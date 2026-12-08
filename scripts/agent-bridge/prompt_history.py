"""Format du fichier prompts/…/<id>.history — source unique (pont + backend).

Décision opérateur du 2026-11-26. Chaque prompt est un bloc :

    U- 2026-11-26 09:02:11
    U: relis les consignes de 325-125
    U: puis dis-moi ce qui manque pour le lot 382
    U-

    A- 2026-11-26 09:05:47 de 325-125
    A: Lot 382 republié à 09:04.
    A-

- U : tapé à la main par l'opérateur dans le dashboard (seul écrivain U) ;
- A : tout ce qui arrive par le bus (autre agent, pont au démarrage, watchdog,
  crontab…) ; l'ouverture porte « de <expéditeur> ». L'expéditeur `cli` reste
  A : `send.sh` le met dès que $TMUX est vide, ce qui est le cas du shell des
  agents Claude Code (674 messages « [cli] » relevés le 2026-11-26, surtout
  des relais d'agents).

Une ligne vide du message devient « U: » seule. Un message d'une seule ligne
garde le cadre (3 lignes). Les deux sortes sont toujours écrites : le filtre
user/agent/both ne change que l'affichage.

Les anciennes lignes « AAAA-MM-JJ HH:MM[:SS] | texte » (et leurs lignes de
suite sans date) restent lisibles : source inconnue, visibles seulement avec
le filtre both.
"""

import fcntl
import os
import re
from datetime import datetime
from pathlib import Path

KINDS = ("U", "A")
VIEWS = ("user", "agent", "both")
DEFAULT_VIEW = "both"
VIEW_LIMIT = 100

_VIEW_KIND = {"user": "U", "agent": "A"}
_VIEW_MARKER = {"user": b"U- ", "agent": b"A- "}
_OPEN_RE = re.compile(
    r"^([UA])- (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})(?: de (\S+))?$")
_SENDER_BAD = re.compile(r"[^A-Za-z0-9_.:@-]")
_SENDER_MAX = 64
_TAIL_CHUNK = 1 << 20


def split_lines(text):
    """Découpe sur les seuls retours à la ligne (\\n, \\r\\n, \\r).

    Pas str.splitlines() : il coupe aussi sur U+2028, \\x0c… qu'un prompt
    peut contenir ; écriture et lecture doivent couper au même endroit.
    """
    return text.replace("\r\n", "\n").replace("\r", "\n").split("\n")


def clean_sender(sender):
    """Expéditeur sûr pour l'en-tête : une seule « ligne », sans espace."""
    value = _SENDER_BAD.sub("_", str(sender or "").strip())
    return value[:_SENDER_MAX]


def _now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _block(kind, ts, sender, lines):
    head = f"{kind}- {ts}"
    if kind == "A" and sender:
        head += f" de {sender}"
    body = [f"{kind}: {line}" if line else f"{kind}:" for line in lines]
    return [head, *body, f"{kind}-"]


def format_entry(kind, text, sender=None, ts=None):
    """Bloc complet (terminé par un saut de ligne) pour un prompt."""
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}: {kind!r}")
    lines = split_lines(str(text or "").strip("\r\n"))
    return "\n".join(_block(kind, ts or _now(), clean_sender(sender), lines)) + "\n"


def append_entry(path, kind, text, sender=None):
    """Ajoute un bloc en une seule écriture verrouillée.

    Le pont et le dashboard écrivent dans le même fichier : flock + O_APPEND
    empêchent deux blocs de s'entrelacer.
    """
    data = format_entry(kind, text, sender).encode("utf-8", errors="replace")
    fd = os.open(str(path), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o666)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]
    finally:
        os.close(fd)


def _legacy_head(line):
    """Ancienne entrée « date | texte » (même règle que l'ancien lecteur)."""
    return line[:4].isdigit() and " | " in line[:25]


def _is_head(line):
    return bool(_OPEN_RE.match(line)) or _legacy_head(line)


def parse(text, partial_head=False):
    """Liste des messages : {kind: 'U'|'A'|'', ts, sender, lines}.

    kind '' = ancienne entrée (source inconnue). partial_head : le texte
    commence au milieu du fichier — sa première ligne (peut-être coupée) et
    tout ce qui précède le premier en-tête sont ignorés.
    """
    lines = split_lines(text)
    if partial_head:
        first = next((i for i in range(1, len(lines)) if _is_head(lines[i])),
                     len(lines))
        lines = lines[first:]
    entries = []
    current = None        # bloc U/A ouvert
    legacy_open = False   # la dernière entrée ancienne accepte des suites
    for line in lines:
        if current is not None:
            kind = current["kind"]
            if line == f"{kind}-":
                entries.append(current)
                current = None
                continue
            if line == f"{kind}:":
                current["lines"].append("")
                continue
            if line.startswith(f"{kind}: "):
                current["lines"].append(line[3:])
                continue
            # Bloc non fermé : on le garde tel quel et on relit la ligne.
            entries.append(current)
            current = None
        match = _OPEN_RE.match(line)
        if match:
            current = {"kind": match.group(1), "ts": match.group(2),
                       "sender": match.group(3) or "", "lines": []}
            legacy_open = False
            continue
        if _legacy_head(line):
            ts, body = line.split(" | ", 1)
            entries.append({"kind": "", "ts": ts.strip(), "sender": "",
                            "lines": [body]})
            legacy_open = True
            continue
        if not line.strip():
            continue
        if legacy_open:
            entries[-1]["lines"].append(line)
        else:
            entries.append({"kind": "", "ts": "", "sender": "", "lines": [line]})
            legacy_open = True
    if current is not None:
        entries.append(current)
    return entries


def matches(entry, view):
    kind = _VIEW_KIND.get(view)
    return kind is None or entry["kind"] == kind


def read_tail(path, view=DEFAULT_VIEW, limit=VIEW_LIMIT):
    """Les `limit` derniers messages du filtre, sans lire tout le fichier.

    Lecture par la fin, fenêtre doublée tant qu'il manque des messages
    (certains .history dépassent 30 Mo).
    """
    if view not in VIEWS:
        raise ValueError(f"view must be one of {VIEWS}: {view!r}")
    limit = max(1, int(limit))
    try:
        size = Path(path).stat().st_size
    except OSError:
        return []
    if size == 0:
        return []
    window = min(size, _TAIL_CHUNK)
    marker = _VIEW_MARKER.get(view)
    with open(path, "rb") as fh:
        while True:
            start = size - window
            fh.seek(start)
            raw = fh.read(window)
            if marker and not (raw.startswith(marker) or b"\n" + marker in raw):
                # Aucun bloc de cette sorte dans la fenêtre (ancien fichier) :
                # inutile d'analyser ligne à ligne.
                selected = []
            else:
                text = raw.decode("utf-8", errors="replace")
                selected = [e for e in parse(text, partial_head=start > 0)
                            if matches(e, view)]
            if len(selected) >= limit or start == 0:
                return selected[-limit:]
            window = min(size, window * 2)


def render(entry):
    """Lignes d'affichage d'un message, au format du fichier."""
    if entry["kind"] in KINDS:
        return _block(entry["kind"], entry["ts"], entry["sender"], entry["lines"])
    lines = list(entry["lines"]) or [""]
    if entry["ts"]:
        lines[0] = f"{entry['ts']} | {lines[0]}"
    return lines


def last_entry_line(path):
    """« date | première ligne » du dernier message daté, ou "".

    Rappel injecté au redémarrage et après compaction (« Dernière ligne de
    ton historique »), même forme qu'avec l'ancien format.
    """
    for entry in reversed(read_tail(path, DEFAULT_VIEW, limit=20)):
        if not entry["ts"]:
            continue
        first = next((line for line in entry["lines"] if line.strip()), "")
        return f"{entry['ts']} | {first}"
    return ""
