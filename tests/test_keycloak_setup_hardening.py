"""
Scripts Keycloak, import du realm et worktree de release (relevé mx9, 2026-12-05).

F-12 — setup/keycloak_*.sh et setup/install_keycloak.sh :
- le mot de passe admin, celui du compte et le jeton admin étaient des
  ARGUMENTS de curl / docker (« -d …password=$X », « -H "Authorization: Bearer
  $T" », « -e KC_BOOTSTRAP_ADMIN_PASSWORD=$X ») : ps et /proc/*/cmdline les
  montrent à tous les comptes de la machine ;
- setup/secrets.cfg était exécuté (source / eval) : une valeur « $(…) » y
  devenait une commande ;
- nom de compte et mot de passe étaient concaténés dans le JSON et les URL :
  un « " » changeait le JSON, un « / » ou « ? » changeait l'URL.

web/keycloak/realm-multi-agent.json : redirectUris et webOrigins « * », flux
standard actif, comptes livrés avec des mots de passe connus, sslRequired none.

Installations existantes : Keycloak accepte encore admin/admin (le mot de passe
de secrets.cfg ne sert qu'à la création). Les scripts gardent ce repli mais
signalent tout jeton admin obtenu avec un mot de passe par défaut publié.

F-15 — patch/hub-release.sh : worktree de release à un chemin prévisible.

Les scripts ne tournent que sur des copies sous tmp_path, avec un PATH qui ne
contient QUE des exécutables du test : faux curl / docker / sudo (ils
enregistrent arguments, stdin et fichiers lus) et, pour chaque outil réel
utilisé, un relais qui enregistre ses arguments avant de l'exécuter. Aucun
appel ne peut atteindre le Keycloak ni le docker de la machine, et TOUT
processus lancé par un script a ses arguments contrôlés.
"""
import base64
import json
import os
import re
import select
import shutil
import stat
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SETUP = ROOT / "setup"
# Lecteur commun de secrets.cfg (infra.sh, agent.sh, web.sh) : les cinq scripts
# le sourcent, aucun n'a son propre analyseur.
SECRETS_LIB = ROOT / "scripts" / "secrets.sh"
REALM_FILE = ROOT / "web" / "keycloak" / "realm-multi-agent.json"
USER_SCRIPTS = ("keycloak_user_create.sh", "keycloak_user_delete.sh",
                "keycloak_user_list.sh", "keycloak_passwd_modify.sh")
ALL_SCRIPTS = USER_SCRIPTS + ("install_keycloak.sh",)
# Outils réels dont les scripts ont le droit de dépendre (ni jq, ni rm).
REAL_TOOLS = ("python3", "tr", "cut", "ls", "grep", "date", "mktemp", "chmod",
              "mkdir", "mv", "basename", "dirname", "uname", "sleep")

KC = "http://keycloak.invalid:8080"
HEALTH = "http://keycloak-health.invalid:9000"
API = KC + "/admin/realms/multi-agent"
ADMIN_USER = "kcadmin"
ADMIN_PW = 'Adm1n "dq" \\ $HOME `id` &=+%é'      # gitleaks:allow
DB_PW = 'Db "p" \\ $w &='                         # gitleaks:allow
# Guillemet, antislash, dollar, espace, esperluette, égal — et quelques autres.
NASTY_PW = 'p"a\\s $HOME `id` $(id) &=%+;\'é|#x'  # gitleaks:allow
TTY_PW = 'Tty "pw" $x 42'                         # gitleaks:allow
USER_ID = "3f2b8c1e-5d47-4a9b-8e21-0c9d7a6b5e4f"
ROLE_ID = "9a8b7c6d-1e2f-4a3b-9c4d-5e6f7a8b9c0d"
CLIENT_UUID = "11111111-2222-4333-8444-555555555555"
SCOPE_UUID = "66666666-7777-4888-9999-aaaaaaaaaaaa"


def _b64(data):
    return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")


def _jwt(**claims):
    return f"{_b64({'alg': 'none'})}.{_b64(claims)}.c2ln"


ADMIN_TOKEN = _jwt(sub="admin-cli", jti="jeton-admin-du-test")
USER_TOKEN = _jwt(preferred_username="dev1", jti="jeton-du-compte")

# ── Faux exécutables ─────────────────────────────────────────────────────────

FAKE_CURL = r'''
import base64, json, os, re, sys

state = os.environ["MA_FAKE_DIR"]
argv = sys.argv[1:]
VALUE_OPTS = {"-o", "-w", "--max-time", "-X", "-H", "-d", "--data-binary"}
FLAG_OPTS = {"-s"}
method = url = out_file = write_out = body = None
headers, unsupported = [], []
_stdin = None


def from_file(spec):
    global _stdin
    path = spec[1:]
    if path == "-":
        if _stdin is None:
            _stdin = sys.stdin.buffer.read()
        return _stdin
    with open(path, "rb") as fh:
        return fh.read()


i = 0
while i < len(argv):
    arg = argv[i]
    if arg in VALUE_OPTS and i + 1 < len(argv):
        value = argv[i + 1]
        i += 2
        if arg == "-X":
            method = value
        elif arg == "-o":
            out_file = value
        elif arg == "-w":
            write_out = value
        elif arg == "-H":
            if value.startswith("@"):
                headers += [line for line in from_file(value).decode().splitlines() if line.strip()]
            else:
                headers.append(value)
        elif arg in ("-d", "--data-binary"):
            body = from_file(value) if value.startswith("@") else value.encode()
    elif arg in FLAG_OPTS:
        i += 1
    elif arg.startswith("-"):
        unsupported.append(arg)
        i += 1
    else:
        url = arg
        i += 1
method = method or ("POST" if body is not None else "GET")

with open(os.path.join(state, "curl_rules.json")) as fh:
    rules = json.load(fh)
used_path = os.path.join(state, "curl_used.json")
used = {}
if os.path.exists(used_path):
    with open(used_path) as fh:
        used = json.load(fh)
status, answer, exit_code, matched = 404, '{"error": "faux curl : aucune regle"}', 0, None
for index, rule in enumerate(rules):
    if rule["method"] != method or not re.search(rule["url"], url or ""):
        continue
    if rule["times"] is not None and used.get(str(index), 0) >= rule["times"]:
        continue
    used[str(index)] = used.get(str(index), 0) + 1
    status, answer, exit_code, matched = rule["status"], rule["body"], rule["exit"], index
    break
with open(used_path, "w") as fh:
    json.dump(used, fh)
with open(os.path.join(state, "curl_calls.jsonl"), "a") as fh:
    fh.write(json.dumps({
        "argv": argv, "method": method, "url": url, "headers": headers,
        "body_b64": None if body is None else base64.b64encode(body).decode(),
        "unsupported": unsupported, "rule": matched, "status": status}) + "\n")
if unsupported:
    sys.stderr.write("faux curl : option non geree %s\n" % unsupported)
    sys.exit(96)
if out_file is None:
    sys.stdout.write(answer)
if write_out:
    sys.stdout.write(write_out.replace("%{http_code}", str(status)))
sys.exit(exit_code)
'''

FAKE_DOCKER = r'''
import json, os, sys

state = os.environ["MA_FAKE_DIR"]
argv = sys.argv[1:]
record = {"argv": argv}
if "--env-file" in argv:
    path = argv[argv.index("--env-file") + 1]
    record["env_file_path"] = path
    record["env_file_mode"] = oct(os.stat(path).st_mode & 0o777)
    with open(path, "rb") as fh:
        record["env_file"] = fh.read().decode("utf-8")
with open(os.path.join(state, "docker_calls.jsonl"), "a") as fh:
    fh.write(json.dumps(record) + "\n")
command = argv[0] if argv else ""
if command == "ps":
    listing = os.path.join(state, "docker_ps.txt")
    if os.path.exists(listing):
        with open(listing) as fh:
            sys.stdout.write(fh.read())
elif command == "run":
    if os.path.exists(os.path.join(state, "docker_run_fails")):
        sys.stderr.write("faux docker : run en echec\n")
        sys.exit(125)
    print("f00dfeedcafe")
sys.exit(0)
'''

FAKE_SUDO = r'''
import json, os, sys

with open(os.path.join(os.environ["MA_FAKE_DIR"], "sudo_calls.jsonl"), "a") as fh:
    fh.write(json.dumps({"argv": sys.argv[1:]}) + "\n")
sys.exit(1)
'''

# Relais d'un outil réel : nom, nombre d'arguments, arguments (séparés par
# NUL, un fichier par processus), puis l'outil lui-même.
SHIM = '''#!/bin/bash
printf '%s\\0' "{name}" "$#" "$@" >> "$MA_FAKE_DIR/argv/{name}.$$"
exec "{real}" "$@"
'''


def rule(method, url, status=200, body="", times=None, exit_code=0):
    return {"method": method, "url": url, "status": status, "body": body,
            "times": times, "exit": exit_code}


USER = {"id": USER_ID, "username": "dev1", "enabled": True}
HEALTH_OK = rule("GET", r"/health/ready$")
ADMIN_LOGIN = rule("POST", r"/realms/master/protocol/openid-connect/token$",
                   body=json.dumps({"access_token": ADMIN_TOKEN, "expires_in": 60}))
USER_LOGIN = rule("POST", r"/realms/multi-agent/protocol/openid-connect/token$",
                  body=json.dumps({"access_token": USER_TOKEN}))
CREATE_OK = rule("POST", r"/admin/realms/multi-agent/users$", status=201)
RESET_OK = rule("PUT", rf"/admin/realms/multi-agent/users/{USER_ID}/reset-password$", status=204)
DELETE_OK = rule("DELETE", rf"/admin/realms/multi-agent/users/{USER_ID}$", status=204)
ROLE_FOUND = rule("GET", r"/admin/realms/multi-agent/roles/operator$",
                  body=json.dumps({"id": ROLE_ID, "name": "operator", "composite": False}))
MAPPING_OK = rule("POST", rf"/admin/realms/multi-agent/users/{USER_ID}/role-mappings/realm$",
                  status=204)
LIST_USERS = rule("GET", r"/admin/realms/multi-agent/users\?max=100$", body=json.dumps([
    USER, {"id": "0f0e0d0c-0b0a-4908-8706-050403020100", "username": "alice", "enabled": False}]))


def user_lookup(*users, times=None):
    return rule("GET", r"/admin/realms/multi-agent/users\?username=",
                body=json.dumps(list(users)), times=times)


def form(body):
    return urllib.parse.parse_qs(body, keep_blank_values=True, strict_parsing=True)


class Sandbox:
    def __init__(self, root):
        self.root = root
        self.repo, self.bin, self.fake = root / "repo", root / "bin", root / "fake"
        self.tmp, self.cwd, self.home = root / "tmp", root / "cwd", root / "home"
        for directory in (self.repo / "setup", self.repo / "scripts",
                          self.repo / "web" / "keycloak", self.bin,
                          self.fake / "argv", self.tmp, self.cwd, self.home):
            directory.mkdir(parents=True)
        for name in ALL_SCRIPTS:
            shutil.copy(SETUP / name, self.repo / "setup" / name)
        self.secrets_lib = self.repo / "scripts" / SECRETS_LIB.name
        shutil.copy(SECRETS_LIB, self.secrets_lib)
        shutil.copy(REALM_FILE, self.repo / "web" / "keycloak" / REALM_FILE.name)
        for name, source in (("curl", FAKE_CURL), ("docker", FAKE_DOCKER), ("sudo", FAKE_SUDO)):
            self._executable(name, f"#!{sys.executable}\n{source}")
        for name in REAL_TOOLS:
            real = shutil.which(name)
            assert real, f"outil absent de la machine de test : {name}"
            self._executable(name, SHIM.format(name=name, real=real))
        self.secrets_file = self.repo / "setup" / "secrets.cfg"
        self.rules()
        self.secrets()

    def _executable(self, name, content):
        path = self.bin / name
        path.write_text(content, encoding="utf-8")
        path.chmod(0o755)

    def secrets(self, lines=None, *, text=None, mode=0o600):
        """Faux setup/secrets.cfg : `lines` remplace tout, `text` s'ajoute au socle."""
        if lines is None:
            lines = [f"KEYCLOAK_URL={KC}", f"KEYCLOAK_HEALTH_URL={HEALTH}",
                     f"KEYCLOAK_ADMIN={ADMIN_USER}", "KEYCLOAK_REALM=multi-agent"]
            if text is None:
                # Entre apostrophes : la valeur contient des blancs et des « " ».
                lines.append(f"KEYCLOAK_ADMIN_PASSWORD='{ADMIN_PW}'")
        content = "\n".join(lines) + "\n" + (text or "")
        self.secrets_file.write_bytes(content.encode("utf-8"))
        self.secrets_file.chmod(mode)

    def rules(self, *rules):
        """Réponses du faux curl, dans l'ordre ; les compteurs `times` repartent de zéro."""
        (self.fake / "curl_rules.json").write_text(json.dumps([*rules, HEALTH_OK, ADMIN_LOGIN]))
        (self.fake / "curl_used.json").write_text("{}")

    def env(self, **extra):
        # Environnement fermé : PATH = exécutables du test, rien d'hérité.
        return {"PATH": str(self.bin), "HOME": str(self.home), "TMPDIR": str(self.tmp),
                "MA_FAKE_DIR": str(self.fake), "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", **extra}

    def script(self, name):
        return str(self.repo / "setup" / name)

    def run(self, name, *args, input=None, env=None):
        stdin = {"input": input} if input is not None else {"stdin": subprocess.DEVNULL}
        return subprocess.run(["/bin/bash", self.script(name), *args], cwd=self.cwd,
                              env=self.env(**(env or {})), capture_output=True, text=True,
                              timeout=120, **stdin)

    def _jsonl(self, name):
        path = self.fake / name
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def curl(self):
        calls = self._jsonl("curl_calls.jsonl")
        for call in calls:
            assert not call["unsupported"], f"option curl non gérée par le faux : {call['argv']}"
            raw = call.pop("body_b64")
            call["body"] = None if raw is None else base64.b64decode(raw).decode("utf-8")
        return calls

    def calls(self, method, suffix):
        return [c for c in self.curl() if c["method"] == method and (c["url"] or "").endswith(suffix)]

    def one(self, method, suffix):
        found = self.calls(method, suffix)
        assert len(found) == 1, f"{method} …{suffix} : {len(found)} appel(s), 1 attendu"
        return found[0]

    def docker(self, command=None):
        calls = self._jsonl("docker_calls.jsonl")
        return [c for c in calls if command is None or c["argv"][:1] == [command]]

    def sudo(self):
        return self._jsonl("sudo_calls.jsonl")

    def all_argv(self):
        """(nom, arguments) de CHAQUE processus lancé par le script."""
        seen = [("curl", c["argv"]) for c in self._jsonl("curl_calls.jsonl")]
        seen += [("docker", c["argv"]) for c in self.docker()]
        seen += [("sudo", c["argv"]) for c in self.sudo()]
        for path in sorted((self.fake / "argv").iterdir()):
            tokens = path.read_bytes().split(b"\0")[:-1]
            position = 0
            while position < len(tokens):
                count = int(tokens[position + 1])
                arguments = tokens[position + 2:position + 2 + count]
                seen.append((tokens[position].decode(),
                             [a.decode("utf-8", "surrogateescape") for a in arguments]))
                position += 2 + count
        return seen

    def assert_secrets_off_argv(self, *secrets):
        seen = self.all_argv()
        assert {name for name, _ in seen} & {"curl", "docker"}, "aucun appel enregistré"
        assert "dirname" in {name for name, _ in seen}, "les relais n'enregistrent rien"
        for name, argv in seen:
            for argument in argv:
                for secret in secrets:
                    assert secret not in argument, f"secret en argument de {name} : {argv!r}"

    def pwned(self):
        return sorted(str(p.relative_to(self.root)) for p in self.root.rglob("PWNED*"))

    def files_containing(self, secret):
        """Fichiers du bac à sable (hors enregistrements du test) contenant `secret`."""
        needle = secret.encode("utf-8")
        return sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*")
                      if p.is_file() and self.fake not in p.parents and needle in p.read_bytes())


@pytest.fixture
def sb(tmp_path):
    return Sandbox(tmp_path)


def _read(name):
    return (SETUP / name).read_text(encoding="utf-8")


def _code_lines(text):
    return [line for line in text.splitlines() if not line.lstrip().startswith("#")]


# ── 1. Aucun secret en argument, valeurs intactes ────────────────────────────

class TestSecretsStayOffCommandLines:
    def test_create_delivers_secrets_intact_and_off_every_argv(self, sb):
        sb.rules(user_lookup(times=1), user_lookup(USER), ROLE_FOUND, CREATE_OK, MAPPING_OK,
                 USER_LOGIN)
        r = sb.run("keycloak_user_create.sh", "dev1", "-", "operator", input=NASTY_PW + "\n")
        assert r.returncode == 0, r.stdout + r.stderr

        token = sb.one("POST", "/realms/master/protocol/openid-connect/token")
        assert token["url"] == KC + "/realms/master/protocol/openid-connect/token"
        assert form(token["body"]) == {"grant_type": ["password"], "client_id": ["admin-cli"],
                                       "username": [ADMIN_USER], "password": [ADMIN_PW]}

        created = sb.one("POST", "/admin/realms/multi-agent/users")
        assert json.loads(created["body"]) == {
            "username": "dev1", "enabled": True,
            "credentials": [{"type": "password", "value": NASTY_PW, "temporary": False}]}
        assert created["headers"] == ["Authorization: Bearer " + ADMIN_TOKEN,
                                      "Content-Type: application/json"]

        login = sb.one("POST", "/realms/multi-agent/protocol/openid-connect/token")
        assert form(login["body"]) == {"grant_type": ["password"], "client_id": ["multi-agent-web"],
                                       "username": ["dev1"], "password": [NASTY_PW]}

        sb.assert_secrets_off_argv(ADMIN_PW, NASTY_PW, ADMIN_TOKEN, USER_TOKEN)
        for secret in (ADMIN_PW, NASTY_PW, ADMIN_TOKEN, USER_TOKEN):
            assert secret not in r.stdout + r.stderr

    def test_every_admin_call_reads_the_bearer_from_a_descriptor(self, sb):
        sb.rules(user_lookup(times=1), user_lookup(USER), ROLE_FOUND, CREATE_OK, MAPPING_OK,
                 USER_LOGIN)
        assert sb.run("keycloak_user_create.sh", "dev1", "-", "operator",
                      input=NASTY_PW + "\n").returncode == 0
        admin_calls = [c for c in sb.curl() if "/admin/realms/" in c["url"]]
        assert len(admin_calls) >= 5
        for call in admin_calls:
            assert "Authorization: Bearer " + ADMIN_TOKEN in call["headers"], call["url"]
            header_args = [call["argv"][i + 1] for i, a in enumerate(call["argv"]) if a == "-H"]
            assert any(h.startswith("@/") for h in header_args), call["argv"]
            assert not any("Authorization" in a or "Bearer" in a for a in call["argv"])

    def test_password_given_as_argument_is_flagged_and_stays_off_child_argv(self, sb):
        """Forme historique conservée : le mot de passe est dans l'argv du script
        lui-même (inévitable), jamais dans celui d'un processus qu'il lance."""
        sb.rules(user_lookup(times=1), CREATE_OK, USER_LOGIN)
        r = sb.run("keycloak_user_create.sh", "dev1", NASTY_PW)
        assert r.returncode == 0, r.stdout + r.stderr
        assert "visible in ps" in r.stdout
        created = sb.one("POST", "/admin/realms/multi-agent/users")
        assert json.loads(created["body"])["credentials"][0]["value"] == NASTY_PW
        sb.assert_secrets_off_argv(ADMIN_PW, NASTY_PW, ADMIN_TOKEN, USER_TOKEN)
        assert NASTY_PW not in r.stdout + r.stderr

    def test_stdin_password_without_trailing_newline(self, sb):
        sb.rules(user_lookup(times=1), CREATE_OK, USER_LOGIN)
        r = sb.run("keycloak_user_create.sh", "dev1", "-", input=NASTY_PW)
        assert r.returncode == 0, r.stdout + r.stderr
        assert "visible in ps" not in r.stdout
        created = sb.one("POST", "/admin/realms/multi-agent/users")
        assert json.loads(created["body"])["credentials"][0]["value"] == NASTY_PW

    def test_password_typed_at_a_terminal_is_not_echoed(self, sb):
        pty = pytest.importorskip("pty")
        sb.rules(user_lookup(times=1), CREATE_OK, USER_LOGIN)
        master, slave = pty.openpty()
        proc = subprocess.Popen(["/bin/bash", sb.script("keycloak_user_create.sh"), "dev1", "-"],
                                stdin=slave, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                cwd=sb.cwd, env=sb.env())
        os.close(slave)
        echoed = b""
        try:
            # L'invite sort une fois l'écho coupé : n'écrire qu'après elle.
            prompt, deadline = b"", time.monotonic() + 60
            while b"Password: " not in prompt and time.monotonic() < deadline:
                if select.select([proc.stderr], [], [], 1)[0]:
                    chunk = os.read(proc.stderr.fileno(), 4096)
                    if not chunk:
                        break
                    prompt += chunk
            assert b"Password: " in prompt, prompt
            os.write(master, (TTY_PW + "\n").encode())
            out, err = proc.communicate(timeout=120)
            while select.select([master], [], [], 0.2)[0]:
                try:
                    chunk = os.read(master, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                echoed += chunk
        finally:
            os.close(master)
            if proc.poll() is None:
                proc.kill()
        assert proc.returncode == 0, out.decode() + err.decode()
        assert TTY_PW.encode() not in echoed
        assert TTY_PW.encode() not in out + err
        created = sb.one("POST", "/admin/realms/multi-agent/users")
        assert json.loads(created["body"])["credentials"][0]["value"] == TTY_PW

    def test_passwd_modify_delivers_the_new_password_intact(self, sb):
        sb.rules(user_lookup(USER), RESET_OK, USER_LOGIN)
        r = sb.run("keycloak_passwd_modify.sh", "dev1", "-", input=NASTY_PW + "\n")
        assert r.returncode == 0, r.stdout + r.stderr
        reset = sb.one("PUT", f"/users/{USER_ID}/reset-password")
        assert reset["url"] == f"{API}/users/{USER_ID}/reset-password"
        assert json.loads(reset["body"]) == {"type": "password", "value": NASTY_PW,
                                             "temporary": False}
        assert reset["headers"] == ["Authorization: Bearer " + ADMIN_TOKEN,
                                    "Content-Type: application/json"]
        login = sb.one("POST", "/realms/multi-agent/protocol/openid-connect/token")
        assert form(login["body"])["password"] == [NASTY_PW]
        assert form(sb.one("POST", "/realms/master/protocol/openid-connect/token")["body"])[
            "password"] == [ADMIN_PW]
        sb.assert_secrets_off_argv(ADMIN_PW, NASTY_PW, ADMIN_TOKEN, USER_TOKEN)
        for secret in (ADMIN_PW, NASTY_PW, ADMIN_TOKEN, USER_TOKEN):
            assert secret not in r.stdout + r.stderr

    def test_list_and_delete_keep_admin_secrets_off_argv(self, sb):
        sb.rules(LIST_USERS, user_lookup(USER), DELETE_OK)
        listed = sb.run("keycloak_user_list.sh")
        assert listed.returncode == 0, listed.stdout + listed.stderr
        assert "dev1" in listed.stdout and "alice" in listed.stdout
        assert "Total: 2 user(s)" in listed.stdout
        deleted = sb.run("keycloak_user_delete.sh", "dev1")
        assert deleted.returncode == 0, deleted.stdout + deleted.stderr
        assert sb.one("DELETE", f"/users/{USER_ID}")["url"] == f"{API}/users/{USER_ID}"
        health = sb.calls("GET", "/health/ready")
        assert [c["url"] for c in health] == [HEALTH + "/health/ready"] * 2
        tokens = sb.calls("POST", "/realms/master/protocol/openid-connect/token")
        assert [form(c["body"])["password"] for c in tokens] == [[ADMIN_PW]] * 2
        sb.assert_secrets_off_argv(ADMIN_PW, ADMIN_TOKEN)
        for output in (listed, deleted):
            assert ADMIN_PW not in output.stdout + output.stderr
            assert ADMIN_TOKEN not in output.stdout + output.stderr

    def test_profile_scope_repair_uses_the_same_transport(self, sb):
        """Jeton de login sans preferred_username : le scope profile est rattaché
        au client — identifiants validés, jeton admin toujours hors argv."""
        no_username = rule("POST", r"/realms/multi-agent/protocol/openid-connect/token$",
                           body=json.dumps({"access_token": _jwt(sub="x")}))
        sb.rules(user_lookup(times=1), CREATE_OK, no_username,
                 rule("GET", r"/clients\?clientId=multi-agent-web$",
                      body=json.dumps([{"id": CLIENT_UUID}])),
                 rule("GET", r"/client-scopes$",
                      body=json.dumps([{"id": SCOPE_UUID, "name": "profile"}])),
                 rule("PUT", rf"/clients/{CLIENT_UUID}/default-client-scopes/{SCOPE_UUID}$",
                      status=204))
        r = sb.run("keycloak_user_create.sh", "dev1", "-", input=NASTY_PW + "\n")
        assert r.returncode == 0, r.stdout + r.stderr
        assert "Profile scope fixed" in r.stdout
        attach = sb.one("PUT", f"/default-client-scopes/{SCOPE_UUID}")
        assert attach["url"] == f"{API}/clients/{CLIENT_UUID}/default-client-scopes/{SCOPE_UUID}"
        sb.assert_secrets_off_argv(ADMIN_PW, NASTY_PW, ADMIN_TOKEN)

    def test_profile_scope_repair_refuses_ids_that_are_not_uuids(self, sb):
        no_username = rule("POST", r"/realms/multi-agent/protocol/openid-connect/token$",
                           body=json.dumps({"access_token": _jwt(sub="x")}))
        sb.rules(user_lookup(times=1), CREATE_OK, no_username,
                 rule("GET", r"/clients\?clientId=multi-agent-web$",
                      body=json.dumps([{"id": "../../users"}])),
                 rule("GET", r"/client-scopes$",
                      body=json.dumps([{"id": SCOPE_UUID, "name": "profile"}])))
        r = sb.run("keycloak_user_create.sh", "dev1", "-", input=NASTY_PW + "\n")
        assert r.returncode == 0, r.stdout + r.stderr
        assert "Profile scope fixed" not in r.stdout
        assert [c for c in sb.curl() if c["method"] == "PUT"] == []

    def test_static_no_secret_is_built_into_a_command_line(self):
        for name in ALL_SCRIPTS:
            code = "\n".join(_code_lines(_read(name)))
            assert not re.search(r'-H\s+"Authorization', code), name
            assert "Bearer $" not in code, name
            assert not re.search(r"password=\$", code), name
            assert '\\"value\\":\\"$' not in code, name
            assert not re.search(r"-e\s+KC_(BOOTSTRAP_ADMIN|DB)_PASSWORD", code), name
        for name in USER_SCRIPTS:
            # Forme vérifiée contre le vrai curl plus bas (contrat).
            assert ("curl -s --max-time 10 -H @<(printf 'Authorization: Bearer %s\\n' "
                    '"$ADMIN_TOKEN") "$@"') in _read(name), name


# ── 2. secrets.cfg est lu, jamais exécuté ────────────────────────────────────

# (texte écrit après « CLÉ= », valeur lue). Le lecteur commun prend un mot nu
# jusqu'au premier blanc, ou le contenu d'une paire de guillemets — sans
# jamais rien évaluer.
INJECTIONS = [
    ("$(touch PWNED_SUBST)", "$(touch"),
    ("`touch PWNED_BACKTICK`", "`touch"),
    ("x; touch PWNED_SEMI", "x;"),
    ('"$(touch PWNED_DQ)"', "$(touch PWNED_DQ)"),
    ("'`touch PWNED_SQ`; touch PWNED_SQ2'", "`touch PWNED_SQ`; touch PWNED_SQ2"),
    ('x"; touch PWNED_QUOTE; "', 'x";'),
    ("x && touch PWNED_AND", "x"),
    ("${IFS}$(touch${IFS}PWNED_IFS)", "${IFS}$(touch${IFS}PWNED_IFS)"),
    ("$'\\x41'$(touch PWNED_ANSI)", "$'\\x41'$(touch"),
]
# Lignes que le lecteur ignore, et clés qu'il lit mais qu'aucun script ne demande.
HOSTILE_LINES = ("touch PWNED_BARE_LINE\n"
                 "EVIL=$(touch PWNED_OTHER_KEY)\n"
                 "export KEYCLOAK_ADMIN=$(touch PWNED_EXPORT)\n"
                 "KEYCLOAK_ADMIN_PASSWORD_BIS=`touch PWNED_NEAR_KEY`\n")
USER_SCRIPT_RUNS = {
    "keycloak_user_list.sh": ((), None, (LIST_USERS,)),
    "keycloak_user_delete.sh": (("dev1",), None, (user_lookup(USER), DELETE_OK)),
    "keycloak_user_create.sh": (("dev1", "-"), NASTY_PW + "\n",
                                (user_lookup(times=1), CREATE_OK, USER_LOGIN)),
    "keycloak_passwd_modify.sh": (("dev1", "-"), NASTY_PW + "\n",
                                  (user_lookup(USER), RESET_OK, USER_LOGIN)),
}


def _keys_nobody_asked_for(sb):
    """Lignes que le lecteur commun accepte (clé en majuscules) et qui
    détourneraient un script s'il les prenait : choix des commandes (PATH,
    BASH_ENV — les relais du test sont des scripts bash), code de l'encodeur
    (KC_PY), arguments déjà contrôlés, chemins internes."""
    assert not re.search(r"[\s'\"]", str(sb.root))
    evil_bin = sb.root / "evilbin"
    evil_bin.mkdir()
    for name in ("curl", "docker", "sudo", *REAL_TOOLS):
        path = evil_bin / name
        path.write_text(f"#!/bin/bash\n: > '{sb.root}/PWNED_PATH_{name}'\nexit 1\n")
        path.chmod(0o755)
    bash_env = sb.root / "bash_env.sh"
    bash_env.write_text(f": > '{sb.root}/PWNED_BASH_ENV'\n")
    return (f"PATH={evil_bin}\n"
            f"BASH_ENV={bash_env}\n"
            "KC_PY='import os; open(os.environ[\"MA_FAKE_DIR\"] + \"/../PWNED_KC_PY\", \"w\")'\n"
            "USERNAME=intruder\nPASSWORD=changeme\nNEW_PASSWORD=changeme\nROLE=admin\n"
            "REALM=master\nADMIN_TOKEN=forged\n"
            "SECRETS_FILE=/nonexistent/secrets.cfg\nSECRETS_LIB=/nonexistent/secrets.sh\n"
            "SCRIPT_DIR=/nonexistent\nBASE_DIR=/nonexistent\n"
            "REALM_FILE=/nonexistent/realm.json\n")


class TestSecretsFileIsNeverExecuted:
    @pytest.mark.parametrize("written,literal", INJECTIONS)
    def test_user_script_reads_shell_syntax_as_text(self, sb, written, literal):
        sb.secrets(text=f"KEYCLOAK_ADMIN_PASSWORD={written}\n{HOSTILE_LINES}")
        sb.rules(LIST_USERS)
        r = sb.run("keycloak_user_list.sh")
        assert r.returncode == 0, r.stdout + r.stderr
        assert sb.pwned() == []
        token = sb.one("POST", "/realms/master/protocol/openid-connect/token")
        assert form(token["body"])["password"] == [literal]
        assert form(token["body"])["username"] == [ADMIN_USER]

    @pytest.mark.parametrize("name", sorted(USER_SCRIPT_RUNS))
    def test_every_user_script_is_covered(self, sb, name):
        args, stdin, rules = USER_SCRIPT_RUNS[name]
        # Entre guillemets doubles : la forme que « source » exécutait.
        sb.secrets(text=f'KEYCLOAK_ADMIN_PASSWORD="$(touch PWNED_SUBST)`touch PWNED_BT`"\n'
                        f"{HOSTILE_LINES}")
        sb.rules(*rules)
        r = sb.run(name, *args, input=stdin)
        assert r.returncode == 0, r.stdout + r.stderr
        assert sb.pwned() == []
        token = sb.one("POST", "/realms/master/protocol/openid-connect/token")
        assert form(token["body"])["password"] == ["$(touch PWNED_SUBST)`touch PWNED_BT`"]

    @pytest.mark.parametrize("written,literal", INJECTIONS)
    def test_install_reads_shell_syntax_as_text(self, sb, written, literal):
        sb.secrets([f"KEYCLOAK_ADMIN_PASSWORD={written}",
                    'KEYCLOAK_PUBLIC_URL="https://dash.example.test$(touch PWNED_URL)"'],
                   text=HOSTILE_LINES)
        r = sb.run("install_keycloak.sh")
        assert r.returncode == 0, r.stdout + r.stderr
        assert sb.pwned() == []
        (started,) = sb.docker("run")
        assert started["env_file"].splitlines()[0] == "KC_BOOTSTRAP_ADMIN_PASSWORD=" + literal
        assert "KC_HOSTNAME=https://dash.example.test$(touch PWNED_URL)" in started["argv"]

    @pytest.mark.parametrize("text,expected", [
        ("KEYCLOAK_ADMIN_PASSWORD=plain-value\n", "plain-value"),
        ("KEYCLOAK_ADMIN_PASSWORD=plain-value   # commentaire\n", "plain-value"),
        ('KEYCLOAK_ADMIN_PASSWORD="double quoted"\n', "double quoted"),
        ("KEYCLOAK_ADMIN_PASSWORD='single $quoted \"dq\" \\'\n", 'single $quoted "dq" \\'),
        ('KEYCLOAK_ADMIN_PASSWORD="hash # inside"   # commentaire\n', "hash # inside"),
        ("KEYCLOAK_ADMIN_PASSWORD=a#b\n", "a#b"),
        ('KEYCLOAK_ADMIN_PASSWORD=a"b\n', 'a"b'),
        ("KEYCLOAK_ADMIN_PASSWORD=crlf-value\r\n", "crlf-value"),
        ("KEYCLOAK_ADMIN_PASSWORD=no-final-newline", "no-final-newline"),
        ("KEYCLOAK_ADMIN_PASSWORD=first\nKEYCLOAK_ADMIN_PASSWORD=last-wins\n", "last-wins"),
        # Valeur courte exprès : plus longue, gitleaks (CI) la prend pour un secret.
        ("KEYCLOAK_ADMIN_PASSWORD=a=b=c\n", "a=b=c"),
        # Colonne 0 et nom exact seulement : sinon la valeur par défaut historique.
        ("  KEYCLOAK_ADMIN_PASSWORD=indented\n", "admin"),
        ("export KEYCLOAK_ADMIN_PASSWORD=exported\n", "admin"),
        ("KEYCLOAK_ADMIN_PASSWORD_OLD=other-key\n", "admin"),
        ("KEYCLOAK_ADMIN_PASSWORD=\n", "admin"),
    ])
    def test_values_reach_keycloak_as_the_shared_reader_gives_them(self, sb, text, expected):
        """Formes d'un secrets.cfg ordinaire, lues par scripts/secrets.sh (dont la
        grammaire est verrouillée par tests/test_scripts_hardening.py)."""
        sb.secrets(text=text)
        sb.rules(LIST_USERS)
        r = sb.run("keycloak_user_list.sh")
        assert r.returncode == 0, r.stdout + r.stderr
        token = sb.one("POST", "/realms/master/protocol/openid-connect/token")
        assert form(token["body"]) == {"grant_type": ["password"], "client_id": ["admin-cli"],
                                       "username": [ADMIN_USER], "password": [expected]}

    def test_file_wins_over_environment_and_environment_fills_the_gaps(self, sb):
        sb.rules(LIST_USERS)
        env = {"KEYCLOAK_ADMIN_PASSWORD": "from-environment", "KEYCLOAK_ADMIN": "env-admin"}
        assert sb.run("keycloak_user_list.sh", env=env).returncode == 0
        sb.secrets([f"KEYCLOAK_URL={KC}", f"KEYCLOAK_HEALTH_URL={HEALTH}"])
        assert sb.run("keycloak_user_list.sh", env=env).returncode == 0
        first, second = sb.calls("POST", "/realms/master/protocol/openid-connect/token")
        assert (form(first["body"])["username"], form(first["body"])["password"]) == (
            [ADMIN_USER], [ADMIN_PW])
        assert (form(second["body"])["username"], form(second["body"])["password"]) == (
            ["env-admin"], ["from-environment"])

    def test_hostile_realm_from_the_file_is_refused_before_any_call(self, sb):
        sb.secrets([f"KEYCLOAK_URL={KC}", f"KEYCLOAK_HEALTH_URL={HEALTH}",
                    "KEYCLOAK_REALM=multi-agent/../master"])
        r = sb.run("keycloak_user_list.sh")
        assert r.returncode == 1
        assert "Invalid KEYCLOAK_REALM" in r.stdout
        assert sb.curl() == []

    @pytest.mark.parametrize("name", ALL_SCRIPTS)
    def test_readable_secrets_file_warns_with_the_chmod_command(self, sb, name):
        """Fichier lisible par d'autres comptes : avertissement, pas de refus."""
        args, stdin, rules = USER_SCRIPT_RUNS.get(name, ((), None, ()))
        sb.rules(*rules)
        sb.secrets_file.chmod(0o644)
        loose = sb.run(name, *args, input=stdin)
        assert loose.returncode == 0, loose.stdout + loose.stderr
        warnings = [line for line in loose.stdout.splitlines() if "chmod 600" in line]
        assert len(warnings) == 1 and str(sb.secrets_file) in warnings[0]

        sb.rules(*rules)
        sb.secrets_file.chmod(0o600)
        strict = sb.run(name, *args, input=stdin)
        assert "chmod 600" not in strict.stdout + strict.stderr

    @pytest.mark.parametrize("name", sorted(USER_SCRIPT_RUNS))
    def test_only_the_requested_keys_leave_the_file(self, sb, name):
        """Le lecteur commun exporte TOUTE clé en majuscules. Pris tel quel, un
        secrets.cfg choisirait les commandes (PATH), le code de l'encodeur
        (KC_PY) et remplacerait des arguments déjà contrôlés."""
        args, stdin, rules = USER_SCRIPT_RUNS[name]
        sb.secrets(text=f"KEYCLOAK_ADMIN_PASSWORD='{ADMIN_PW}'\n" + _keys_nobody_asked_for(sb))
        sb.rules(*rules)
        r = sb.run(name, *args, input=stdin)
        assert r.returncode == 0, r.stdout + r.stderr
        assert sb.pwned() == []
        calls = sb.curl()
        assert all(c["url"].startswith((KC + "/", HEALTH + "/")) for c in calls)
        admin_calls = [c for c in calls if "/admin/realms/" in c["url"]]
        assert admin_calls and all(c["url"].startswith(API + "/") for c in admin_calls)
        assert all(c["headers"][0] == "Authorization: Bearer " + ADMIN_TOKEN for c in admin_calls)
        assert [c for c in calls if "/roles" in c["url"] or "role-mappings" in c["url"]] == []
        token = sb.one("POST", "/realms/master/protocol/openid-connect/token")
        assert form(token["body"])["password"] == [ADMIN_PW]
        bodies = " ".join(c["body"] or "" for c in calls)
        assert "intruder" not in bodies and "changeme" not in bodies

    def test_install_only_takes_the_keys_it_asks_for(self, sb):
        sb.secrets(["KEYCLOAK_ADMIN=kcadmin", f"KEYCLOAK_ADMIN_PASSWORD='{ADMIN_PW}'"],
                   text=_keys_nobody_asked_for(sb))
        r = sb.run("install_keycloak.sh")
        assert r.returncode == 0, r.stdout + r.stderr
        assert sb.pwned() == []
        (started,) = sb.docker("run")
        realm_file = sb.repo / "web" / "keycloak" / REALM_FILE.name
        assert (f"{realm_file}:/opt/keycloak/data/import/realm-multi-agent.json:ro"
                in started["argv"])
        assert started["env_file"].splitlines()[0] == "KC_BOOTSTRAP_ADMIN_PASSWORD=" + ADMIN_PW
        assert len(list((sb.repo / "removed").iterdir())) == 1

    @pytest.mark.parametrize("name", ALL_SCRIPTS)
    @pytest.mark.parametrize("broken,message", [
        ("reader-missing", "scripts/secrets.sh is missing"),
        ("reader-emptied", "does not provide load_secrets_cfg"),
        ("file-unreadable", "not readable by this account"),
    ])
    def test_secrets_file_that_cannot_be_read_stops_the_script(self, sb, name, broken, message):
        """secrets.cfg présent mais illisible (lecteur commun absent ou vidé,
        droits du fichier) : arrêt net, plutôt que de continuer avec les
        valeurs par défaut — donc avec admin/admin."""
        if broken == "file-unreadable" and os.geteuid() == 0:
            pytest.skip("root lit tout fichier")
        args, stdin, rules = USER_SCRIPT_RUNS.get(name, ((), None, ()))
        sb.rules(*rules)
        if broken == "reader-missing":
            sb.secrets_lib.rename(sb.root / "parked-secrets.sh")
        elif broken == "reader-emptied":
            sb.secrets_lib.write_text("# aucun lecteur ici\n")
        else:
            sb.secrets_file.chmod(0o000)
        try:
            r = sb.run(name, *args, input=stdin)
        finally:
            sb.secrets_file.chmod(0o600)
        assert r.returncode == 1, r.stdout + r.stderr
        assert message in r.stdout
        assert sb.curl() == [] and sb.docker("run") == []

    def test_without_a_secrets_file_the_environment_is_used(self, sb):
        sb.secrets_file.rename(sb.root / "parked-secrets.cfg")
        sb.secrets_lib.rename(sb.root / "parked-secrets.sh")   # rien à lire : pas requis
        sb.rules(LIST_USERS)
        r = sb.run("keycloak_user_list.sh", env={
            "KEYCLOAK_URL": KC, "KEYCLOAK_HEALTH_URL": HEALTH,
            "KEYCLOAK_ADMIN": "env-admin", "KEYCLOAK_ADMIN_PASSWORD": "from-environment"})
        assert r.returncode == 0, r.stdout + r.stderr
        token = sb.one("POST", "/realms/master/protocol/openid-connect/token")
        assert (form(token["body"])["username"], form(token["body"])["password"]) == (
            ["env-admin"], ["from-environment"])
        assert "chmod 600" not in r.stdout + r.stderr

    def test_static_no_script_evaluates_the_secrets_file(self):
        """Seul fichier sourcé : le lecteur commun, qui est du code du dépôt.
        secrets.cfg n'est ni sourcé ni évalué, et aucun script ne garde son
        propre analyseur."""
        for name in ALL_SCRIPTS:
            text = _read(name)
            sourced = []
            for line in _code_lines(text):
                assert not re.search(r"(^|[\s;&|(])eval\s", line), f"{name}: {line}"
                assert not re.search(r"\bset\s+-a\b", line), f"{name}: {line}"
                if re.search(r"(^|[\s;&|(])source\s", line) or re.search(r"^\s*\.\s+\S", line):
                    sourced.append(line.strip())
            assert sourced == ['source "$SECRETS_LIB"'], f"{name}: {sourced}"
            assert re.search(r'^SECRETS_LIB="\$(SCRIPT_DIR/\.\.|BASE_DIR)/scripts/secrets\.sh"$',
                             text, re.M), name
            # Le lecteur commun n'est appelé que dans un sous-shell : $( … ).
            calls = [line.strip() for line in _code_lines(text) if 'load_secrets_cfg "' in line]
            assert len(calls) == 1, f"{name}: {calls}"
            assert calls[0].startswith('if value=$(load_secrets_cfg "$SECRETS_FILE" && '), name
            assert not re.search(r"^load_secrets\(\)", text, re.M), name

    def test_helper_blocks_are_identical_in_every_script(self):
        """Pas de bibliothèque propre à setup/ : les copies doivent rester égales."""
        block = re.compile(r"^# ══ BLOC COMMUN keycloak_\*\.sh — début.*?"
                           r"^# ══ BLOC COMMUN keycloak_\*\.sh — fin[^\n]*\n", re.S | re.M)
        loader = re.compile(r"^kc_load_secrets\(\) \{\n.*?^\}\n", re.S | re.M)
        blocks = {name: block.search(_read(name)) for name in USER_SCRIPTS}
        assert all(blocks.values()), blocks
        assert len({m.group(0) for m in blocks.values()}) == 1
        loaders = {name: loader.search(_read(name)) for name in ALL_SCRIPTS}
        assert all(loaders.values()), loaders
        assert len({m.group(0) for m in loaders.values()}) == 1


# ── 3. Nom de compte, mot de passe, rôle : contrôlés avant tout appel ────────

HOSTILE_USERNAMES = ["../../../realms/master", "a/b", "a?exact=false", "a#b", "a b",
                     "a&exact=false", 'a"b', "a\\b", "$(touch PWNED_NAME)", "`id`", "-n",
                     ".hidden", "@root", "a%2Fb", "a\nb", "é", "a" * 64]


class TestArgumentsAreValidatedBeforeAnyCall:
    @pytest.mark.parametrize("name,extra", [
        ("keycloak_user_create.sh", (NASTY_PW,)),
        ("keycloak_passwd_modify.sh", (NASTY_PW,)),
        ("keycloak_user_delete.sh", ()),
    ])
    @pytest.mark.parametrize("username", HOSTILE_USERNAMES)
    def test_hostile_username_is_refused(self, sb, name, extra, username):
        r = sb.run(name, username, *extra)
        assert r.returncode == 1, r.stdout + r.stderr
        assert "Invalid username" in r.stdout
        assert sb.curl() == [], "appel réseau malgré un nom refusé"
        assert sb.pwned() == []

    @pytest.mark.parametrize("username", ["dev1", "Dev.One_2", "dev1@example.com", "a" * 63, "7"])
    def test_ordinary_usernames_are_accepted(self, sb, username):
        sb.rules(user_lookup({"id": USER_ID, "username": username.lower()}), DELETE_OK)
        r = sb.run("keycloak_user_delete.sh", username)
        assert r.returncode == 0, r.stdout + r.stderr

    @pytest.mark.parametrize("name", ["keycloak_user_create.sh", "keycloak_passwd_modify.sh"])
    @pytest.mark.parametrize("username,password", [
        ("dev1", "changeme"), ("dev1", "ChangeMe"), ("dev1", "password"), ("dev1", "PASSWORD"),
        ("dev1", "admin"), ("dev1", "short7!"), ("dev1", "1234567"),
        ("devoneuser", "devoneuser"), ("devoneuser", "DevOneUser"),
        # Publié avec le compte viewer (<= v3.3.2), refusé par le relais du dashboard.
        ("dev1", "viewer123"), ("dev1", "Viewer123"),
    ])
    def test_weak_password_is_refused(self, sb, name, username, password):
        for given, stdin in ((password, None), ("-", password + "\n")):
            r = sb.run(name, username, given, input=stdin)
            assert r.returncode == 1, r.stdout + r.stderr
            assert "Password refused" in r.stdout
            assert sb.curl() == [], "appel réseau malgré un mot de passe refusé"

    @pytest.mark.parametrize("name", ["keycloak_user_create.sh", "keycloak_passwd_modify.sh"])
    def test_empty_password_is_refused(self, sb, name):
        missing = sb.run(name, "dev1", "")
        assert missing.returncode == 1 and "Usage:" in missing.stdout
        empty_stdin = sb.run(name, "dev1", "-", input="")
        assert empty_stdin.returncode == 1 and "Password refused" in empty_stdin.stdout
        assert sb.curl() == []

    @pytest.mark.parametrize("role", ["root", "Admin", "admin,viewer", "viewer ", "*",
                                      "$(touch PWNED_ROLE)", "../admin"])
    def test_unknown_role_is_refused(self, sb, role):
        r = sb.run("keycloak_user_create.sh", "dev1", NASTY_PW, role)
        assert r.returncode == 1, r.stdout + r.stderr
        assert "Invalid role" in r.stdout
        assert sb.curl() == []
        assert sb.pwned() == []


# ── 4. Résolution exacte du compte, identifiant en forme d'UUID ──────────────

class TestUserIsResolvedExactly:
    def test_lookup_is_exact_and_url_encoded(self, sb):
        sb.rules(user_lookup({"id": USER_ID, "username": "dev1@example.com"}), DELETE_OK)
        r = sb.run("keycloak_user_delete.sh", "dev1@example.com")
        assert r.returncode == 0, r.stdout + r.stderr
        (lookup,) = [c for c in sb.curl() if "/users?username=" in c["url"]]
        assert lookup["url"] == f"{API}/users?username=dev1%40example.com&exact=true"
        assert sb.one("DELETE", f"/users/{USER_ID}")["url"] == f"{API}/users/{USER_ID}"

    def test_username_case_is_ignored_like_keycloak_does(self, sb):
        sb.rules(user_lookup(USER), DELETE_OK)
        assert sb.run("keycloak_user_delete.sh", "Dev1").returncode == 0
        assert len(sb.calls("DELETE", f"/users/{USER_ID}")) == 1

    @pytest.mark.parametrize("users", [
        [{"id": USER_ID, "username": "dev10"}],                       # préfixe, pas le compte
        [{"id": "../../../clients/x", "username": "dev1"}],           # identifiant forgé
        [{"id": USER_ID + "/role-mappings", "username": "dev1"}],
        [{"id": USER_ID.replace("-", ""), "username": "dev1"}],
        [{"id": USER_ID, "username": "dev1"},                         # ambigu
         {"id": "0f0e0d0c-0b0a-4908-8706-050403020100", "username": "dev1"}],
        [],
    ])
    @pytest.mark.parametrize("name,extra,method", [
        ("keycloak_user_delete.sh", (), "DELETE"),
        ("keycloak_passwd_modify.sh", (NASTY_PW,), "PUT"),
    ])
    def test_unreliable_lookup_answer_is_not_used(self, sb, name, extra, method, users):
        sb.rules(user_lookup(*users), DELETE_OK, RESET_OK,
                 rule("DELETE", r".*", status=204), rule("PUT", r".*", status=204))
        r = sb.run(name, "dev1", *extra)
        assert r.returncode == 1, r.stdout + r.stderr
        assert "not found" in r.stdout
        assert [c for c in sb.curl() if c["method"] == method] == []

    def test_keycloak_error_answer_is_not_a_user(self, sb):
        sb.rules(rule("GET", r"/users\?username=", status=403,
                      body=json.dumps({"error": "HTTP 403 Forbidden"})))
        r = sb.run("keycloak_user_delete.sh", "dev1")
        assert r.returncode == 1 and "not found" in r.stdout
        assert [c for c in sb.curl() if c["method"] == "DELETE"] == []

    def test_create_refuses_an_existing_account(self, sb):
        sb.rules(user_lookup(USER))
        r = sb.run("keycloak_user_create.sh", "dev1", "-", "admin", input=NASTY_PW + "\n")
        assert r.returncode == 1 and "already exists" in r.stdout
        assert sb.calls("POST", "/admin/realms/multi-agent/users") == []

    def test_admin_token_with_header_breaking_characters_is_refused(self, sb):
        """Le jeton part dans un en-tête : une réponse forgée ne peut pas en ajouter."""
        sb.rules(rule("POST", r"/realms/master/protocol/openid-connect/token$",
                      body=json.dumps({"access_token": "abc\r\nX-Injected: 1"})), LIST_USERS)
        r = sb.run("keycloak_user_list.sh")
        assert r.returncode == 1 and "Failed to get admin token" in r.stdout
        assert [c for c in sb.curl() if "/admin/realms/" in c["url"]] == []


# ── 5. Rôle optionnel de keycloak_user_create.sh ─────────────────────────────

class TestRoleArgument:
    def test_role_is_read_before_the_account_and_mapped_after(self, sb):
        sb.rules(user_lookup(times=1), user_lookup(USER), ROLE_FOUND, CREATE_OK, MAPPING_OK,
                 USER_LOGIN)
        r = sb.run("keycloak_user_create.sh", "dev1", "-", "operator", input=NASTY_PW + "\n")
        assert r.returncode == 0, r.stdout + r.stderr
        mapping = sb.one("POST", f"/users/{USER_ID}/role-mappings/realm")
        assert mapping["url"] == f"{API}/users/{USER_ID}/role-mappings/realm"
        assert json.loads(mapping["body"]) == [{"id": ROLE_ID, "name": "operator"}]
        assert "Authorization: Bearer " + ADMIN_TOKEN in mapping["headers"]
        order = [(c["method"], c["url"]) for c in sb.curl()]
        assert (order.index(("GET", f"{API}/roles/operator"))
                < order.index(("POST", f"{API}/users"))
                < order.index(("POST", f"{API}/users/{USER_ID}/role-mappings/realm")))
        assert "Realm role 'operator' assigned" in r.stdout
        assert "MA_DEFAULT_ROLE" not in r.stdout

    def test_missing_realm_role_is_created_first(self, sb):
        sb.rules(user_lookup(times=1), user_lookup(USER),
                 rule("GET", r"/roles/viewer$", status=404, times=1,
                      body=json.dumps({"error": "Could not find role"})),
                 rule("POST", r"/admin/realms/multi-agent/roles$", status=201),
                 rule("GET", r"/roles/viewer$", body=json.dumps({"id": ROLE_ID, "name": "viewer"})),
                 CREATE_OK, MAPPING_OK, USER_LOGIN)
        r = sb.run("keycloak_user_create.sh", "dev1", "-", "viewer", input=NASTY_PW + "\n")
        assert r.returncode == 0, r.stdout + r.stderr
        assert json.loads(sb.one("POST", "/admin/realms/multi-agent/roles")["body"]) == {
            "name": "viewer"}
        assert json.loads(sb.one("POST", f"/users/{USER_ID}/role-mappings/realm")["body"]) == [
            {"id": ROLE_ID, "name": "viewer"}]

    def test_without_role_nothing_changes_and_one_line_says_so(self, sb):
        sb.rules(user_lookup(times=1), CREATE_OK, USER_LOGIN)
        r = sb.run("keycloak_user_create.sh", "dev1", "-", input=NASTY_PW + "\n")
        assert r.returncode == 0, r.stdout + r.stderr
        notices = [line for line in r.stdout.splitlines() if "MA_DEFAULT_ROLE" in line]
        assert len(notices) == 1 and "No role given" in notices[0]
        assert [c for c in sb.curl() if "/roles" in c["url"] or "role-mappings" in c["url"]] == []
        assert "roles" not in json.loads(sb.one("POST", "/admin/realms/multi-agent/users")["body"])

    def test_role_that_cannot_be_read_or_created_stops_before_the_account(self, sb):
        sb.rules(user_lookup(times=1), CREATE_OK,
                 rule("GET", r"/roles/admin$", status=403, body=json.dumps({"error": "forbidden"})),
                 rule("POST", r"/admin/realms/multi-agent/roles$", status=403))
        r = sb.run("keycloak_user_create.sh", "dev1", "-", "admin", input=NASTY_PW + "\n")
        assert r.returncode == 1 and "no account created" in r.stdout
        assert sb.calls("POST", "/admin/realms/multi-agent/users") == []

    def test_answer_naming_another_role_is_not_mapped(self, sb):
        """« viewer » demandé, Keycloak répond le rôle admin : rien n'est attribué."""
        sb.rules(user_lookup(times=1), CREATE_OK,
                 rule("GET", r"/roles/viewer$", body=json.dumps({"id": ROLE_ID, "name": "admin"})),
                 rule("POST", r"/admin/realms/multi-agent/roles$", status=409))
        r = sb.run("keycloak_user_create.sh", "dev1", "-", "viewer", input=NASTY_PW + "\n")
        assert r.returncode == 1 and "no account created" in r.stdout
        assert sb.calls("POST", "/admin/realms/multi-agent/users") == []

    def test_failed_mapping_removes_the_account_instead_of_leaving_it_roleless(self, sb):
        """Sans rôle, le compte recevrait MA_DEFAULT_ROLE (admin par défaut)."""
        sb.rules(user_lookup(times=1), user_lookup(USER), ROLE_FOUND, CREATE_OK, DELETE_OK,
                 rule("POST", r"/role-mappings/realm$", status=500))
        r = sb.run("keycloak_user_create.sh", "dev1", "-", "operator", input=NASTY_PW + "\n")
        assert r.returncode == 1, r.stdout + r.stderr
        assert "Failed to assign realm role" in r.stdout and "removed again" in r.stdout
        assert len(sb.calls("DELETE", f"/users/{USER_ID}")) == 1
        assert "Done." not in r.stdout

    def test_failed_mapping_and_failed_removal_is_reported_loudly(self, sb):
        sb.rules(user_lookup(times=1), user_lookup(USER), ROLE_FOUND, CREATE_OK,
                 rule("POST", r"/role-mappings/realm$", status=500),
                 rule("DELETE", r"/users/", status=500))
        r = sb.run("keycloak_user_create.sh", "dev1", "-", "operator", input=NASTY_PW + "\n")
        assert r.returncode == 1
        assert "EXISTS WITHOUT ROLE" in r.stdout
        assert "./setup/keycloak_user_delete.sh dev1" in r.stdout


# ── 5 bis. « Account is not fully set up » (action requise VERIFY_PROFILE) ───
#
# Relevé sur un Keycloak 26.8 réel : un realm importé par Keycloak >= 24 exige
# de chaque compte un profil complet (e-mail, prénom, nom). Un compte fait d'un
# nom et d'un mot de passe y est refusé au login du dashboard — et le realm ne
# livrant plus aucun compte, une installation neuve n'aurait eu AUCUN compte
# utilisable. Les deux scripts qui testent un login désactivent cette action
# dans le realm ; ils ne touchent à rien d'autre et ne l'annoncent que faite.

LOGIN_URL = r"/realms/multi-agent/protocol/openid-connect/token$"
LOGIN_PATH = "/realms/multi-agent/protocol/openid-connect/token"
ACTION_PATH = "/authentication/required-actions/VERIFY_PROFILE"
ACTION_URL = r"/admin/realms/multi-agent/authentication/required-actions/VERIFY_PROFILE$"
VERIFY_PROFILE = {"alias": "VERIFY_PROFILE", "name": "Verify Profile",
                  "providerId": "VERIFY_PROFILE", "enabled": True, "defaultAction": False,
                  "priority": 90, "config": {"k": 'v "q" é'}}
ACTION_OFF_OK = rule("PUT", ACTION_URL, status=204)
REPAIRED = ("Realm 'multi-agent' asked every account for a complete profile (e-mail, first and "
            "last name: required action VERIFY_PROFILE), which a password login can never fill "
            "in — disabled in the realm")
NOT_SET_UP_SECTION = "setup/KEYCLOAK.md, « Account is not fully set up »"
CREATED_BUT_REFUSED = "User created, but Keycloak refuses its login: « Account is not fully set up »"
CHANGED_BUT_REFUSED = "Password updated, but Keycloak refuses the login: « Account is not fully set up »"


def not_set_up(times=None):
    """Réponse de Keycloak relevée : 400 invalid_grant, « Account is not fully set up »."""
    return rule("POST", LOGIN_URL, status=400, times=times, body=json.dumps(
        {"error": "invalid_grant", "error_description": "Account is not fully set up"}))


def action(**changes):
    return rule("GET", ACTION_URL, body=json.dumps({**VERIFY_PROFILE, **changes}))


class TestAccountNotFullySetUp:
    def _create(self, sb, *rules):
        sb.rules(user_lookup(times=1), user_lookup(USER), ROLE_FOUND, CREATE_OK, MAPPING_OK, *rules)
        r = sb.run("keycloak_user_create.sh", "dev1", "-", "operator", input=NASTY_PW + "\n")
        assert r.returncode == 0, r.stdout + r.stderr
        assert "Realm role 'operator' assigned" in r.stdout
        return r

    def test_fresh_realm_is_repaired_once_and_the_account_signs_in(self, sb):
        r = self._create(sb, not_set_up(times=1), USER_LOGIN, action(), ACTION_OFF_OK)
        # L'action relue est renvoyée telle quelle, « enabled » seul changé.
        update = sb.one("PUT", ACTION_PATH)
        assert update["url"] == API + ACTION_PATH
        assert json.loads(update["body"]) == {**VERIFY_PROFILE, "enabled": False}
        assert update["headers"] == ["Authorization: Bearer " + ADMIN_TOKEN,
                                     "Content-Type: application/json"]
        assert sb.one("GET", ACTION_PATH)["url"] == API + ACTION_PATH
        logins = sb.calls("POST", LOGIN_PATH)
        assert [form(c["body"]) for c in logins] == [
            {"grant_type": ["password"], "client_id": ["multi-agent-web"],
             "username": ["dev1"], "password": [NASTY_PW]}] * 2
        said = [line for line in r.stdout.splitlines() if "disabled in the realm" in line]
        assert len(said) == 1 and "[WARN]" in said[0] and REPAIRED in said[0]
        assert "Login test passed — JWT contains preferred_username='dev1'" in r.stdout
        assert "refuses its login" not in r.stdout and "may not be configured" not in r.stdout
        sb.assert_secrets_off_argv(ADMIN_PW, NASTY_PW, ADMIN_TOKEN, USER_TOKEN)
        for secret in (ADMIN_PW, NASTY_PW, ADMIN_TOKEN, USER_TOKEN):
            assert secret not in r.stdout + r.stderr

    def test_action_already_off_means_another_cause_and_nothing_is_changed(self, sb):
        """Action requise posée sur le compte lui-même : rien à réparer dans le
        realm — le refus est expliqué, pas maquillé en « client non configuré »."""
        r = self._create(sb, not_set_up(), action(enabled=False), ACTION_OFF_OK)
        assert len(sb.calls("GET", ACTION_PATH)) == 1
        assert [c for c in sb.curl() if c["method"] == "PUT"] == []
        assert len(sb.calls("POST", LOGIN_PATH)) == 1
        refused = [line for line in r.stdout.splitlines() if "fully set up" in line]
        assert len(refused) == 2 and all("[WARN]" in line for line in refused)
        assert CREATED_BUT_REFUSED in refused[0] and NOT_SET_UP_SECTION in refused[1]
        assert "disabled in the realm" not in r.stdout
        assert "may not be configured" not in r.stdout and "Login test passed" not in r.stdout

    @pytest.mark.parametrize("answer", [
        rule("GET", ACTION_URL, status=404, body=json.dumps({"error": "HTTP 404 Not Found"})),
        rule("GET", ACTION_URL, body="<html>502 Bad Gateway</html>"),
        rule("GET", ACTION_URL, body=json.dumps([VERIFY_PROFILE])),
        rule("GET", ACTION_URL, body=json.dumps({**VERIFY_PROFILE, "alias": "UPDATE_PASSWORD"})),
        rule("GET", ACTION_URL, body=json.dumps({**VERIFY_PROFILE, "enabled": "true"})),
        rule("GET", ACTION_URL, body=json.dumps({"enabled": True})),
        rule("GET", ACTION_URL, body="", exit_code=7),
    ])
    def test_answer_that_is_not_the_active_action_is_never_sent_back(self, sb, answer):
        r = self._create(sb, not_set_up(), answer, ACTION_OFF_OK)
        assert [c for c in sb.curl() if c["method"] == "PUT"] == []
        assert len(sb.calls("POST", LOGIN_PATH)) == 1
        assert CREATED_BUT_REFUSED in r.stdout and "disabled in the realm" not in r.stdout

    @pytest.mark.parametrize("refusal", [
        rule("PUT", ACTION_URL, status=401), rule("PUT", ACTION_URL, status=403),
        rule("PUT", ACTION_URL, status=500), rule("PUT", ACTION_URL, status=200),
        rule("PUT", ACTION_URL, status=204, exit_code=28),
    ])
    def test_change_that_keycloak_did_not_confirm_is_not_announced(self, sb, refusal):
        r = self._create(sb, not_set_up(), action(), refusal)
        assert len(sb.calls("PUT", ACTION_PATH)) == 1
        assert len(sb.calls("POST", LOGIN_PATH)) == 1
        assert "disabled in the realm" not in r.stdout
        assert CREATED_BUT_REFUSED in r.stdout and NOT_SET_UP_SECTION in r.stdout

    def test_account_still_refused_after_the_repair_gets_one_retry_only(self, sb):
        r = self._create(sb, not_set_up(), action(), ACTION_OFF_OK)
        assert len(sb.calls("PUT", ACTION_PATH)) == 1
        assert len(sb.calls("POST", LOGIN_PATH)) == 2
        assert r.stdout.count("disabled in the realm") == 1
        assert CREATED_BUT_REFUSED in r.stdout and "Login test passed" not in r.stdout

    def test_admin_token_that_cannot_be_renewed_leaves_the_realm_alone(self, sb):
        master = r"/realms/master/protocol/openid-connect/token$"
        sb.rules(user_lookup(times=1), CREATE_OK, not_set_up(), action(), ACTION_OFF_OK,
                 rule("POST", master, times=1, body=json.dumps({"access_token": ADMIN_TOKEN})),
                 rule("POST", master, status=401, body=json.dumps({"error": "invalid_grant"})))
        r = sb.run("keycloak_user_create.sh", "dev1", "-", input=NASTY_PW + "\n")
        assert r.returncode == 0, r.stdout + r.stderr
        assert len(sb.calls("POST", "/realms/master/protocol/openid-connect/token")) == 2
        assert [c for c in sb.curl() if "required-actions" in c["url"]] == []
        assert CREATED_BUT_REFUSED in r.stdout and "disabled in the realm" not in r.stdout

    @pytest.mark.parametrize("status,body", [
        (401, json.dumps({"error": "invalid_grant",
                          "error_description": "Invalid user credentials"})),
        (400, json.dumps({"error": "unauthorized_client",
                          "error_description": "Client not allowed for direct access grants"})),
        (502, "<html>502 Bad Gateway</html>"),
        (200, ""),
    ])
    def test_other_login_failures_never_touch_the_realm(self, sb, status, body):
        sb.rules(user_lookup(times=1), CREATE_OK, action(), ACTION_OFF_OK,
                 rule("POST", LOGIN_URL, status=status, body=body))
        r = sb.run("keycloak_user_create.sh", "dev1", "-", input=NASTY_PW + "\n")
        assert r.returncode == 0, r.stdout + r.stderr
        assert [c for c in sb.curl() if "required-actions" in c["url"]] == []
        assert len(sb.calls("POST", LOGIN_PATH)) == 1
        assert "may not be configured" in r.stdout and "fully set up" not in r.stdout

    def test_healthy_realm_is_not_even_read(self, sb):
        r = self._create(sb, USER_LOGIN, action(), ACTION_OFF_OK)
        assert [c for c in sb.curl() if "required-actions" in c["url"]] == []
        assert "Login test passed" in r.stdout and "fully set up" not in r.stdout

    def test_password_change_repairs_the_realm_the_same_way(self, sb):
        sb.rules(user_lookup(USER), RESET_OK, not_set_up(times=1), USER_LOGIN, action(),
                 ACTION_OFF_OK)
        r = sb.run("keycloak_passwd_modify.sh", "dev1", "-", input=NASTY_PW + "\n")
        assert r.returncode == 0, r.stdout + r.stderr
        assert json.loads(sb.one("PUT", ACTION_PATH)["body"]) == {**VERIFY_PROFILE,
                                                                  "enabled": False}
        assert [form(c["body"])["password"] for c in sb.calls("POST", LOGIN_PATH)] == [
            [NASTY_PW]] * 2
        assert r.stdout.count(REPAIRED) == 1
        assert "Login test passed — 'dev1' can authenticate with new password" in r.stdout
        assert "refuses the login" not in r.stdout and "Login test failed" not in r.stdout
        sb.assert_secrets_off_argv(ADMIN_PW, NASTY_PW, ADMIN_TOKEN, USER_TOKEN)

    def test_password_change_reports_an_account_that_stays_refused(self, sb):
        sb.rules(user_lookup(USER), RESET_OK, not_set_up(), action(enabled=False), ACTION_OFF_OK)
        r = sb.run("keycloak_passwd_modify.sh", "dev1", "-", input=NASTY_PW + "\n")
        assert r.returncode == 0, r.stdout + r.stderr
        assert "Password updated successfully" in r.stdout
        assert CHANGED_BUT_REFUSED in r.stdout and NOT_SET_UP_SECTION in r.stdout
        assert [c for c in sb.curl() if c["method"] == "PUT"
                and "required-actions" in c["url"]] == []
        assert "Login test passed" not in r.stdout and "Login test failed" not in r.stdout
        assert "disabled in the realm" not in r.stdout

    def test_password_change_keeps_its_message_for_other_failures(self, sb):
        sb.rules(user_lookup(USER), RESET_OK, action(), ACTION_OFF_OK,
                 rule("POST", LOGIN_URL, status=401, body=json.dumps(
                     {"error": "invalid_grant", "error_description": "Invalid user credentials"})))
        r = sb.run("keycloak_passwd_modify.sh", "dev1", "-", input=NASTY_PW + "\n")
        assert r.returncode == 0, r.stdout + r.stderr
        assert "Login test failed: Invalid user credentials" in r.stdout
        assert [c for c in sb.curl() if "required-actions" in c["url"]] == []

    def test_only_the_two_scripts_that_test_a_login_can_change_the_realm(self):
        for name in USER_SCRIPTS:
            code = "\n".join(_code_lines(_read(name)))
            calls = [line.strip() for line in code.splitlines()
                     if "kc_disable_verify_profile" in line and "()" not in line]
            # Un seul appel, dans kc_login_test (bloc commun), sous le refus relevé.
            assert calls == ["kc_disable_verify_profile || break"], name
            tests = [line.strip() for line in code.splitlines()
                     if "kc_login_test " in line and "()" not in line]
            expected = {"keycloak_user_create.sh": ['kc_login_test "$USERNAME" "$PASSWORD" || true'],
                        "keycloak_passwd_modify.sh":
                            ['if kc_login_test "$USERNAME" "$NEW_PASSWORD"; then']}
            assert tests == expected.get(name, []), name
            # Seule écriture d'authentification du realm : cette action, par son nom.
            assert code.count("authentication/required-actions/") == 1, name
            assert "authentication/required-actions/VERIFY_PROFILE" in code, name

    def test_documentation_names_the_cause_and_the_manual_commands(self):
        """Titre désigné par les deux scripts : il doit exister tel quel."""
        doc = (SETUP / "KEYCLOAK.md").read_text(encoding="utf-8")
        assert re.search(r"^### « Account is not fully set up »$", doc, re.M)
        for name in ("keycloak_user_create.sh", "keycloak_passwd_modify.sh"):
            assert NOT_SET_UP_SECTION in _read(name), name
        commands = " ".join(doc.split()).replace("\\ ", "")
        # Commandes relevées sur un Keycloak 26.8 réel.
        assert ("docker exec -it ma-keycloak /opt/keycloak/bin/kcadm.sh update "
                "authentication/required-actions/VERIFY_PROFILE -r multi-agent "
                "-s enabled=false") in commands
        assert ("docker exec -it ma-keycloak /opt/keycloak/bin/kcadm.sh update users/<id> "
                "-r multi-agent -s 'requiredActions=[]'") in commands
        assert "disabled in the realm" in doc
        upgrade = (ROOT / "patch" / "HOW_TO_UPGRADE.md").read_text(encoding="utf-8")
        assert "VERIFY_PROFILE" in upgrade and "« Account is not fully set up »" in upgrade


# ── 6. install_keycloak.sh ───────────────────────────────────────────────────

def _install_secrets(sb, admin_password=ADMIN_PW):
    lines = ["KEYCLOAK_ADMIN=kcadmin", f"KEYCLOAK_DB_PASSWORD='{DB_PW}'",
             "KEYCLOAK_PUBLIC_URL=https://dash.example.test"]
    if admin_password is not None:
        lines.append(f"KEYCLOAK_ADMIN_PASSWORD='{admin_password}'")
    sb.secrets(lines)


class TestInstallKeycloak:
    def test_passwords_reach_docker_through_a_private_env_file(self, sb):
        _install_secrets(sb)
        r = sb.run("install_keycloak.sh")
        assert r.returncode == 0, r.stdout + r.stderr
        (started,) = sb.docker("run")
        assert started["env_file"] == (f"KC_BOOTSTRAP_ADMIN_PASSWORD={ADMIN_PW}\n"
                                       f"KC_DB_PASSWORD={DB_PW}\n")
        assert started["env_file_mode"] == "0o600"
        argv = started["argv"]
        assert not any(a.startswith(("KC_BOOTSTRAP_ADMIN_PASSWORD", "KC_DB_PASSWORD"))
                       for a in argv)
        assert "KC_BOOTSTRAP_ADMIN_USERNAME=kcadmin" in argv
        assert "KC_HOSTNAME=https://dash.example.test" in argv
        assert "KC_PROXY_HEADERS=xforwarded" in argv
        assert argv[-2:] == ["start", "--import-realm"]
        sb.assert_secrets_off_argv(ADMIN_PW, DB_PW)
        assert ADMIN_PW not in r.stdout + r.stderr and DB_PW not in r.stdout + r.stderr

    def test_env_file_is_emptied_and_parked_in_removed(self, sb):
        _install_secrets(sb)
        assert sb.run("install_keycloak.sh").returncode == 0
        (started,) = sb.docker("run")
        env_file = Path(started["env_file_path"])
        assert env_file.parent == sb.tmp and re.fullmatch(r"ma-keycloak-env\.\w{10}", env_file.name)
        assert not env_file.exists()
        (parked,) = (sb.repo / "removed").iterdir()
        assert re.fullmatch(r"\d{8}_\d{6}_" + re.escape(env_file.name), parked.name)
        assert parked.stat().st_size == 0
        assert stat.S_IMODE(parked.stat().st_mode) == 0o600
        # Le mot de passe ne reste que dans secrets.cfg.
        assert sb.files_containing(ADMIN_PW) == ["repo/setup/secrets.cfg"]
        assert sb.files_containing(DB_PW) == ["repo/setup/secrets.cfg"]

    def test_env_file_is_disposed_even_when_docker_fails(self, sb):
        _install_secrets(sb)
        (sb.fake / "docker_run_fails").touch()
        r = sb.run("install_keycloak.sh")
        assert r.returncode != 0
        assert "INSTALLED AND READY" not in r.stdout
        assert list(sb.tmp.iterdir()) == []
        (parked,) = (sb.repo / "removed").iterdir()
        assert parked.stat().st_size == 0
        assert sb.files_containing(ADMIN_PW) == ["repo/setup/secrets.cfg"]

    @pytest.mark.parametrize("admin_password", ["changeme", "admin", "", None])
    def test_default_class_admin_password_is_refused(self, sb, admin_password):
        _install_secrets(sb, admin_password)
        r = sb.run("install_keycloak.sh")
        assert r.returncode == 1
        assert "KEYCLOAK_ADMIN_PASSWORD" in r.stdout
        assert sb.docker("run") == [] and sb.docker("rm") == []
        assert list(sb.tmp.iterdir()) == []

    def test_running_container_is_left_alone(self, sb):
        _install_secrets(sb)
        (sb.fake / "docker_ps.txt").write_text("ma-redis\nma-keycloak\n")
        r = sb.run("install_keycloak.sh")
        assert r.returncode == 0, r.stdout + r.stderr
        assert sb.docker("run") == [] and sb.docker("rm") == []
        assert not (sb.repo / "removed").exists()

    def test_never_escalates_and_announces_the_missing_account(self, sb):
        _install_secrets(sb)
        r = sb.run("install_keycloak.sh")
        assert r.returncode == 0, r.stdout + r.stderr
        assert sb.sudo() == []
        assert "NO dashboard account" in r.stdout
        assert "./setup/keycloak_user_create.sh <username> - admin" in r.stdout
        assert "framework/" not in r.stdout
        # secrets.cfg ne change pas le mot de passe admin d'un volume existant.
        assert "setup/KEYCLOAK.md, « Mot de passe admin de Keycloak »" in r.stdout


# ── 7. Les scripts eux-mêmes ─────────────────────────────────────────────────

class TestScriptsAreSound:
    @pytest.mark.parametrize("path", [SETUP / name for name in ALL_SCRIPTS]
                             + [ROOT / "patch" / "hub-release.sh"], ids=lambda p: p.name)
    def test_bash_syntax(self, path):
        r = subprocess.run(["/bin/bash", "-n", str(path)], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr

    def test_no_new_dependency_and_no_deletion(self):
        """PATH du bac à sable = REAL_TOOLS : un jq ou un rm ferait échouer les
        tests ci-dessus. Garde statique pour les branches qu'ils ne parcourent pas."""
        for name in ALL_SCRIPTS:
            for line in _code_lines(_read(name)):
                assert not re.search(r"(^|[\s;&|(])jq\s", line), f"{name}: {line}"
                assert not re.search(r"(^|[;&|(]\s*)\s*(rm|rmdir|unlink)\s", line.strip()), (
                    f"{name}: {line}")

    def test_usage_without_arguments(self, sb):
        for name in ("keycloak_user_create.sh", "keycloak_passwd_modify.sh",
                     "keycloak_user_delete.sh"):
            r = sb.run(name)
            assert r.returncode == 1 and "Usage:" in r.stdout
        assert sb.curl() == []

    def test_unreachable_keycloak_stops_before_credentials_are_sent(self, sb):
        sb.rules(rule("GET", r"/health/ready$", status=503))
        r = sb.run("keycloak_user_list.sh")
        assert r.returncode == 1 and "not reachable" in r.stdout
        assert sb.calls("POST", "/realms/master/protocol/openid-connect/token") == []

    def test_wrong_admin_password_is_reported(self, sb):
        sb.rules(rule("POST", r"/realms/master/protocol/openid-connect/token$", status=401,
                      body=json.dumps({"error": "invalid_grant",
                                       "error_description": "Invalid user credentials"})))
        r = sb.run("keycloak_passwd_modify.sh", "dev1", "-", input=NASTY_PW + "\n")
        assert r.returncode == 1
        assert "Failed to get admin token" in r.stdout
        assert "Invalid user credentials" in r.stdout
        # ADMIN_PW contient « $ » : rappel que secrets.cfg n'est plus évalué.
        assert "read literally" in r.stdout
        # Cas relevé en service : secrets.cfg fort, Keycloak resté en admin/admin.
        assert "only sets the admin password when Keycloak is first created" in r.stdout
        assert ADMIN_SECTION in r.stdout
        assert ADMIN_PW not in r.stdout + r.stderr


# ── 7 bis. Mot de passe admin par défaut encore accepté par Keycloak ─────────

DEFAULT_ADMIN_WARNING = "The Keycloak admin password is a published default"
ADMIN_SECTION = "setup/KEYCLOAK.md, « Mot de passe admin de Keycloak »"


class TestPublishedDefaultAdminPassword:
    """Relevé sur une installation en service : Keycloak s'ouvrait en
    admin/admin alors que secrets.cfg portait un mot de passe fort
    (KC_BOOTSTRAP_ADMIN_PASSWORD ne sert qu'à la création). Les scripts
    gardent le repli « admin » — c'est avec eux que l'opérateur sort de cet
    état — mais disent que le mot de passe accepté est un défaut publié."""

    @pytest.mark.parametrize("name", sorted(USER_SCRIPT_RUNS))
    @pytest.mark.parametrize("line,sent", [
        ("", "admin"),                                   # clé absente : repli historique
        ("KEYCLOAK_ADMIN_PASSWORD=\n", "admin"),
        ("KEYCLOAK_ADMIN_PASSWORD=admin\n", "admin"),
        ("KEYCLOAK_ADMIN_PASSWORD='changeme'\n", "changeme"),
    ])
    def test_accepted_default_is_flagged_once_and_the_script_goes_on(self, sb, name, line, sent):
        args, stdin, rules = USER_SCRIPT_RUNS[name]
        sb.secrets(text=line)
        sb.rules(*rules)
        r = sb.run(name, *args, input=stdin)
        assert r.returncode == 0, r.stdout + r.stderr
        token = sb.one("POST", "/realms/master/protocol/openid-connect/token")
        assert form(token["body"])["password"] == [sent]
        flagged = [text for text in r.stdout.splitlines() if DEFAULT_ADMIN_WARNING in text]
        assert len(flagged) == 1, r.stdout
        assert "[WARN]" in flagged[0] and ADMIN_SECTION in flagged[0]

    def test_strong_admin_password_is_not_flagged(self, sb):
        sb.rules(LIST_USERS)
        r = sb.run("keycloak_user_list.sh")
        assert r.returncode == 0, r.stdout + r.stderr
        assert DEFAULT_ADMIN_WARNING not in r.stdout + r.stderr

    def test_default_refused_by_keycloak_is_a_plain_failure(self, sb):
        """« admin » essayé faute de réglage, refusé : le vrai mot de passe
        n'est pas un défaut, rien à signaler de plus que l'échec."""
        sb.secrets(text="")
        sb.rules(rule("POST", r"/realms/master/protocol/openid-connect/token$", status=401,
                      body=json.dumps({"error": "invalid_grant"})))
        r = sb.run("keycloak_user_list.sh")
        assert r.returncode == 1 and "Failed to get admin token" in r.stdout
        assert DEFAULT_ADMIN_WARNING not in r.stdout + r.stderr
        assert ADMIN_SECTION in r.stdout   # où changer le mot de passe réel

    def test_second_token_of_a_run_does_not_repeat_the_warning(self, sb):
        """La réparation du scope profile redemande un jeton admin."""
        no_username = rule("POST", r"/realms/multi-agent/protocol/openid-connect/token$",
                           body=json.dumps({"access_token": _jwt(sub="x")}))
        sb.secrets(text="")
        sb.rules(user_lookup(times=1), CREATE_OK, no_username,
                 rule("GET", r"/clients\?clientId=multi-agent-web$",
                      body=json.dumps([{"id": CLIENT_UUID}])),
                 rule("GET", r"/client-scopes$",
                      body=json.dumps([{"id": SCOPE_UUID, "name": "profile"}])),
                 rule("PUT", rf"/clients/{CLIENT_UUID}/default-client-scopes/{SCOPE_UUID}$",
                      status=204))
        r = sb.run("keycloak_user_create.sh", "dev1", "-", input=NASTY_PW + "\n")
        assert r.returncode == 0, r.stdout + r.stderr
        assert len(sb.calls("POST", "/realms/master/protocol/openid-connect/token")) == 2
        assert r.stdout.count(DEFAULT_ADMIN_WARNING) == 1

    def test_documentation_tells_how_to_leave_the_default_state(self):
        """Section désignée par les scripts, par infra.sh et par le guide de
        mise à jour : son titre exact doit exister."""
        doc = (SETUP / "KEYCLOAK.md").read_text(encoding="utf-8")
        assert re.search(r"^## Mot de passe admin de Keycloak$", doc, re.M)
        assert re.search(r"^### Comptes par défaut des installations existantes$", doc, re.M)
        for name in USER_SCRIPTS + ("install_keycloak.sh",):
            assert ADMIN_SECTION in _read(name), name
        commands = " ".join(doc.split()).replace("\\ ", "")   # commandes sur deux lignes
        assert ("docker exec -it ma-keycloak /opt/keycloak/bin/kcadm.sh config credentials "
                "--server http://localhost:8080 --realm master --user admin") in commands
        assert ("docker exec -it ma-keycloak /opt/keycloak/bin/kcadm.sh set-password "
                "-r master --username admin") in commands
        # Aucun mot de passe sur une ligne de commande, même en exemple.
        assert "--new-password" not in doc and "--password" not in doc
        assert ("python3 web/backend/multi_agent/default_credentials.py "
                "--keycloak-url http://127.0.0.1:8080") in doc
        assert "./setup/keycloak_passwd_modify.sh <compte> -" in doc
        assert "./setup/keycloak_user_delete.sh <compte>" in doc
        assert "MA_SKIP_DEFAULT_CREDENTIALS_AUDIT=1" in doc
        assert "default_password_refused" in doc
        # secrets.cfg fort + Keycloak resté en admin/admin : les scripts échouent
        # tant que le mot de passe réel n'est pas changé — la doc le dit.
        assert "Failed to get admin token" in doc and "étapes 1 à 3" in doc


def test_real_curl_takes_header_and_body_off_its_command_line(tmp_path):
    """Contrat avec le VRAI curl, sans aucun script du dépôt : les formes
    utilisées (« -H @<(…) », « --data-binary @- », « --data-urlencode nom@- »)
    transmettent bien en-tête et corps. Serveur HTTP du test, port éphémère
    sur 127.0.0.1 — jamais Keycloak."""
    curl = shutil.which("curl")
    if curl is None:
        pytest.skip("curl absent")
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            received.append({"path": self.path, "auth": self.headers.get("Authorization"),
                             "type": self.headers.get("Content-Type"),
                             "body": self.rfile.read(length)})
            self.send_response(201)
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_PUT = do_POST

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    assert port not in (8080, 9000)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    body = json.dumps({"type": "password", "value": NASTY_PW, "temporary": False})
    env = {"PATH": os.path.dirname(curl), "HOME": str(tmp_path), "LC_ALL": "C.UTF-8",
           "CURL": curl, "URL": f"http://127.0.0.1:{port}", "BODY": body,
           "TOKEN": ADMIN_TOKEN, "PW": NASTY_PW}
    try:
        json_call = subprocess.run(["/bin/bash", "-c", (
            'printf "%s" "$BODY" | "$CURL" -s --max-time 10 '
            '-H @<(printf "Authorization: Bearer %s\\n" "$TOKEN") -o /dev/null -w "%{http_code}" '
            '-X PUT -H "Content-Type: application/json" --data-binary @- "$URL/json"')],
            env=env, capture_output=True, text=True, timeout=60)
        form_call = subprocess.run(["/bin/bash", "-c", (
            'printf "%s" "$PW" | "$CURL" -s --max-time 10 -X POST "$URL/form" '
            '-d grant_type=password -d username=dev1 --data-urlencode password@-')],
            env=env, capture_output=True, text=True, timeout=60)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)
    assert json_call.stdout == "201", json_call.stderr
    assert form_call.returncode == 0, form_call.stderr
    as_json, as_form = received
    assert as_json["path"] == "/json"
    assert as_json["auth"] == "Bearer " + ADMIN_TOKEN
    assert as_json["type"] == "application/json"
    assert as_json["body"] == body.encode()
    assert form(as_form["body"].decode()) == {"grant_type": ["password"], "username": ["dev1"],
                                              "password": [NASTY_PW]}


# ── 8. Import du realm ───────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def realm():
    return json.loads(REALM_FILE.read_text(encoding="utf-8"))


class TestRealmImport:
    def _client(self, realm):
        (client,) = [c for c in realm["clients"] if c["clientId"] == "multi-agent-web"]
        return client

    def test_realm_and_client_are_the_ones_the_backend_expects(self, realm):
        config = (ROOT / "web" / "backend" / "multi_agent" / "config.py").read_text()
        assert 'os.environ.get("KEYCLOAK_REALM", "multi-agent")' in config
        assert 'os.environ.get("KEYCLOAK_CLIENT_ID", "multi-agent-web")' in config
        assert realm["realm"] == "multi-agent" and realm["enabled"] is True
        assert [c["clientId"] for c in realm["clients"]] == ["multi-agent-web"]

    def test_client_only_allows_the_direct_grant(self, realm):
        client = self._client(realm)
        assert client["directAccessGrantsEnabled"] is True
        assert client["publicClient"] is True
        assert client["standardFlowEnabled"] is False
        assert client["implicitFlowEnabled"] is False
        assert client["serviceAccountsEnabled"] is False
        assert client["redirectUris"] == []
        assert client["webOrigins"] == []

    def test_no_wildcard_redirect_or_origin_anywhere(self, realm):
        def walk(node, key=""):
            if isinstance(node, dict):
                for name, value in node.items():
                    yield from walk(value, name)
            elif isinstance(node, list):
                for value in node:
                    yield from walk(value, key)
            else:
                yield key, node
        risky = [(k, v) for k, v in walk(realm)
                 if k in ("redirectUris", "webOrigins", "rootUrl", "baseUrl", "adminUrl")
                 or (isinstance(v, str) and "*" in v)]
        assert risky == []

    def test_no_account_and_no_credential_is_shipped(self, realm):
        assert realm.get("users", []) == []
        text = REALM_FILE.read_text(encoding="utf-8")
        for needle in ('"credentials"', '"secret"', '"password"', "changeme", "viewer123",
                       "operator123", '"value"', "secretData", "credentialData"):
            assert needle not in text, needle
        assert realm["registrationAllowed"] is False

    def test_the_three_realm_roles_exist(self, realm):
        assert {r["name"] for r in realm["roles"]["realm"]} == {"admin", "operator", "viewer"}

    def test_role_claim_still_reaches_the_token(self, realm):
        """Le backend lit le claim `roles` : le mapper livré doit rester."""
        (scope,) = [s for s in realm["clientScopes"] if s["name"] == "roles"]
        (mapper,) = scope["protocolMappers"]
        assert mapper["protocolMapper"] == "oidc-usermodel-realm-role-mapper"
        assert mapper["config"]["claim.name"] == "roles"
        assert mapper["config"]["access.token.claim"] == "true"
        assert "roles" in self._client(realm)["defaultClientScopes"]

    def test_brute_force_protection_is_on_with_bounded_lockout(self, realm):
        assert realm["bruteForceProtected"] is True
        assert realm["permanentLockout"] is False
        assert 3 <= realm["failureFactor"] <= 10
        assert realm["waitIncrementSeconds"] >= 60
        assert 300 <= realm["maxFailureWaitSeconds"] <= 3600
        assert realm["maxDeltaTimeSeconds"] >= 3600
        assert realm["minimumQuickLoginWaitSeconds"] >= 30

    def test_ssl_is_required_for_external_requests(self, realm):
        assert realm["sslRequired"] == "external"

    def test_documentation_matches_the_import(self):
        doc = (SETUP / "KEYCLOAK.md").read_text(encoding="utf-8")
        assert "./setup/keycloak_user_create.sh <username> - admin" in doc
        assert "aucun compte du dashboard" in doc
        assert "MA_DEFAULT_ROLE=viewer" in doc
        assert "<password|-> [rôle]" in doc
        # Plus de tableau de comptes livrés, plus de secret en argument de curl.
        for stale in ("(temporaire)", "| `dev1` |", "operator123", "password=changeme",
                      "password=admin", "| Standard Flow | Oui |", "| Redirect URIs | `*` |",
                      '-H "Authorization: Bearer'):
            assert stale not in doc, stale


# ── 9. Worktree de release (F-15) ────────────────────────────────────────────

RELEASE_SCRIPT = ROOT / "patch" / "hub-release.sh"
PROBE_TEST = '''import os
import stat
from pathlib import Path


def test_probe():
    root = Path(__file__).resolve().parents[1]
    target = os.environ.get("MA_RELEASE_PROBE")
    if target:
        info = root.stat()
        Path(target).write_text(f"{root}\\n{stat.S_IMODE(info.st_mode):o}\\n{info.st_uid}\\n")
'''


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True,
                          text=True, env=dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null")
                          ).stdout.strip()


class TestReleaseWorktree:
    def test_static_no_predictable_temporary_path(self):
        code = _code_lines(RELEASE_SCRIPT.read_text(encoding="utf-8"))
        assignments = [line.strip() for line in code if line.strip().startswith("RELEASE_WT=")]
        assert assignments == [
            'RELEASE_WT=""',
            'RELEASE_WT="$(mktemp -d "${TMPDIR:-/tmp}/ma-release.XXXXXXXXXX")"']
        for line in code:
            assert not re.search(r"/tmp/[\w.$-]", line), line
            assert "ma-release-$$" not in line, line
        # Le retrait reste celui de git, jamais un rm.
        assert 'git -C "$BASE" worktree remove --force "$RELEASE_WT"' in "\n".join(code)

    def test_worktree_is_private_unpredictable_and_removed(self, tmp_path):
        """Release sur un dépôt synthétique (origin nu) : le test lancé PAR la
        release note le chemin et le mode du worktree où il tourne."""
        origin = tmp_path / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
        repo, tmpdir, probe = tmp_path / "hub", tmp_path / "release-tmp", tmp_path / "probe.txt"
        (repo / "patch").mkdir(parents=True)
        (repo / "tests").mkdir()
        tmpdir.mkdir()
        for name in ("hub-release.sh", "check-secrets.sh"):
            shutil.copy(ROOT / "patch" / name, repo / "patch" / name)
        (repo / "CLAUDE.md").write_text("# Multi-Agent System v3.3.0\n")
        (repo / "README.md").write_text("# Multi-Agent System v3.3.0\n")
        (repo / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n")
        (repo / "tests" / "test_probe.py").write_text(PROBE_TEST)
        subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
        for key, value in (("user.name", "Test"), ("user.email", "test@example.invalid"),
                           ("commit.gpgsign", "false"), ("tag.gpgsign", "false")):
            _git(repo, "config", key, value)
        _git(repo, "remote", "add", "origin", str(origin))
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "init")
        _git(repo, "tag", "-a", "v3.3.0", "-m", "v3.3.0")

        env = dict(os.environ, TMPDIR=str(tmpdir), GIT_CONFIG_GLOBAL="/dev/null",
                   MA_RELEASE_PROBE=str(probe))
        r = subprocess.run(["bash", "patch/hub-release.sh", "--worktree", "--no-push"],
                           cwd=repo, capture_output=True, text=True, env=env, timeout=300)
        assert r.returncode == 0, r.stdout + r.stderr

        worktree, mode, owner = probe.read_text().splitlines()
        worktree = Path(worktree)
        assert worktree.parent == tmpdir
        assert re.fullmatch(r"ma-release\.[A-Za-z0-9]{10}", worktree.name), worktree.name
        assert mode == "700"
        assert int(owner) == os.getuid()
        assert f"Release dans un worktree propre : {worktree}" in r.stdout
        # Même retrait qu'avant : plus de worktree, plus de répertoire.
        assert not worktree.exists() and list(tmpdir.iterdir()) == []
        assert _git(repo, "worktree", "list").count("\n") == 0
        assert _git(repo, "log", "-1", "--format=%s") == "release: v3.3.1"
