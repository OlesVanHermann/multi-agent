"""Model/effort selection regressions for duplicate numeric prompt directories."""

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

import engines
from web.backend.multi_agent.models import EffortUpdate, LoginModelUpdate
from web.backend.multi_agent.prompts import _find_agent_config
from web.backend.multi_agent.routers import config as config_router
from web.backend.multi_agent.routers.config import (
    _config_owner_dir,
    _effort_levels_for_model,
    _link_path_for,
)


def _fixture_dirs(tmp_path: Path) -> tuple[Path, Path, Path]:
    prompts = tmp_path / "prompts"
    hub = prompts / "000-hub-master"
    active = prompts / "000-super-master"
    hub.mkdir(parents=True)
    active.mkdir()
    (prompts / "fable-5.model").write_text("claude-fable-5\n")
    (active / "000.model").symlink_to("../fable-5.model")
    return prompts, hub, active


def test_config_resolver_selects_directory_that_owns_override(tmp_path):
    prompts, _hub, active = _fixture_dirs(tmp_path)

    assert _find_agent_config(prompts, "000", "model") == active / "000.model"
    assert engines.resolve_agent_config(
        prompts, "000", "model") == "claude-fable-5"
    assert engines.agent_engine(prompts, "000") == "claude"
    assert _config_owner_dir(prompts, "000") == active
    assert _link_path_for(prompts, "000", "effort") == (
        active / "000.effort",
        "../",
    )


def test_config_resolver_rejects_two_exact_overrides(tmp_path):
    prompts, hub, _active = _fixture_dirs(tmp_path)
    (hub / "000.model").symlink_to("../fable-5.model")

    with pytest.raises(RuntimeError, match="multiple .model overrides"):
        _find_agent_config(prompts, "000", "model")
    with pytest.raises(RuntimeError, match="multiple .model overrides"):
        engines.resolve_agent_config(prompts, "000", "model")


@pytest.mark.parametrize(
    "model,levels",
    [
        ("claude-fable-5", ["AUTO", "L", "M", "H", "X", "MAX"]),
        ("claude-fable-5-1", ["AUTO", "L", "M", "H", "X", "MAX"]),
        ("claude-fable-5-2", ["AUTO", "L", "M", "H", "X", "MAX"]),
        ("claude-opus-5", ["AUTO", "L", "M", "H", "X", "MAX"]),
        ("claude-opus-5-5", ["AUTO", "L", "M", "H", "X", "MAX"]),
        ("claude-opus-5-6", ["AUTO", "L", "M", "H", "X", "MAX"]),
        ("claude-sonnet-5-6", ["AUTO", "L", "M", "H", "X", "MAX"]),
        ("claude-sonnet-5", ["AUTO", "L", "M", "H", "X", "MAX"]),
        ("gpt-5.6-sol", ["L", "M", "H", "X", "MAX"]),
        ("gpt-6-astra", ["L", "M", "H", "X", "MAX"]),
        ("gpt-6.1-sol", ["L", "M", "H", "X", "MAX"]),
        ("gpt-6.2-sol", ["L", "M", "H", "X", "MAX"]),
        ("gpt-6.2-astra", ["L", "M", "H", "X", "MAX"]),
        # « Persistent » (ligne 5 de GPT-6.3-Astra, codex-cli 0.177.4) n'est pas proposé.
        ("gpt-6.3-astra", ["L", "M", "H", "X", "MAX"]),
        ("gpt-6.1-terra", ["L", "M", "H", "X", "MAX"]),
        ("gpt-6-sol", ["L", "M", "H", "X", "MAX"]),
        ("gpt-6-luna", ["L", "M", "H", "X", "MAX"]),
        ("gpt-5.5", ["L", "M", "H", "X", "MAX"]),
        ("gpt-5.4", ["L", "M", "H", "X", "MAX"]),
        ("gpt-5.4-mini", ["L", "M", "H", "X", "MAX"]),
        ("gpt-5.3-codex-spark", ["L", "M", "H", "X", "MAX"]),
        ("claude-opus-4-8", ["AUTO", "L", "M", "H"]),
        # Mythos : X/MAX non relevés (compte du hub sans accès, 2026-12-05).
        ("claude-mythos-5-2", ["AUTO", "L", "M", "H"]),
        ("claude-mythos-5-1", ["AUTO", "L", "M", "H"]),
    ],
)
def test_effort_levels_follow_model_capabilities(model, levels):
    assert _effort_levels_for_model(model) == levels


def test_fable_5_2_supports_ultracode():
    """Relevé Claude Code 2.1.319 (mx30, 2026-11-10) : /effort ultracode on|off
    accepté sur claude-fable-5-2."""
    assert engines.ultracode_supported("claude-fable-5-2")


@pytest.mark.parametrize("model", ["claude-mythos-5-2", "claude-mythos-5-1"])
def test_mythos_extended_effort_waits_for_a_real_tui_reading(model):
    """Relevé Claude Code 2.1.334 (mx9, 2026-12-05) : `/model` refusé (« Mythos
    5.x isn't available for your account yet »), donc ni `/effort max` ni
    Ultracode n'ont pu être essayés. Tant qu'aucun compte ayant l'accès ne les
    a relevés, Mythos garde les niveaux de base."""
    assert model not in engines.EXTENDED_EFFORT_MODELS
    assert not engines.ultracode_supported(model)


def test_removing_effort_override_reapplies_inherited_level(tmp_path, monkeypatch):
    prompts = tmp_path / "prompts"
    agent_dir = prompts / "334-dev-voip"
    agent_dir.mkdir(parents=True)
    (prompts / "334.effort").write_text("X\n")
    override = agent_dir / "334-234.effort"
    override.write_text("H\n")

    async def no_live_session(*_args, **_kwargs):
        return SimpleNamespace(returncode=1, stdout="", stderr="")

    monkeypatch.setattr(config_router.cfg, "BASE_DIR", tmp_path)
    monkeypatch.setattr(config_router, "_run_subprocess", no_live_session)

    result = asyncio.run(config_router.update_effort(
        EffortUpdate(agent_id="334-234", level="")))

    assert not override.exists()
    assert result["status"] == "removed"
    assert result["level"] == "X"
    assert result["configured_level"] is None
    assert result["applied"] is False
    assert result["reason"] == "session absente"


# ── Règle opérateur 2026-07-29 : le MOTEUR décide de l'application ──────
# Modèle à moteur constant et effort → à chaud, automatiquement.
# Changement de moteur (ou de login) → enregistré, redémarrage requis,
# JAMAIS automatique : c'est une décision de l'utilisateur.

def _model_fixture(tmp_path, model_file, model_id):
    prompts = tmp_path / "prompts"
    agent_dir = prompts / "334-dev-voip"
    agent_dir.mkdir(parents=True)
    for name, ident in (("opus-5", "claude-opus-5"),
                        ("sonnet-5", "claude-sonnet-5"),
                        ("gpt-5-6-sol", "gpt-5.6-sol")):
        (prompts / f"{name}.model").write_text(ident + "\n")
    (prompts / "default.model").symlink_to("opus-5.model")
    (agent_dir / "334-334.model").symlink_to(f"../{model_file}.model")
    (agent_dir / "334-334.effort").write_text("M\n")
    return prompts, agent_dir


def _record_calls(monkeypatch, tmp_path, alive=True):
    """Session vivante et libre ; enregistre les commandes lancées."""
    calls = []

    async def fake_run(cmd, **_kwargs):
        calls.append(cmd)
        if cmd[:2] == ["tmux", "has-session"]:
            return SimpleNamespace(returncode=0 if alive else 1,
                                   stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(config_router.cfg, "BASE_DIR", tmp_path)
    monkeypatch.setattr(config_router, "_run_subprocess", fake_run)
    monkeypatch.setattr(config_router.state, "redis_pool", None)
    return calls


def test_model_change_within_same_engine_is_applied_hot(tmp_path, monkeypatch):
    """claude-opus-5 → claude-sonnet-5 : même CLI, on change dans le TUI."""
    _model_fixture(tmp_path, "opus-5", "claude-opus-5")
    calls = _record_calls(monkeypatch, tmp_path)

    result = asyncio.run(config_router.update_login_model(
        LoginModelUpdate(agent_id="334-334", type="model", value="sonnet-5")))

    assert result["engine_changed"] is False
    assert result["restart_required"] is False
    assert result["applied"] is True
    assert result["deferred"] is False
    assert any("engine_apply_model_effort" in " ".join(c) for c in calls), (
        "le modèle doit être appliqué au TUI de la session en cours")


def test_engine_switch_is_deferred_and_never_restarts(tmp_path, monkeypatch):
    """claude-* → gpt-* : autre binaire, autre profil. On enregistre et on
    dit que le redémarrage appartient à l'utilisateur."""
    _model_fixture(tmp_path, "opus-5", "claude-opus-5")
    calls = _record_calls(monkeypatch, tmp_path)

    result = asyncio.run(config_router.update_login_model(
        LoginModelUpdate(agent_id="334-334", type="model",
                         value="gpt-5-6-sol")))

    assert result["engine_changed"] is True
    assert result["restart_required"] is True
    assert result["applied"] is False
    assert result["deferred"] is True
    assert "redémarrage requis" in result["reason"]
    assert not any("engine_apply_model_effort" in " ".join(c) for c in calls)
    assert not any("restart" in " ".join(c) for c in calls), (
        "aucun redémarrage ne doit jamais être déclenché automatiquement")


def test_login_change_requires_restart_too(tmp_path, monkeypatch):
    """Le profil est passé au CLI à son lancement : pas de bascule à chaud."""
    prompts, _agent_dir = _model_fixture(tmp_path, "opus-5", "claude-opus-5")
    (prompts / "login3a.login").write_text("login3a\n")
    calls = _record_calls(monkeypatch, tmp_path)

    result = asyncio.run(config_router.update_login_model(
        LoginModelUpdate(agent_id="334-334", type="login", value="login3a")))

    assert result["restart_required"] is True
    assert result["applied"] is False
    assert not any("engine_apply_model_effort" in " ".join(c) for c in calls)


def test_hot_apply_is_shared_between_model_and_effort_routes():
    """Une seule implémentation du chemin d'application à chaud."""
    source = (Path(config_router.__file__)).read_text()
    assert source.count("engine_apply_model_effort") == 1, (
        "le chemin d'application doit rester unique (_apply_to_live_tui)")


# ── Advisor : catalogue prompts/*.advisor → *.model, appliqué à chaud ──

def _advisor_catalog(prompts):
    for name, ident in (("fable-5-2", "claude-fable-5-2"),
                        ("opus-5-5", "claude-opus-5-5"),
                        ("haiku-4-5", "claude-haiku-4-5")):
        (prompts / f"{name}.model").write_text(ident + "\n")
        (prompts / f"{name}.advisor").symlink_to(f"{name}.model")

def test_advisor_catalog_is_ls_of_advisor_files(tmp_path, monkeypatch):
    """Catalogue = ls prompts/*.advisor, sans liste figée ; hors catalogue → 400."""
    from fastapi import HTTPException
    from web.backend.multi_agent.models import AdvisorUpdate
    prompts, _agent_dir = _model_fixture(tmp_path, "opus-5", "claude-opus-5")
    _advisor_catalog(prompts)
    (prompts / "default.advisor").write_text("\n")
    (prompts / "300.advisor").symlink_to("opus-5-5.advisor")   # override à plat
    _record_calls(monkeypatch, tmp_path)
    assert config_router._advisor_catalog(prompts) == [
        "fable-5-2", "haiku-4-5", "opus-5-5"]
    for value in ("opus-5", "fable", "300"):
        with pytest.raises(HTTPException) as exc:
            asyncio.run(config_router.set_advisor(
                AdvisorUpdate(agent_id="334-334", value=value)))
        assert exc.value.status_code == 400, value


def test_advisor_is_applied_hot_with_model_id(tmp_path, monkeypatch):
    from web.backend.multi_agent.models import AdvisorUpdate
    prompts, agent_dir = _model_fixture(tmp_path, "opus-5", "claude-opus-5")
    _advisor_catalog(prompts)
    calls = _record_calls(monkeypatch, tmp_path)

    result = asyncio.run(config_router.set_advisor(
        AdvisorUpdate(agent_id="334-334", value="fable-5-2")))

    assert result["applied"] is True
    link = agent_dir / "334-334.advisor"
    assert link.is_symlink() and str(link.readlink()) == "../fable-5-2.advisor"
    assert link.read_text().strip() == "claude-fable-5-2"
    sent = [c for c in calls if "engine_apply_advisor" in " ".join(c)]
    assert sent and sent[-1][-1] == "claude-fable-5-2", "le TUI reçoit l'identifiant du .model"


def test_advisor_removal_sends_inherited_value_or_off(tmp_path, monkeypatch):
    from web.backend.multi_agent.models import AdvisorUpdate
    prompts, agent_dir = _model_fixture(tmp_path, "opus-5", "claude-opus-5")
    _advisor_catalog(prompts)
    (agent_dir / "334-334.advisor").symlink_to("../opus-5-5.advisor")
    calls = _record_calls(monkeypatch, tmp_path)

    result = asyncio.run(config_router.set_advisor(
        AdvisorUpdate(agent_id="334-334", value="")))

    assert result["status"] == "removed"
    sent = [c for c in calls if "engine_apply_advisor" in " ".join(c)]
    assert sent and sent[-1][-1] == "", "vide = /advisor off"


def test_advisor_not_sent_to_codex(tmp_path, monkeypatch):
    from web.backend.multi_agent.models import AdvisorUpdate
    prompts, _agent_dir = _model_fixture(tmp_path, "gpt-5-6-sol", "gpt-5.6-sol")
    _advisor_catalog(prompts)
    calls = _record_calls(monkeypatch, tmp_path)

    result = asyncio.run(config_router.set_advisor(
        AdvisorUpdate(agent_id="334-334", value="opus-5-5")))

    assert result["applied"] is False
    assert not [c for c in calls if "engine_apply_advisor" in " ".join(c)]


def test_read_advisor_symlink_and_legacy_text(tmp_path):
    allowed = ["fable-5-2", "opus-5-5"]
    (tmp_path / "300.advisor").symlink_to("../opus-5-5.advisor")
    assert config_router._read_advisor(tmp_path / "300.advisor", allowed) == "opus-5-5"
    for legacy, expected in (("fable-5-2", "fable-5-2"), ("opus", ""),
                             ("haiku-4-5", "")):
        (tmp_path / "000.advisor").write_text(legacy + "\n")
        assert config_router._read_advisor(
            tmp_path / "000.advisor", allowed) == expected, legacy


def test_advisor_change_never_writes_through_catalog_symlink(tmp_path, monkeypatch):
    """Incident ma2 2026-10-06 : un write_text() sur l'override symlink avait
    écrasé fable-5-2.model (« fable-5-2 » au lieu de claude-fable-5-2)."""
    from web.backend.multi_agent.models import AdvisorUpdate
    prompts, agent_dir = _model_fixture(tmp_path, "opus-5", "claude-opus-5")
    _advisor_catalog(prompts)
    (agent_dir / "334-334.advisor").symlink_to("../fable-5-2.advisor")
    calls = _record_calls(monkeypatch, tmp_path)

    for value in ("opus-5-5", "fable-5-2", ""):
        asyncio.run(config_router.set_advisor(
            AdvisorUpdate(agent_id="334-334", value=value)))

    for name, ident in (("fable-5-2", "claude-fable-5-2"),
                        ("opus-5-5", "claude-opus-5-5")):
        assert (prompts / f"{name}.model").read_text() == ident + "\n", name
    sent = [c[-1] for c in calls if "engine_apply_advisor" in " ".join(c)]
    assert sent == ["claude-opus-5-5", "claude-fable-5-2", ""]


# ── Ultracode : interrupteur séparé de l'effort (décision opérateur, 2026-10-09) ──

def test_ultracode_on_is_written_and_applied_hot(tmp_path, monkeypatch):
    from web.backend.multi_agent.models import UltracodeUpdate
    _prompts, agent_dir = _model_fixture(tmp_path, "opus-5", "claude-opus-5")
    calls = _record_calls(monkeypatch, tmp_path)

    result = asyncio.run(config_router.update_ultracode(
        UltracodeUpdate(agent_id="334-334", value="on")))

    assert (agent_dir / "334-334.ultracode").read_text() == "on\n"
    assert result["applied"] is True
    sent = [c for c in calls if "engine_apply_ultracode" in " ".join(c)]
    assert sent and sent[0][-1] == "on"


def test_ultracode_refused_for_codex_models(tmp_path, monkeypatch):
    from fastapi import HTTPException
    from web.backend.multi_agent.models import UltracodeUpdate
    _model_fixture(tmp_path, "gpt-5-6-sol", "gpt-5.6-sol")
    _record_calls(monkeypatch, tmp_path)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(config_router.update_ultracode(
            UltracodeUpdate(agent_id="334-334", value="on")))
    assert exc.value.status_code == 400


def test_ultracode_default_requires_confirm_global(tmp_path, monkeypatch):
    from fastapi import HTTPException
    from web.backend.multi_agent.models import UltracodeUpdate
    prompts, _ = _model_fixture(tmp_path, "opus-5", "claude-opus-5")
    _record_calls(monkeypatch, tmp_path)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(config_router.update_ultracode(
            UltracodeUpdate(agent_id="default", value="on")))
    assert exc.value.status_code == 409
    result = asyncio.run(config_router.update_ultracode(
        UltracodeUpdate(agent_id="default", value="on", confirm_global=True)))
    assert (prompts / "default.ultracode").read_text() == "on\n"
    assert result["applied"] is False


def test_ultracode_supported_only_on_claude5():
    assert engines.ultracode_supported("claude-opus-5-5")
    assert engines.ultracode_supported("claude-opus-5-6")
    assert engines.ultracode_supported("claude-sonnet-5-6")
    assert not engines.ultracode_supported("claude-opus-4-8")
    assert not engines.ultracode_supported("gpt-6-astra")


# ── /effort auto et /autocompact (relevé Claude Code 2.1.337, 2026-12-06) ──

def test_effort_auto_is_accepted_for_claude_and_reapplies_ultracode(tmp_path, monkeypatch):
    """« /effort auto » éteint Ultracode : il est renvoyé s'il est configuré on."""
    _prompts, agent_dir = _model_fixture(tmp_path, "opus-5", "claude-opus-5")
    (agent_dir / "334-334.ultracode").write_text("on\n")
    calls = _record_calls(monkeypatch, tmp_path)

    result = asyncio.run(config_router.update_effort(
        EffortUpdate(agent_id="334-334", level="AUTO")))

    assert (agent_dir / "334-334.effort").read_text() == "AUTO\n"
    assert result["applied"] is True
    joined = [" ".join(c) for c in calls]
    effort_i = next(i for i, c in enumerate(joined) if "engine_apply_model_effort" in c)
    uc_i = next(i for i, c in enumerate(joined) if "engine_apply_ultracode" in c)
    assert calls[effort_i][-1] == "AUTO"
    assert effort_i < uc_i and calls[uc_i][-1] == "on"


def test_effort_auto_refused_for_codex(tmp_path, monkeypatch):
    from fastapi import HTTPException
    _model_fixture(tmp_path, "gpt-5-6-sol", "gpt-5.6-sol")
    _record_calls(monkeypatch, tmp_path)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(config_router.update_effort(
            EffortUpdate(agent_id="334-334", level="AUTO")))
    assert exc.value.status_code == 400


def test_autocompact_written_and_applied_hot(tmp_path, monkeypatch):
    from web.backend.multi_agent.models import AutocompactUpdate
    _prompts, agent_dir = _model_fixture(tmp_path, "opus-5", "claude-opus-5")
    calls = _record_calls(monkeypatch, tmp_path)

    result = asyncio.run(config_router.update_autocompact(
        AutocompactUpdate(agent_id="334-334", value="200k")))

    assert (agent_dir / "334-334.autocompact").read_text() == "200k\n"
    assert result["applied"] is True and result["autocompact"] == "200k"
    sent = [c for c in calls if "engine_apply_autocompact" in " ".join(c)]
    assert sent and sent[0][-1] == "200k"


def test_autocompact_removal_falls_back_to_default_1m(tmp_path, monkeypatch):
    from web.backend.multi_agent.models import AutocompactUpdate
    _prompts, agent_dir = _model_fixture(tmp_path, "opus-5", "claude-opus-5")
    (agent_dir / "334-334.autocompact").write_text("300k\n")
    calls = _record_calls(monkeypatch, tmp_path)

    result = asyncio.run(config_router.update_autocompact(
        AutocompactUpdate(agent_id="334-334", value="")))

    assert not (agent_dir / "334-334.autocompact").exists()
    assert result["status"] == "removed" and result["autocompact"] == "1m"
    sent = [c for c in calls if "engine_apply_autocompact" in " ".join(c)]
    assert sent and sent[0][-1] == "1m"


@pytest.mark.parametrize("value", ["150k", "2m", "off", "AUTO;ls"])
def test_autocompact_rejects_values_outside_picker(tmp_path, monkeypatch, value):
    from fastapi import HTTPException
    from web.backend.multi_agent.models import AutocompactUpdate
    _model_fixture(tmp_path, "opus-5", "claude-opus-5")
    _record_calls(monkeypatch, tmp_path)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(config_router.update_autocompact(
            AutocompactUpdate(agent_id="334-334", value=value)))
    assert exc.value.status_code == 400


def test_autocompact_refused_for_codex_and_default_needs_confirm(tmp_path, monkeypatch):
    from fastapi import HTTPException
    from web.backend.multi_agent.models import AutocompactUpdate
    prompts, _ = _model_fixture(tmp_path, "gpt-5-6-sol", "gpt-5.6-sol")
    _record_calls(monkeypatch, tmp_path)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(config_router.update_autocompact(
            AutocompactUpdate(agent_id="334-334", value="300k")))
    assert exc.value.status_code == 400
    with pytest.raises(HTTPException) as exc:
        asyncio.run(config_router.update_autocompact(
            AutocompactUpdate(agent_id="default", value="300k")))
    assert exc.value.status_code == 409
    result = asyncio.run(config_router.update_autocompact(
        AutocompactUpdate(agent_id="default", value="300k", confirm_global=True)))
    assert (prompts / "default.autocompact").read_text() == "300k\n"
    assert result["applied"] is False


def test_hot_model_change_resends_autocompact(tmp_path, monkeypatch):
    """/autocompact est réglé par modèle : renvoyé après /model."""
    _prompts, agent_dir = _model_fixture(tmp_path, "opus-5", "claude-opus-5")
    (agent_dir / "334-334.autocompact").write_text("500k\n")
    calls = _record_calls(monkeypatch, tmp_path)

    result = asyncio.run(config_router.update_login_model(
        LoginModelUpdate(agent_id="334-334", type="model", value="sonnet-5")))

    assert result["applied"] is True
    joined = [" ".join(c) for c in calls]
    model_i = next(i for i, c in enumerate(joined) if "engine_apply_model_effort" in c)
    ac_i = next(i for i, c in enumerate(joined) if "engine_apply_autocompact" in c)
    assert model_i < ac_i and calls[ac_i][-1] == "500k"


def test_logins_models_lists_autocompact(tmp_path, monkeypatch):
    prompts, agent_dir = _model_fixture(tmp_path, "opus-5", "claude-opus-5")
    (agent_dir / "agent.type").symlink_to("agent_x45.type")
    (agent_dir / "334-334-system.md").write_text("# x\n")
    (agent_dir / "334-334.autocompact").write_text("700k\n")
    _record_calls(monkeypatch, tmp_path)
    monkeypatch.setattr(config_router.state, "_cache", {"agents": []})

    data = asyncio.run(config_router.get_logins_models())

    assert data["autocompact_choices"][0] == "auto"
    assert data["autocompact_choices"][-1] == "1m"
    assert data["default_autocompact"] == "1m"
    row = next(a for a in data["agents"] if a["id"] == "334-334")
    assert row["autocompact"] == "700k"
    assert row["autocompact_source"] == "override"
    assert row["autocompact_supported"] is True
    assert row["effort_levels"][0] == "AUTO"
