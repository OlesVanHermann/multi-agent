"""Historique des prompts U/A (décision opérateur, 2026-11-26).

Format du fichier <id>.history, filtre user/agent/both, 100 derniers messages.
"""

import asyncio
import sys
from pathlib import Path

import pytest

BASE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE_DIR / "scripts" / "agent-bridge"))

import prompt_history as ph  # noqa: E402


# ── Format validé par l'opérateur ────────────────────────────────────────

def test_user_block_matches_validated_example():
    block = ph.format_entry(
        "U", "relis les consignes de 325-125\npuis dis-moi ce qui manque pour le lot 382",
        ts="2026-11-26 09:02:11")
    assert block == (
        "U- 2026-11-26 09:02:11\n"
        "U: relis les consignes de 325-125\n"
        "U: puis dis-moi ce qui manque pour le lot 382\n"
        "U-\n")


def test_agent_block_carries_sender():
    block = ph.format_entry(
        "A", "Lot 382 republié à 09:04.\ngood 10 884, eval 1 814\nAucune action demandée.",
        sender="325-125", ts="2026-11-26 09:05:47")
    assert block == (
        "A- 2026-11-26 09:05:47 de 325-125\n"
        "A: Lot 382 republié à 09:04.\n"
        "A: good 10 884, eval 1 814\n"
        "A: Aucune action demandée.\n"
        "A-\n")


def test_single_line_keeps_frame_and_blank_line_is_bare_prefix():
    assert ph.format_entry("U", "go", ts="2026-11-26 09:00:00") == (
        "U- 2026-11-26 09:00:00\nU: go\nU-\n")
    assert ph.format_entry("U", "a\n\nb", ts="2026-11-26 09:00:00") == (
        "U- 2026-11-26 09:00:00\nU: a\nU:\nU: b\nU-\n")


def test_sender_cannot_break_the_header():
    block = ph.format_entry("A", "x", sender="325\nU- 2026-01-01 00:00:00",
                            ts="2026-11-26 09:00:00")
    head = block.split("\n")[0]
    assert head.startswith("A- 2026-11-26 09:00:00 de 325_U-_2026")
    assert len(ph.parse(block)) == 1


# ── Écriture + relecture ─────────────────────────────────────────────────

def test_append_then_parse_roundtrip(tmp_path):
    path = tmp_path / "300-300.history"
    text = "ligne 1\n\n  indentée\nU- 2026-01-01 00:00:00\nfin même ligne"
    ph.append_entry(path, "U", text)
    ph.append_entry(path, "A", "réponse", sender="100")
    entries = ph.parse(path.read_text())
    assert [e["kind"] for e in entries] == ["U", "A"]
    assert entries[0]["lines"] == [
        "ligne 1", "", "  indentée", "U- 2026-01-01 00:00:00",
        "fin même ligne"]
    assert entries[1]["sender"] == "100"
    assert entries[1]["lines"] == ["réponse"]


def test_legacy_lines_and_continuations_are_one_message(tmp_path):
    text = (
        "2026-11-12 07:36:49 | deviens agent /x/348-348.md\n"
        "2026-11-12 07:37:03 | Dernière ligne de ton historique : \"…\"\n"
        "Continue.\n"
        "U- 2026-11-26 09:02:11\nU: nouveau\nU-\n"
        "2026-11-14 10:00 | ancien format sans secondes\n")
    entries = ph.parse(text)
    assert [e["kind"] for e in entries] == ["", "", "U", ""]
    assert entries[1]["lines"] == ["Dernière ligne de ton historique : \"…\"", "Continue."]
    assert entries[3]["ts"] == "2026-11-14 10:00"


def test_unclosed_block_is_kept_and_next_block_still_parsed():
    text = "A- 2026-11-26 09:00:00 de 100\nA: coupé\nU- 2026-11-26 09:01:00\nU: ok\nU-\n"
    entries = ph.parse(text)
    assert [(e["kind"], e["lines"]) for e in entries] == [
        ("A", ["coupé"]), ("U", ["ok"])]


# ── Filtre user / agent / both, 100 derniers messages ────────────────────

def _mixed_file(path, n_user, n_agent):
    with open(path, "w") as fh:
        fh.write("2026-11-01 08:00:00 | ancienne ligne\n")
    for i in range(max(n_user, n_agent)):
        if i < n_user:
            ph.append_entry(path, "U", f"user {i}\nsuite {i}")
        if i < n_agent:
            ph.append_entry(path, "A", f"agent {i}", sender="100")


def test_views_filter_and_cap_at_100_messages(tmp_path):
    path = tmp_path / "h.history"
    _mixed_file(path, 150, 120)
    user = ph.read_tail(path, "user")
    agent = ph.read_tail(path, "agent")
    both = ph.read_tail(path, "both")
    assert len(user) == len(agent) == len(both) == 100
    assert {e["kind"] for e in user} == {"U"}
    assert {e["kind"] for e in agent} == {"A"}
    assert user[-1]["lines"] == ["user 149", "suite 149"]   # 2 lignes = 1 message
    assert agent[0]["lines"] == ["agent 20"]


def test_legacy_lines_only_in_both(tmp_path):
    path = tmp_path / "h.history"
    _mixed_file(path, 2, 1)
    assert [e["kind"] for e in ph.read_tail(path, "both")] == ["", "U", "A", "U"]
    assert all(e["kind"] == "U" for e in ph.read_tail(path, "user"))


def test_tail_reading_across_small_windows(tmp_path, monkeypatch):
    """Lecture par la fin : un bloc coupé par la fenêtre n'est jamais compté."""
    monkeypatch.setattr(ph, "_TAIL_CHUNK", 64)
    path = tmp_path / "h.history"
    for i in range(40):
        ph.append_entry(path, "A", f"agent {i}\nlong " + "x" * 30, sender="100")
        if i % 10 == 0:
            ph.append_entry(path, "U", f"user {i}")
    user = ph.read_tail(path, "user", limit=100)
    assert [e["lines"] for e in user] == [["user 0"], ["user 10"], ["user 20"], ["user 30"]]
    assert ph.read_tail(path, "user", limit=1)[0]["lines"] == ["user 30"]
    tail = ph.read_tail(path, "agent", limit=3)
    assert [e["lines"][0] for e in tail] == ["agent 37", "agent 38", "agent 39"]


def test_view_without_any_block_of_that_kind(tmp_path, monkeypatch):
    """Ancien fichier : user et agent sont vides, both montre tout."""
    monkeypatch.setattr(ph, "_TAIL_CHUNK", 64)
    path = tmp_path / "h.history"
    path.write_text("".join(f"2026-11-01 08:00:{i:02d} | ancien {i}\n" for i in range(30)))
    assert ph.read_tail(path, "user") == []
    assert ph.read_tail(path, "agent") == []
    assert len(ph.read_tail(path, "both")) == 30
    ph.append_entry(path, "U", "premier U")
    assert [e["lines"] for e in ph.read_tail(path, "user")] == [["premier U"]]


def test_render_matches_file_format():
    entry = ph.parse(ph.format_entry("A", "a\n\nb", sender="100",
                                     ts="2026-11-26 09:00:00"))[0]
    assert ph.render(entry) == ["A- 2026-11-26 09:00:00 de 100", "A: a", "A:", "A: b", "A-"]
    legacy = ph.parse("2026-11-12 07:37:03 | x\nContinue.\n")[0]
    assert ph.render(legacy) == ["2026-11-12 07:37:03 | x", "Continue."]


# ── Rappel « Dernière ligne de ton historique » ──────────────────────────

def test_last_entry_line_new_and_legacy_format(tmp_path):
    path = tmp_path / "h.history"
    path.write_text("2026-11-14 10:00 | tâche précédente\n")
    assert ph.last_entry_line(path) == "2026-11-14 10:00 | tâche précédente"
    with open(path, "a") as fh:
        fh.write(ph.format_entry("A", "\npremière\nseconde", sender="100",
                                 ts="2026-11-26 09:05:47"))
    assert ph.last_entry_line(path) == "2026-11-26 09:05:47 | première"
    assert ph.last_entry_line(tmp_path / "absent.history") == ""


# ── Pont : prompt écrit sans l'enveloppe, U ou A selon l'expéditeur ──────

def _bridge(tmp_path, task):
    from agent import TmuxAgent
    d = tmp_path / "300-demo"
    d.mkdir()
    prompt = d / "300-300.md"
    prompt.write_text("# agent\n")
    bridge = object.__new__(TmuxAgent)
    bridge.agent_id = "300-300"
    bridge.current_task = task
    bridge._log = lambda *a, **k: None
    bridge._log_event = lambda *a, **k: None
    bridge._find_prompt_file = lambda: str(prompt)
    bridge._wait_tui_not_busy = lambda: True
    bridge._capture_pane = lambda *a, **k: ""
    bridge._send_keys = lambda *a, **k: None
    bridge._wait_for_response = lambda **k: "ok"
    return bridge, d / "300-300.history"


@pytest.mark.parametrize("sender", ["100", "cli", "watchdog"])
def test_bridge_writes_agent_block_without_envelope(tmp_path, sender):
    """Tout ce qui passe par le pont est A, même « cli » : send.sh le met dès
    que $TMUX est vide, ce qui est le cas du shell des agents Claude Code."""
    task = {"prompt": "fais X\npuis Y", "from_agent": sender}
    bridge, history = _bridge(tmp_path, task)
    delivered = ("[ENVELOPPE BRIDGE — recopier ces valeurs dans toute réponse métier]\n"
                 f"FROM={sender}\n[FIN ENVELOPPE]\n\n" + task["prompt"])
    assert bridge._run_claude(delivered) == "ok"
    (entry,) = ph.parse(history.read_text())
    assert (entry["kind"], entry["sender"]) == ("A", sender)
    assert entry["lines"] == ["fais X", "puis Y"]


def test_bridge_keeps_prompt_when_task_does_not_match(tmp_path):
    bridge, history = _bridge(tmp_path, {"prompt": "autre", "from_agent": "auto_init"})
    bridge._run_claude("deviens agent /x.md")
    (entry,) = ph.parse(history.read_text())
    assert (entry["kind"], entry["sender"], entry["lines"]) == (
        "A", "auto_init", ["deviens agent /x.md"])


# ── Dashboard : prompts tapés à la main, réglage du filtre ───────────────

@pytest.fixture
def backend(tmp_path, monkeypatch):
    from web.backend.multi_agent import config as cfg
    from web.backend.multi_agent import prompts, state
    (tmp_path / "prompts" / "345").mkdir(parents=True)
    (tmp_path / "prompts" / "345" / "345-300.md").write_text("intention\n")
    monkeypatch.setattr(cfg, "BASE_DIR", tmp_path)
    monkeypatch.setattr(state, "redis_pool", None)
    return prompts, tmp_path / "prompts" / "345" / "345-300.history"


def test_dashboard_prompt_is_a_user_block_with_real_lines(backend):
    prompts, history = backend
    prompts._log_prompt_history("345-300", "ligne 1\nligne 2")
    (entry,) = ph.parse(history.read_text())
    assert (entry["kind"], entry["lines"]) == ("U", ["ligne 1", "ligne 2"])


def test_history_view_setting_and_endpoint(backend):
    from fastapi import HTTPException
    from web.backend.multi_agent.routers import agents, config as config_routes
    prompts, history = backend
    assert prompts.read_history_view() == "both"
    prompts._log_prompt_history("345-300", "à la main")
    ph.append_entry(history, "A", "du bus", sender="345-100")

    asyncio.run(config_routes.set_history_view({"view": "agent"}))
    assert prompts.read_history_view() == "agent"
    result = asyncio.run(agents.get_agent_history("345-300"))
    assert result["view"] == "agent"
    assert result["lines"][1:] == ["A: du bus", "A-"]

    asyncio.run(config_routes.set_history_view({"view": "user"}))
    result = asyncio.run(agents.get_agent_history("345-300"))
    assert result["lines"][1:] == ["U: à la main", "U-"]

    with pytest.raises(HTTPException):
        asyncio.run(config_routes.set_history_view({"view": "tout"}))
    # Le fichier reçoit toujours les deux sortes, quel que soit le filtre.
    assert [e["kind"] for e in ph.parse(history.read_text())] == ["U", "A"]
