"""hub-release.sh : release depuis un hub dont login/ est modifié (v3.3.0).

Sur le hub, les CLI en cours réécrivent login/claude*/settings.json et
history.jsonl : l'arbre n'est jamais propre et les releases v3.2.37 et
v3.2.38 ont dû être refaites à la main dans un worktree. --worktree fait
ce travail dans le script, --no-push laisse le push à l'opérateur.

Le script est exécuté sur un dépôt synthétique avec un origin nu : jamais
sur le dépôt réel (il créerait un vrai tag).
"""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def hub(tmp_path):
    """Dépôt « hub » minimal sur main, origin nu, tag v3.3.0 déjà publié."""
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    repo = tmp_path / "hub"
    (repo / "patch").mkdir(parents=True)
    (repo / "tests").mkdir()
    (repo / "login" / "claude1a").mkdir(parents=True)
    for name in ("hub-release.sh", "check-secrets.sh"):
        shutil.copy(ROOT / "patch" / name, repo / "patch" / name)
    (repo / "CLAUDE.md").write_text("# Multi-Agent System v3.3.0\n")
    (repo / "README.md").write_text("# Multi-Agent System v3.3.0\n")
    (repo / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n")
    (repo / "tests" / "test_ok.py").write_text("def test_ok():\n    assert True\n")
    (repo / "login" / "claude1a" / "settings.json").write_text("{}\n")
    (repo / "login" / "claude1a" / "history.jsonl").write_text("")
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    for key, value in (("user.name", "Test"), ("user.email", "test@example.invalid"),
                       ("commit.gpgsign", "false"), ("tag.gpgsign", "false")):
        _git(repo, "config", key, value)
    _git(repo, "remote", "add", "origin", str(origin))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "init")
    _git(repo, "tag", "-a", "v3.3.0", "-m", "v3.3.0")
    return repo


def _release(repo, *args):
    env = dict(os.environ, TMPDIR=str(repo.parent), GIT_CONFIG_GLOBAL="/dev/null")
    return subprocess.run(["bash", "patch/hub-release.sh", *args], cwd=repo,
                          capture_output=True, text=True, env=env)


def _dirty_login(repo):
    """Ce que font les CLI en cours sur le hub."""
    (repo / "login" / "claude1a" / "settings.json").write_text('{"model": "x"}\n')
    (repo / "login" / "claude1a" / "history.jsonl").write_text('{"transcript": 1}\n')
    (repo / "login" / "claude1a" / "untracked.json").write_text("{}\n")


def test_dirty_login_is_refused_without_worktree(hub):
    _dirty_login(hub)
    r = _release(hub, "--no-push")
    assert r.returncode != 0
    assert "--worktree" in r.stdout
    assert _git(hub, "tag", "--list") == "v3.3.0"


def test_worktree_release_with_dirty_login_no_push(hub):
    _dirty_login(hub)
    before = (hub / "login" / "claude1a" / "settings.json").read_text()
    r = _release(hub, "--worktree", "--no-push")
    assert r.returncode == 0, r.stdout + r.stderr

    # Tag sur un commit orphelin, même arbre que main avancé en fast-forward.
    assert _git(hub, "rev-list", "--count", "v3.3.1") == "1"
    assert _git(hub, "rev-parse", "v3.3.1^{tree}") == _git(hub, "rev-parse", "HEAD^{tree}")
    assert _git(hub, "log", "-1", "--format=%s") == "release: v3.3.1"
    assert "v3.3.1" in (hub / "CLAUDE.md").read_text()

    # login/ n'a été ni lu ni touché : le manifest décrit le contenu commité.
    assert (hub / "login" / "claude1a" / "settings.json").read_text() == before
    manifest = _git(hub, "show", "HEAD:patch/checksums.sha256")
    committed = subprocess.run(
        ["sha256sum"], input=_git(hub, "show", "HEAD:login/claude1a/settings.json") + "\n",
        capture_output=True, text=True, check=True).stdout.split()[0]
    assert f"{committed}  login/claude1a/settings.json" in manifest

    # Rien n'est poussé ; la commande est donnée, avec le SHA de l'orphelin.
    origin = hub.parent / "origin.git"
    assert _git(origin, "for-each-ref") == ""
    orphan = _git(hub, "rev-parse", "v3.3.1^{commit}")
    assert f"git push --force origin {orphan}:refs/heads/main" in r.stdout
    assert "git push --force origin v3.3.1" in r.stdout

    # Le worktree temporaire est retiré.
    assert _git(hub, "worktree", "list").count("\n") == 0


def test_worktree_refuses_uncommitted_change_outside_login(hub):
    """Un correctif non commité serait absent de la release sans alerte."""
    (hub / "README.md").write_text("# Multi-Agent System v3.3.0\nfix local\n")
    r = _release(hub, "--worktree", "--no-push")
    assert r.returncode != 0
    assert "hors login/" in r.stdout
    assert _git(hub, "tag", "--list") == "v3.3.0"


def test_push_sends_only_the_orphan(hub):
    r = _release(hub, "--worktree")
    assert r.returncode == 0, r.stdout + r.stderr
    origin = hub.parent / "origin.git"
    orphan = _git(hub, "rev-parse", "v3.3.1^{commit}")
    assert _git(origin, "rev-parse", "refs/heads/main") == orphan
    assert _git(origin, "rev-list", "--count", "refs/heads/main") == "1"
    assert _git(origin, "rev-parse", "v3.3.1^{commit}") == orphan


def test_unknown_argument_is_rejected(hub):
    r = _release(hub, "--nopush")
    assert r.returncode != 0
    assert _git(hub, "tag", "--list") == "v3.3.0"
