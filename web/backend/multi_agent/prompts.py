"""Résolution des fichiers prompts/, panel-config, favoris et historique (B1)."""

import asyncio
import json
import re
import time
from pathlib import Path
from typing import Optional

from . import config as cfg
from . import state

# cfg a inséré scripts/agent-bridge dans sys.path (même convention que ids.py).
import prompt_history  # noqa: E402


def _read_panel_config() -> dict:
    """Read panel-config.json, return {"overrides": {}} if missing/corrupt.

    Migration lazy : si le nouveau chemin (sessions/, preserve par upgrade)
    n'existe pas encore, reprendre l'ancien (web/, efface par chaque upgrade).
    """
    try:
        return json.loads(cfg.PANEL_CONFIG_PATH.read_text())
    except Exception:
        pass
    try:
        data = json.loads(cfg.PANEL_CONFIG_PATH_LEGACY.read_text())
        _write_panel_config(data)  # migre vers sessions/ au premier acces
        return data
    except Exception:
        return {"overrides": {}}


def _write_panel_config(data: dict):
    """Atomic write: .tmp + rename."""
    cfg.PANEL_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = cfg.PANEL_CONFIG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.rename(cfg.PANEL_CONFIG_PATH)


class AmbiguousAgentConfig(RuntimeError):
    """Deux répertoires de même préfixe portent le même fichier d'override.

    État créé hors API (copie de répertoire pendant une migration). Levée
    plutôt que résolue par ordre d'itération ; les routes la convertissent
    en erreur par ligne (GET) ou en 409 (écritures), jamais en 500 global.
    """


def _resolve_prompts_dir(prompts_dir: Path, numeric_id: str) -> Optional[Path]:
    """Resolve a numeric agent ID to its prompts directory.
    Handles both plain (345/) and named (345-develop-fonction-beta/) directories.
    """
    # Exact match first
    exact = prompts_dir / numeric_id
    if exact.is_dir():
        return exact
    # Named directory: 345-*
    for d in prompts_dir.iterdir():
        if d.is_dir() and re.match(rf'^{re.escape(numeric_id)}-', d.name):
            return d
    return None


def _find_agent_config(prompts_dir: Path, agent_id: str, ext: str) -> Optional[Path]:
    """Find config file (.model, .login, .effort) for an agent.
    Check every matching agent directory first, then prompts/.

    More than one named directory can temporarily share a numeric prefix after
    an upgrade (for example ``000-hub-master`` and ``000-super-master``).
    Select the directory that actually contains the exact config filename
    instead of trusting directory iteration order.
    """
    base_id = agent_id.split("-")[0] if "-" in agent_id else agent_id
    directories = []
    exact = prompts_dir / base_id
    if exact.is_dir():
        directories.append(exact)
    directories.extend(sorted(
        d for d in prompts_dir.glob(f"{base_id}-*") if d.is_dir()
    ))
    matches = []
    for agent_dir in directories:
        candidate = agent_dir / f"{agent_id}.{ext}"
        if candidate.exists() or candidate.is_symlink():
            matches.append(candidate)
    if len(matches) > 1:
        raise AmbiguousAgentConfig(
            f"{agent_id}: multiple .{ext} overrides: "
            + ", ".join(str(path) for path in matches)
        )
    if matches:
        return matches[0]
    candidate = prompts_dir / f"{agent_id}.{ext}"
    if candidate.exists() or candidate.is_symlink():
        return candidate
    return None


def _find_agent_prompt(prompts_dir: Path, agent_id: str) -> Optional[Path]:
    """Find prompt file for an agent. Supports:
    - x45 new: prompts/{parent}*/{id}.md (e.g. prompts/345/345-500.md)
    - x45 old: prompts/{id}/system.md
    - flat: prompts/{id}-*.md
    Handles named directories (345-develop-fonction-beta/).
    """
    parent_id = agent_id.split('-')[0] if '-' in agent_id else agent_id
    # x45: resolve named directory
    parent_dir = _resolve_prompts_dir(prompts_dir, parent_id)
    if parent_dir:
        entry = parent_dir / f"{agent_id}.md"
        if entry.exists():
            return entry
    # Flat format
    matches = sorted(prompts_dir.glob(f"{agent_id}-*.md"))
    if matches:
        return matches[0]
    return None


def _history_file(agent_id: str) -> Path:
    """Flat agents: prompts/{agent_id}.history
    x45 agents:  prompts/{parent-dir}/{agent_id}.history
    """
    prompts_dir = cfg.BASE_DIR / "prompts"
    parent_id = agent_id.split('-')[0] if '-' in agent_id else agent_id
    # Try x45 directory first
    parent_dir = _resolve_prompts_dir(prompts_dir, parent_id)
    if parent_dir:
        return parent_dir / f"{agent_id}.history"
    return prompts_dir / f"{agent_id}.history"


def _history_view_file() -> Path:
    """Filtre d'affichage de l'historique (user/agent/both), réglage global.

    Nom distinct de prompts/tmux.history, qui est l'history-limit de tmux.
    """
    return cfg.BASE_DIR / "prompts" / "history.view"


def read_history_view() -> str:
    try:
        value = _history_view_file().read_text().strip()
    except OSError:
        return prompt_history.DEFAULT_VIEW
    return value if value in prompt_history.VIEWS else prompt_history.DEFAULT_VIEW


def write_history_view(view: str) -> None:
    if view not in prompt_history.VIEWS:
        raise ValueError(f"view must be one of {prompt_history.VIEWS}")
    _history_view_file().write_text(f"{view}\n")


def read_history_messages(agent_id: str, view: str) -> list[str]:
    """Les VIEW_LIMIT derniers messages du filtre, en lignes d'affichage."""
    lines: list[str] = []
    for entry in prompt_history.read_tail(
            _history_file(agent_id), view, prompt_history.VIEW_LIMIT):
        lines.extend(prompt_history.render(entry))
    return lines


def _log_prompt_history(agent_id: str, text: str):
    """Append submitted prompt to agent history file + Redis stream.

    Tapé à la main dans le dashboard : bloc U (prompt_history.py), lignes
    du message conservées.
    """
    try:
        parent_id = agent_id.split('-')[0] if '-' in agent_id else agent_id
        history_file = _history_file(agent_id)
        prompt_history.append_entry(history_file, "U", text or "")
        # Also push to Redis stream for real-time history
        if state.redis_pool:
            hm = time.strftime("%H:%M")
            first = next((l for l in prompt_history.split_lines(text or "")
                          if l.strip()), "")
            short = first[:20]
            asyncio.get_event_loop().create_task(
                state.redis_pool.xadd(
                    cfg.PROMPT_HISTORY_STREAM,
                    {"time": hm, "agent": parent_id, "text": short},
                    maxlen=50,
                )
            )
    except Exception:
        pass  # never break the submit flow


def _favoris_file(user: str, project: str) -> Path:
    safe_user = "".join(c for c in user if c.isalnum() or c in "-_")[:30].strip() or "default"
    safe_proj = "".join(c for c in project if c.isalnum() or c in "-_ ")[:30].strip() or "default"
    return cfg.BASE_DIR / "prompts" / f"favoris-{safe_user}-{safe_proj}.json"
