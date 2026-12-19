"""
B6 — État agents lu depuis Redis (publié par le bridge)

Le bridge dérive l'état du pane lui-même (_parse_pane_state) et le publie
dans le hash agent ; le dashboard lit Redis d'abord et ne retombe sur le
scan tmux que pour les états absents/périmés (_pane_states_from_redis).
"""
import json
import os
import sys

import pytest

_HERE = os.path.dirname(os.path.realpath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_HERE, '..'))
sys.path.insert(0, os.path.join(_REPO_ROOT, 'scripts', 'agent-bridge'))
sys.path.insert(0, os.path.join(_REPO_ROOT, 'web', 'backend'))


class TestParsePaneState:
    def _parse(self, out, pane_cmd="claude", agent_id="300"):
        from agent import _parse_pane_state
        return _parse_pane_state(out, pane_cmd, agent_id)

    def test_busy_when_esc_to_interrupt(self):
        out = "...\nbypass permissions · esc to interrupt\n"
        assert self._parse(out)['busy'] is True

    def test_idle_when_prompt_visible(self):
        out = "bypass permissions on\n❯ \n"
        st = self._parse(out)
        assert st['busy'] is False
        assert st['claude_alive'] is True

    def test_idle_when_status_line_is_far_from_pane_bottom(self):
        out = "❯ \nbypass permissions on\n" + "\n" * 25
        st = self._parse(out)
        assert st['busy'] is False
        assert st['claude_alive'] is True

    def test_not_busy_when_claude_dead(self):
        st = self._parse("whatever", pane_cmd="bash")
        assert st['busy'] is False
        assert st['claude_alive'] is False

    def test_context_pct_extraction(self):
        out = "bypass permissions\n❯\n4% until auto-compact\n"
        assert self._parse(out)['context_pct'] == 4

    def test_context_pct_alt_format(self):
        out = "bypass permissions\n❯\nauto-compact: 12%\n"
        assert self._parse(out)['context_pct'] == 12

    def test_context_pct_absent(self):
        assert self._parse("bypass permissions\n❯\n")['context_pct'] == -1

    def test_api_error_three_occurrences(self):
        out = "bypass permissions\n❯\n" + "API Error: x\n" * 3
        assert self._parse(out)['api_error'] is True

    def test_api_error_when_alive_without_status_line(self):
        # claude tourne mais aucune ligne "bypass permissions" → UI cassée
        assert self._parse("garbage\n❯\n")['api_error'] is True

    def test_no_api_error_nominal(self):
        out = "bypass permissions\n❯\nAPI Error: once\n"
        assert self._parse(out)['api_error'] is False

    def test_compacting_flags(self):
        st = self._parse("bypass permissions\nCompacting conversation...\n❯\n")
        assert st['compacted'] is True
        assert st['done_compacting'] is False
        st = self._parse("bypass permissions\nConversation compacted\n❯\n")
        assert st['done_compacting'] is True

    def test_prompt_loaded_compound_id(self):
        out = ("bypass permissions\nConversation compacted\n"
               "Read prompts/345-team/345-500.md\n❯\n")
        assert self._parse(out, agent_id="345-500")['prompt_loaded'] is True

    def test_misc_flags(self):
        out = ("bypass permissions · 2 bashes ↓ 12 lines\n"
               "Enter to select\nContext limit reached\n/model opus\n"
               "plan mode on\n❯\n")
        st = self._parse(out)
        assert st['has_bashes'] is True
        assert st['has_down'] is True
        assert st['plan_mode'] is True
        assert st['waiting_approval'] is True
        assert st['context_limit'] is True
        assert st['model_change'] is True

    def test_codex_runtime_model_is_read_from_footer(self):
        from agent import _runtime_effort_from_pane, _runtime_model_from_pane
        from engines import load_markers
        out = "› Implement feature\n  gpt-5.6-luna low · ~/multi-agent\n"
        assert _runtime_model_from_pane(out, load_markers("codex")) == "gpt-5.6-luna"
        assert _runtime_effort_from_pane(out, load_markers("codex")) == "low"

    def test_codex_160_footer_uses_display_name(self):
        """codex-cli 0.160.1 (relevé mx3) : footer « GPT-6-Astra max · … »."""
        from agent import _runtime_effort_from_pane, _runtime_model_from_pane
        from engines import load_markers
        out = ("› Ask Codex to do anything\n"
               "  GPT-6-Astra max · ~/multi-agent · Deviens agent mono-repo\n")
        assert _runtime_model_from_pane(out, load_markers("codex")) == "gpt-6-astra"
        assert _runtime_effort_from_pane(out, load_markers("codex")) == "max"
        out = "  GPT-6.1-Sol default · ~/multi-agent\n"
        assert _runtime_model_from_pane(out, load_markers("codex")) == "gpt-6.1-sol"
        assert _runtime_effort_from_pane(out, load_markers("codex")) == "default"

    def test_codex_170_footer_display_name_with_a_space(self):
        """codex-cli 0.170.0 (relevé mx81, 2026-11-18) : « GPT-6.1 Terra max · … ».

        Avant : modèle lu « gpt-6.1 », effort non lu → faux model_mismatch
        (agent jaune) pour tout agent sur gpt-6.1-terra."""
        from agent import _runtime_effort_from_pane, _runtime_model_from_pane
        from engines import load_markers
        markers = load_markers("codex")
        out = ("› Ask Codex to do anything\n"
               "  GPT-6.1 Terra max · ~/multi-agent\n"
               "  ← for agents · ? for shortcuts"
               "                                                     ⚠ 1 warning · f2 to view\n")
        assert _runtime_model_from_pane(out, markers) == "gpt-6.1-terra"
        assert _runtime_effort_from_pane(out, markers) == "max"
        # Les autres noms du picker 0.170.0 n'ont pas d'espace : inchangés.
        for shown, model in (("GPT-6.2-Sol", "gpt-6.2-sol"), ("GPT-6.2-Astra", "gpt-6.2-astra"),
                             ("GPT-6-Luna", "gpt-6-luna"), ("GPT-5.6-Sol", "gpt-5.6-sol")):
            out = f"  {shown} xhigh · ~/multi-agent\n"
            assert _runtime_model_from_pane(out, markers) == model
            assert _runtime_effort_from_pane(out, markers) == "xhigh"

    def test_codex_177_footer_gpt_6_3_astra(self):
        """codex-cli 0.177.4 (relevé mx9, 2026-12-12) : footer
        « GPT-6.3-Astra persistent · <répertoire> ». Le nom normalisé doit
        égaler le contenu du .model, sinon faux model_mismatch."""
        from agent import _runtime_effort_from_pane, _runtime_model_from_pane
        from engines import load_markers
        markers = load_markers("codex")
        out = ("› Ask Codex to do anything\n"
               "  GPT-6.3-Astra persistent · /tmp/codex-releve\n"
               "  ← for agents · ? for shortcuts"
               "                                                     ⚠ 1 warning · f2 to view\n")
        with open(os.path.join(_REPO_ROOT, "prompts", "gpt-6-3-astra.model")) as f:
            assert _runtime_model_from_pane(out, markers) == f.read().strip() == "gpt-6.3-astra"
        assert _runtime_effort_from_pane(out, markers) == "persistent"
        # Relevé mx9 (même version) : choix au picker, confirmation puis footer.
        out = ("• Model changed to gpt-6.1-terra high\n"
               "› Ask Codex to do anything\n"
               "  GPT-6.1 Terra high · ~/multi-agent\n")
        assert _runtime_model_from_pane(out, markers) == "gpt-6.1-terra"
        assert _runtime_effort_from_pane(out, markers) == "high"

    def test_codex_footer_is_read_on_one_line_only(self):
        """Une ligne du transcript commençant par « GPT-… » sans « · » ne doit
        pas s'étendre jusqu'au footer : avec \\s et [^·], le motif traversait
        les lignes et lisait « gpt-6.1-terra » au lieu de gpt-6.2-astra."""
        from agent import _runtime_effort_from_pane, _runtime_model_from_pane
        from engines import load_markers
        markers = load_markers("codex")
        out = ("  GPT-6.1 Terra est plus rapide pour ce lot\n"
               "› Ask Codex to do anything\n"
               "  GPT-6.2-Astra xhigh · ~/multi-agent\n")
        assert _runtime_model_from_pane(out, markers) == "gpt-6.2-astra"
        assert _runtime_effort_from_pane(out, markers) == "xhigh"

    def test_claude_runtime_model_remains_unknown_without_tui_interaction(self):
        from agent import _runtime_model_from_pane
        from engines import load_markers
        assert _runtime_model_from_pane("bypass permissions", load_markers("claude")) == ""

    def test_claude_model_effort_observation_is_passive(self):
        from agent import TmuxAgent
        instance = object.__new__(TmuxAgent)
        instance._observed_model = ""
        instance._observed_effort = ""
        instance._observe_claude_model_effort(
            "Set model to Fable 5 and saved as your default for new sessions\n"
            "Set effort level to xhigh (saved as your default)\n"
        )
        assert instance._observed_model == "claude-fable-5"
        assert instance._observed_effort == "xhigh"

    def test_claude_model_effort_observation_uses_latest_confirmation(self):
        from agent import TmuxAgent
        instance = object.__new__(TmuxAgent)
        instance._observed_model = ""
        instance._observed_effort = ""
        instance._observe_claude_model_effort(
            "Set model to Sonnet 5 and saved as your default for new sessions\n"
            "Set effort level to high (saved as your default)\n"
            "Set model to Fable 5 and saved as your default for new sessions\n"
            "Set effort level to max (this session only)\n"
        )
        assert instance._observed_model == "claude-fable-5"
        assert instance._observed_effort == "max"

    @pytest.mark.parametrize("shown,name", [("Mythos 5.2", "mythos-5-2"),
                                            ("Mythos 5.1", "mythos-5-1")])
    def test_claude_model_observation_matches_mythos_catalog_entry(self, shown, name):
        """« Mythos 5.2 » et « Mythos 5.1 » sont les noms affichés par le TUI
        (relevé Claude Code 2.1.334, mx9, 2026-12-05, sur la ligne de refus du
        compte). La ligne de confirmation n'a PAS été vue : elle suit ici le
        gabarit des autres modèles. Le nom normalisé doit égaler le contenu du
        .model, sinon tout agent Mythos passerait en model_mismatch."""
        from agent import TmuxAgent
        instance = object.__new__(TmuxAgent)
        instance._observed_model = ""
        instance._observed_effort = ""
        instance._observe_claude_model_effort(
            f"Set model to {shown} and saved as your default for new sessions\n")
        with open(os.path.join(_REPO_ROOT, "prompts", f"{name}.model")) as f:
            assert instance._observed_model == f.read().strip() == f"claude-{name}"

    def test_claude_effort_auto_confirmation_is_observed(self):
        """Relevé Claude Code 2.1.337 (2026-12-06) : « Effort level set to auto »."""
        from agent import TmuxAgent, _expected_effort_name
        instance = object.__new__(TmuxAgent)
        instance._observed_model = ""
        instance._observed_effort = ""
        instance._observe_claude_model_effort(
            "Set effort level to high (saved as your default)\n"
            "  ⎿  Effort level set to auto\n"
        )
        assert instance._observed_effort == "auto"
        assert _expected_effort_name("AUTO", "claude") == "auto"
        # codex n'a pas d'auto : le framework y applique high (chiffre 3)
        assert _expected_effort_name("AUTO", "codex") == "high"

    def test_bridge_never_uses_bare_model_or_effort_as_probe(self):
        source = open(os.path.join(_REPO_ROOT, "scripts", "agent-bridge", "agent.py")).read()
        assert "_check_claude_model_effort" not in source
        assert "MODEL_CHECK_INTERVAL" not in source
        from engines import load_markers
        markers = load_markers("claude")
        assert "NEVER" in markers["model_check_command"]
        assert "NEVER" in markers["effort_check_command"]


class TestPaneStatesFromRedis:
    @pytest.fixture(scope="class")
    @classmethod
    def srv(cls):
        pytest.importorskip("fastapi")
        import server
        return server

    def test_fresh_state_used_no_fallback(self, srv):
        now = 1000
        state = {'busy': True, 'context_pct': 3}
        data = {"300": {"pane_state": json.dumps(state), "pane_state_ts": str(now - 5)}}
        states, stale = srv._pane_states_from_redis(["300"], data, now)
        assert states == {"300": state}
        assert stale == []

    def test_stale_ts_goes_to_fallback(self, srv):
        now = 1000
        data = {"300": {"pane_state": "{}", "pane_state_ts": str(now - srv.PANE_STATE_TTL - 1)}}
        states, stale = srv._pane_states_from_redis(["300"], data, now)
        assert states == {}
        assert stale == ["300"]

    def test_missing_state_goes_to_fallback(self, srv):
        states, stale = srv._pane_states_from_redis(["300", "301"], {"300": {}}, 1000)
        assert states == {}
        assert stale == ["300", "301"]

    def test_bad_json_goes_to_fallback(self, srv):
        data = {"300": {"pane_state": "{not json", "pane_state_ts": "999"}}
        states, stale = srv._pane_states_from_redis(["300"], data, 1000)
        assert states == {}
        assert stale == ["300"]

    def test_bad_ts_goes_to_fallback(self, srv):
        data = {"300": {"pane_state": "{}", "pane_state_ts": "abc"}}
        states, stale = srv._pane_states_from_redis(["300"], data, 1000)
        assert states == {}
        assert stale == ["300"]

    def test_mixed_fresh_and_stale(self, srv):
        now = 1000
        fresh = {'busy': False}
        data = {
            "300": {"pane_state": json.dumps(fresh), "pane_state_ts": str(now)},
            "301": {},
        }
        states, stale = srv._pane_states_from_redis(["300", "301"], data, now)
        assert states == {"300": fresh}
        assert stale == ["301"]


class TestUltracodeObservation:
    """Ultracode lu sur la bordure du composer (relevé Claude Code 2.1.295)."""

    def test_claude_border_label_means_on(self):
        import re
        from engines import load_markers
        pattern = load_markers("claude")["runtime_ultracode_pattern"]
        on = "──────────────────────────────── ultracode ─\n❯ \n"
        off = "────────────────────────────────────────────\n❯ \n"
        assert re.search(pattern, on, re.MULTILINE)
        assert not re.search(pattern, off, re.MULTILINE)

    def test_codex_has_no_ultracode(self):
        from engines import load_markers
        import engines
        assert load_markers("codex")["runtime_ultracode_pattern"] in (
            engines.NA_SENTINEL, engines.NEVER_MATCH)
