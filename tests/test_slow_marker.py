"""Suite rapide v3.3.0 : le marqueur « slow » désigne des fichiers réels."""
import re
from pathlib import Path

TESTS = Path(__file__).resolve().parent
CONFTEST = (TESTS / "conftest.py").read_text(encoding="utf-8")


def _slow_files():
    block = re.search(r"SLOW_TEST_FILES = frozenset\(\{(.*?)\}\)", CONFTEST, re.S)
    assert block, "SLOW_TEST_FILES introuvable dans tests/conftest.py"
    return re.findall(r'"([^"]+)"', block.group(1))


def test_slow_files_exist():
    names = _slow_files()
    assert names
    missing = [name for name in names if not (TESTS / name).is_file()]
    assert not missing, f"SLOW_TEST_FILES cite des fichiers absents : {missing}"


def test_slow_marker_is_applied(request):
    """Ce fichier-ci est dans la suite rapide ; le marqueur est déclaré."""
    assert request.node.get_closest_marker("slow") is None
    markers = "\n".join(request.config.getini("markers"))
    assert "slow:" in markers


def test_release_script_runs_the_full_suite():
    """La release ne doit jamais se contenter de la suite rapide."""
    source = (TESTS.parent / "patch" / "hub-release.sh").read_text(encoding="utf-8")
    assert "python3 -m pytest tests/ -v" in source
    assert "not slow" not in source
