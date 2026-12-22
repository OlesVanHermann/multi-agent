"""web.sh : un build frontend en échec est visible et ne casse rien (v3.3.0).

Avant : « npm run build 2>/dev/null » cachait l'erreur, « Frontend built »
s'affichait quand même, et rebuild supprimait dist/ puis arrêtait le
dashboard avant de construire.

web.sh tourne ici sur une copie, avec de faux npm / lsof / pkill / python3
en tête de PATH : le dashboard réel de la machine n'est jamais touché.
"""
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

FAKE_NPM = """#!/bin/bash
# faux npm : « install » réussit ; « run build » suit $FAKE_NPM_BUILD.
echo "npm $*" >> "$FAKE_CALLS"
[ "$1" = "install" ] && exit 0
if [ "$FAKE_NPM_BUILD" = "fail" ]; then
    echo "error: Vite requires Node.js version 20.19+ or 22.12+" >&2
    exit 1
fi
out=dist
while [ $# -gt 0 ]; do
    [ "$1" = "--outDir" ] && out="$2"
    shift
done
mkdir -p "$out" && printf "<html>new</html>" > "$out/index.html"
"""

FAKE_NOOP = """#!/bin/bash
echo "$(basename "$0") $*" >> "$FAKE_CALLS"
exit {code}
"""


@pytest.fixture
def site(tmp_path):
    base = tmp_path / "site"
    (base / "scripts").mkdir(parents=True)
    (base / "setup").mkdir()
    (base / "web" / "frontend" / "src").mkdir(parents=True)
    (base / "web" / "backend").mkdir(parents=True)
    shutil.copy(ROOT / "scripts" / "web.sh", base / "scripts" / "web.sh")
    # web.sh lit secrets.cfg par le chargeur littéral (jamais `source`).
    shutil.copy(ROOT / "scripts" / "secrets.sh", base / "scripts" / "secrets.sh")
    (base / "setup" / "secrets.cfg").write_text("HEALTH_TOKEN=x\n")
    dist = base / "web" / "frontend" / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html>old</html>")

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    scripts = {"npm": FAKE_NPM,
               # lsof : rien n'écoute sur :8050 ; pkill : rien à tuer.
               "lsof": FAKE_NOOP.format(code=1),
               "pkill": FAKE_NOOP.format(code=1),
               "python3": FAKE_NOOP.format(code=0),
               "sleep": FAKE_NOOP.format(code=0)}
    for name, body in scripts.items():
        path = fake_bin / name
        path.write_text(body)
        path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return base, fake_bin


def _web(site, action, build):
    base, fake_bin = site
    calls = base.parent / "calls.log"
    env = dict(os.environ, PATH=f"{fake_bin}:{os.environ['PATH']}",
               FAKE_NPM_BUILD=build, FAKE_CALLS=str(calls))
    result = subprocess.run(["bash", str(base / "scripts" / "web.sh"), action],
                            capture_output=True, text=True, env=env, timeout=60)
    return result, (calls.read_text() if calls.exists() else "")


def _index(site):
    return (site[0] / "web" / "frontend" / "dist" / "index.html").read_text()


def test_rebuild_failure_is_loud_and_keeps_everything(site):
    result, calls = _web(site, "rebuild", "fail")
    assert result.returncode != 0
    out = result.stdout + result.stderr
    assert "FAILED" in out
    assert "Vite requires Node.js" in out          # l'erreur réelle est montrée
    assert "Frontend rebuilt" not in out
    assert _index(site) == "<html>old</html>"       # ancien build intact
    assert "pkill" not in calls                     # dashboard jamais arrêté
    log = site[0] / "logs" / "000" / "frontend-build.log"
    assert "Vite requires Node.js" in log.read_text()


def test_rebuild_success_swaps_dist_and_archives_old(site):
    result, calls = _web(site, "rebuild", "ok")
    assert result.returncode == 0, result.stdout + result.stderr
    assert _index(site) == "<html>new</html>"
    archived = list((site[0] / "removed").glob("*_frontend-dist/index.html"))
    assert len(archived) == 1 and archived[0].read_text() == "<html>old</html>"
    assert not (site[0] / "web" / "frontend" / "dist.build").exists()
    # Build d'abord, arrêt ensuite.
    assert calls.index("npm run build") < calls.index("pkill")


def test_start_shows_error_but_still_serves_previous_build(site):
    base, _ = site
    newer = base / "web" / "frontend" / "src" / "App.jsx"
    newer.write_text("// modifié après le build\n")
    old = base / "web" / "frontend" / "dist" / "index.html"
    os.utime(old, (1, 1))
    result, calls = _web(site, "start", "fail")
    out = result.stdout + result.stderr
    assert result.returncode == 0
    assert "FAILED" in out and "ancien build" in out
    assert "Frontend built" not in out
    assert _index(site) == "<html>old</html>"
    assert "python3 -m uvicorn" in calls            # le dashboard démarre quand même
