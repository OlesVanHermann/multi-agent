"""Durcissement des scripts de lancement (audit sécurité, décembre 2026).

- remote.ssh / <id>.remote : contenu de fichier TAPÉ dans un shell local.
- .advisor : valeur TAPÉE dans le TUI.
- TMPDIR privé de Codex : nom prévisible dans /tmp, créé avec l'umask courant.
- cibles tmux : `agent-334` absent se résolvait par préfixe vers
  `agent-334-134` (arrêt de la mauvaise session).

Aucun tmux réel : faux binaires en tête de PATH.
"""
import contextlib
import http.server
import json
import os
import re
import socket
import stat
import subprocess
import sys
import threading
from pathlib import Path

import pytest

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / "scripts" / "agent-bridge"))

import engines  # noqa: E402


def _env(**extra):
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
           "HOME": os.environ.get("HOME", "/tmp"), "LANG": "C.UTF-8"}
    env.update(extra)
    return env


def _bash(script, env=None, cwd=None):
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                          env=env or _env(), cwd=cwd, timeout=30)


def _fake_bin(directory, name, body):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text("#!/bin/bash\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


# ── secrets.cfg lu, jamais exécuté ───────────────────────────────────────────

class TestSecretsFileIsNotEvaluated:
    def _load(self, tmp_path, content, show):
        cfg = tmp_path / "secrets.cfg"
        cfg.write_text(content)
        script = (f'source "{BASE}/scripts/secrets.sh"; load_secrets_cfg "{cfg}"; '
                  + "; ".join(f'printf "%s=[%s]\\n" {name} "${{{name}-<unset>}}"'
                              for name in show))
        proc = _bash(script, cwd=str(tmp_path))
        assert proc.returncode == 0, proc.stderr
        return dict(line.split("=", 1) for line in proc.stdout.splitlines())

    def test_shell_syntax_in_a_value_is_never_executed(self, tmp_path):
        values = self._load(tmp_path, (
            "A=$(touch PWNED_A)\n"
            "B=`touch PWNED_B`\n"
            "C=ok; touch PWNED_C\n"
            "D=\"$(touch PWNED_D)\"\n"
            "E=x && touch PWNED_E\n"), "ABCDE")
        assert sorted(p.name for p in tmp_path.iterdir()) == ["secrets.cfg"]
        assert values["A"] == "[$(touch]"
        assert values["B"] == "[`touch]"
        assert values["C"] == "[ok;]"
        assert values["D"] == "[$(touch PWNED_D)]"

    def test_values_are_read_like_before_for_ordinary_files(self, tmp_path):
        values = self._load(tmp_path, (
            "# commentaire\n"
            "KEYCLOAK_URL=http://localhost:8080\n"
            "HEALTH_TOKEN=\"deux mots\"\n"
            "REDIS_PASSWORD='p@ss$w0rd!&'   # note\n"
            "REDIS_PORT=6379 # port\n"
            "EMPTY=     # laisser vide\n"
            "#DISABLED=1\n"
            "lower=ignored\n"
            "WITH9DIGIT=ignored\n"
            "  INDENTED=ignored\n"
            "LAST=sans-saut-de-ligne"),
            ["KEYCLOAK_URL", "HEALTH_TOKEN", "REDIS_PASSWORD", "REDIS_PORT",
             "EMPTY", "DISABLED", "lower", "WITH9DIGIT", "INDENTED", "LAST"])
        assert values == {
            "KEYCLOAK_URL": "[http://localhost:8080]", "HEALTH_TOKEN": "[deux mots]",
            "REDIS_PASSWORD": "[p@ss$w0rd!&]", "REDIS_PORT": "[6379]",
            "EMPTY": "[]", "DISABLED": "[<unset>]", "lower": "[<unset>]",
            "WITH9DIGIT": "[<unset>]", "INDENTED": "[<unset>]",
            "LAST": "[sans-saut-de-ligne]",
        }

    def test_values_are_exported_to_child_processes(self, tmp_path):
        cfg = tmp_path / "secrets.cfg"
        cfg.write_text("REDIS_PASSWORD=child-visible\n")
        proc = _bash(f'source "{BASE}/scripts/secrets.sh"; load_secrets_cfg "{cfg}"; '
                     'bash -c \'printf "%s" "$REDIS_PASSWORD"\'')
        assert proc.stdout == "child-visible"

    def test_missing_file_is_not_an_error(self, tmp_path):
        proc = _bash(f'set -e; source "{BASE}/scripts/secrets.sh"; '
                     f'load_secrets_cfg "{tmp_path}/absent"; echo OK')
        assert proc.stdout == "OK\n"

    def test_no_launch_script_evaluates_the_secrets_file(self):
        for path in sorted((BASE / "scripts").glob("*.sh")):
            text = path.read_text()
            for line in text.splitlines():
                if "secrets.cfg" in line and not line.lstrip().startswith("#"):
                    assert "eval" not in line, f"{path.name}: {line.strip()[:100]}"
                    assert not re.match(r"\s*(source|\.)\s", line), \
                        f"{path.name}: {line.strip()[:100]}"
        for name in ("agent.sh", "infra.sh", "web.sh"):
            assert 'load_secrets_cfg "$BASE_DIR/setup/secrets.cfg"' in \
                (BASE / "scripts" / name).read_text()


# ── secrets d'administration : hors de l'environnement des agents ─────────────

ADMIN_KEYS = ["KEYCLOAK_ADMIN_PASSWORD", "KEYCLOAK_DB_PASSWORD",
              "KC_BOOTSTRAP_ADMIN_PASSWORD", "KC_DB_PASSWORD"]
_SHOW_CHILD = ('bash -c \'printf "child=%s|%s|%s|%s\\n" "${KEYCLOAK_ADMIN_PASSWORD-<unset>}" '
               '"${KEYCLOAK_DB_PASSWORD-<unset>}" "${REDIS_PASSWORD-<unset>}" "${KEYCLOAK_URL-<unset>}"\'')


class TestAdminSecretsStayOutOfAgentEnvironments:
    """agent.sh, infra.sh et web.sh exportaient TOUTES les clés de secrets.cfg :
    le serveur tmux, donc chaque pane d'agent (CLI, outils, journaux, contexte
    envoyé au modèle), héritait du mot de passe admin de Keycloak — alors que
    le fichier lui-même est interdit aux agents par les règles deny."""

    def test_admin_keys_are_readable_by_the_loading_script_only(self, tmp_path):
        cfg = tmp_path / "secrets.cfg"
        cfg.write_text("KEYCLOAK_ADMIN_PASSWORD=kc-admin-secret\nKEYCLOAK_DB_PASSWORD='db secret'\n"
                       "REDIS_PASSWORD=redis-secret\nKEYCLOAK_URL=http://kc\n")
        proc = _bash(f'source "{BASE}/scripts/secrets.sh"; load_secrets_cfg "{cfg}"; '
                     'printf "self=%s|%s\\n" "$KEYCLOAK_ADMIN_PASSWORD" "$KEYCLOAK_DB_PASSWORD"; '
                     + _SHOW_CHILD)
        assert proc.stdout.splitlines() == [
            "self=kc-admin-secret|db secret",
            # Redis et l'URL restent hérités : les outils des agents s'en servent.
            "child=<unset>|<unset>|redis-secret|http://kc"]

    @pytest.mark.parametrize("file_content", ["REDIS_PASSWORD=redis-secret\nKEYCLOAK_URL=http://kc\n", None])
    def test_value_exported_by_the_caller_is_not_passed_on_either(self, tmp_path, file_content):
        """Dashboard sous systemd (EnvironmentFile) → agent.sh : la clé arrive
        déjà exportée, même quand le fichier ne la définit pas ou manque."""
        cfg = tmp_path / "secrets.cfg"
        if file_content is not None:
            cfg.write_text(file_content)
        env = _env(KEYCLOAK_ADMIN_PASSWORD="from-parent", REDIS_PASSWORD="redis-secret",
                   KEYCLOAK_URL="http://kc")
        proc = _bash(f'source "{BASE}/scripts/secrets.sh"; load_secrets_cfg "{cfg}"; '
                     'printf "self=%s\\n" "$KEYCLOAK_ADMIN_PASSWORD"; ' + _SHOW_CHILD, env)
        assert proc.stdout.splitlines() == ["self=from-parent",
                                            "child=<unset>|<unset>|redis-secret|http://kc"]

    def test_forget_helper_cleans_the_shell_and_a_running_tmux_server(self, tmp_path):
        log = tmp_path / "tmux.log"
        _fake_bin(tmp_path / "bin", "tmux", f'printf "%s\\n" "$*" >> "{log}"\n')
        env = _env(KEYCLOAK_ADMIN_PASSWORD="kc-admin-secret", KC_DB_PASSWORD="db",
                   REDIS_PASSWORD="redis-secret", KEYCLOAK_URL="http://kc")
        env["PATH"] = f"{tmp_path / 'bin'}:{env['PATH']}"
        proc = _bash(f'source "{BASE}/scripts/lib.sh"; ma_forget_admin_secrets; echo "rc=$?"; '
                     'printf "self=%s\\n" "$KEYCLOAK_ADMIN_PASSWORD"; ' + _SHOW_CHILD
                     + '; bash -c \'printf "db=%s\\n" "${KC_DB_PASSWORD-<unset>}"\'', env)
        assert proc.stdout.splitlines() == ["rc=0", "self=kc-admin-secret",
                                            "child=<unset>|<unset>|redis-secret|http://kc", "db=<unset>"]
        assert log.read_text().splitlines() == [f"set-environment -g -u {key}" for key in ADMIN_KEYS]
        assert "kc-admin-secret" not in log.read_text()

    def test_forget_helper_never_fails_without_tmux_or_without_server(self, tmp_path):
        _fake_bin(tmp_path / "bin", "tmux", 'echo "no server running" >&2\nexit 1\n')
        env = _env(KEYCLOAK_ADMIN_PASSWORD="x")
        env["PATH"] = f"{tmp_path / 'bin'}:{env['PATH']}"
        proc = _bash(f'set -e; source "{BASE}/scripts/lib.sh"; ma_forget_admin_secrets; echo OK', env)
        assert proc.stdout == "OK\n" and proc.stderr == ""
        empty = tmp_path / "vide"
        empty.mkdir()
        bash = subprocess.run(["bash", "-c", "command -v bash"], capture_output=True, text=True).stdout.strip()
        proc = subprocess.run([bash, "-c", f'set -e; source "{BASE}/scripts/lib.sh"; '
                               'ma_forget_admin_secrets; echo OK'],
                              capture_output=True, text=True, env={"PATH": str(empty)}, timeout=30)
        assert proc.stdout == "OK\n"

    @pytest.mark.parametrize("script", ["agent.sh", "infra.sh"])
    def test_tmux_server_is_started_after_the_cleanup(self, script):
        text = (BASE / "scripts" / script).read_text()
        body = re.search(r"^apply_tmux_history_limit\(\) \{\n(.*?)^\}", text, re.S | re.M).group(1)
        assert body.index("ma_forget_admin_secrets") < body.index("tmux start-server")
        # Toute création de session passe par apply_tmux_history_limit, sauf la
        # relance immédiate d'infra.sh (serveur déjà nettoyé quelques lignes plus haut).
        creations = [m.start() for m in re.finditer(r"^\s*tmux new-session ", text, re.M)]
        guarded = [m.start() for m in re.finditer(r"^\s*apply_tmux_history_limit\n", text, re.M)]
        assert creations and guarded and min(guarded) < min(creations)

    def test_the_three_lists_are_the_same(self):
        def shell_list(path, name):
            match = re.search(rf'^{name}="([^"]*)"$', (BASE / path).read_text(), re.M)
            assert match, f"{name} introuvable dans {path}"
            return match.group(1).split()
        assert shell_list("scripts/secrets.sh", "MA_SECRETS_NOT_EXPORTED") == ADMIN_KEYS
        assert shell_list("scripts/lib.sh", "MA_ADMIN_SECRET_KEYS") == ADMIN_KEYS
        config = (BASE / "web" / "backend" / "multi_agent" / "config.py").read_text()
        listed = re.search(r"^ADMIN_SECRET_KEYS = \((.*?)\)$", config, re.S | re.M).group(1)
        assert re.findall(r'"([A-Z_]+)"', listed) == ADMIN_KEYS

    def test_backend_drops_them_from_its_own_environment(self):
        """Sous systemd, EnvironmentFile=setup/secrets.cfg donne toutes les clés
        au backend, qui lance tmux et agent.sh."""
        pytest.importorskip("fastapi")
        code = ("import os, sys\n"
                f"sys.path.insert(0, {str(BASE / 'web' / 'backend')!r})\n"
                "from multi_agent import config\n"
                "print(sorted(k for k in config.ADMIN_SECRET_KEYS if k in os.environ))\n"
                "print(os.environ.get('REDIS_PASSWORD'), os.environ.get('KEYCLOAK_URL'))\n")
        env = _env(**{key: "valeur-admin" for key in ADMIN_KEYS},
                   REDIS_PASSWORD="redis-secret", KEYCLOAK_URL="http://kc")
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                              env=env, timeout=60)
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.splitlines() == ["[]", "redis-secret http://kc"]


class TestSchedulerLaunchReadsSecretsLiterally:
    """Le backend lançait le crontab-scheduler par « set -a; source
    setup/secrets.cfg » : le fichier redevenait du code, et le scheduler — donc
    tout ce qu'il lance — recevait le mot de passe admin de Keycloak."""

    @pytest.fixture
    def tmuxio(self):
        pytest.importorskip("fastapi")
        sys.path.insert(0, str(BASE / "web" / "backend"))
        from multi_agent import tmuxio
        return tmuxio

    def _run(self, tmuxio, tmp_path, secrets, with_lib=True):
        base = tmp_path / "base dir"            # un blanc : tout doit être cité
        (base / "setup").mkdir(parents=True)
        script = base / "sched.py"
        script.write_text(
            "import os\n"
            "print('|'.join(os.environ.get(k, '<unset>') for k in (\n"
            "    'REDIS_PASSWORD', 'KEYCLOAK_URL', 'KEYCLOAK_ADMIN_PASSWORD',\n"
            "    'KEYCLOAK_DB_PASSWORD', 'VALEUR')))\n"
            "print('cwd=' + os.getcwd())\n")
        cfg = base / "setup" / "secrets.cfg"
        if secrets is not None:
            cfg.write_text(secrets)
        lib = BASE / "scripts" / "secrets.sh" if with_lib else tmp_path / "absent.sh"
        log = base / "sched.log"
        command = tmuxio.scheduler_shell_command(base, script, log, cfg, lib)
        # tmux passe cette chaîne à son shell par défaut : sh suffit ici.
        proc = subprocess.run(["sh", "-c", command], capture_output=True, text=True,
                              env=_env(KEYCLOAK_ADMIN_PASSWORD="herite-du-backend"),
                              cwd=str(tmp_path), timeout=60)
        return proc, base, log

    def test_values_are_data_and_admin_keys_do_not_reach_the_scheduler(self, tmuxio, tmp_path):
        marker = tmp_path / "execute"
        proc, base, log = self._run(tmuxio, tmp_path, (
            "REDIS_PASSWORD=redis-secret\nKEYCLOAK_URL=http://kc\n"
            "KEYCLOAK_ADMIN_PASSWORD=kc-admin-secret\nKEYCLOAK_DB_PASSWORD=db-secret\n"
            f'VALEUR="$(touch {marker})"\n'
            f"touch {marker}\n"))
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.splitlines() == [
            f"redis-secret|http://kc|<unset>|<unset>|$(touch {marker})", f"cwd={base}"]
        assert not marker.exists()
        assert log.read_text() == proc.stdout
        assert "kc-admin-secret" not in proc.stdout + proc.stderr

    @pytest.mark.parametrize("secrets, with_lib", [(None, True), ("REDIS_PASSWORD=x\n", False)])
    def test_scheduler_still_starts_without_the_file_or_the_reader(self, tmuxio, tmp_path,
                                                                 secrets, with_lib):
        proc, base, _log = self._run(tmuxio, tmp_path, secrets, with_lib)
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.splitlines()[1] == f"cwd={base}"
        assert "source" not in tmuxio.scheduler_shell_command(
            base, base / "sched.py", base / "sched.log",
            base / "setup" / "secrets.cfg", tmp_path / "absent.sh")

    def test_backend_no_longer_sources_the_file(self):
        server = (BASE / "web" / "backend" / "server.py").read_text()
        assert "set -a" not in server and "source {" not in server
        assert "scheduler_shell_command(" in server


# ── remote.ssh ───────────────────────────────────────────────────────────────

class TestRemoteSshCommand:
    def _valid(self, command):
        proc = _bash(f'source "{BASE}/scripts/lib.sh"; remote_ssh_command_valid "$CMD"',
                     _env(CMD=command))
        return proc.returncode == 0

    @pytest.mark.parametrize("command", [
        "ssh host", "ssh -p 2222 user@host", "ssh  user@10.0.0.1 ",
        "ssh -i ~/.ssh/id_ed25519 -o StrictHostKeyChecking=accept-new -J jump user@host",
        "ssh -4 -A root@[2001:db8::1]".replace("[", "").replace("]", ""),
    ])
    def test_plain_ssh_commands_are_accepted(self, command):
        assert self._valid(command), command

    @pytest.mark.parametrize("command", [
        "ssh host; touch PWNED", "ssh host && id", "ssh host | sh", "ssh $(id)",
        "ssh `id`", "ssh host\ntouch PWNED", "ssh host\rtouch PWNED",
        'ssh "host"', "ssh 'host'", "ssh host > /tmp/x", "ssh host &",
        "ssh -o ProxyCommand=/tmp/evil host", "ssh -oproxycommand=/tmp/evil host",
        "ssh -o LocalCommand=/tmp/evil -o PermitLocalCommand=yes host",
        "ssh -o KnownHostsCommand=/tmp/evil host",
        "ssh", "ssh ", "scp a b", "sshx host", " ssh host", "ssh host\\",
        "ssh ${IFS}host", "ssh host #x", "ssh host!",
    ])
    def test_anything_a_shell_would_interpret_is_refused(self, command):
        assert not self._valid(command), command

    def test_agent_sh_validates_both_files_before_typing(self):
        text = (BASE / "scripts" / "agent.sh").read_text()
        start = text.index("start_remote() {")
        body = text[start:text.index("\n}\n", start)]
        typed = body.index('tmux send-keys -t "$SESSION_NAME" "$ssh_cmd')
        assert body.index("remote_ssh_command_valid") < typed
        assert body.index('"$remote_session" =~ ^[A-Za-z0-9_.-]{1,64}$') < typed
        assert "=~ ^ssh[[:space:]] ]]" not in body, "l'ancien contrôle par préfixe a disparu"


# ── .advisor ─────────────────────────────────────────────────────────────────

class TestAdvisorValue:
    def _apply(self, tmp_path, value):
        log = tmp_path / "tmux.log"
        count = tmp_path / "captures"
        _fake_bin(tmp_path / "bin", "tmux", (
            f'printf "%s\\n" "$*" >> "{log}"\n'
            'if [ "$1" = "capture-pane" ]; then\n'
            f'  n=$(cat "{count}" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > "{count}"\n'
            '  [ "$n" -ge 2 ] && echo "Advisor set to quelque chose"\n'
            'fi\nexit 0\n'))
        _fake_bin(tmp_path / "bin", "sleep", "exit 0\n")
        env = _env(VALUE=value)
        env["PATH"] = f"{tmp_path / 'bin'}:{env['PATH']}"
        proc = _bash(f'source "{BASE}/scripts/engines.sh"; '
                     'engine_apply_advisor agent-300 claude "$VALUE"', env)
        return proc, (log.read_text() if log.exists() else "")

    @pytest.mark.parametrize("value", [
        "opus\n/exit", "opus /exit", "opus;x", "$(id)", "a" * 65, "opus\r",
    ])
    def test_hostile_value_is_never_typed(self, tmp_path, value):
        proc, log = self._apply(tmp_path, value)
        assert proc.returncode == 1
        assert "valeur invalide" in proc.stderr
        assert log == "", "aucune touche envoyée"

    def test_plain_model_name_is_typed_literally(self, tmp_path):
        proc, log = self._apply(tmp_path, "claude-fable-5-2")
        assert proc.returncode == 0, proc.stderr
        assert "send-keys -t agent-300:0.0 -l /advisor claude-fable-5-2" in log


# ── TMPDIR privé ─────────────────────────────────────────────────────────────

def _tmpdir_guard_script():
    proc = _bash(f'source "{BASE}/scripts/engines.sh"; '
                 'engine_launch_cmd codex /L codex1a gpt-5.6-sol M 348-248',
                 {k: v for k, v in _env().items()})
    assert proc.returncode == 0, proc.stderr
    match = re.search(r"sh -c '([^']*)'", proc.stdout)
    assert match, proc.stdout
    return match.group(1)


class TestPrivateTmpdir:
    def _run(self, target):
        return subprocess.run(["sh", "-c", _tmpdir_guard_script(), "true"],
                              env=_env(TMPDIR=str(target)), capture_output=True,
                              text=True, timeout=20)

    def test_directory_is_created_closed_to_others(self, tmp_path):
        target = tmp_path / "codex-300"
        proc = self._run(target)
        assert proc.returncode == 0, proc.stderr
        assert stat.S_IMODE(target.stat().st_mode) == 0o700

    def test_existing_open_directory_is_closed(self, tmp_path):
        target = tmp_path / "codex-300"
        target.mkdir()
        target.chmod(0o775)
        assert self._run(target).returncode == 0
        assert stat.S_IMODE(target.stat().st_mode) == 0o700

    def test_symlink_planted_in_advance_is_refused(self, tmp_path):
        elsewhere = tmp_path / "elsewhere"
        elsewhere.mkdir()
        target = tmp_path / "codex-300"
        target.symlink_to(elsewhere)
        proc = self._run(target)
        assert proc.returncode == 1
        assert "refuse" in proc.stderr
        assert list(elsewhere.iterdir()) == []

    def test_python_prefix_carries_the_same_guard(self):
        prefix = engines.private_tmpdir_prefix("codex", "keepalive-codex1a")
        tmpdir = engines.private_tmpdir("codex", "keepalive-codex1a")
        assert prefix == (f"mkdir -p -m 700 '{tmpdir}' && [ -O '{tmpdir}' ] && "
                          f"[ ! -L '{tmpdir}' ] && chmod 700 '{tmpdir}' && TMPDIR='{tmpdir}' ")
        assert engines.private_tmpdir_prefix("claude", "300") == ""
        assert engines.private_tmpdir_prefix("codex", "../x") == ""

    def test_callers_use_the_guarded_prefix(self):
        for relative in ("scripts/crontab-scheduler.py",
                         "web/backend/multi_agent/routers/config.py"):
            text = (BASE / relative).read_text()
            assert "engines.private_tmpdir_prefix(" in text, relative
            assert "mkdir -p '{tmpdir}'" not in text, relative


# ── Cibles tmux exactes ──────────────────────────────────────────────────────

class TestExactTmuxTargets:
    @pytest.mark.parametrize("relative", [
        "scripts/agent.sh", "scripts/infra.sh", "scripts/bridge.sh",
        "scripts/send.sh", "scripts/lib.sh",
    ])
    def test_session_lookups_never_match_by_prefix(self, relative):
        text = (BASE / relative).read_text()
        loose = re.findall(r'tmux (?:has-session|kill-session) -t "(?!=)[^"]*"', text)
        assert loose == [], f"{relative}: cible non ancrée {loose}"

    def test_stop_validates_the_identifier_first(self):
        text = (BASE / "scripts" / "agent.sh").read_text()
        start = text.index("stop_single() {")
        body = text[start:text.index("\n}\n", start)]
        assert body.index('validate_agent_id "$agent_id" || return 1') \
            < body.index("set_desired_state")


# ── /health du bridge Chrome : jeton lu, jamais sur une ligne de commande ────

# Valeur de test écrite en deux morceaux : d'un seul tenant, gitleaks (CI,
# security.yml) la prend pour une clé et fait échouer la release.
BRIDGE_TOKEN = ("01234567" + "89abcdef") * 4


def _bridge_handler(expected_token):
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            authorised = expected_token is None \
                or self.headers.get("Authorization") == f"Bearer {expected_token}"
            body = json.dumps({"status": "ok", "extensionConnected": True} if authorised
                              else {"error": "Unauthorized: missing or invalid token"}).encode()
            self.send_response(200 if authorised else 401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass
    return Handler


@contextlib.contextmanager
def _fake_bridge(expected_token=BRIDGE_TOKEN):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _bridge_handler(expected_token))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _closed_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


_HEALTH = (f'source "{BASE}/scripts/lib.sh"; rc=0; body=$(cdp_bridge_health) || rc=$?; '
           'printf "rc=%s body=%s state=%s\\n" "$rc" "$body" "$(cdp_bridge_state)"')


class TestCdpBridgeHealth:
    """Le bridge Chrome exige son jeton sur chaque requête, /health compris :
    infra.sh l'interrogeait sans jeton — un bridge à jour aurait été annoncé
    « NOT RUNNING », ou pire « OK » sur la seule foi d'une réponse 401."""

    def _home(self, tmp_path, content=BRIDGE_TOKEN + "\n", relative=".config/cdp-bridge/token"):
        token = tmp_path / "home" / relative
        token.parent.mkdir(parents=True, exist_ok=True)
        token.write_text(content)
        token.chmod(0o600)
        return tmp_path / "home"

    def test_token_file_of_the_account_is_sent(self, tmp_path):
        with _fake_bridge() as port:
            proc = _bash(_HEALTH, _env(HOME=str(self._home(tmp_path)), CDP_BRIDGE_PORT=str(port)))
        assert proc.stdout == 'rc=0 body={"status": "ok", "extensionConnected": true} state=ok\n', proc.stderr

    def test_windows_line_ending_in_the_file_is_not_part_of_the_token(self, tmp_path):
        home = self._home(tmp_path, BRIDGE_TOKEN + "\r\n")
        with _fake_bridge() as port:
            proc = _bash(_HEALTH, _env(HOME=str(home), CDP_BRIDGE_PORT=str(port)))
        assert proc.stdout.startswith("rc=0 "), proc.stdout

    def test_environment_token_wins_over_the_file(self, tmp_path):
        home = self._home(tmp_path, "f" * 64 + "\n")
        with _fake_bridge() as port:
            proc = _bash(_HEALTH, _env(HOME=str(home), CDP_BRIDGE_PORT=str(port),
                                       CDP_BRIDGE_TOKEN=BRIDGE_TOKEN))
        assert proc.stdout.startswith("rc=0 "), proc.stdout

    def test_same_file_rule_as_the_bridge(self, tmp_path):
        """CDP_BRIDGE_TOKEN_FILE, sinon XDG_CONFIG_HOME absolu, sinon ~/.config."""
        home = self._home(tmp_path, "f" * 64 + "\n")
        elsewhere = tmp_path / "ailleurs" / "jeton"
        elsewhere.parent.mkdir()
        elsewhere.write_text(BRIDGE_TOKEN + "\n")
        xdg = tmp_path / "xdg" / "cdp-bridge" / "token"
        xdg.parent.mkdir(parents=True)
        xdg.write_text(BRIDGE_TOKEN + "\n")
        with _fake_bridge() as port:
            common = dict(HOME=str(home), CDP_BRIDGE_PORT=str(port))
            by_file = _bash(_HEALTH, _env(CDP_BRIDGE_TOKEN_FILE=str(elsewhere), **common))
            by_xdg = _bash(_HEALTH, _env(XDG_CONFIG_HOME=str(tmp_path / "xdg"), **common))
            relative_xdg = _bash(_HEALTH, _env(XDG_CONFIG_HOME="xdg", **common), cwd=str(tmp_path))
        assert by_file.stdout.startswith("rc=0 "), by_file.stdout
        assert by_xdg.stdout.startswith("rc=0 "), by_xdg.stdout
        # XDG relatif : ignoré, comme dans cdp-bridge-host.js → ~/.config (mauvais jeton ici)
        assert relative_xdg.stdout.startswith("rc=4 "), relative_xdg.stdout

    def test_refused_token_is_told_apart_from_a_healthy_bridge(self, tmp_path):
        home = tmp_path / "home-sans-jeton"
        home.mkdir()
        with _fake_bridge() as port:
            proc = _bash(_HEALTH, _env(HOME=str(home), CDP_BRIDGE_PORT=str(port)))
        assert proc.stdout == ('rc=4 body={"error": "Unauthorized: missing or invalid token"} '
                               'state=refused\n'), proc.stderr

    def test_bridge_from_before_the_token_still_answers(self, tmp_path):
        home = tmp_path / "home-sans-jeton"
        home.mkdir()
        with _fake_bridge(expected_token=None) as port:
            proc = _bash(_HEALTH, _env(HOME=str(home), CDP_BRIDGE_PORT=str(port)))
        assert proc.stdout.startswith("rc=0 ") and proc.stdout.endswith("state=ok\n"), proc.stdout

    def test_nothing_listening_is_down_not_refused(self, tmp_path):
        proc = _bash(_HEALTH, _env(HOME=str(self._home(tmp_path)), CDP_BRIDGE_PORT=str(_closed_port())))
        assert proc.stdout == "rc=1 body= state=down\n", proc.stderr

    def _recording_curl(self, tmp_path):
        argv, headers = tmp_path / "curl.argv", tmp_path / "curl.headers"
        _fake_bin(tmp_path / "bin", "curl",
                  f'printf "%s\\n" "$@" >> "{argv}"\n'
                  f'for a in "$@"; do case "$a" in @*) cat "${{a#@}}" >> "{headers}" ;; esac; done\n'
                  'printf "{}\\n200"\n')
        return argv, headers

    def test_token_never_reaches_a_command_line(self, tmp_path):
        argv, headers = self._recording_curl(tmp_path)
        env = _env(HOME=str(self._home(tmp_path)), CDP_BRIDGE_PORT="9222")
        env["PATH"] = f"{tmp_path / 'bin'}:{env['PATH']}"
        proc = _bash(_HEALTH, env)
        assert proc.stdout.startswith("rc=0 "), proc.stderr
        assert BRIDGE_TOKEN not in argv.read_text()
        assert f"Authorization: Bearer {BRIDGE_TOKEN}\n" in headers.read_text()
        assert "http://127.0.0.1:9222/health" in argv.read_text().splitlines()

    @pytest.mark.parametrize("token", ["abc def", "abc\tdef", "abc\ndef: x"])
    def test_token_that_would_split_the_header_is_not_sent(self, tmp_path, token):
        argv, headers = self._recording_curl(tmp_path)
        home = tmp_path / "home-sans-jeton"
        home.mkdir()
        env = _env(HOME=str(home), CDP_BRIDGE_PORT="9222", CDP_BRIDGE_TOKEN=token)
        env["PATH"] = f"{tmp_path / 'bin'}:{env['PATH']}"
        _bash(_HEALTH, env)
        assert not headers.exists()
        assert "-H" not in argv.read_text().splitlines()

    def test_infra_goes_through_the_helper(self):
        text = (BASE / "scripts" / "infra.sh").read_text()
        assert not re.search(r"curl[^\n]*:9222", text)
        assert "cdp_bridge_health" in text and "cdp_bridge_state" in text


class TestTestsNeverUseTheLiveBus:
    """« pytest tests/ » tourne sur des machines en service : hub-release.sh le
    lance à chaque release. Deux tests visaient le Redis de la machine
    (localhost:6379) ; l'un supprimait agent:300/301:inbox|outbox puis y
    écrivait une requête : les flux réels étaient effacés s'ils existaient,
    et un bridge en marche pouvait livrer la requête à son agent (relevé mx9,
    2026-12-06 ; suppression et écriture observées, livraison non observée).
    Un test qui a besoin d'un vrai Redis prend la fixture `redis_client` :
    serveur privé, port libre."""

    LOCAL = r"(?:localhost|127\.0\.0\.1|::1|\[::1\])"

    def _clients(self):
        for path in sorted((BASE / "tests").glob("*.py")):
            if path.name == Path(__file__).name:
                continue   # ce fichier cite les formes interdites
            text = path.read_text(encoding="utf-8")
            for match in re.finditer(r"\bRedis\(([^()]*(?:\([^()]*\)[^()]*)*)\)", text):
                yield path.name, match.group(1), text.count("\n", 0, match.start()) + 1
            for match in re.finditer(r"redis://[^\s\"']*", text):
                yield path.name, match.group(0), text.count("\n", 0, match.start()) + 1

    def test_no_client_targets_the_standard_local_port(self):
        offenders = []
        for name, args, line in self._clients():
            if args.startswith("redis://"):
                if re.match(rf"redis://{self.LOCAL}(?::6379)?(?:/|$)", args):
                    offenders.append(f"{name}:{line}: {args}")
                continue
            names_port = re.search(r"\bport\s*=", args)
            if re.search(r"\bport\s*=\s*6379\b", args):
                offenders.append(f"{name}:{line}: port=6379")
            elif re.search(rf"\bhost\s*=\s*['\"]{self.LOCAL}['\"]", args) and not names_port:
                offenders.append(f"{name}:{line}: hôte local sans port (6379 par défaut)")
        assert offenders == [], offenders

    def test_real_clients_in_the_suite_use_a_free_private_port(self):
        """Les clients réels restants : chacun vise le port qu'il vient d'obtenir."""
        real = [(name, args) for name, args, _ in self._clients()
                if not args.startswith("redis://") and "port" in args]
        assert real, "plus aucun client Redis réel dans tests/ : garde à revoir"
        for name, args in real:
            assert re.search(r"\bport\s*=\s*(?:port|private\[\"port\"\])", args), (name, args)

    def test_the_two_former_offenders_take_the_private_fixture(self):
        for name in ("test_correlation_id.py", "test_rate_limit_redis.py"):
            text = (BASE / "tests" / name).read_text(encoding="utf-8")
            assert "redis_client" in text, name
            code = "\n".join(line for line in text.splitlines()
                             if not line.lstrip().startswith("#"))
            assert "6379" not in code.replace('!= 6379', ''), name
            assert "localhost" not in code, name
