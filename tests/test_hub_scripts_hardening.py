"""
Scripts du hub et de mise à jour : rien de ce qu'écrit une autre machine
n'est exécuté ni publié (relevé mx9, 2026-12-05).

- hub-receive.sh passait le NOM d'une branche poussée par une machine projet
  dans un script sed (« s|hub/patch/$project/|| ») : un nom de ref accepte
  « | ; $ { } », et le drapeau « e » de GNU sed exécute la ligne. Pousser une
  branche suffisait à exécuter une commande sur le hub au prochain
  « ./patch/hub-receive.sh » (étape quotidienne de l'opérateur ou d'un agent).
- Les sujets de commit étaient affichés par « echo -e » : séquences
  d'échappement du terminal interprétées.
- sync-to-git.sh poussait tout fichier non ignoré, dont un secrets.cfg copié
  hors de setup/ comme le prescrivaient deux guides, et mettait PROJECT_NAME
  tel quel dans le nom de la branche.
- .gitignore ré-incluait login/claudeXY/** en entier : l'historique de
  prompts et le texte collé partaient dans le premier « git add -A ».
- upgrade.sh annonçait une mise à jour réussie quand le téléchargement
  échouait, et son mode strict ne vérifiait rien sur une branche.

Tout est exécuté sur des dépôts synthétiques sous tmp_path, jamais sur le
dépôt réel ni sur le hub.
"""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ENV = dict(os.environ, GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null",
           GIT_TERMINAL_PROMPT="0")

# Nom de ref VALIDE pour git, qui exécutait « touch PWNED » sur le hub.
EVIL_BRANCH = "patch/A|touch${IFS}PWNED|e;s|C/x"


def _git(repo, *args, check=True):
    return subprocess.run(["git", "-C", str(repo), *args], check=check, env=ENV,
                          capture_output=True, text=True).stdout.strip()


def _init(path, *, bare=False):
    args = ["git", "init", "-q", "-b", "main"] + (["--bare"] if bare else []) + [str(path)]
    subprocess.run(args, check=True, env=ENV)
    if not bare:
        for key, value in (("user.name", "Test"), ("user.email", "test@example.invalid"),
                           ("commit.gpgsign", "false")):
            _git(path, "config", key, value)
    return path


@pytest.fixture
def hub_and_clone(tmp_path):
    """Hub nu + clone de travail (remote « hub ») avec le script sous patch/."""
    hub = _init(tmp_path / "hub.git", bare=True)
    clone = _init(tmp_path / "clone")
    (clone / "patch").mkdir()
    shutil.copy(ROOT / "patch" / "hub-receive.sh", clone / "patch" / "hub-receive.sh")
    (clone / "README.md").write_text("base\n")
    _git(clone, "add", "-A")
    _git(clone, "commit", "-q", "-m", "init")
    _git(clone, "remote", "add", "hub", str(hub))
    _git(clone, "push", "-q", "hub", "main")
    return hub, clone


def _push_branch(clone, name, subject="fix: changement"):
    _git(clone, "checkout", "-q", "-B", "tmp-work", "main")
    (clone / "change.txt").write_text(name + "\n")
    _git(clone, "add", "change.txt")
    _git(clone, "commit", "-q", "-m", subject)
    _git(clone, "push", "-q", "hub", f"HEAD:refs/heads/{name}")
    _git(clone, "checkout", "-q", "main")


def _receive(clone):
    return subprocess.run(["bash", "patch/hub-receive.sh"], cwd=clone, env=ENV,
                          capture_output=True, text=True, timeout=60)


class TestHubReceiveBranchNames:
    def test_git_accepts_the_hostile_name(self, hub_and_clone):
        """Garde du test : le nom hostile est bien un nom de ref valide."""
        hub, clone = hub_and_clone
        _push_branch(clone, EVIL_BRANCH)
        assert EVIL_BRANCH in _git(hub, "for-each-ref", "--format=%(refname:short)")

    def test_old_construct_executed_the_branch_name(self, tmp_path):
        """Le défaut, isolé : la ligne d'origine exécute le nom de la branche."""
        # Guillemets simples : le nom arrive de git tel quel, « ${IFS} » littéral.
        old = ("branch='hub/" + EVIL_BRANCH + "'\n"
               'project=$(echo "$branch" | sed \'s|hub/patch/||\' | cut -d\'/\' -f1)\n'
               'desc=$(echo "$branch" | sed "s|hub/patch/$project/||")\n')
        subprocess.run(["bash", "-c", old], cwd=tmp_path, env=ENV, capture_output=True, timeout=30)
        if not (tmp_path / "PWNED").exists():
            pytest.skip("sed de cette machine sans drapeau « e » (pas GNU sed)")
        assert (tmp_path / "PWNED").exists()

    def test_branch_name_is_never_executed(self, hub_and_clone):
        hub, clone = hub_and_clone
        _push_branch(clone, EVIL_BRANCH)
        _push_branch(clone, "patch/mx23/fix-timeout")
        r = _receive(clone)
        assert r.returncode == 0, r.stderr
        assert not (clone / "PWNED").exists(), "le nom de la branche a été exécuté"
        assert not list(clone.rglob("PWNED"))
        assert "hors format" in r.stdout
        assert "fix-timeout" in r.stdout          # les branches saines restent listées
        assert "[mx23]" in r.stdout
        assert "Total: 1 patch branch(es)" in r.stdout

    @pytest.mark.parametrize("name", [
        "patch/proj/$(touch${IFS}PWNED)",
        "patch/proj/`touch${IFS}PWNED`",
        "patch/proj/a;touch${IFS}PWNED",
        "patch/p|touch${IFS}PWNED|e/x",
        "patch/proj/a'b",
        "patch/proj/a&b",
    ])
    def test_other_hostile_names_are_reported_not_interpreted(self, hub_and_clone, name):
        hub, clone = hub_and_clone
        _push_branch(clone, name)
        r = _receive(clone)
        assert r.returncode == 0, r.stderr
        assert not list(clone.rglob("PWNED"))
        assert "hors format" in r.stdout
        assert "Total: 0 patch branch(es)" in r.stdout

    @pytest.mark.parametrize("name", ["patch/mx23/fix-timeout", "patch/ma2/add_prefix.v2",
                                      "patch/history-append", "patch/mx6/a/b"])
    def test_ordinary_names_are_listed(self, hub_and_clone, name):
        hub, clone = hub_and_clone
        _push_branch(clone, name)
        r = _receive(clone)
        assert r.returncode == 0, r.stderr
        assert "hors format" not in r.stdout
        assert "Total: 1 patch branch(es)" in r.stdout


class TestCommitSubjectsAreInert:
    def test_escape_sequences_do_not_reach_the_terminal(self, hub_and_clone):
        hub, clone = hub_and_clone
        # Séquence littérale (echo -e la transformait en ESC) + octet ESC réel.
        _push_branch(clone, "patch/mx23/esc",
                     subject="fix \\033[2J\\033[1;1H!! FAUX MESSAGE \x1b[2Jfin")
        r = _receive(clone)
        assert r.returncode == 0, r.stderr
        assert "\x1b[2J" not in r.stdout
        assert "\x1b[1;1H" not in r.stdout
        assert "FAUX MESSAGE" in r.stdout        # le texte reste lisible, inerte

    def test_scripts_no_longer_echo_e_untrusted_text(self):
        for name in ("hub-receive.sh", "hub-cherry-pick.sh"):
            src = (ROOT / "patch" / name).read_text()
            for line in src.splitlines():
                if "echo -e" in line:
                    assert "$last" not in line and "$msg" not in line and "$desc" not in line, line


@pytest.fixture
def project_machine(tmp_path):
    """Machine projet : copie de travail (MA_SRC), clone propre (MA_GIT), hub."""
    hub = _init(tmp_path / "hub.git", bare=True)
    git_clone = _init(tmp_path / "multi-agent-git")
    (git_clone / "README.md").write_text("framework\n")
    _git(git_clone, "add", "-A")
    _git(git_clone, "commit", "-q", "-m", "init")
    _git(git_clone, "remote", "add", "hub", str(hub))
    _git(git_clone, "push", "-q", "hub", "main")

    src = tmp_path / "multi-agent"
    for d in ("scripts", "patch", "setup", "web/frontend"):
        (src / d).mkdir(parents=True)
    (src / "scripts" / "tool.sh").write_text("#!/bin/bash\necho ok\n")
    (src / "scripts" / "secrets.cfg").write_text("REDIS_PASSWORD=vrai-secret-de-la-machine\n")
    (src / "setup" / "secrets.cfg").write_text("HEALTH_TOKEN=vrai-jeton\n")
    (src / "setup" / "secrets.cfg.template").write_text("HEALTH_TOKEN=changeme\n")
    (src / "web" / ".env").write_text("API_KEY=vraie-cle\n")
    (src / "web" / "frontend" / ".env.local").write_text("TOKEN=x\n")
    (src / "web" / "frontend" / ".env.development").write_text("VITE_X=1\n")
    # En-tête en deux morceaux : le scanner de la CI (gitleaks) ne doit pas
    # prendre ce fichier de test pour une clé.
    (src / "scripts" / "deploy.pem").write_text("-----BEGIN " + "PRIVATE KEY-----\n")
    for name in ("sync-to-git.sh", "check-secrets.sh"):
        shutil.copy(ROOT / "patch" / name, src / "patch" / name)
    return hub, git_clone, src


def _sync(src, git_clone, description, **extra):
    env = dict(ENV, MA_SRC=str(src), MA_GIT=str(git_clone), HUB_REMOTE="hub", **extra)
    return subprocess.run(["bash", str(src / "patch" / "sync-to-git.sh"), description],
                          cwd=src, env=env, capture_output=True, text=True, timeout=120)


class TestSyncToGit:
    def test_secrets_never_reach_the_hub(self, project_machine):
        hub, git_clone, src = project_machine
        (src / "project-config.md").write_text("PROJECT_NAME=mx23\n")
        r = _sync(src, git_clone, "fix-tool")
        assert r.returncode == 0, r.stdout + r.stderr
        pushed = _git(hub, "ls-tree", "-r", "--name-only", "patch/mx23/fix-tool").splitlines()
        assert "scripts/tool.sh" in pushed
        assert "setup/secrets.cfg.template" in pushed
        assert "web/frontend/.env.development" in pushed      # fichier versionné : conservé
        for leaked in ("scripts/secrets.cfg", "setup/secrets.cfg", "web/.env",
                       "web/frontend/.env.local", "scripts/deploy.pem"):
            assert leaked not in pushed, leaked
        blob = subprocess.run(["git", "-C", str(hub), "grep", "-c", "vrai-", "patch/mx23/fix-tool"],
                              capture_output=True, text=True, env=ENV)
        assert blob.stdout.strip() == ""

    def test_project_name_cannot_shape_a_hostile_branch(self, project_machine):
        hub, git_clone, src = project_machine
        (src / "project-config.md").write_text("PROJECT_NAME=A|touch${IFS}PWNED|e;s|C\n")
        r = _sync(src, git_clone, "fix-tool")
        assert r.returncode == 0, r.stdout + r.stderr
        refs = _git(hub, "for-each-ref", "--format=%(refname:short)").splitlines()
        patch_refs = [ref for ref in refs if ref.startswith("patch/")]
        assert patch_refs == ["patch/AtouchIFSPWNEDesC/fix-tool"]

    def test_tracked_secret_blocks_the_push(self, project_machine):
        """Un secrets.cfg déjà suivi dans le clone : check-secrets arrête tout."""
        hub, git_clone, src = project_machine
        (src / "project-config.md").write_text("PROJECT_NAME=mx23\n")
        (git_clone / "legacy").mkdir()
        (git_clone / "legacy" / "old-secrets.cfg").write_text("X=1\n")
        _git(git_clone, "add", "-f", "legacy/old-secrets.cfg")
        _git(git_clone, "commit", "-q", "-m", "ancien état")
        _git(git_clone, "push", "-q", "hub", "main")
        r = _sync(src, git_clone, "fix-tool")
        assert r.returncode == 1
        assert "rien n'est commité ni poussé" in r.stdout
        refs = _git(hub, "for-each-ref", "--format=%(refname:short)").splitlines()
        assert not [ref for ref in refs if ref.startswith("patch/")]


IGNORED = [
    "login/claude1a/history.jsonl", "login/claude1a/paste-cache/abc.txt",
    "login/claude1a/.credentials.json", "login/claude1a/.claude.json",
    "login/claude1a/plugins/synced/a_b/x.json", "login/claude1a/skills/x/SKILL.md",
    "login/claude3b/policy-limits.json", "login/claude3b/remote-settings.json",
    "login/claude3b/projects/p/session.jsonl", "login/claude4b/telemetry/t.json",
    "login/codex1a/auth.json", "login/codex1a/config.toml", "login/nouveau/.credentials.json",
    "setup/secrets.cfg", "scripts/secrets.cfg", "secrets.cfg", "web/backend/secrets.cfg",
    ".env", "web/.env", "web/frontend/.env.local", "web/frontend/.env.production",
]
VERSIONED = [
    "login/claude1a/settings.json", "login/claude4b/settings.json", "login/.gitkeep",
    "setup/secrets.cfg.template", "web/frontend/.env.development", "scripts/agent.sh",
    "patch/check-secrets.sh",
]


def _is_ignored(path: str) -> bool:
    r = subprocess.run(["git", "-C", str(ROOT), "check-ignore", "-q", "--no-index", path], env=ENV)
    return r.returncode == 0


class TestGitignoreKeepsOperatorDataOut:
    @pytest.mark.parametrize("path", IGNORED)
    def test_local_state_and_secrets_are_ignored(self, path):
        assert _is_ignored(path), f"{path} partirait dans un « git add -A »"

    @pytest.mark.parametrize("path", VERSIONED)
    def test_framework_files_stay_versioned(self, path):
        assert not _is_ignored(path)

    def test_no_cli_runtime_file_is_tracked(self):
        tracked = _git(ROOT, "ls-files", "--", "login").splitlines()
        runtime = [p for p in tracked
                   if not p.endswith(("/settings.json", "/.gitkeep")) and p != "login/.gitkeep"]
        assert runtime == [], "état local d'un profil suivi par git"

    def test_documented_release_path_does_not_use_git_add_all(self):
        text = (ROOT / "CLAUDE.md").read_text()
        release = text.split("### Release", 1)[1].split("\n---", 1)[0]
        commands = [line for line in release.splitlines() if line.startswith("git ")]
        assert commands == [], commands

    def test_guides_point_to_the_only_ignored_secrets_file(self):
        import re
        for name in ("SETUP-HUB.md", "SETUP-CLIENT.md"):
            text = (ROOT / "patch" / name).read_text()
            # Aucune COMMANDE ne crée ni n'édite un secrets.cfg hors de setup/.
            wrong = re.findall(r"^\s*(?:cp|install|nano|vi|vim|\$EDITOR)\b.*scripts/secrets\.cfg.*$",
                               text, flags=re.M)
            assert wrong == [], (name, wrong)
            assert "setup/secrets.cfg" in text


# Fichiers que les CLI réécrivent, retirés du suivi git par cette release.
RUNTIME_FILES = ("history.jsonl", "mcp-needs-auth-cache.json",
                 "plugins/blocklist.json", "plugins/known_marketplaces.json")
LOCAL_IDENTITY = "git -c user.name=local -c user.email=local@localhost "
UNTRACK = "git rm -q --cached --ignore-unmatch -- "
LOCAL_COMMIT = LOCAL_IDENTITY + "commit -q -m "
PULL_WITH_HISTORY = LOCAL_IDENTITY + "pull --rebase --autostash <remote> main"
RESET_ON_PARENTLESS = "git fetch origin main && git reset --keep FETCH_HEAD"
LOCAL_SETTINGS = '{"modifié": "par le CLI de cette machine"}\n'


def _documented(prefix):
    """Une commande telle que le guide de mise à jour la donne à l'opérateur."""
    guide = (ROOT / "patch" / "HOW_TO_UPGRADE.md").read_text(encoding="utf-8")
    lines = [line.strip() for line in guide.splitlines() if line.strip().startswith(prefix)]
    assert len(lines) == 1, (prefix, lines)
    return lines[0]


def _sh(machine, command):
    return subprocess.run(["bash", "-c", command], cwd=machine, env=ENV,
                          capture_output=True, text=True)


def _release_and_machine(tmp_path, *, parentless):
    """Dépôt publié + machine qui le suit par git, dont les CLI ont écrit dans
    les fichiers alors suivis ; puis la release qui les retire du suivi.
    `parentless` : la release est un commit sans parent, comme sur GitHub."""
    upstream = _init(tmp_path / "upstream")
    profile = upstream / "login" / "claude1a"
    (profile / "plugins").mkdir(parents=True)
    for name in RUNTIME_FILES:
        (profile / name).write_text("")
    (profile / "settings.json").write_text("{}\n")
    (upstream / "README.md").write_text("v1\n")
    _git(upstream, "add", "-A")
    _git(upstream, "commit", "-q", "-m", "release: v1")

    # Machine SANS identité git : les commandes du guide doivent s'en passer.
    machine = tmp_path / "machine"
    subprocess.run(["git", "clone", "-q", str(upstream), str(machine)], check=True, env=ENV)
    _git(machine, "config", "commit.gpgsign", "false")
    for name in RUNTIME_FILES:
        (machine / "login" / "claude1a" / name).write_text(f"état local de {name}\n")
    # Comme en service : settings.json, toujours suivi, est modifié par le CLI.
    (machine / "login" / "claude1a" / "settings.json").write_text(LOCAL_SETTINGS)

    # La release : même .gitignore que le dépôt, fichiers runtime désindexés.
    shutil.copy(ROOT / ".gitignore", upstream / ".gitignore")
    _git(upstream, "rm", "-q", "--cached", "--",
         *[f"login/claude1a/{name}" for name in RUNTIME_FILES])
    (upstream / "README.md").write_text("v2\n")
    _git(upstream, "add", ".gitignore", "README.md")
    _git(upstream, "commit", "-q", "-m", "release: v2")
    if parentless:
        root = _git(upstream, "commit-tree", "HEAD^{tree}", "-m", "release: v2")
        _git(upstream, "update-ref", "refs/heads/main", root)
    return upstream, machine


@pytest.fixture
def release_and_machine(tmp_path):
    return _release_and_machine(tmp_path, parentless=False)


@pytest.fixture
def parentless_release_and_machine(tmp_path):
    return _release_and_machine(tmp_path, parentless=True)


def _pull(machine):
    return subprocess.run(["git", "-C", str(machine), "pull", "-q", "origin", "main"],
                          env=ENV, capture_output=True, text=True)


def _assert_updated_and_nothing_lost(upstream, machine):
    assert _git(machine, "rev-parse", "HEAD") == _git(upstream, "rev-parse", "main")
    assert (machine / "README.md").read_text() == "v2\n"
    # Les fichiers restent sur le disque, avec leur contenu local…
    for name in RUNTIME_FILES:
        assert (machine / "login" / "claude1a" / name).read_text() == f"état local de {name}\n"
    assert (machine / "login" / "claude1a" / "settings.json").read_text() == LOCAL_SETTINGS
    # … ne sont plus suivis, et un « git add -A » ne les reprend pas.
    assert _git(machine, "ls-files", "--", "login") == "login/claude1a/settings.json"
    assert _git(machine, "status", "--porcelain") == "M login/claude1a/settings.json"
    assert _git(machine, "stash", "list") == ""
    _git(machine, "add", "-A")
    assert _git(machine, "status", "--porcelain") == "M  login/claude1a/settings.json"


class TestUntrackedProfileFilesAndGitUpdates:
    """Retirer du suivi un fichier modifié localement fait échouer la mise à
    jour PAR GIT de la machine qui le modifie (upgrade.sh, lui, ne touche pas
    à login/). Le guide donne les commandes à lancer avant : ce sont CES
    lignes, relues dans le guide, qui sont exécutées ici."""

    def _prepare(self, machine):
        for prefix in (UNTRACK, LOCAL_COMMIT):
            done = _sh(machine, _documented(prefix))
            assert done.returncode == 0, (prefix, done.stderr)

    def test_release_keeps_only_settings_under_login(self, release_and_machine):
        upstream, _ = release_and_machine
        assert _git(upstream, "ls-files", "--", "login") == "login/claude1a/settings.json"

    def test_plain_update_is_refused_and_nothing_is_lost(self, release_and_machine):
        _, machine = release_and_machine
        r = _pull(machine)
        assert r.returncode != 0
        assert "would be overwritten" in r.stderr
        assert (machine / "README.md").read_text() == "v1\n"
        for name in RUNTIME_FILES:
            assert (machine / "login" / "claude1a" / name).read_text() == f"état local de {name}\n"

    def test_untracking_without_the_local_commit_is_still_refused(self, release_and_machine):
        """Pourquoi le guide demande le commit local : sans lui git refuse de
        « supprimer » des fichiers devenus non suivis."""
        _, machine = release_and_machine
        assert _sh(machine, _documented(UNTRACK)).returncode == 0
        r = _pull(machine)
        assert r.returncode != 0
        assert "untracked working tree files would be removed" in r.stderr
        for name in RUNTIME_FILES:
            assert (machine / "login" / "claude1a" / name).read_text() == f"état local de {name}\n"

    def test_documented_steps_then_pull_on_a_repository_with_history(self, release_and_machine):
        upstream, machine = release_and_machine
        self._prepare(machine)
        r = _sh(machine, _documented(PULL_WITH_HISTORY).replace("<remote>", "origin"))
        assert r.returncode == 0, r.stdout + r.stderr
        # Le commit local a disparu : la machine est exactement sur la release.
        _assert_updated_and_nothing_lost(upstream, machine)

    def test_documented_steps_then_reset_on_a_parentless_release(
            self, parentless_release_and_machine):
        upstream, machine = parentless_release_and_machine
        assert _git(upstream, "rev-list", "--count", "main") == "1"
        self._prepare(machine)
        # Ce que le guide affirme : « git pull » n'y fonctionne pas.
        refused = _pull(machine)
        assert refused.returncode != 0
        r = _sh(machine, _documented(RESET_ON_PARENTLESS))
        assert r.returncode == 0, r.stdout + r.stderr
        _assert_updated_and_nothing_lost(upstream, machine)

    def test_steps_are_harmless_once_the_machine_is_up_to_date(self, release_and_machine):
        upstream, machine = release_and_machine
        self._prepare(machine)
        assert _sh(machine, _documented(PULL_WITH_HISTORY).replace(
            "<remote>", "origin")).returncode == 0
        # Relancées : plus rien à retirer, donc rien à committer (git le dit et
        # sort en 1) ; settings.json, modifié mais non indexé, n'est pas pris.
        assert _sh(machine, _documented(UNTRACK)).returncode == 0
        again = _sh(machine, _documented(LOCAL_COMMIT))
        said = again.stdout + again.stderr
        assert again.returncode == 1, said
        assert "no changes added to commit" in said or "nothing to commit" in said
        _assert_updated_and_nothing_lost(upstream, machine)

    def test_documented_command_names_every_untracked_kind_and_nothing_else(self):
        command = _documented(UNTRACK)
        specs = command[len(UNTRACK):].split()
        assert specs == [f"'login/*/{name}'" for name in RUNTIME_FILES]
        # Rien d'autre que ces quatre sortes de fichiers n'a quitté l'index.
        tracked = _git(ROOT, "ls-files", "--", "login").splitlines()
        assert all(p.endswith(("/settings.json", "/.gitkeep")) or p == "login/.gitkeep"
                   for p in tracked), tracked
        # settings.json reste suivi : la commande ne doit pas le viser.
        assert "settings.json" not in command and " -r" not in command
        # Le commit local ne prend que l'index (les retraits) : ni -a ni chemin.
        commit = _documented(LOCAL_COMMIT)
        assert " -a" not in commit and " -- " not in commit and "add" not in commit


def _framework_repo(tmp_path, *, valid=True):
    repo = _init(tmp_path / "release")
    if valid:
        (repo / "scripts" / "agent-bridge").mkdir(parents=True)
        (repo / "scripts" / "agent-bridge" / "agent.py").write_text("# agent\n")
        (repo / "CLAUDE.md").write_text("# Multi-Agent System v9.9.9\n")
    else:
        (repo / "README.md").write_text("autre dépôt\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "release")
    return repo


def _upgrade(cwd, repo_url, *args, **extra):
    env = dict(ENV, MA_UPGRADE_REPO_URL=repo_url, **extra)
    return subprocess.run(["bash", str(ROOT / "patch" / "upgrade.sh"), "--dry-run", *args],
                          cwd=cwd, env=env, capture_output=True, text=True, timeout=120)


class TestUpgradeDownload:
    @pytest.fixture
    def site(self, tmp_path):
        site = tmp_path / "site"
        site.mkdir()
        (site / "CLAUDE.md").write_text("# Multi-Agent System v1.0.0\n")
        return site

    def test_failed_download_is_an_error(self, site, tmp_path):
        r = _upgrade(site, f"file://{tmp_path}/absent.git")
        assert r.returncode != 0
        assert "Téléchargement impossible" in r.stdout
        assert "Dry-run terminé" not in r.stdout
        assert sorted(p.name for p in site.iterdir()) == ["CLAUDE.md"]

    def test_unknown_target_is_an_error(self, site, tmp_path):
        repo = _framework_repo(tmp_path)
        r = _upgrade(site, f"file://{repo}", "v0.0.0-absent")
        assert r.returncode != 0
        assert "Téléchargement impossible" in r.stdout

    def test_foreign_repository_is_refused(self, site, tmp_path):
        repo = _framework_repo(tmp_path, valid=False)
        r = _upgrade(site, f"file://{repo}")
        assert r.returncode != 0
        assert "n'est pas un framework multi-agent" in r.stdout
        assert "Dry-run terminé" not in r.stdout

    def test_strict_mode_refuses_an_unsigned_branch(self, site, tmp_path):
        repo = _framework_repo(tmp_path)
        r = _upgrade(site, f"file://{repo}", MA_UPGRADE_STRICT="1")
        assert r.returncode != 0
        assert "n'est pas un tag" in r.stdout
        assert "Dry-run terminé" not in r.stdout

    def test_strict_mode_refuses_an_unsigned_tag(self, site, tmp_path):
        repo = _framework_repo(tmp_path)
        _git(repo, "tag", "-a", "v9.9.9", "-m", "v9.9.9")
        r = _upgrade(site, f"file://{repo}", "v9.9.9", MA_UPGRADE_STRICT="1")
        assert r.returncode != 0
        assert "non signé" in r.stdout

    def test_default_mode_warns_that_a_branch_is_not_authenticated(self, site, tmp_path):
        repo = _framework_repo(tmp_path)
        r = _upgrade(site, f"file://{repo}")
        assert "authenticité non vérifiée" in r.stdout
