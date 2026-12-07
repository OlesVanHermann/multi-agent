"""
Fixtures partagées pour les tests 345-output
Complémente tests/conftest.py du projet principal

EF-001, EF-002, EF-003, EF-004 — Fixtures pour mocks Redis, tmux, CDP
"""
import pytest
import os
import sys
import subprocess
import time
from unittest.mock import MagicMock, patch

# Add paths — R-SYMLINKPROOF: robust path resolution via marker search
def _find_project_root(start, markers=('CLAUDE.md', '.git')):
    """Remonte les répertoires jusqu'à trouver un marqueur du projet (R-SYMLINKPROOF)."""
    current = os.path.realpath(start)
    while current != os.path.dirname(current):
        if any(os.path.exists(os.path.join(current, m)) for m in markers):
            return current
        current = os.path.dirname(current)
    raise FileNotFoundError(f"Marqueur {markers} introuvable en remontant depuis {start}")

_BASE = _find_project_root(os.path.dirname(os.path.realpath(__file__)))
sys.path.insert(0, os.path.join(_BASE, 'scripts', 'agent-bridge'))


@pytest.fixture(scope="session")
def redis_client():
    """Client vers un redis-server privé éphémère (port libre, sans
    persistance). Skip si le binaire redis-server est absent."""
    import shutil
    import socket
    if shutil.which("redis-server") is None:
        pytest.skip("redis-server absent")
    redis_mod = pytest.importorskip("redis")
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    proc = subprocess.Popen(
        ["redis-server", "--port", str(port), "--bind", "127.0.0.1",
         "--save", "", "--appendonly", "no"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    client = redis_mod.Redis(host="127.0.0.1", port=port, decode_responses=True)
    deadline = time.time() + 10
    while True:
        try:
            client.ping()
            break
        except redis_mod.exceptions.ConnectionError:
            if time.time() > deadline:
                proc.terminate()
                pytest.skip("redis-server n'a pas démarré")
            time.sleep(0.1)
    yield client
    proc.terminate()
    proc.wait(timeout=5)


@pytest.fixture
def mock_tmux_session():
    """Session tmux jetable réelle (skip si tmux absent)."""
    import shutil
    if shutil.which("tmux") is None:
        pytest.skip("tmux absent")
    name = f"pytest-tmux-{os.getpid()}-{int(time.time() * 1000) % 100000}"
    subprocess.run(["tmux", "new-session", "-d", "-s", name], check=True)
    yield name
    subprocess.run(["tmux", "kill-session", "-t", name], capture_output=True)


@pytest.fixture
def sample_messages():
    """Messages legacy (List A:inject:{id}) dans les formats supportés."""
    return {
        'with_from': "FROM:100|go example.com",
        'simple': "Hello agent",
        'with_type': "FROM:300|DONE SUCCESS",
    }


@pytest.fixture
def mock_redis_client():
    """Mock Redis client with common operations pre-configured"""
    client = MagicMock()
    client.ping.return_value = True
    client.get.return_value = None
    client.set.return_value = True
    client.delete.return_value = 1
    client.keys.return_value = []
    client.hset.return_value = True
    client.hgetall.return_value = {}
    client.xadd.return_value = "1-0"
    client.xread.return_value = None
    client.blpop.return_value = None
    client.rpush.return_value = 1
    return client


@pytest.fixture
def mock_websocket():
    """Mock WebSocket connection for CDP tests"""
    ws = MagicMock()
    ws.send = MagicMock()
    ws.recv = MagicMock(return_value='{"id": 1, "result": {}}')
    ws.close = MagicMock()
    ws.settimeout = MagicMock()
    return ws


@pytest.fixture
def sample_cdp_responses():
    """Sample CDP response data for testing"""
    import json
    return {
        'empty': json.dumps({"id": 1, "result": {}}),
        'string_value': json.dumps({
            "id": 1,
            "result": {"result": {"type": "string", "value": "test"}}
        }),
        'bool_true': json.dumps({
            "id": 1,
            "result": {"result": {"type": "boolean", "value": True}}
        }),
        'bool_false': json.dumps({
            "id": 1,
            "result": {"result": {"type": "boolean", "value": False}}
        }),
        'coords': json.dumps({
            "id": 1,
            "result": {"result": {"type": "object", "value": {"x": 100, "y": 200}}}
        }),
        'null_value': json.dumps({
            "id": 1,
            "result": {"result": {"type": "object", "value": None}}
        }),
        'error': json.dumps({
            "id": 1,
            "error": {"message": "Element not found"}
        }),
        'screenshot': json.dumps({
            "id": 1,
            "result": {"data": "iVBORw0KGgo="}  # minimal base64
        }),
    }


@pytest.fixture
def agent_bridge_mocks():
    """Common mocks for TmuxAgent initialization"""
    with patch('agent.subprocess.run') as mock_run, \
         patch('agent.redis.Redis') as mock_redis_cls:
        mock_redis_instance = MagicMock()
        mock_redis_instance.ping.return_value = True
        mock_redis_cls.return_value = mock_redis_instance
        mock_run.return_value = MagicMock(returncode=0, stdout="10\n")
        yield {
            'run': mock_run,
            'redis_cls': mock_redis_cls,
            'redis': mock_redis_instance,
        }


# ── Suite rapide (v3.3.0) ────────────────────────────────────────────────
# Cinq fichiers pilotent de vrais tmux / CLI factices avec des attentes
# réelles : ~500 s sur les ~620 s de la suite (mesure mx9, 2026-11-27,
# --durations). Ils portent le marqueur « slow » :
#
#   python3 -m pytest tests/ -m "not slow"    # intégration d'un patch
#   python3 -m pytest tests/                  # tout (hub-release.sh)
#
# Liste tenue ici, en un seul endroit ; un test isolé peut aussi porter
# @pytest.mark.slow. Le marqueur est déclaré ici et non dans pytest.ini seul :
# pytest.ini n'est pas synchronisé par upgrade.sh.
SLOW_TEST_FILES = frozenset({
    "test_agent_session_resume.py",
    "test_codex_picker.py",
    "test_agent_new_session.py",
    "test_agent_update_resume.py",
    "test_e2e_bridge.py",
})


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        'slow: tests longs (tmux, CLI factices, attentes réelles) — '
        'exclus par -m "not slow"')


def pytest_collection_modifyitems(config, items):
    for item in items:
        if os.path.basename(str(item.fspath)) in SLOW_TEST_FILES:
            item.add_marker(pytest.mark.slow)
