"""Picker /model de Codex : chiffre du modèle (engine_codex_model_digit).

Incident ma2 2026-10-07 : codex-cli 0.160.1 affiche « 5. GPT-5.6-Sol » ;
la recherche sensible à la casse de « gpt-5.6-sol » échouait, le picker était
refermé et l'agent restait sur le modèle par défaut (GPT-6.1-Sol).

codex-cli 0.170.0 (relevé mx81, 2026-11-18) : « 3. GPT-6.1 Terra » (espace
dans le nom d'affichage) et 10 modèles dont 8 seulement à l'écran (« ↓ »).

Relevé mx9 (même jour, même version) : un chiffre choisit sa ligne même hors
de la fenêtre (« 2 » avec les lignes 3-10 affichées → GPT-6.2-Astra) ; flèches
puis Enter sur « › 10. GPT-5.6-Luna » ouvrent son écran d'effort.
engine_apply_model_effort fait donc défiler le picker pour voir une ligne
cachée et atteint les lignes ≥ 10 aux flèches (bout en bout plus bas, sur un
picker factice).

codex-cli 0.171.0 (relevé mx9, 2026-11-22 et 2026-11-23) : plus de numéro à
partir de la ligne 10 (« ›     GPT-5.6-Luna »). L'ancienne lecture ne voyait
plus le curseur sur cette ligne (Luna et, depuis GPT-5.6-Terra, GPT-6.2-Sol
« introuvables ») et tirait 5 de « GPT-5.6-Luna (current) » : un effort seul
choisissait GPT-6-Astra sans erreur. Le numéro se déduit de l'entrée
au-dessus ; le bout en bout tourne sur les deux affichages.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

BASE_DIR = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
ENGINES_SH = os.path.join(BASE_DIR, "scripts", "engines.sh")

# Relevé sur codex-cli 0.160.1 (session jetable codex1a, ma2).
PICKER_0_160_1 = """\
  Select Model and Effort
› 1. GPT-6.1-Sol (current)  Latest workhorse model for coding and everyday work.
  2. GPT-6-Astra            Frontier intelligence for the most demanding work.
  3. GPT-6-Sol              Previous generation workhorse model.
  4. GPT-6-Luna             Fast and affordable model for easier tasks.
  5. GPT-5.6-Sol            Older generation workhorse model.
  6. GPT-5.6-Terra          Older balanced model for straightforward work.
  7. GPT-5.6-Luna           Older fast and efficient model.
"""

# Relevé sur codex-cli 0.170.0 (Codex jetable codex1a, tmux isolé 110x2000,
# mx81, 2026-11-18) : picker à l'ouverture, sélection sur l'entrée courante.
PICKER_0_170_0 = """\
  Select Model and Effort


  1. GPT-6.2-Sol              Fast, go-to model for coding and everyday work.
  2. GPT-6.2-Astra            Our most capable model for complex coding and professional work.
› 3. GPT-6.1 Terra (current)  Efficient model that excels at visual understanding and computer use.
  4. GPT-6.1-Sol              Previous generation model for coding and everyday work.
  5. GPT-6-Astra              Previous generation model for complex coding and professional work.
  6. GPT-6-Sol                Legacy model for coding and everyday work.
  7. GPT-6-Luna               Fast and affordable model for easier tasks.
  8. GPT-5.6-Sol              Legacy model for coding and everyday work.
↓
  enter select · esc back
"""

# Même picker après 7 × flèche bas (sans valider) : la liste défile.
PICKER_0_170_0_SCROLLED = """\
  Select Model and Effort

↑
  3. GPT-6.1 Terra (current)  Efficient model that excels at visual understanding and computer use.
  4. GPT-6.1-Sol              Previous generation model for coding and everyday work.
  5. GPT-6-Astra              Previous generation model for complex coding and professional work.
  6. GPT-6-Sol                Legacy model for coding and everyday work.
  7. GPT-6-Luna               Fast and affordable model for easier tasks.
  8. GPT-5.6-Sol              Legacy model for coding and everyday work.
  9. GPT-5.6-Terra            Legacy balanced model for agentic coding.
› 10. GPT-5.6-Luna            Legacy fast model for simpler tasks.

  enter select · esc back
"""

# Relevés sur codex-cli 0.171.0 (Codex jetable, tmux isolé 110x54, mx9,
# 2026-11-23) : à l'ouverture (courant en ligne 1), puis 9 × flèche bas.
# À partir de la ligne 10, la colonne du numéro reste vide.
PICKER_0_171_0 = """\
  Select Model and Effort


› 1. GPT-6.2-Sol (current)  Fast, go-to model for coding and everyday work.
  2. GPT-6.2-Astra          Our most capable model for complex coding and professional work.
  3. GPT-6.1 Terra          Efficient model that excels at visual understanding and computer use.
  4. GPT-6.1-Sol            Previous generation model for coding and everyday work.
  5. GPT-6-Astra            Previous generation model for complex coding and professional work.
  6. GPT-6-Sol              Legacy model for coding and everyday work.
  7. GPT-6-Luna             Fast and affordable model for easier tasks.
  8. GPT-5.6-Sol            Legacy model for coding and everyday work.
↓
  enter select · esc back
"""

PICKER_0_171_0_ROW_10 = """\
  Select Model and Effort

↑
  3. GPT-6.1 Terra          Efficient model that excels at visual understanding and computer use.
  4. GPT-6.1-Sol            Previous generation model for coding and everyday work.
  5. GPT-6-Astra            Previous generation model for complex coding and professional work.
  6. GPT-6-Sol              Legacy model for coding and everyday work.
  7. GPT-6-Luna             Fast and affordable model for easier tasks.
  8. GPT-5.6-Sol            Legacy model for coding and everyday work.
  9. GPT-5.6-Terra          Legacy balanced model for agentic coding.
›     GPT-5.6-Luna          Legacy fast model for simpler tasks.

  enter select · esc back
"""

# GPT-5.6-Luna courante : picker à l'ouverture, puis 1 × flèche haut.
PICKER_0_171_0_LUNA_CURRENT = """\
  Select Model and Effort

↑
  3. GPT-6.1 Terra            Efficient model that excels at visual understanding and computer use.
  4. GPT-6.1-Sol              Previous generation model for coding and everyday work.
  5. GPT-6-Astra              Previous generation model for complex coding and professional work.
  6. GPT-6-Sol                Legacy model for coding and everyday work.
  7. GPT-6-Luna               Fast and affordable model for easier tasks.
  8. GPT-5.6-Sol              Legacy model for coding and everyday work.
  9. GPT-5.6-Terra            Legacy balanced model for agentic coding.
›     GPT-5.6-Luna (current)  Legacy fast model for simpler tasks.

  enter select · esc back
"""

PICKER_0_171_0_LUNA_CURRENT_UP = """\
  Select Model and Effort

↑
  3. GPT-6.1 Terra            Efficient model that excels at visual understanding and computer use.
  4. GPT-6.1-Sol              Previous generation model for coding and everyday work.
  5. GPT-6-Astra              Previous generation model for complex coding and professional work.
  6. GPT-6-Sol                Legacy model for coding and everyday work.
  7. GPT-6-Luna               Fast and affordable model for easier tasks.
  8. GPT-5.6-Sol              Legacy model for coding and everyday work.
› 9. GPT-5.6-Terra            Legacy balanced model for agentic coding.
      GPT-5.6-Luna (current)  Legacy fast model for simpler tasks.

  enter select · esc back
"""


# Relevé sur codex-cli 0.177.4 (Codex jetable codex1a, tmux isolé 110x54, mx9,
# 2026-12-12) : picker à l'ouverture. GPT-6.3-Astra y apparaît ; il est ABSENT
# du picker de codex-cli 0.172.0 (même machine, même jour), dont la ligne 1
# est GPT-6.2-Sol.
PICKER_0_177_4 = """\
  Select Model and Effort


› 1. GPT-6.3-Astra (current)  Our most capable and intuitive model.
  2. GPT-6.2-Sol              Fast, go-to model for coding and everyday work.
  3. GPT-6.2-Astra            Previous generation model for complex coding and professional work.
  4. GPT-6.1 Terra            Efficient model that excels at visual understanding and computer use.
  5. GPT-6.1-Sol              Previous generation model for coding and everyday work.
  6. GPT-6-Astra              Previous generation model for complex coding and professional work.
  7. GPT-6-Sol                Legacy model for coding and everyday work.
  8. GPT-6-Luna               Fast and affordable model for easier tasks.
↓
  enter select · esc back
"""

# Modèles livrés qui n'existent pas dans les pickers relevés avant 0.177.4.
NEEDS_CODEX_0_177_4 = {"gpt-6.3-astra"}


def _digit(pane, model):
    r = subprocess.run(
        ["bash", "-c", 'source "$1"; engine_codex_model_digit "$2" "$3"',
         "_", ENGINES_SH, pane, model],
        capture_output=True, text=True, timeout=10)
    return r.stdout if r.returncode == 0 else None


def test_model_digit_is_case_insensitive():
    expected = {"gpt-5.6-sol": "5", "gpt-6-astra": "2", "gpt-6-sol": "3",
                "gpt-5.6-luna": "7", "gpt-6.1-sol": "1"}
    for model, digit in expected.items():
        assert _digit(PICKER_0_160_1, model) == digit, model


def test_codex_170_every_visible_model_has_its_own_digit():
    expected = {"gpt-6.2-sol": "1", "gpt-6.2-astra": "2", "gpt-6.1-terra": "3",
                "gpt-6.1-sol": "4", "gpt-6-astra": "5", "gpt-6-sol": "6",
                "gpt-6-luna": "7", "gpt-5.6-sol": "8"}
    for model, digit in expected.items():
        assert _digit(PICKER_0_170_0, model) == digit, model


def test_codex_170_display_name_with_a_space():
    """gpt-6.1-terra s'affiche « GPT-6.1 Terra » : trouvé malgré l'espace,
    sans qu'un identifiant partiel (gpt-6.1) ne le prenne pour lui."""
    assert _digit(PICKER_0_170_0, "gpt-6.1-terra") == "3"
    for partial in ("gpt-6.1", "gpt-6", "gpt-6.2", "gpt-6.1 terra", ""):
        assert _digit(PICKER_0_170_0, partial) is None, partial


def test_models_off_screen_or_from_position_10_are_not_found():
    """10 modèles, 8 à l'écran : 9 et 10 n'ont pas de chiffre à l'ouverture.
    Une position ≥ 10 n'est jamais rendue comme chiffre : « 10 » serait tapé
    1 puis 0 et choisirait le modèle 1 (engine_apply_model_effort fait
    défiler le picker et passe aux flèches, voir plus bas)."""
    assert _digit(PICKER_0_170_0, "gpt-5.6-terra") is None
    assert _digit(PICKER_0_170_0, "gpt-5.6-luna") is None
    assert _digit(PICKER_0_170_0_SCROLLED, "gpt-5.6-terra") == "9"
    assert _digit(PICKER_0_170_0_SCROLLED, "gpt-5.6-luna") is None
    assert _digit(PICKER_0_170_0_SCROLLED, "gpt-6.2-sol") is None   # défilé hors écran


def _sh(snippet, *args, env=None, timeout=10):
    return subprocess.run(["bash", "-c", f'source "{ENGINES_SH}"\n{snippet}', "_", *args],
                          capture_output=True, text=True, timeout=timeout, env=env)


def _out(snippet, *args):
    r = _sh(snippet, *args)
    return r.stdout if r.returncode == 0 else None


def test_rows_10_and_more_are_read_but_never_typed():
    """La ligne 10 se lit (engine_codex_model_row) mais ne se tape pas."""
    row = 'engine_codex_model_row "$1" "$2"'
    assert _out(row, PICKER_0_170_0_SCROLLED, "gpt-5.6-luna") == "10"
    assert _out(row, PICKER_0_170_0_SCROLLED, "gpt-5.6-terra") == "9"
    assert _out(row, PICKER_0_170_0, "gpt-6.1-terra") == "3"
    assert _out(row, PICKER_0_170_0, "gpt-5.6-luna") is None
    assert _out('engine_codex_model_digit "$1" "$2"', PICKER_0_170_0_SCROLLED,
                "gpt-5.6-luna") is None


def test_current_row_and_cursor():
    assert _out('engine_codex_current_row "$1"', PICKER_0_170_0) == "3"
    assert _out('engine_codex_current_row "$1"', PICKER_0_160_1) == "1"
    assert _out('engine_codex_picker_cursor "$1"', PICKER_0_170_0) == "3"
    assert _out('engine_codex_picker_cursor "$1"', PICKER_0_170_0_SCROLLED) == "10"
    assert _out('engine_codex_picker_cursor "$1"', "› Ask Codex to do anything\n") is None


def test_picker_view_drops_the_transcript_above():
    pane = ("› 1. Fais le point sur GPT-6-Astra\n"
            "  2. GPT-6-Astra  pour les tâches lourdes\n" + PICKER_0_170_0)
    view = _out('_engine_codex_picker_view "$1"', pane)
    assert view.startswith("  Select Model and Effort")
    assert _out('engine_codex_model_row "$1" "$2"', view, "gpt-6-astra") == "5"
    assert _out('engine_codex_picker_cursor "$1"', view) == "3"
    # Sans le titre, rien n'est retiré.
    assert _out('_engine_codex_picker_view "$1"', "  1. a\n  2. b\n").rstrip("\n") == "  1. a\n  2. b"


def test_every_distributed_gpt_model_is_in_the_captured_picker():
    """Un .model GPT livré par l'upgrade doit correspondre à une ligne du
    picker relevé : un identifiant absent de codex ne serait jamais appliqué.
    La liste vient de upgrade.sh (pas du répertoire : une machine peut avoir
    ses propres .model)."""
    sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
    from test_upgrade_manifest_sync import UPGRADE, bash_array
    shipped = [name for name in bash_array(UPGRADE, "PROMPTS_FRAMEWORK_FILES")
               if name.startswith("gpt-") and name.endswith(".model")]
    # 2 depuis le 2026-12-06 (décision opérateur : catalogue réduit à
    # gpt-6-2-sol et gpt-6-2-astra) ; 10 avant. 3 depuis le 2026-12-12
    # (gpt-6-3-astra ajouté). Compte exact à dessein.
    assert len(shipped) == 3, shipped
    row = 'engine_codex_model_row "$1" "$2"'
    for name in shipped:
        model = (Path(BASE_DIR) / "prompts" / name).read_text().strip()
        assert _out(row, PICKER_0_177_4, model), (
            f"{name} ({model}) absent du picker codex-cli 0.177.4")
        if model in NEEDS_CODEX_0_177_4:
            # Exige un codex récent : « introuvable » (jamais deviné) avant.
            assert _out(row, PICKER_0_170_0, model) is None
            assert _out(row, PICKER_0_171_0, model) is None
            continue
        assert _out(row, PICKER_0_170_0, model) or _out(row, PICKER_0_170_0_SCROLLED, model), (
            f"{name} ({model}) absent du picker codex-cli 0.170.0")
        assert _out(row, PICKER_0_171_0, model) or _out(row, PICKER_0_171_0_ROW_10, model), (
            f"{name} ({model}) absent du picker codex-cli 0.171.0")


# ── codex-cli 0.171.0 : plus de numéro à partir de la ligne 10 ─────────────
def test_codex_171_row_10_without_number_is_read_from_the_row_above():
    row = 'engine_codex_model_row "$1" "$2"'
    assert _out('engine_codex_picker_cursor "$1"', PICKER_0_171_0_ROW_10) == "10"
    assert _out(row, PICKER_0_171_0_ROW_10, "gpt-5.6-luna") == "10"
    assert _out(row, PICKER_0_171_0_ROW_10, "gpt-5.6-terra") == "9"
    assert _out(row, PICKER_0_171_0_ROW_10, "gpt-6-astra") == "5"
    assert _out(row, PICKER_0_171_0_ROW_10, "gpt-6.2-sol") is None   # défilé hors écran
    assert _digit(PICKER_0_171_0_ROW_10, "gpt-5.6-luna") is None     # jamais tapée
    assert _out('engine_codex_picker_cursor "$1"', PICKER_0_171_0) == "1"
    assert _out('engine_codex_current_row "$1"', PICKER_0_171_0) == "1"
    assert _out(row, PICKER_0_171_0, "gpt-5.6-luna") is None


def test_codex_171_current_model_on_row_10_is_never_read_in_its_name():
    """« GPT-5.6-Luna (current) » sans numéro : l'ancienne lecture tirait 5
    de « 5.6 » et un changement d'effort seul choisissait GPT-6-Astra."""
    for view, cursor in ((PICKER_0_171_0_LUNA_CURRENT, "10"),
                         (PICKER_0_171_0_LUNA_CURRENT_UP, "9")):
        assert _out('engine_codex_current_row "$1"', view) == "10"
        assert _out('engine_codex_picker_cursor "$1"', view) == cursor
        assert _out('engine_codex_model_row "$1" "$2"', view, "gpt-5.6-luna") == "10"


def test_cursor_on_checks_the_name_of_the_highlighted_entry():
    on = '_engine_codex_cursor_on "$1" "$2"'
    assert _sh(on, PICKER_0_171_0_ROW_10, "gpt-5.6-luna").returncode == 0
    assert _sh(on, PICKER_0_171_0_ROW_10, "gpt-5.6-terra").returncode == 1
    assert _sh(on, PICKER_0_171_0_LUNA_CURRENT, "").returncode == 0       # « (current) »
    assert _sh(on, PICKER_0_171_0_LUNA_CURRENT_UP, "").returncode == 1
    assert _sh(on, PICKER_0_171_0_LUNA_CURRENT_UP, "gpt-5.6-terra").returncode == 0
    assert _sh(on, PICKER_0_170_0_SCROLLED, "gpt-5.6-luna").returncode == 0


def test_row_without_number_and_nothing_above_is_unknown():
    """Sans entrée numérotée juste au-dessus, la position ne se devine pas :
    le modèle est « introuvable » (picker refermé), jamais choisi au hasard."""
    view = ("  Select Model and Effort\n↑\n"
            "›     GPT-7-Sol             Some model.\n"
            "      GPT-7-Luna            Some model.\n"
            "  enter select · esc back\n")
    assert _out('engine_codex_picker_cursor "$1"', view) is None
    assert _out('engine_codex_model_row "$1" "$2"', view, "gpt-7-luna") is None
    assert _sh('_engine_codex_cursor_on "$1" "$2"', view, "gpt-7-sol").returncode == 1


def test_entries_only_between_the_title_and_the_hint():
    """Le transcript au-dessus du titre et ce qui suit l'aide ne sont pas des
    entrées, même avec l'indentation d'une entrée sans numéro."""
    pane = ("› 1. Fais le point\n      GPT-6-Astra  plus haut\n"
            + PICKER_0_171_0_ROW_10 + "      GPT-6.2-Sol  après l'aide\n")
    entries = _out('_engine_codex_picker_entries "$1"', pane).splitlines()
    assert [e.split(" ", 2)[:2] for e in entries] == [
        [str(n), "1" if n == 10 else "0"] for n in range(3, 11)]
    assert entries[-1].split(" ", 2)[2].startswith("GPT-5.6-Luna ")
    assert _out('engine_codex_model_row "$1" "$2"', pane, "gpt-6.2-sol") is None


@pytest.mark.parametrize("env", [
    {}, {"LC_ALL": "C"}, {"LC_ALL": "C.UTF-8"}, "mawk", "mawk-C"])
def test_picker_reading_is_the_same_with_any_awk_and_locale(env, tmp_path):
    """« › » fait 3 octets : la lecture ne dépend ni de la locale ni de l'awk
    (mawk est l'awk par défaut d'Ubuntu ; gawk sur d'autres machines)."""
    run_env = dict(os.environ)
    if isinstance(env, str):
        mawk = shutil.which("mawk")
        if not mawk:
            pytest.skip("mawk absent")
        (tmp_path / "awk").symlink_to(mawk)
        run_env["PATH"] = f"{tmp_path}:{run_env['PATH']}"
        if env == "mawk-C":
            run_env["LC_ALL"] = "C"
    else:
        run_env.update(env)
    checks = [
        ('engine_codex_picker_cursor "$1"', PICKER_0_171_0_ROW_10, "10"),
        ('engine_codex_current_row "$1"', PICKER_0_171_0_LUNA_CURRENT, "10"),
        ('engine_codex_picker_cursor "$1"', PICKER_0_171_0_LUNA_CURRENT_UP, "9"),
        ('engine_codex_picker_cursor "$1"', PICKER_0_170_0_SCROLLED, "10"),
        ('engine_codex_current_row "$1"', PICKER_0_170_0, "3"),
    ]
    for snippet, view, expected in checks:
        r = _sh(snippet, view, env=run_env)
        assert (r.returncode, r.stdout) == (0, expected), (snippet, r.stderr)
    r = _sh('engine_codex_model_row "$1" "$2"', PICKER_0_171_0_ROW_10, "gpt-5.6-luna", env=run_env)
    assert (r.returncode, r.stdout) == (0, "10"), r.stderr


# ── Bout en bout : engine_apply_model_effort face à un picker factice ──────
# Le factice reproduit ce qui a été relevé sur 0.170.0 : fenêtre de 8 lignes
# qui suit le curseur, curseur initial sur le modèle courant, chiffre absolu
# et immédiat (« 1 » n'attend pas de second chiffre), Enter sur la ligne
# surlignée. FAKE_WRAP=1 : la liste boucle aux bords comme le vrai picker
# (relevé mx9 : Down sur la ligne 10 → ligne 1) ; FAKE_WRAP=0 couvre une
# version qui ne bouclerait pas. FAKE_NUMBERED=9 : affichage de 0.171.0, plus
# de numéro à partir de la ligne 10 (« ›     GPT-5.6-Luna »).
FAKE_PICKER = r'''
import os, select, sys, tty

MODELS = [('gpt-6.2-sol', 'GPT-6.2-Sol'), ('gpt-6.2-astra', 'GPT-6.2-Astra'),
          ('gpt-6.1-terra', 'GPT-6.1 Terra'), ('gpt-6.1-sol', 'GPT-6.1-Sol'),
          ('gpt-6-astra', 'GPT-6-Astra'), ('gpt-6-sol', 'GPT-6-Sol'),
          ('gpt-6-luna', 'GPT-6-Luna'), ('gpt-5.6-sol', 'GPT-5.6-Sol'),
          ('gpt-5.6-terra', 'GPT-5.6-Terra'), ('gpt-5.6-luna', 'GPT-5.6-Luna')]
# FAKE_63=1 : picker de codex-cli 0.177.4, GPT-6.3-Astra en ligne 1. Son
# écran d'effort a « 5. Persistent » et More reasoning… en 6.
if os.environ.get('FAKE_63') == '1':
    MODELS.insert(0, ('gpt-6.3-astra', 'GPT-6.3-Astra'))
WINDOW = 8
LEVELS = {'1': 'low', '2': 'medium', '3': 'high', '4': 'xhigh'}
WRAP = os.environ.get('FAKE_WRAP') == '1'
NUMBERED = int(os.environ.get('FAKE_NUMBERED', '0')) or len(MODELS)
# Transcript d'un agent en marche, resté affiché au-dessus du picker.
HISTORY = (['› 1. Fais le point sur GPT-6-Astra',
            '  2. GPT-6-Astra  pour les tâches lourdes', '']
           if os.environ.get('FAKE_HISTORY') == '1' else [])
current = int(os.environ.get('FAKE_CURRENT', '0'))
effort = 'default'
log = open(os.environ['FAKE_LOG'], 'a', buffering=1)


def screen(lines):
    sys.stdout.write('\x1b[2J\x1b[H' + '\n'.join(HISTORY + lines) + '\n')
    sys.stdout.flush()


def idle(note=None):
    screen(([note] if note else []) + ['› Ask Codex to do anything',
                                      '  %s %s · ~/b' % (MODELS[current][1], effort)])


def picker():
    lines = ['  Select Model and Effort']
    if top > 0:
        lines.append('↑')
    for i in range(top, min(top + WINDOW, len(MODELS))):
        mark = '› ' if i == cursor else '  '
        name = MODELS[i][1] + (' (current)' if i == current else '')
        if i < NUMBERED:
            lines.append('%s%d. %-26s description' % (mark, i + 1, name))
        else:
            lines.append('%s    %-26s description' % (mark, name))
    if top + WINDOW < len(MODELS):
        lines.append('↓')
    lines.append('  enter select · esc back')
    screen(lines)


def persistent():
    return MODELS[chosen][0] == 'gpt-6.3-astra'


def effort_screen():
    rows = ['› 1. Low', '  2. Medium', '  3. High', '  4. Extra high']
    if persistent():
        rows += ['  5. Persistent        Keep working on long-running tasks',
                 '  6. More reasoning…   Max and Ultra consume usage limits faster']
    else:
        rows += ['  5. More reasoning…']
    screen(['  Select Reasoning Level for ' + MODELS[chosen][1]] + rows)


def key():
    ch = os.read(0, 1)
    if ch == b'\x1b':
        if select.select([0], [], [], 0.05)[0]:
            seq = os.read(0, 2)
            return {b'[A': 'UP', b'[B': 'DOWN', b'OA': 'UP', b'OB': 'DOWN'}.get(seq, 'ESC')
        return 'ESC'
    return ch.decode(errors='replace')


def apply(level):
    global current, effort, state
    current, effort, state = chosen, level, 'idle'
    log.write('APPLIED %s %s\n' % (MODELS[chosen][0], level))
    idle('• Model changed to %s %s' % (MODELS[chosen][0], level))


tty.setcbreak(sys.stdin)
state, line, cursor, top, chosen = 'idle', '', 0, 0, 0
idle()
while True:
    k = key()
    log.write('KEY %s %s\n' % (state, k.replace('\n', 'ENTER').replace('\r', 'ENTER')))
    if state == 'idle':
        if k == '\x15':
            line = ''
        elif k in ('\r', '\n'):
            if line == '/model':
                state, cursor = 'model', current
                top = max(0, cursor - WINDOW + 1)
                picker()
            line = ''
        elif k.isprintable():
            line += k
    elif state == 'model':
        if k == 'ESC':
            state = 'idle'
            idle()
        elif k in ('DOWN', 'UP'):
            step = 1 if k == 'DOWN' else -1
            if WRAP:
                cursor = (cursor + step) % len(MODELS)
            else:
                cursor = min(len(MODELS) - 1, max(0, cursor + step))
            top = min(top, cursor)
            top = max(top, cursor - WINDOW + 1)
            picker()
        elif k.isdigit() and k != '0' and int(k) <= len(MODELS):
            chosen, state = int(k) - 1, 'effort'
            effort_screen()
        elif k in ('\r', '\n'):
            chosen, state = cursor, 'effort'
            effort_screen()
    elif state == 'effort':
        if k == 'ESC':
            state = 'model'
            picker()
        elif k in LEVELS:
            apply(LEVELS[k])
        elif k == '5' and persistent():
            apply('persistent')
        elif k == ('6' if persistent() else '5'):
            state = 'advanced'
            screen(['  Advanced Reasoning', '› 1. Max', '  2. Ultra'])
    elif state == 'advanced':
        if k in ('\r', '\n'):
            apply('max')
'''


@pytest.fixture
def picker_env():
    root = Path(tempfile.mkdtemp(prefix="mp", dir="/tmp"))   # chemin court : socket tmux
    (root / "fake_picker.py").write_text(FAKE_PICKER)
    tmuxdir = root / "t"
    tmuxdir.mkdir()
    env = {k: v for k, v in os.environ.items() if k != "TMUX"}
    env["TMUX_TMPDIR"] = str(tmuxdir)
    subprocess.run(["tmux", "new-session", "-d", "-s", "ma-test-keep"], env=env, check=True)
    subprocess.run(["tmux", "set-option", "-g", "default-command", "bash --norc --noprofile"],
                   env=env, check=True)
    yield root, env
    subprocess.run(["tmux", "kill-server"], env=env, capture_output=True)
    shutil.rmtree(root, ignore_errors=True)


def _pane(env, session):
    return subprocess.run(["tmux", "capture-pane", "-t", f"{session}:0", "-p"],
                          env=env, capture_output=True, text=True).stdout


def _start_picker(root, env, current, wrap, history=0, numbered=0, with_63=0):
    session = "agent-399"
    log = root / "picker.log"
    subprocess.run(["tmux", "new-session", "-d", "-s", session, "-x", "110", "-y", "40"],
                   env=env, check=True)
    subprocess.run(["tmux", "send-keys", "-t", session,
                    f"FAKE_CURRENT={current} FAKE_WRAP={wrap} FAKE_HISTORY={history} "
                    f"FAKE_NUMBERED={numbered} FAKE_63={with_63} "
                    f"FAKE_LOG={log} {sys.executable} {root}/fake_picker.py", "Enter"],
                   env=env, check=True)
    deadline = time.time() + 10
    while time.time() < deadline and "Ask Codex" not in _pane(env, session):
        time.sleep(0.1)
    assert "Ask Codex" in _pane(env, session), _pane(env, session)
    return session, log


def _model_keys(log):
    """Touches reçues pendant que la liste des modèles était ouverte."""
    return [line.split(" ", 2)[2] for line in log.read_text().splitlines()
            if line.startswith("KEY model ")]


# Les deux affichages relevés : numéro sur toutes les lignes (≤ 0.170.0), ou
# plus de numéro à partir de la ligne 10 (0.171.0).
RENDERINGS = pytest.mark.parametrize("numbered", [0, 9], ids=["codex-0.170.0", "codex-0.171.0"])


@RENDERINGS
@pytest.mark.parametrize("model,effort,current,wrap,history,applied", [
    # espace dans le nom d'affichage, ligne visible : chiffre 3
    ("gpt-6.1-terra", "H", 0, 0, 0, "gpt-6.1-terra high"),
    # ligne 9 cachée sous la fenêtre : on descend pour la voir, puis chiffre 9
    ("gpt-5.6-terra", "X", 0, 0, 0, "gpt-5.6-terra xhigh"),
    # ligne 10 : flèches jusqu'à elle puis Enter, jamais « 1 » + « 0 »
    ("gpt-5.6-luna", "MAX", 0, 0, 0, "gpt-5.6-luna max"),
    ("gpt-5.6-luna", "L", 0, 1, 0, "gpt-5.6-luna low"),
    # courant en ligne 10, cible cachée AU-DESSUS de la fenêtre
    ("gpt-6.2-sol", "M", 9, 0, 0, "gpt-6.2-sol medium"),
    ("gpt-6.2-sol", "M", 9, 1, 0, "gpt-6.2-sol medium"),
    # courant en ligne 10, cible visible juste au-dessus : chiffre 9
    ("gpt-5.6-terra", "M", 9, 1, 0, "gpt-5.6-terra medium"),
    # courant en ligne 9 : on passe par la ligne 10 pour revoir la ligne 1
    # (échec sur 0.171.0 avant ce correctif : curseur illisible en ligne 10)
    ("gpt-6.2-sol", "L", 8, 1, 0, "gpt-6.2-sol low"),
    ("gpt-6.2-sol", "L", 8, 0, 0, "gpt-6.2-sol low"),
    # modèle vide = garder le courant, ici en ligne 10 (sur 0.171.0, avant ce
    # correctif : « 5 » tapé, GPT-6-Astra choisi sans erreur)
    ("", "H", 9, 0, 0, "gpt-5.6-luna high"),
    # transcript au-dessus du picker : « 2. GPT-6-Astra  … » et « › 1. … »
    # ne sont pas des lignes du picker (GPT-6-Astra est en ligne 5)
    ("gpt-6-astra", "H", 0, 1, 1, "gpt-6-astra high"),
    ("gpt-5.6-luna", "M", 0, 1, 1, "gpt-5.6-luna medium"),
])
def test_apply_reaches_every_row(picker_env, model, effort, current, wrap, history, applied,
                                 numbered):
    root, env = picker_env
    session, log = _start_picker(root, env, current, wrap, history, numbered)
    r = _sh('engine_apply_model_effort "$1" codex "$2" "$3"', session, model, effort,
            env=env, timeout=90)
    assert r.returncode == 0, r.stderr + log.read_text()
    assert [line for line in log.read_text().splitlines() if line.startswith("APPLIED ")] == [
        f"APPLIED {applied}"], log.read_text()
    if applied.startswith("gpt-5.6-luna"):
        # ligne 10 : aucun chiffre tapé dans la liste des modèles
        keys = _model_keys(log)
        assert not [k for k in keys if k.isdigit()], keys
        assert keys[-1] == "ENTER", keys


@pytest.mark.parametrize("model,effort,current,applied", [
    # GPT-6.3-Astra : « 5 » est Persistent — MAX passe par la ligne 6.
    ("gpt-6.3-astra", "MAX", 1, "gpt-6.3-astra max"),
    ("gpt-6.3-astra", "X", 1, "gpt-6.3-astra xhigh"),
    ("gpt-6.3-astra", "H", 0, "gpt-6.3-astra high"),
    # effort seul sur le modèle courant
    ("", "MAX", 0, "gpt-6.3-astra max"),
    # même picker, modèle sans Persistent : More reasoning… reste en 5
    ("gpt-6.2-astra", "MAX", 0, "gpt-6.2-astra max"),
])
def test_max_never_lands_on_persistent(picker_env, model, effort, current, applied):
    """codex-cli 0.177.4 (relevé mx9, 2026-12-12) : avec le chiffre fixe 5,
    MAX sur GPT-6.3-Astra appliquait « persistent »."""
    root, env = picker_env
    session, log = _start_picker(root, env, current, 1, numbered=9, with_63=1)
    r = _sh('engine_apply_model_effort "$1" codex "$2" "$3"', session, model, effort,
            env=env, timeout=90)
    assert r.returncode == 0, r.stderr + log.read_text()
    assert [line for line in log.read_text().splitlines() if line.startswith("APPLIED ")] == [
        f"APPLIED {applied}"], log.read_text()


def test_missing_effort_label_types_nothing(picker_env):
    """Libellé du niveau absent de l'écran : aucun chiffre tapé, écrans
    refermés, modèle et niveau inchangés."""
    root, env = picker_env
    fake = root / "fake_picker.py"
    fake.write_text(fake.read_text().replace("'  4. Extra high'", "'  4. Deeper'"))
    session, log = _start_picker(root, env, 0, 1)
    r = _sh('engine_apply_model_effort "$1" codex "$2" X', session, "gpt-6.2-astra",
            env=env, timeout=90)
    assert r.returncode == 1 and "introuvable dans l'écran d'effort" in r.stderr, r.stderr
    deadline = time.time() + 5
    while time.time() < deadline and "Ask Codex" not in _pane(env, session):
        time.sleep(0.1)
    assert "Ask Codex" in _pane(env, session), _pane(env, session)
    text = log.read_text()
    assert "APPLIED" not in text
    assert not [l for l in text.splitlines() if l.startswith("KEY effort ") and l[-1].isdigit()], text


@RENDERINGS
def test_unknown_model_closes_the_picker(picker_env, numbered):
    root, env = picker_env
    session, log = _start_picker(root, env, 0, 0, numbered=numbered)
    r = _sh('engine_apply_model_effort "$1" codex "$2" H', session, "gpt-9-nope",
            env=env, timeout=90)
    assert r.returncode == 1 and "introuvable" in r.stderr, r.stderr
    # Échap est envoyé juste avant le retour : laisser le factice le lire.
    deadline = time.time() + 5
    while time.time() < deadline and _model_keys(log)[-1] != "ESC":
        time.sleep(0.1)
    assert _model_keys(log)[-1] == "ESC", _model_keys(log)
    assert "APPLIED" not in log.read_text()
    assert "Ask Codex" in _pane(env, session)
