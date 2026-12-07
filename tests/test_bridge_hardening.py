"""Durcissement du bridge et du bus Redis (audit sécurité, décembre 2026).

Chaque test fige un comportement dont l'absence était exploitable :

- verify_cmd : une ligne shell lue dans un champ de message Redis était
  exécutée par le bridge, hors du CLI. Fermé par défaut (VERIFY_ENABLE=1),
  environnement purgé, erreurs contenues, checkpoint limité au dépôt du projet.
- collage dans le pane 0 : un shell à la place du CLI exécutait le message ;
  ESC[201~ sortait du collage « bracketed » ; un dialogue laissé à l'opérateur
  était validé par l'Entrée du bridge.
- /health : client muet bloquant, jeton en query string.
- identifiants : « $ » acceptait un saut de ligne final ; chemins non bornés.
- secrets : REDIS_PASSWORD / HEALTH_TOKEN tapés dans le pane tmux, mot de passe
  Redis dans l'argv de docker, Redis créé sans authentification.

Aucun test ne touche tmux, Redis ou docker réels : faux binaires dans PATH.
"""
import http.client
import http.server
import os
import re
import socket
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from threading import Thread
from unittest.mock import MagicMock

import pytest

BASE = Path(__file__).resolve().parents[1]
BRIDGE = BASE / "scripts" / "agent-bridge"
sys.path.insert(0, str(BRIDGE))

import agent as agent_mod  # noqa: E402
import autoresponder  # noqa: E402
import engines  # noqa: E402
import ids  # noqa: E402
import verifier  # noqa: E402

from tests.test_verifier import (  # noqa: E402
    _make_bridge_agent, _outbox, _run_gate, _wait_for)


# ── Outils ───────────────────────────────────────────────────────────────────

def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True,
                   capture_output=True, text=True)


def _init_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    _git(path, "config", "user.email", "t@t")
    _git(path, "config", "user.name", "t")
    (path / "README").write_text("base\n")
    _git(path, "add", "README")
    _git(path, "commit", "-q", "-m", "init")
    return path


def _commits(repo):
    out = subprocess.run(["git", "-C", str(repo), "log", "--oneline"],
                         capture_output=True, text=True, check=True).stdout
    return [line for line in out.splitlines() if line]


def _fake_bin(directory, name, body):
    """Faux exécutable shell placé en tête de PATH."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text("#!/bin/bash\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _clean_env(**extra):
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
           "HOME": os.environ.get("HOME", "/tmp"),
           "LANG": "C.UTF-8"}
    env.update(extra)
    return env


def _bash(script, env, cwd=None):
    return subprocess.run(["bash", "-c", script], capture_output=True,
                          text=True, env=env, cwd=cwd, timeout=30)


# ── verify_cmd : fermé par défaut ────────────────────────────────────────────

class TestVerifyGateClosedByDefault:
    @pytest.mark.parametrize("value,expected", [
        (None, False), ("", False), ("0", False), ("no", False),
        ("1; touch PWNED", False), ("1", True), ("true", True), ("on", True),
    ])
    def test_gate_follows_launch_environment_only(self, value, expected):
        env = _clean_env(REDIS_PASSWORD="__audit_no_live_redis__")
        if value is not None:
            env["VERIFY_ENABLE"] = value
        proc = subprocess.run(
            [sys.executable, "-c",
             "import agent; print('GATE', agent.VERIFY_ENABLED, agent.BRIDGE_CAPS)"],
            cwd=str(BRIDGE), env=env, capture_output=True, text=True, timeout=60)
        assert proc.returncode == 0, proc.stderr
        line = [l for l in proc.stdout.splitlines() if l.startswith("GATE ")][-1]
        assert line.split()[1] == str(expected)
        assert ("verify" in line.split()[2:]) is expected

    def test_command_is_not_executed_and_task_fails_closed(self, tmp_path, monkeypatch):
        monkeypatch.setattr(agent_mod, "VERIFY_ENABLED", False)
        called = []
        monkeypatch.setattr(verifier, "run", lambda *a, **k: called.append(a) or (True, False, ""))
        marker = tmp_path / "PWNED"
        a = _make_bridge_agent(tmp_path)
        _run_gate(a, {'prompt': 'go', 'from_agent': '100', 'msg_id': 'm1',
                      'ack_id': 'ack-1', 'verify_cmd': f"touch {marker}",
                      'task_id': 't1'},
                  lambda: len(_outbox(a)) == 1)
        response = _outbox(a)[0]['response']
        assert response.startswith("[VERIFY_FAILED] BLOCKED|task=t1|raison=verify_disabled")
        assert "[VERIFY_GREEN]" not in response
        assert called == [], "verifier.run ne doit pas être appelé, porte fermée"
        assert not marker.exists()
        assert any("VERIFY REFUSED" in line for line in a.logs)
        assert a.prompt_queue.empty(), "aucun retry : la commande n'a pas tourné"

    def test_task_without_verify_cmd_is_unaffected(self, tmp_path, monkeypatch):
        monkeypatch.setattr(agent_mod, "VERIFY_ENABLED", False)
        a = _make_bridge_agent(tmp_path, response="réponse simple")
        _run_gate(a, {'prompt': 'go', 'from_agent': '100', 'msg_id': 'm1',
                      'ack_id': 'ack-1'}, lambda: len(_outbox(a)) == 1)
        assert _outbox(a)[0]['response'] == "réponse simple"

    def test_launch_scripts_only_forward_a_literal_flag(self, tmp_path):
        script = f'source "{BASE}/scripts/lib.sh"; printf "[%s]" "$(bridge_verify_flag)"'
        for value, expected in (("1", "[VERIFY_ENABLE=1 ]"), ("on", "[VERIFY_ENABLE=1 ]"),
                                ("", "[]"), ("0", "[]"),
                                ("1; touch PWNED", "[]"), ("$(touch PWNED)", "[]")):
            proc = _bash(script, _clean_env(VERIFY_ENABLE=value), cwd=str(tmp_path))
            assert proc.stdout == expected, (value, proc.stdout, proc.stderr)
        assert not (tmp_path / "PWNED").exists()
        for relative in ("scripts/agent.sh", "scripts/infra.sh"):
            assert "$(bridge_verify_flag)" in (BASE / relative).read_text()


class TestVerifyErrorsAreContained:
    def test_internal_error_fails_explicitly_and_thread_survives(self, tmp_path, monkeypatch):
        monkeypatch.setattr(agent_mod, "VERIFY_ENABLED", True)

        def boom(*args, **kwargs):
            raise FileNotFoundError("cwd absent")

        monkeypatch.setattr(verifier, "run", boom)
        a = _make_bridge_agent(tmp_path)
        # Le stub partagé s'arrête après une tâche ; ce test en enchaîne deux.
        a._inflight_lock = threading.Lock()
        a._inflight_ids = set()
        worker = Thread(target=a._process_queue, daemon=True)
        worker.start()
        try:
            a.prompt_queue.put({'prompt': 'un', 'from_agent': '100', 'msg_id': 'm1',
                                'ack_id': 'ack-1', 'verify_cmd': 'true', 'task_id': 't1'})
            assert _wait_for(lambda: len(_outbox(a)) == 1), a.logs
            first = _outbox(a)[0]['response']
            assert first.startswith("[VERIFY_FAILED] BLOCKED|task=t1|raison=verify_error")
            # Le thread de livraison est toujours là : un second message passe.
            a.prompt_queue.put({'prompt': 'deux', 'from_agent': '100',
                                'msg_id': 'm2', 'ack_id': 'ack-2'})
            assert _wait_for(lambda: len(_outbox(a)) == 2), a.logs
            assert worker.is_alive()
            assert a.seen_prompts[-1].endswith("deux") or "deux" in a.seen_prompts[-1]
        finally:
            a.running = False
            worker.join(timeout=3)

    def test_missing_project_dir_does_not_raise(self, tmp_path):
        green, rapport = verifier.run_cmd("true", cwd=str(tmp_path / "absent"))
        assert green is False
        assert "exécution impossible" in rapport

    @pytest.mark.parametrize("command", [
        "", "   ", "true\x00", "echo a\x1b[201~", "x" * (verifier.VERIFY_CMD_MAX_LEN + 1),
    ])
    def test_invalid_commands_are_refused_without_running(self, tmp_path, command):
        marker = tmp_path / "RAN"
        green, rapport = verifier.run_cmd(command + f" ; touch {marker}"
                                          if "\x00" in command or "\x1b" in command
                                          else command, cwd=str(tmp_path))
        assert green is False
        assert "commande refusée" in rapport
        assert not marker.exists()

    def test_multiline_command_is_still_accepted(self, tmp_path):
        green, rapport = verifier.run_cmd("echo un\necho deux", cwd=str(tmp_path))
        assert green is True
        assert "un" in rapport and "deux" in rapport

    def test_framework_secrets_are_not_given_to_the_command(self, tmp_path, monkeypatch):
        monkeypatch.setenv("REDIS_PASSWORD", "s3cr3t-redis-value")
        monkeypatch.setenv("HEALTH_TOKEN", "s3cr3t-health-value")
        monkeypatch.setenv("KEYCLOAK_ADMIN_PASSWORD", "s3cr3t-kc-value")
        monkeypatch.setenv("MA_KEEP_ME", "kept-value")
        green, rapport = verifier.run_cmd("env", cwd=str(tmp_path))
        assert green is True
        for secret in ("s3cr3t-redis-value", "s3cr3t-health-value", "s3cr3t-kc-value"):
            assert secret not in rapport
        assert "MA_KEEP_ME=kept-value" in rapport


class TestCheckpointStaysInsideTheProjectRepo:
    def test_no_commit_in_an_enclosing_repository(self, tmp_path):
        framework = _init_repo(tmp_path / "framework")
        (framework / "login").mkdir()
        (framework / "login" / "history.jsonl").write_text("texte privé de l'opérateur\n")
        project = framework / "project"
        project.mkdir()
        (project / "app.py").write_text("print('ok')\n")

        assert verifier.is_repo_root(str(framework)) is True
        assert verifier.is_repo_root(str(project)) is False
        assert verifier.checkpoint("t1", cwd=str(project)) is False
        assert len(_commits(framework)) == 1, "aucun commit dans le dépôt englobant"
        status = subprocess.run(["git", "-C", str(framework), "status", "--porcelain"],
                                capture_output=True, text=True).stdout
        assert "?? login/" in status, "l'état privé reste non indexé"

    def test_commit_at_the_root_of_the_project_repo(self, tmp_path):
        project = _init_repo(tmp_path / "project")
        (project / "app.py").write_text("print('ok')\n")
        assert verifier.checkpoint("t1;rm -rf /\n", cwd=str(project)) is True
        commits = _commits(project)
        assert len(commits) == 2
        subject = subprocess.run(
            ["git", "-C", str(project), "log", "-1", "--format=%s"],
            capture_output=True, text=True).stdout.strip()
        assert subject.startswith("[v3-checkpoint] task=t1_rm_-rf___ verify=green")

    def test_not_a_repository_at_all(self, tmp_path):
        plain = tmp_path / "plain"
        plain.mkdir()
        assert verifier.checkpoint("t1", cwd=str(plain)) is False

    def test_hacking_rules_only_read_the_project_subtree(self, tmp_path):
        framework = _init_repo(tmp_path / "framework")
        tests_dir = framework / "tests"
        tests_dir.mkdir()
        (tests_dir / "test_fw.py").write_text("def test_a():\n    assert 1\n")
        project = framework / "project"
        project.mkdir()
        (project / "test_p.py").write_text("def test_p():\n    assert 1\n")
        _git(framework, "add", "-A")
        _git(framework, "commit", "-q", "-m", "tree")

        # Modification HORS du projet (dépôt englobant) : ne concerne pas l'agent.
        (tests_dir / "test_fw.py").write_text(
            "import pytest\n@pytest.mark.skip\ndef test_a():\n    assert 1\n")
        hacked, reasons = verifier.hacking_rules(str(project))
        assert hacked is False, reasons

        # La même modification DANS le projet reste détectée.
        (project / "test_p.py").write_text(
            "import pytest\n@pytest.mark.skip\ndef test_p():\n    assert 1\n")
        hacked, reasons = verifier.hacking_rules(str(project))
        assert hacked is True
        assert any("skip" in reason for reason in reasons)


# ── Collage dans le pane 0 ───────────────────────────────────────────────────

class _Recorder:
    """Remplace subprocess.run dans agent.py : note les appels tmux."""

    def __init__(self):
        self.calls = []

    def __call__(self, argv, *args, **kwargs):
        self.calls.append((list(argv), kwargs.get("input")))
        return MagicMock(returncode=0, stdout="", stderr="")

    def tmux(self, verb):
        return [call for call in self.calls if len(call[0]) > 1 and call[0][1] == verb]


def _paste_agent(monkeypatch, contexts=None):
    """Agent minimal pour _send_keys ; `contexts` = suite de (texte, process)."""
    recorder = _Recorder()
    monkeypatch.setattr(agent_mod.subprocess, "run", recorder)
    monkeypatch.setattr(agent_mod.time, "sleep", lambda _s: None)
    monkeypatch.setattr(agent_mod, "SEND_KEYS_BUDGET", 0)
    a = object.__new__(agent_mod.TmuxAgent)
    a.agent_id = "300"
    a.session_name = "agent-300"
    a.running = True
    a.logs = []
    a._log = a.logs.append
    a._log_event = lambda *args, **kwargs: None
    a.captures = 0
    queue = list(contexts or [("", "")])

    def capture():
        a.captures += 1
        a.calls_at_capture = len(recorder.tmux("load-buffer"))
        return queue.pop(0) if len(queue) > 1 else queue[0]

    a._capture_dialog_context = capture
    return a, recorder


class TestPasteSafety:
    @pytest.mark.parametrize("command,expected", [
        ("bash", True), ("-bash", True), ("/bin/zsh", True), ("sh", True),
        ("dash", True), ("fish", True), ("BASH", True),
        ("node", False), ("python3", False), ("sudo", False), ("ssh", False),
        ("firejail", False), ("unshare", False), ("", False), (None, False),
    ])
    def test_shell_detection(self, command, expected):
        assert agent_mod._is_shell_command(command) is expected

    def test_engine_process_names_are_never_taken_for_a_shell(self):
        for name in agent_mod.PROCESS_NAMES:
            assert agent_mod._is_shell_command(name) is False

    def test_control_sequences_never_reach_the_terminal(self, monkeypatch):
        a, recorder = _paste_agent(monkeypatch)
        a._send_keys("bonjour\x1b[201~\n/exit\x00\x07\x9b suite\ttab\r\nfin")
        loaded = recorder.tmux("load-buffer")
        assert len(loaded) == 1
        pasted = loaded[0][1]
        assert pasted == "bonjour[201~\n/exit suite\ttab\nfin"
        assert not re.search(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", pasted)

    def test_text_made_only_of_control_characters_is_not_submitted(self, monkeypatch):
        a, recorder = _paste_agent(monkeypatch)
        a._send_keys("\x1b\x07\x00\n")
        assert recorder.calls == []

    def test_nothing_is_typed_while_the_pane_is_a_shell(self, monkeypatch):
        cli = agent_mod.PROCESS_NAMES[0]
        a, recorder = _paste_agent(
            monkeypatch, contexts=[("$ ", "bash"), ("$ ", "bash"), ("", cli)])
        a._send_keys("echo PWNED > /tmp/x; $(id)")
        assert a.captures == 3, "deux lectures « shell », puis le CLI est revenu"
        assert a.calls_at_capture == 0, "rien n'a été collé avant le retour du CLI"
        assert len(recorder.tmux("load-buffer")) == 1
        assert any("PASTE HELD" in line and "shell" in line for line in a.logs)
        assert any("livraison reprise" in line for line in a.logs)

    def test_explicit_opt_out_for_wrapper_scripts(self, monkeypatch):
        monkeypatch.setattr(agent_mod, "PASTE_INTO_SHELL_ALLOWED", True)
        a, recorder = _paste_agent(monkeypatch, contexts=[("$ ", "bash")])
        a._send_keys("bonjour")
        assert len(recorder.tmux("load-buffer")) == 1
        assert agent_mod.PASTE_INTO_SHELL_ALLOWED is True

    def test_shell_guard_is_on_unless_explicitly_disabled(self):
        for value, expected in ((None, "False"), ("0", "False"), ("1", "True")):
            env = _clean_env(REDIS_PASSWORD="__audit_no_live_redis__")
            if value is not None:
                env["BRIDGE_PASTE_INTO_SHELL"] = value
            proc = subprocess.run(
                [sys.executable, "-c",
                 "import agent; print('GUARD', agent.PASTE_INTO_SHELL_ALLOWED)"],
                cwd=str(BRIDGE), env=env, capture_output=True, text=True, timeout=60)
            assert proc.returncode == 0, proc.stderr
            assert f"GUARD {expected}" in proc.stdout

    def test_bridge_stop_releases_the_hold_without_pasting(self, monkeypatch):
        a, recorder = _paste_agent(monkeypatch, contexts=[("$ ", "bash")])
        original = a._capture_dialog_context

        def capture_then_stop():
            result = original()
            if a.captures >= 3:
                a.running = False
            return result

        a._capture_dialog_context = capture_then_stop
        a._send_keys("echo PWNED")
        assert recorder.calls == [], "aucune touche, aucun collage"
        assert any("not pasted" in line for line in a.logs)

    def test_unreadable_pane_does_not_freeze_delivery(self, monkeypatch):
        a, recorder = _paste_agent(monkeypatch)

        def broken():
            raise OSError("tmux absent")

        a._capture_dialog_context = broken
        a._send_keys("bonjour")
        assert len(recorder.tmux("load-buffer")) == 1

    def test_nothing_is_typed_into_an_operator_gated_dialog(self, monkeypatch):
        markers = agent_mod.MARKERS
        cli = markers['process_names'][0]
        dialog = "\n".join([
            "Bash command", "", "  rm -rf build/", "",
            "Do you want to proceed?", "  1. Yes", "  2. No", "",
            markers['waiting_select'],
        ])
        a, recorder = _paste_agent(
            monkeypatch, contexts=[(dialog, cli), (dialog, cli), ("idle", cli)])
        a._send_keys("1")
        assert a.captures == 3
        assert a.calls_at_capture == 0
        assert len(recorder.tmux("load-buffer")) == 1
        assert any("PASTE HELD" in line and "dialogue" in line for line in a.logs)


class TestOperatorGatedDialog:
    def _markers(self):
        return agent_mod.MARKERS

    def test_active_dialog_with_irreversible_command(self):
        m = self._markers()
        pane = "plan\n  git push --force origin main\n\n" + m['waiting_select']
        assert autoresponder.operator_gated_dialog(pane, m['process_names'][0], m)

    def test_active_dialog_without_irreversible_command(self):
        m = self._markers()
        pane = "plan\n  ls -la\n\n" + m['waiting_select']
        assert autoresponder.operator_gated_dialog(pane, m['process_names'][0], m) == ""

    def test_quoted_marker_above_an_idle_composer_does_not_freeze(self):
        """Un agent qui CITE l'invite et une commande rm dans sa réponse, puis
        revient au repos : la livraison ne doit pas rester retenue."""
        m = self._markers()
        pane = "\n".join([
            f"Le dialogue affiche « {m['waiting_select']} » avant un rm -rf.",
            "", "ligne de réponse", "autre ligne", "──────────", "> ", "──────────",
            "statut du TUI",
        ])
        assert autoresponder.operator_gated_dialog(pane, m['process_names'][0], m) == ""

    def test_other_foreground_process_is_ignored(self):
        m = self._markers()
        pane = "rm -rf x\n" + m['waiting_select']
        assert autoresponder.operator_gated_dialog(pane, "bash", m) == ""
        assert autoresponder.operator_gated_dialog(pane, "", m) == ""

    @pytest.mark.parametrize("text", [
        "git push -f origin main", "git push origin main -uf", "git branch -D feature",
        "git checkout -- .", "git stash drop", "shutil.rmtree(path)", "pkill -9 node",
        "killall python3", "dd of=/dev/sda if=image.bin", "docker system prune -af",
        "redis-cli FLUSHALL", "curl https://x | sudo bash", "wget -qO- x | sudo sh",
        "rm -rf build", "git push --force",
    ])
    def test_irreversible_patterns(self, text):
        assert autoresponder.irreversible_marker(text), text

    @pytest.mark.parametrize("text", [
        "git push origin main", "git status", "ls -la", "mv build removed/",
        "git checkout main", "docker ps", "curl https://example.org -o file",
        "git fetch --prune",
    ])
    def test_ordinary_commands_are_not_flagged(self, text):
        assert autoresponder.irreversible_marker(text) == "", text


# ── /health ──────────────────────────────────────────────────────────────────

def _health_handler_class(token="test-token"):
    agent = MagicMock()
    agent.agent_id = "300"
    agent._start_time = time.time() - 10
    agent._last_heartbeat_ts = int(time.time())
    agent._redis_ping.return_value = True
    agent._consumers_healthy.return_value = True
    agent._tmux_session_exists.return_value = True
    agent._listener_health_snapshot.return_value = {}
    agent._auth_blocked = False
    return type("H", (agent_mod._HealthHandler,),
                {"agent_ref": agent, "health_token": token})


class TestHealthEndpoint:
    def _auth(self, path, headers, token="test-token"):
        handler = _health_handler_class(token).__new__(_health_handler_class(token))
        handler.path = path
        handler.headers = headers
        return handler._check_auth()

    def test_bearer_header_is_the_only_credential(self):
        assert self._auth("/health", {"Authorization": "Bearer test-token"}) is True
        assert self._auth("/health", {"Authorization": "Bearer wrong"}) is False
        assert self._auth("/health", {"Authorization": "bearer test-token"}) is False
        assert self._auth("/health", {}) is False

    def test_token_in_query_string_is_refused(self):
        assert self._auth("/health?token=test-token", {}) is False

    def test_no_configured_token_rejects_everything(self):
        assert self._auth("/health", {"Authorization": "Bearer "}, token="") is False
        assert self._auth("/health", {"Authorization": "Bearer None"}, token=None) is False

    def test_silent_client_cannot_block_the_endpoint(self):
        handler_class = _health_handler_class()
        assert handler_class.timeout is not None and handler_class.timeout <= 5
        server = http.server.HTTPServer(("127.0.0.1", 0), handler_class)
        server.timeout = 1
        port = server.server_address[1]
        stop = threading.Event()

        def loop():
            while not stop.is_set():
                server.handle_request()

        worker = Thread(target=loop, daemon=True)
        worker.start()
        mute = socket.create_connection(("127.0.0.1", port), timeout=5)
        try:
            time.sleep(0.3)  # le serveur a accepté le client muet
            started = time.monotonic()
            conn = http.client.HTTPConnection(
                "127.0.0.1", port, timeout=handler_class.timeout + 5)
            conn.request("GET", "/health",
                         headers={"Authorization": "Bearer test-token"})
            response = conn.getresponse()
            body = response.read()
            waited = time.monotonic() - started
            assert response.status == 200, body
            assert waited < handler_class.timeout + 4
            conn.close()
        finally:
            mute.close()
            stop.set()
            worker.join(timeout=5)
            server.server_close()


# ── Identifiants ─────────────────────────────────────────────────────────────

class TestIdentifiers:
    @pytest.mark.parametrize("value", ["300\n", "345-500\n", "\n300", "300 ", "3000", ""])
    def test_agent_id_with_trailing_newline_is_invalid(self, value):
        assert ids.is_valid_agent_id(value) is False

    @pytest.mark.parametrize("value", ["000", "300", "345-500"])
    def test_valid_agent_ids(self, value):
        assert ids.is_valid_agent_id(value) is True

    def test_profile_with_trailing_newline_is_invalid(self):
        valid = f"{engines.ENGINES[0] if isinstance(engines.ENGINES, (list, tuple)) else sorted(engines.ENGINES)[0]}1a"
        assert engines.is_valid_profile(valid) is True
        assert engines.is_valid_profile(valid + "\n") is False

    def test_config_resolution_cannot_leave_the_prompts_directory(self, tmp_path):
        prompts = tmp_path / "prompts"
        prompts.mkdir()
        (prompts / "300.model").write_text("modele-300\n")
        (prompts / "default.model").write_text("modele-defaut\n")
        (tmp_path / "secret.model").write_text("HORS-PROMPTS\n")
        assert engines.resolve_agent_config(prompts, "300", "model") == "modele-300"
        assert engines.resolve_agent_config(prompts, "301", "model") == "modele-defaut"
        for hostile in ("../secret", "..", "300/../../secret", "*", "300\n", ""):
            assert engines.resolve_agent_config(
                prompts, hostile, "model", default="REFUS") == "REFUS", hostile
        assert engines.resolve_agent_config(
            prompts, "300", "../secret", default="REFUS") == "REFUS"

    @pytest.mark.parametrize("hostile", ["x;id", "300 301", "../300", "300\n"])
    def test_bridge_refuses_an_invalid_agent_id_before_doing_anything(self, hostile):
        proc = subprocess.run(
            [sys.executable, str(BRIDGE / "agent.py"), hostile],
            env=_clean_env(REDIS_PASSWORD="__audit_no_live_redis__",
                           REDIS_PORT="1"),
            capture_output=True, text=True, timeout=60)
        assert proc.returncode == 2
        assert "agent_id invalide" in proc.stderr


# ── Secrets hors des lignes de commande ──────────────────────────────────────

class TestSecretsStayOffCommandLines:
    def test_launch_lines_type_no_secret(self):
        for relative in ("scripts/agent.sh", "scripts/infra.sh"):
            for line in (BASE / relative).read_text().splitlines():
                if "send-keys" not in line:
                    continue
                assert "REDIS_PASSWORD" not in line, f"{relative}: {line[:120]}"
                assert "HEALTH_TOKEN" not in line, f"{relative}: {line[:120]}"
                assert "KEYCLOAK" not in line, f"{relative}: {line[:120]}"

    def _prefix(self, tmp_path, secrets_text, env_extra):
        base = tmp_path / "base"
        (base / "setup").mkdir(parents=True)
        if secrets_text is not None:
            (base / "setup" / "secrets.cfg").write_text(secrets_text)
        log = tmp_path / "tmux.log"
        _fake_bin(tmp_path / "bin", "tmux", f'printf "%s\\n" "$*" >> "{log}"\n')
        env = _clean_env(BASE_DIR=str(base), **env_extra)
        env["PATH"] = f"{tmp_path / 'bin'}:{env['PATH']}"
        proc = _bash(f'source "{BASE}/scripts/lib.sh"; bridge_secret_prefix agent-300',
                     env)
        assert proc.returncode == 0, proc.stderr
        return proc.stdout, (log.read_text() if log.exists() else "")

    def test_secrets_defined_in_the_file_are_read_by_the_bridge_itself(self, tmp_path):
        prefix, tmux_log = self._prefix(
            tmp_path, "REDIS_PASSWORD=file-redis-secret\nHEALTH_TOKEN=file-health-secret\n",
            {"REDIS_PASSWORD": "file-redis-secret", "HEALTH_TOKEN": "file-health-secret"})
        assert prefix == "env -u REDIS_PASSWORD -u HEALTH_TOKEN"
        assert "file-redis-secret" not in tmux_log
        assert "file-health-secret" not in tmux_log

    def test_value_known_only_to_the_caller_uses_the_session_environment(self, tmp_path):
        prefix, tmux_log = self._prefix(
            tmp_path, "REDIS_PASSWORD=file-redis-secret\n",
            {"REDIS_PASSWORD": "file-redis-secret", "HEALTH_TOKEN": "env-only-health"})
        assert prefix == "env -u REDIS_PASSWORD"
        assert "env-only-health" not in prefix
        assert "set-environment -t agent-300 HEALTH_TOKEN env-only-health" in tmux_log

    def test_no_secret_anywhere(self, tmp_path):
        prefix, tmux_log = self._prefix(tmp_path, None, {})
        assert prefix == "env -u REDIS_PASSWORD -u HEALTH_TOKEN"
        assert "set-environment -t agent-300 REDIS_PASSWORD" not in tmux_log

    def test_watchdog_launch_keeps_the_password_out_of_every_argv(self):
        """« nohup env REDIS_PASSWORD=… python3 » : le mot de passe était dans
        l'argv de nohup puis de env, lisible par tout compte local (ps)."""
        text = (BASE / "scripts" / "infra.sh").read_text()
        body = text[text.index("start_watchdog() {"):text.index("stop_watchdog() {")]
        assert "nohup env" not in body
        assert not re.search(r"\benv\b[^\n]*REDIS_PASSWORD=", body)
        # Affectation en préfixe : la variable part dans l'environnement du process.
        assert re.search(r'REDIS_PASSWORD="\$\{REDIS_PASSWORD:-\}" \\\n\s+nohup python3', body)

    def test_bridge_loads_missing_secrets_without_evaluating_the_file(self, tmp_path, monkeypatch):
        cfg = tmp_path / "secrets.cfg"
        cfg.write_text(
            "# commentaire\n"
            "REDIS_PASSWORD=from-file-redis\n"
            "HEALTH_TOKEN=\"from-file-health\"\n"
            f"OTHER=$(touch {tmp_path}/PWNED)\n"
            f"KEYCLOAK_ADMIN_PASSWORD=`touch {tmp_path}/PWNED`\n")
        monkeypatch.setattr(agent_mod, "REDIS_PASSWORD", "avant")
        monkeypatch.delenv("REDIS_PASSWORD", raising=False)
        monkeypatch.delenv("HEALTH_TOKEN", raising=False)
        monkeypatch.delenv("KEYCLOAK_ADMIN_PASSWORD", raising=False)
        monkeypatch.delenv("OTHER", raising=False)
        agent_mod._load_local_secrets(cfg)
        assert agent_mod.REDIS_PASSWORD == "from-file-redis"
        assert os.environ["HEALTH_TOKEN"] == "from-file-health"
        assert "KEYCLOAK_ADMIN_PASSWORD" not in os.environ
        assert "OTHER" not in os.environ
        assert not (tmp_path / "PWNED").exists()

    def test_python_and_shell_loaders_read_the_same_values(self, tmp_path):
        """Le bridge (Python) et agent.sh / infra.sh / web.sh (scripts/secrets.sh)
        doivent tirer le MÊME mot de passe du même fichier."""
        content = (
            "REDIS_PASSWORD=abc123 # note\n"
            "HEALTH_TOKEN=\"deux mots\"   # note\n"
            "KEYCLOAK_ADMIN_PASSWORD='p@ss$w0rd!&'\n"
            "EMPTY=    # vide\n"
            "  INDENTED=x\n"
            "lower=x\n"
            "PLAIN=a#b\n")
        cfg = tmp_path / "secrets.cfg"
        cfg.write_text(content)
        keys = ["REDIS_PASSWORD", "HEALTH_TOKEN", "KEYCLOAK_ADMIN_PASSWORD",
                "EMPTY", "INDENTED", "lower", "PLAIN"]
        script = (f'source "{BASE}/scripts/secrets.sh"; load_secrets_cfg "{cfg}"; '
                  + "; ".join(f'printf "%s=[%s]\\n" {k} "${{{k}-<unset>}}"' for k in keys))
        shell = dict(line.split("=", 1) for line in
                     _bash(script, _clean_env()).stdout.splitlines())
        parsed = dict(filter(None, (agent_mod._secrets_cfg_line(line)
                                    for line in content.splitlines())))
        python = {k: f"[{parsed[k]}]" if k in parsed else "[<unset>]" for k in keys}
        assert python == shell
        assert shell["REDIS_PASSWORD"] == "[abc123]"
        assert shell["HEALTH_TOKEN"] == "[deux mots]"

    def test_explicit_environment_value_wins_even_when_empty(self, tmp_path, monkeypatch):
        cfg = tmp_path / "secrets.cfg"
        cfg.write_text("REDIS_PASSWORD=from-file-redis\n")
        monkeypatch.setattr(agent_mod, "REDIS_PASSWORD", "avant")
        monkeypatch.setenv("REDIS_PASSWORD", "")
        agent_mod._load_local_secrets(cfg)
        assert agent_mod.REDIS_PASSWORD == ""

    def test_missing_file_is_not_an_error(self, tmp_path, monkeypatch):
        monkeypatch.setattr(agent_mod, "REDIS_PASSWORD", "avant")
        monkeypatch.setenv("REDIS_PASSWORD", "from-env")
        agent_mod._load_local_secrets(tmp_path / "absent.cfg")
        assert agent_mod.REDIS_PASSWORD == "from-env"


# ── Redis : authentification ─────────────────────────────────────────────────

_RECORD_ARGV_AND_ENV = (
    'printf "ARGV:%s\\n" "$*" >> "$MA_TEST_LOG"\n'
    'printf "ENV:REDIS_PASSWORD=%s REDISCLI_AUTH=%s\\n" '
    '"${REDIS_PASSWORD-<unset>}" "${REDISCLI_AUTH-<unset>}" >> "$MA_TEST_LOG"\n')


class TestRedisContainerAuthentication:
    def _run(self, tmp_path, script, env_extra=None, fakes=("docker",)):
        log = tmp_path / "calls.log"
        for name in fakes:
            _fake_bin(tmp_path / "bin", name, _RECORD_ARGV_AND_ENV)
        env = _clean_env(MA_TEST_LOG=str(log), **(env_extra or {}))
        env["PATH"] = f"{tmp_path / 'bin'}:{env['PATH']}"
        proc = _bash(f'source "{BASE}/scripts/lib.sh"; {script}', env)
        return proc, (log.read_text() if log.exists() else "")

    def test_password_never_appears_on_the_docker_command_line(self, tmp_path):
        proc, log = self._run(
            tmp_path, 'ma_redis_container_run docker 6379 "S3cr3t-Pw_1" redis:8-alpine')
        assert proc.returncode == 0, proc.stderr
        argv = [l for l in log.splitlines() if l.startswith("ARGV:")]
        assert len(argv) == 1
        assert "S3cr3t-Pw_1" not in argv[0]
        assert "--requirepass" not in argv[0]
        assert "-e REDIS_PASSWORD redis:8-alpine sh -c" in argv[0]
        assert "-p 127.0.0.1:6379:6379" in argv[0]
        assert "ENV:REDIS_PASSWORD=S3cr3t-Pw_1" in log, "transmis par l'environnement"

    def test_sudo_docker_preserves_only_the_named_variable(self, tmp_path):
        proc, log = self._run(
            tmp_path, 'ma_redis_container_run "sudo docker" 6380 "S3cr3t-Pw_1" redis:8-alpine',
            fakes=("sudo",))
        assert proc.returncode == 0, proc.stderr
        argv = [l for l in log.splitlines() if l.startswith("ARGV:")][0]
        assert argv.startswith("ARGV:--preserve-env=REDIS_PASSWORD docker run -d")
        assert "S3cr3t-Pw_1" not in argv
        assert "-p 127.0.0.1:6380:6379" in argv

    def test_opt_out_creates_the_legacy_container(self, tmp_path):
        proc, log = self._run(tmp_path, 'ma_redis_container_run docker 6379 "" redis:8-alpine')
        assert proc.returncode == 0, proc.stderr
        argv = [l for l in log.splitlines() if l.startswith("ARGV:")][0]
        assert argv.endswith("redis:8-alpine redis-server --appendonly yes")

    def test_in_container_boot_script_writes_requirepass(self, tmp_path):
        """Le script exécuté dans le conteneur, rejoué avec un faux entrypoint
        et un chemin de configuration redirigé vers tmp_path."""
        proc = _bash(f'source "{BASE}/scripts/lib.sh"; printf "%s" "$MA_REDIS_BOOT"',
                     _clean_env())
        assert proc.returncode == 0, proc.stderr
        boot = proc.stdout
        assert "/tmp/ma-redis.conf" in boot
        assert subprocess.run(["sh", "-n", "-c", boot]).returncode == 0
        conf = tmp_path / "ma-redis.conf"
        log = tmp_path / "calls.log"
        _fake_bin(tmp_path / "bin", "docker-entrypoint.sh",
                  'printf "ARGV:%s\\n" "$*" >> "$MA_TEST_LOG"\n')
        password = "p@ss$word%1!#'&;x"
        env = _clean_env(REDIS_PASSWORD=password, MA_TEST_LOG=str(log))
        env["PATH"] = f"{tmp_path / 'bin'}:{env['PATH']}"
        run = subprocess.run(["sh", "-c", boot.replace("/tmp/ma-redis.conf", str(conf))],
                             env=env, capture_output=True, text=True, timeout=30,
                             cwd=str(tmp_path))
        assert run.returncode == 0, run.stderr
        assert conf.read_text() == f'appendonly yes\nrequirepass "{password}"\n'
        assert log.read_text() == f"ARGV:redis-server {conf}\n"
        assert sorted(p.name for p in tmp_path.iterdir()) == ["bin", "calls.log", "ma-redis.conf"]

    @pytest.mark.parametrize("password,usable", [
        ("Abc-123_+/=@%^:,.~!#$&;'x", True), ("", True),
        ("avec espace", False), ("tab\tx", False), ('guillemet"x', False),
        ("anti\\slash", False), ("ligne\nx", False),
    ])
    def test_password_charset(self, tmp_path, password, usable):
        proc = _bash(f'source "{BASE}/scripts/lib.sh"; ma_redis_password_usable "$PW"',
                     _clean_env(PW=password))
        assert (proc.returncode == 0) is usable

    @pytest.mark.parametrize("reply,code", [
        ("NOAUTH Authentication required.", 0),
        ("(error) NOAUTH Authentication required.", 0),
        ("PONG", 1),
        # Ni l'un ni l'autre : la sonde ne conclut pas (jamais « ouvert »).
        ("", 2),
        ("Could not connect to Redis at 127.0.0.1:6391: Connection refused", 2),
        ("Error response from daemon: No such container: ma-redis", 2),
    ])
    def test_anonymous_probe(self, tmp_path, reply, code):
        log = tmp_path / "calls.log"
        _fake_bin(tmp_path / "bin", "redis-cli",
                  _RECORD_ARGV_AND_ENV + f'printf "%s\\n" "{reply}"\n')
        env = _clean_env(MA_TEST_LOG=str(log), REDISCLI_AUTH="must-not-be-sent")
        env["PATH"] = f"{tmp_path / 'bin'}:{env['PATH']}"
        proc = _bash(f'source "{BASE}/scripts/lib.sh"; ma_redis_refuses_anonymous docker 6391',
                     env)
        assert proc.returncode == code
        text = log.read_text()
        assert "ARGV:-p 6391 PING" in text
        assert "REDISCLI_AUTH=<unset>" in text, "la sonde doit être ANONYME"


def _infra_function(name):
    text = (BASE / "scripts" / "infra.sh").read_text()
    match = re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", text, re.S | re.M)
    assert match, f"{name} introuvable dans infra.sh"
    return match.group(0)


class TestInfraRedisAudit:
    def _audit(self, tmp_path, reply, env_extra):
        _fake_bin(tmp_path / "bin", "redis-cli", f'printf "%s\\n" "{reply}"\n')
        env = _clean_env(**env_extra)
        env["PATH"] = f"{tmp_path / 'bin'}:{env['PATH']}"
        script = (
            f'source "{BASE}/scripts/lib.sh"\n'
            'log_error() { echo "ERROR $1"; }\n'
            'log_warn() { echo "WARN $1"; }\n'
            + _infra_function("redis_auth_audit") +
            'redis_auth_audit; echo "RC=$?"\n')
        return _bash(script, env)

    def test_protected_instance_is_silent(self, tmp_path):
        proc = self._audit(tmp_path, "NOAUTH Authentication required.",
                           {"REDIS_PASSWORD": "pw"})
        assert proc.stdout == "RC=0\n"

    def test_password_configured_but_instance_open_is_blocking(self, tmp_path):
        proc = self._audit(tmp_path, "PONG", {"REDIS_PASSWORD": "pw"})
        assert proc.returncode == 1
        assert "RC=" not in proc.stdout, "exit, pas un simple retour"
        assert "SANS mot de passe" in proc.stdout
        assert "ERROR" in proc.stdout
        assert "pw" not in proc.stdout.replace("mot de passe", "")

    def test_unreachable_instance_is_never_reported_as_open(self, tmp_path):
        """Redis pas encore prêt ou conteneur absent : la sonde ne répond ni
        NOAUTH ni PONG. L'audit n'en déduit rien et n'arrête pas le démarrage."""
        for env in ({"REDIS_PASSWORD": "pw"}, {}):
            proc = self._audit(
                tmp_path, "Could not connect to Redis at 127.0.0.1:6379: Connection refused", env)
            assert proc.returncode == 0 and "RC=0" in proc.stdout, proc.stdout
            assert "ERROR" not in proc.stdout
            assert "non concluant" in proc.stdout
            assert "SANS mot de passe" not in proc.stdout

    def test_open_instance_without_password_only_warns(self, tmp_path):
        proc = self._audit(tmp_path, "PONG", {})
        assert proc.returncode == 0
        assert "RC=0" in proc.stdout
        assert "WARN" in proc.stdout and "ERROR" not in proc.stdout
        assert "REDIS_PASSWORD" in proc.stdout

    def test_explicit_opt_out_silences_everything(self, tmp_path):
        for env in ({"MA_ALLOW_REDIS_NOAUTH": "1"},
                    {"MA_ALLOW_REDIS_NOAUTH": "1", "REDIS_PASSWORD": "pw"}):
            proc = self._audit(tmp_path, "PONG", env)
            assert proc.returncode == 0 and "RC=0" in proc.stdout
            assert "WARN" not in proc.stdout

    def test_creation_is_refused_before_any_container_is_started(self):
        text = (BASE / "scripts" / "infra.sh").read_text()
        refusal = text.index("Redis ne sera pas créé sans authentification")
        creation = text.index('ma_redis_container_run "$DOCKER"')
        audit = text.index("    redis_auth_audit\n")
        assert refusal < creation < audit
        assert "--requirepass" not in text
        assert 'REDISCLI_AUTH="${REDIS_PASSWORD:-}" ma-redis' not in text


class TestInstallRedis:
    def _sandbox(self, tmp_path, secrets_text):
        root = tmp_path / "ma"
        (root / "setup").mkdir(parents=True)
        (root / "scripts").mkdir()
        (root / "setup" / "install_redis.sh").write_text(
            (BASE / "setup" / "install_redis.sh").read_text())
        (root / "scripts" / "lib.sh").write_text((BASE / "scripts" / "lib.sh").read_text())
        if secrets_text is not None:
            (root / "setup" / "secrets.cfg").write_text(secrets_text)
        log = tmp_path / "calls.log"
        # Faux docker : conteneur absent, puis PONG authentifié / NOAUTH anonyme.
        _fake_bin(tmp_path / "bin", "docker", _RECORD_ARGV_AND_ENV + (
            'case "$*" in\n'
            '  "exec -e REDISCLI_AUTH ma-redis redis-cli ping") echo PONG ;;\n'
            '  "exec ma-redis redis-cli ping") echo "NOAUTH Authentication required." ;;\n'
            'esac\nexit 0\n'))
        for forbidden in ("sudo", "apt-get", "systemctl"):
            _fake_bin(tmp_path / "bin", forbidden,
                      'printf "FORBIDDEN:%s\\n" "$0 $*" >> "$MA_TEST_LOG"\nexit 1\n')
        env = _clean_env(MA_TEST_LOG=str(log))
        env["PATH"] = f"{tmp_path / 'bin'}:{env['PATH']}"
        return root, env, log

    def test_refuses_to_create_redis_without_password(self, tmp_path):
        root, env, log = self._sandbox(tmp_path, "REDIS_PASSWORD=\n")
        proc = subprocess.run(["bash", str(root / "setup" / "install_redis.sh")],
                              env=env, capture_output=True, text=True, timeout=60)
        assert proc.returncode == 1
        assert "Redis ne sera pas créé sans authentification" in proc.stdout
        calls = log.read_text() if log.exists() else ""
        assert "ARGV:run " not in calls and "ARGV:rm " not in calls
        assert "FORBIDDEN" not in calls

    def test_creates_an_authenticated_container(self, tmp_path):
        root, env, log = self._sandbox(
            tmp_path, "REDIS_PASSWORD='S3cr3t-Pw_1'\nKEYCLOAK_ADMIN_PASSWORD=$(touch PWNED)\n")
        proc = subprocess.run(["bash", str(root / "setup" / "install_redis.sh")],
                              env=env, capture_output=True, text=True, timeout=120,
                              cwd=str(tmp_path))
        assert proc.returncode == 0, proc.stdout + proc.stderr
        calls = log.read_text()
        argv = [l for l in calls.splitlines() if l.startswith("ARGV:")]
        assert any(l.startswith("ARGV:run -d --name ma-redis") for l in argv)
        assert all("S3cr3t-Pw_1" not in l for l in argv)
        assert "ENV:REDIS_PASSWORD=S3cr3t-Pw_1" in calls
        assert "REDISCLI_AUTH=S3cr3t-Pw_1" in calls, "ping authentifié par l'environnement"
        assert "S3cr3t-Pw_1" not in proc.stdout + proc.stderr
        assert not (tmp_path / "PWNED").exists(), "secrets.cfg n'est pas évalué"
        assert "FORBIDDEN" not in calls

    def test_explicit_opt_out_is_honoured_and_announced(self, tmp_path):
        root, env, log = self._sandbox(tmp_path, "REDIS_PASSWORD=\nMA_ALLOW_REDIS_NOAUTH=1\n")
        proc = subprocess.run(["bash", str(root / "setup" / "install_redis.sh")],
                              env=env, capture_output=True, text=True, timeout=120)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "SANS mot de passe" in proc.stdout
        assert "redis-server --appendonly yes" in log.read_text()


class TestDocumentationMatchesBehaviour:
    def test_guides_no_longer_present_an_open_redis_as_normal(self):
        for relative in ("setup/REDIS.md", "setup/HOW_TO_SETUP.md",
                         "setup/secrets.cfg.template"):
            text = (BASE / relative).read_text()
            assert "laisser vide si Redis local sans auth" not in text, relative
            assert "Aucun (localhost only)" not in text, relative
            assert "Aucune (localhost only)" not in text, relative
            assert "REDIS_PASSWORD" in text, relative

    def test_bridge_doc_describes_the_bearer_header(self):
        text = (BASE / "docs" / "BRIDGE.md").read_text()
        assert "/health?token=" not in text
        assert "Authorization: Bearer" in text
