"""Routes de configuration : slots de login neutres et modèles."""

# E1 : la couche moteur est IMPORTÉE, pas recopiée. cfg a déjà inséré
# scripts/agent-bridge dans sys.path (même convention que ids.py / A6).
# Un miroir local aurait exactement le défaut qu'E1 corrige : une hypothèse
# dupliquée qui dérive.
import engines  # noqa: E402

ENGINES = engines.ENGINES
ENGINE_DEFAULT = engines.ENGINE_DEFAULT
ENGINE_MODEL_PREFIX = engines.ENGINE_MODEL_PREFIX
ENGINE_CONFIG_ENV = engines.ENGINE_CONFIG_ENV
ENGINE_BYPASS_FLAG = engines.ENGINE_BYPASS_FLAG
_model_matches_engine = engines.model_matches_engine

import asyncio
import json
import logging
import os
import re
import time
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request

from .. import config as cfg
from .. import state
from ..auth import _get_jwt_username
from ..tmuxio import TMUX_SERVER_ABSENT_DETAIL, _run_subprocess, _tmux_server_alive
from ..models import (
    AdvisorUpdate,
    AgentEngineUpdate,
    AutocompactUpdate,
    EffortUpdate,
    LoginModelUpdate,
    PanelConfigUpdate,
    UltracodeUpdate,
)
from ..prompts import (
    AmbiguousAgentConfig,
    _favoris_file,
    _find_agent_config,
    _read_panel_config,
    _resolve_prompts_dir,
    _write_panel_config,
    read_history_view,
    write_history_view,
)
import prompt_history  # noqa: E402  (scripts/agent-bridge, inséré par cfg)

logger = logging.getLogger(__name__)

router = APIRouter()


async def _collect_keepalive_profile(profile: str) -> tuple[bool, str]:
    """Exécute le collecteur moteur partagé pour une session déjà démarrée."""
    collector = cfg.BASE_DIR / "scripts" / "crontab-scheduler.py"
    try:
        collected = await _run_subprocess(
            [os.sys.executable, str(collector), "--keepalive-profile", profile],
            text=True,
            timeout=130,
        )
    except Exception as exc:
        logger.warning("keepalive collection failed for %s: %s", profile, exc)
        return False, str(exc)
    if collected.returncode != 0:
        detail = collected.stderr.strip()
        logger.warning("keepalive collection failed for %s: %s", profile, detail)
        return False, detail
    return True, ""


def _archive_keepalive_marker(path: Path) -> None:
    """Archive un marqueur opposé sans suppression définitive."""
    if not path.exists():
        return
    removed_dir = cfg.BASE_DIR / "removed"
    removed_dir.mkdir(exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    destination = removed_dir / f"{stamp}_{path.name}"
    suffix = 1
    while destination.exists():
        destination = removed_dir / f"{stamp}_{suffix}_{path.name}"
        suffix += 1
    path.rename(destination)


def _inherits_global(prompts_dir: Path, agent_id: str, ext: str) -> bool:
    """True si l'agent n'a ni override propre ni override de groupe."""
    own = _find_agent_config(prompts_dir, agent_id, ext)
    if own and (own.is_symlink() or (ext == "effort" and own.exists())):
        return False
    if "-" in agent_id:
        parent = prompts_dir / f"{agent_id.split('-')[0]}.{ext}"
        if parent.is_symlink() or (ext == "effort" and parent.exists()):
            return False
    return True


def _global_affected(agents: list[dict], prompts_dir: Path, ext: str) -> list[str]:
    return [a["id"] for a in agents if _inherits_global(prompts_dir, a["id"], ext)]


@router.post("/api/config/advisor")
async def set_advisor(data: AdvisorUpdate):
    """Écrit ou retire le modèle d'advisor d'un agent.

    Endpoint distinct de /api/config/logins-models, qui porte le préflight
    Codex, l'application à chaud et `restart_required` : rien de tout cela ne
    s'applique ici, et les y mêler fragiliserait une bascule de moteur.

    L'advisor est propre au moteur claude, donc seuls les modèles claude sont
    acceptés. Un agent sous codex garde le réglage en base mais le GET renvoie
    "" pour lui — il redeviendra visible s'il repasse sous claude.
    """
    prompts_dir = cfg.BASE_DIR / "prompts"

    if data.agent_id != "default" and not cfg.is_valid_agent_id(data.agent_id):
        raise HTTPException(status_code=400, detail="invalid agent_id")
    if data.value and not re.match(r'^[a-zA-Z0-9_.-]+$', data.value):
        raise HTTPException(status_code=400, detail="invalid value")
    if data.agent_id == "default" and not data.confirm_global:
        raise HTTPException(
            status_code=409,
            detail="global default change requires confirm_global=true")

    catalog = _advisor_catalog(prompts_dir)
    if data.value and data.value not in catalog:
        raise HTTPException(
            status_code=400,
            detail=f"advisor must be one of {', '.join(catalog) or '(catalogue vide)'}")

    # Même résolution que la lecture : répertoire de l'agent d'abord.
    path, prefix = _link_path_for(prompts_dir, data.agent_id, "advisor")
    if not data.value:
        # "" = aucun advisor. Sur un agent, c'est aussi la levée de l'override :
        # le fichier disparaît et la cascade reprend. Sur le défaut global, il
        # n'y a rien au-dessus, donc on écrit le vide explicitement.
        removed = False
        for candidate in {path, prompts_dir / f"{data.agent_id}.advisor"}:
            if candidate.is_symlink() or candidate.exists():
                candidate.unlink()
                removed = True
        if data.agent_id == "default":
            (prompts_dir / "default.advisor").write_text("\n")
        status = "removed" if removed else "unchanged"
    else:
        # Symlink vers l'entrée du catalogue, comme un override .model.
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_symlink() or path.exists():
            path.unlink()
        path.symlink_to(f"{prefix}{data.value}.advisor")
        status = "updated"

    # Application À CHAUD, comme /effort : le fichier seul ne change rien au
    # CLI déjà lancé. Retirer l'override applique la valeur héritée.
    applied = False
    reason = "défaut global enregistré — sessions actives inchangées"
    if data.agent_id != "default":
        # Contenu final de la chaîne de symlinks : l'identifiant du .model.
        effective = engines.resolve_agent_config(
            prompts_dir, data.agent_id, "advisor", "")
        applied, reason = await _apply_advisor_to_live_tui(
            prompts_dir, data.agent_id, effective)
    return {"status": status, "agent_id": data.agent_id,
            "advisor": data.value, "applied": applied,
            "deferred": not applied,
            **({"reason": reason} if not applied else {})}


# Une seule séquence de touches à la fois par TUI. Sans verrou, modèle/effort
# et advisor envoyés coup sur coup s'entrelaçaient dans le même composer :
# « /advisor claude-fable-5-1/effort max » ×3 sur agent-000 (mx3, 2026-10-08).
_tui_locks: dict[str, asyncio.Lock] = {}


def _tui_lock(session: str) -> asyncio.Lock:
    lock = _tui_locks.get(session)
    if lock is None:
        lock = _tui_locks[session] = asyncio.Lock()
    return lock


def _read_ultracode_file(path: Path) -> str:
    """« on » / « off » si le fichier existe et est valide, « » sinon."""
    try:
        value = path.read_text().strip().lower()
    except OSError:
        return ""
    return value if value in ("on", "off") else ""


async def _apply_ultracode_to_live_tui(prompts_dir: Path, agent_id: str, state_value: str):
    """Envoie `/effort ultracode on|off` au TUI d'une session vivante et libre."""
    session = f"agent-{agent_id}"
    alive = await _run_subprocess(["tmux", "has-session", "-t", session])
    if alive.returncode != 0:
        return False, "session absente"
    model_id = _effective_model_id(prompts_dir, agent_id)
    cli = engines.engine_for_model(model_id)
    if cli != "claude" or not engines.ultracode_supported(model_id):
        return False, f"ultracode sans effet sur {model_id or cli}"
    if state.redis_pool:
        try:
            pane = await state.redis_pool.hget(f"agent:{agent_id}", "pane_state")
            if pane and json.loads(pane).get("busy"):
                return False, "agent occupé — effectif au prochain démarrage"
        except Exception:
            pass
    async with _tui_lock(session):
        res = await _run_subprocess(
            ["bash", "-c",
             'source "$1/scripts/engines.sh" && engine_apply_ultracode "$2" "$3" "$4"',
             "_", str(cfg.BASE_DIR), session, cli, state_value],
            timeout=20,
        )
    if res.returncode == 0:
        return True, ""
    detail = (res.stderr or "").strip() if isinstance(res.stderr, str) else ""
    return False, detail or "échec de /effort ultracode (voir logs)"


@router.post("/api/config/ultracode")
async def update_ultracode(data: UltracodeUpdate):
    """Interrupteur Ultracode d'un agent claude (décision opérateur, 2026-10-09).

    Indépendant du niveau d'effort : `/effort <niveau>` ne le change jamais
    et le CLI ne le persiste pas — le fichier .ultracode le renvoie à chaque
    démarrage (agent.sh / infra.sh) et à chaud ici.
    """
    prompts_dir = cfg.BASE_DIR / "prompts"
    if data.agent_id != "default" and not cfg.is_valid_agent_id(data.agent_id):
        raise HTTPException(status_code=400, detail="invalid agent_id")
    if data.agent_id == "default" and not data.confirm_global:
        raise HTTPException(status_code=409, detail="global default change requires confirm_global=true")
    value = (data.value or "").strip().lower()
    if value not in ("on", "off", ""):
        raise HTTPException(status_code=400, detail="value must be on, off or empty")

    root_path = prompts_dir / f"{data.agent_id}.ultracode"
    ultracode_path, _ = _link_path_for(prompts_dir, data.agent_id, "ultracode")
    status = "updated"
    if value == "":
        if data.agent_id == "default":
            raise HTTPException(status_code=400, detail="cannot remove default ultracode")
        for p in {ultracode_path, root_path}:
            if p.exists() or p.is_symlink():
                p.unlink()
        status = "removed"
        value = engines.resolve_agent_config(
            prompts_dir, data.agent_id, "ultracode", "off").strip().lower() or "off"
    else:
        if data.agent_id != "default":
            model_id = _effective_model_id(prompts_dir, data.agent_id)
            if not engines.ultracode_supported(model_id):
                raise HTTPException(
                    status_code=400,
                    detail=f"ultracode indisponible pour le modèle '{model_id or 'unknown'}'")
        ultracode_path.parent.mkdir(parents=True, exist_ok=True)
        ultracode_path.write_text(value + "\n")
        if ultracode_path != root_path and (root_path.exists() or root_path.is_symlink()):
            root_path.unlink()

    applied = False
    reason = ("défaut global enregistré — sessions actives inchangées"
              if data.agent_id == "default" else "session absente")
    if data.agent_id != "default":
        applied, reason = await _apply_ultracode_to_live_tui(prompts_dir, data.agent_id, value)
    return {
        "status": status,
        "agent_id": data.agent_id,
        "ultracode": value,
        "applied": applied,
        "deferred": not applied,
        **({"reason": reason} if not applied else {}),
    }


def _read_autocompact_file(path: Path) -> str:
    """Valeur /autocompact si le fichier existe et est valide, « » sinon."""
    try:
        value = path.read_text().strip().lower()
    except OSError:
        return ""
    return value if value in engines.AUTOCOMPACT_CHOICES else ""


async def _live_claude_session(prompts_dir: Path, agent_id: str):
    """(session, model_id, None) si le TUI claude tourne et est libre, sinon
    (None, None, raison)."""
    session = f"agent-{agent_id}"
    alive = await _run_subprocess(["tmux", "has-session", "-t", session])
    if alive.returncode != 0:
        return None, None, "session absente"
    model_id = _effective_model_id(prompts_dir, agent_id)
    if engines.engine_for_model(model_id) != "claude":
        return None, None, f"sans effet sur {model_id or 'ce moteur'}"
    if state.redis_pool:
        try:
            pane = await state.redis_pool.hget(f"agent:{agent_id}", "pane_state")
            if pane and json.loads(pane).get("busy"):
                return None, None, "agent occupé — effectif au prochain démarrage"
        except Exception:
            pass
    return session, model_id, None


async def _apply_autocompact_to_live_tui(prompts_dir: Path, agent_id: str, value: str):
    """Envoie `/autocompact <valeur>` au TUI d'une session claude vivante et libre."""
    session, _model_id, reason = await _live_claude_session(prompts_dir, agent_id)
    if session is None:
        return False, reason
    async with _tui_lock(session):
        res = await _run_subprocess(
            ["bash", "-c",
             'source "$1/scripts/engines.sh" && engine_apply_autocompact "$2" "$3" "$4"',
             "_", str(cfg.BASE_DIR), session, "claude", value],
            timeout=20,
        )
    if res.returncode == 0:
        return True, ""
    detail = (res.stderr or "").strip() if isinstance(res.stderr, str) else ""
    return False, detail or "échec de /autocompact (voir logs)"


def _effective_autocompact(prompts_dir: Path, agent_id: str) -> str:
    value = engines.resolve_agent_config(
        prompts_dir, agent_id, "autocompact", engines.AUTOCOMPACT_DEFAULT)
    value = (value or "").strip().lower()
    return value if value in engines.AUTOCOMPACT_CHOICES else engines.AUTOCOMPACT_DEFAULT


@router.post("/api/config/autocompact")
async def update_autocompact(data: AutocompactUpdate):
    """Seuil /autocompact d'un agent claude (défaut « auto »).

    Le CLI l'enregistre par modèle dans le settings.json du PROFIL : deux
    agents sur le même profil et le même modèle partagent donc la valeur
    réellement en vigueur. Le fichier .autocompact la renvoie à chaque
    démarrage (agent.sh / infra.sh), après chaque /model, et à chaud ici.
    """
    prompts_dir = cfg.BASE_DIR / "prompts"
    if data.agent_id != "default" and not cfg.is_valid_agent_id(data.agent_id):
        raise HTTPException(status_code=400, detail="invalid agent_id")
    if data.agent_id == "default" and not data.confirm_global:
        raise HTTPException(status_code=409, detail="global default change requires confirm_global=true")
    value = (data.value or "").strip().lower()
    if value and value not in engines.AUTOCOMPACT_CHOICES:
        raise HTTPException(
            status_code=400,
            detail=f"value must be one of {', '.join(engines.AUTOCOMPACT_CHOICES)} or empty")

    root_path = prompts_dir / f"{data.agent_id}.autocompact"
    autocompact_path, _ = _link_path_for(prompts_dir, data.agent_id, "autocompact")
    status = "updated"
    if value == "":
        if data.agent_id == "default":
            raise HTTPException(status_code=400, detail="cannot remove default autocompact")
        for p in {autocompact_path, root_path}:
            if p.exists() or p.is_symlink():
                p.unlink()
        status = "removed"
        value = _effective_autocompact(prompts_dir, data.agent_id)
    else:
        if data.agent_id != "default":
            model_id = _effective_model_id(prompts_dir, data.agent_id)
            if not engines.autocompact_supported(model_id):
                raise HTTPException(
                    status_code=400,
                    detail=f"autocompact indisponible pour le modèle '{model_id or 'unknown'}'")
        autocompact_path.parent.mkdir(parents=True, exist_ok=True)
        autocompact_path.write_text(value + "\n")
        if autocompact_path != root_path and (root_path.exists() or root_path.is_symlink()):
            root_path.unlink()

    applied = False
    reason = ("défaut global enregistré — sessions actives inchangées"
              if data.agent_id == "default" else "session absente")
    if data.agent_id != "default":
        applied, reason = await _apply_autocompact_to_live_tui(prompts_dir, data.agent_id, value)
    return {
        "status": status,
        "agent_id": data.agent_id,
        "autocompact": value,
        "applied": applied,
        "deferred": not applied,
        **({"reason": reason} if not applied else {}),
    }


async def _apply_advisor_to_live_tui(prompts_dir: Path, agent_id: str,
                                     advisor: str):
    """Envoie `/advisor <model_id|off>` au TUI d'une session vivante et libre."""
    session = f"agent-{agent_id}"
    alive = await _run_subprocess(["tmux", "has-session", "-t", session])
    if alive.returncode != 0:
        return False, "session absente"
    cli = engines.engine_for_model(_effective_model_id(prompts_dir, agent_id))
    if cli != "claude":
        return False, f"advisor sans effet sous {cli}"
    if state.redis_pool:
        try:
            pane = await state.redis_pool.hget(f"agent:{agent_id}", "pane_state")
            if pane and json.loads(pane).get("busy"):
                return False, "agent occupé — effectif au prochain démarrage"
        except Exception:
            pass
    async with _tui_lock(session):
        res = await _run_subprocess(
            ["bash", "-c",
             'source "$1/scripts/engines.sh" && engine_apply_advisor "$2" "$3" "$4"',
             "_", str(cfg.BASE_DIR), session, cli, advisor],
            timeout=30,
        )
    if res.returncode == 0:
        return True, ""
    detail = (res.stderr or "").strip() if isinstance(res.stderr, str) else ""
    return False, detail or "échec de la commande /advisor (voir logs)"


def _advisor_catalog(prompts_dir: Path) -> list[str]:
    """Catalogue dynamique des advisors : `ls prompts/*.advisor`.

    Une entrée est un symlink <nom>.advisor → <nom>.model. Sont exclus le
    défaut global et les overrides d'agent posés à plat (300.advisor →
    fable-5-2.advisor). Aucune liste figée : le CLI dit ce qu'il refuse.
    """
    return sorted(
        p.stem for p in prompts_dir.glob("*.advisor")
        if p.stem != "default"
        and not (p.is_symlink() and os.readlink(p).endswith(".advisor"))
    )


def _read_advisor(path: Path, allowed) -> str:
    """Advisor lu depuis un .advisor, "" si absent ou hors catalogue.

    Un override est un symlink vers <nom>.advisor ; un ancien fichier texte
    contenant le nom (fable-5-2) reste lisible.
    """
    try:
        if path.is_symlink():
            value = Path(os.readlink(path)).name.removesuffix(".advisor")
        elif path.exists():
            value = path.read_text().strip()
        else:
            return ""
        return value if value in allowed else ""
    except OSError:
        return ""


@router.get("/api/config/logins-models")
async def get_logins_models():
    """Return available logins, models, defaults, and per-agent assignments."""
    prompts_dir = cfg.BASE_DIR / "prompts"

    # Collect non-symlink .login and .model files
    logins = sorted(
        f.stem for f in prompts_dir.glob("*.login")
        if not f.is_symlink() and f.stem.startswith("login")
    )
    models = sorted(
        f.stem for f in prompts_dir.glob("*.model")
        if not f.is_symlink() and f.stem != "default"
    )
    clis = list(ENGINES)

    # Identifiant réel porté par chaque fichier *.model — sert au garde-fou
    # de compatibilité modèle↔moteur côté UI.
    model_ids = {}
    for name in models:
        try:
            model_ids[name] = (prompts_dir / f"{name}.model").read_text().strip()
        except OSError:
            model_ids[name] = ""

    # Read default effort (H = high ; avant 2026-10-09 la lettre était M)
    default_effort = engines.EFFORT_DEFAULT
    de = prompts_dir / "default.effort"
    if de.exists():
        default_effort = de.read_text().strip() or engines.EFFORT_DEFAULT
    default_ultracode = _read_ultracode_file(prompts_dir / "default.ultracode") or "off"
    default_autocompact = (_read_autocompact_file(prompts_dir / "default.autocompact")
                           or engines.AUTOCOMPACT_DEFAULT)

    # Advisor : réglage propre au moteur claude, choisi dans le catalogue
    # prompts/*.advisor (symlinks vers *.model). "" = aucun advisor.
    advisor_models = _advisor_catalog(prompts_dir)
    default_advisor = _read_advisor(prompts_dir / "default.advisor", advisor_models)

    # Resolve default symlinks
    default_login = ""
    dl = prompts_dir / "default.login"
    if dl.is_symlink():
        target = os.readlink(dl)
        default_login = Path(target).stem  # "claude1a.login" -> "claude1a"
    elif dl.exists():
        default_login = logins[0] if logins else ""

    default_model = ""
    dm = prompts_dir / "default.model"
    if dm.is_symlink():
        target = os.readlink(dm)
        default_model = Path(target).stem
    elif dm.exists():
        default_model = models[0] if models else ""

    # E1 : moteur par défaut. Absence de prompts/default.cli = installation
    # antérieure à E1 → `claude`, comportement historique strictement inchangé.
    default_cli = ENGINE_DEFAULT
    dc = prompts_dir / "default.cli"
    if dc.is_symlink():
        default_cli = Path(os.readlink(dc)).stem
    elif dc.exists():
        default_cli = dc.read_text().strip() or ENGINE_DEFAULT

    # Gather agent IDs from cache + directory scan
    agent_ids = set()
    x45_base_ids = set()  # bare IDs that are compound groups (mono-pair/x45/z21)
    for a in state._cache.get("agents", []):
        agent_ids.add(a["id"])
    # Scan prompts/ directories — detect type from agent.type symlink
    for f in prompts_dir.iterdir():
        if not f.is_dir() or not re.match(r'^\d{3}', f.name):
            continue
        base_id = f.name[:3]
        # Read agent.type to determine kind
        type_link = f / "agent.type"
        agent_type = ""
        if type_link.is_symlink():
            agent_type = Path(os.readlink(type_link)).stem.replace("agent_", "")
        mono_pair = f / "mono-pair.json"
        if agent_type == "mono" and mono_pair.is_file():
            # v3.2 : un mono est un groupe de deux agents (principal +
            # Contradictor), pas une session nue portant le préfixe.
            x45_base_ids.add(base_id)
            try:
                pair = json.loads(mono_pair.read_text())
            except (OSError, json.JSONDecodeError):
                pair = {}
            for member in (pair.get("main"), pair.get("contradictor")):
                if member and re.fullmatch(r'\d{3}-\d{3}', str(member)):
                    agent_ids.add(str(member))
        elif agent_type == "mono":
            agent_ids.add(base_id)
        elif agent_type in ("x45", "z21"):
            x45_base_ids.add(base_id)
            for sf in f.iterdir():
                sm = re.match(r'^(\d{3}-\d{3})-system\.md$', sf.name)
                if sm:
                    agent_ids.add(sm.group(1))
                # Remote agents: .remote files (e.g. 390-190.remote)
                rm = re.match(r'^(\d{3}-\d{3})\.remote$', sf.name)
                if rm:
                    agent_ids.add(rm.group(1))
        else:
            # Legacy: no agent.type — check for compound system.md files
            has_compound = any(re.match(r'^\d{3}-\d{3}-system\.md$', sf.name) for sf in f.iterdir())
            if has_compound:
                x45_base_ids.add(base_id)
                for sf in f.iterdir():
                    sm = re.match(r'^(\d{3}-\d{3})-system\.md$', sf.name)
                    if sm:
                        agent_ids.add(sm.group(1))
            else:
                agent_ids.add(base_id)
    # Remove bare IDs that are compound groups (they use member sessions).
    agent_ids -= x45_base_ids

    # Build per-agent config
    agents = []
    for aid in sorted(agent_ids, key=lambda x: tuple(int(p) for p in x.split("-"))):
        # For compound IDs (301-101), try x45 dir first, then prompts/, then parent (301)
        parent_id = aid.split("-")[0] if "-" in aid else None
        # Un override ambigu (répertoires dupliqués hors API) dégrade la
        # SEULE ligne concernée vers les défauts + config_error ; jamais
        # de 500 global sur le panneau.
        config_error = ""
        try:
            login_file = _find_agent_config(prompts_dir, aid, "login")
            model_file = _find_agent_config(prompts_dir, aid, "model")
            effort_override = _find_agent_config(prompts_dir, aid, "effort")
            advisor_file = _find_agent_config(prompts_dir, aid, "advisor")
        except AmbiguousAgentConfig as exc:
            login_file = model_file = effort_override = advisor_file = None
            config_error = str(exc)

        if login_file and login_file.is_symlink():
            agent_login = Path(os.readlink(login_file)).stem
            login_source = "override"
        elif parent_id and (prompts_dir / f"{parent_id}.login").is_symlink():
            agent_login = Path(os.readlink(prompts_dir / f"{parent_id}.login")).stem
            login_source = "default"
        else:
            agent_login = default_login
            login_source = "default"

        if model_file and model_file.is_symlink():
            agent_model = Path(os.readlink(model_file)).stem
            model_source = "override"
        elif parent_id and (prompts_dir / f"{parent_id}.model").is_symlink():
            agent_model = Path(os.readlink(prompts_dir / f"{parent_id}.model")).stem
            model_source = "default"
        else:
            agent_model = default_model
            model_source = "default"

        model_id = model_ids.get(agent_model, "")
        agent_cli = "codex" if model_id.startswith("gpt-") else "claude"
        cli_source = "model"

        effort_file = effort_override or prompts_dir / f"{aid}.effort"
        if effort_file.exists():
            agent_effort = effort_file.read_text().strip()
            effort_source = "override"
        elif parent_id and (prompts_dir / f"{parent_id}.effort").exists():
            agent_effort = (prompts_dir / f"{parent_id}.effort").read_text().strip()
            effort_source = "default"
        else:
            agent_effort = default_effort
            effort_source = "default"

        # Ultracode : même cascade que .effort (agent, groupe parent, défaut).
        ultracode_override, _ = _link_path_for(prompts_dir, aid, "ultracode")
        agent_ultracode, ultracode_source = None, "default"
        for candidate in (ultracode_override, prompts_dir / f"{aid}.ultracode"):
            agent_ultracode = _read_ultracode_file(candidate)
            if agent_ultracode:
                ultracode_source = "override"
                break
        if not agent_ultracode and parent_id:
            agent_ultracode = _read_ultracode_file(prompts_dir / f"{parent_id}.ultracode")
        agent_ultracode = agent_ultracode or default_ultracode

        # Autocompact : même cascade (agent, groupe parent, défaut « auto »).
        agent_autocompact, autocompact_source = "", "default"
        try:
            autocompact_override, _ = _link_path_for(prompts_dir, aid, "autocompact")
        except AmbiguousAgentConfig:
            autocompact_override = prompts_dir / f"{aid}.autocompact"
        for candidate in (autocompact_override, prompts_dir / f"{aid}.autocompact"):
            agent_autocompact = _read_autocompact_file(candidate)
            if agent_autocompact:
                autocompact_source = "override"
                break
        if not agent_autocompact and parent_id:
            agent_autocompact = _read_autocompact_file(
                prompts_dir / f"{parent_id}.autocompact")
        agent_autocompact = agent_autocompact or default_autocompact

        # Advisor : même cascade que .effort — override de l'agent, puis du
        # groupe parent, puis le défaut global. Non pertinent sous codex.
        # advisor_file vient du try ci-dessus : un override ambigu dégrade
        # cette ligne vers les défauts, il ne fait pas tomber le panneau.
        if advisor_file is not None:
            agent_advisor = _read_advisor(advisor_file, advisor_models)
            advisor_source = "override"
        elif parent_id and (prompts_dir / f"{parent_id}.advisor").exists():
            agent_advisor = _read_advisor(
                prompts_dir / f"{parent_id}.advisor", advisor_models)
            advisor_source = "default"
        else:
            agent_advisor = default_advisor
            advisor_source = "default"

        entry = {
            "id": aid,
            "login": agent_login,
            "login_source": login_source,
            "model": agent_model,
            "model_source": model_source,
            "cli": agent_cli,
            "cli_source": cli_source,
            "effort": agent_effort,
            "effort_source": effort_source,
            "effort_levels": _effort_levels_for_model(model_id),
            "ultracode": agent_ultracode,
            "ultracode_source": ultracode_source,
            "ultracode_supported": agent_cli == "claude" and engines.ultracode_supported(model_id),
            "autocompact": agent_autocompact,
            "autocompact_source": autocompact_source,
            "autocompact_supported": agent_cli == "claude",
            "advisor": agent_advisor if agent_cli == "claude" else "",
            "advisor_source": advisor_source,
        }
        if config_error:
            entry["config_error"] = config_error
        agents.append(entry)

    # Detect group types from agent.type symlink (mono-pair compris).
    groups = []
    for base_id in sorted(x45_base_ids, key=int):
        x45_dir = _resolve_prompts_dir(prompts_dir, base_id)
        if not x45_dir:
            continue
        type_link = x45_dir / "agent.type"
        if type_link.is_symlink():
            group_type = Path(os.readlink(type_link)).stem.replace("agent_", "")
        else:
            group_type = "x45"
        # Collect agent IDs belonging to this group
        group_agents = [a["id"] for a in agents if a["id"].startswith(f"{base_id}-")]
        groups.append({
            "id": base_id,
            "type": group_type,
            "name": x45_dir.name,
            "agents": group_agents,
        })

    return {
        "logins": logins,
        "models": models,
        "clis": clis,
        "model_ids": model_ids,
        "engine_model_prefix": ENGINE_MODEL_PREFIX,
        "default_login": default_login,
        "default_model": default_model,
        "default_cli": default_cli,
        "default_effort": default_effort,
        "default_effort_levels": _effort_levels_for_model(
            model_ids.get(default_model, "")),
        "default_ultracode": default_ultracode,
        "default_ultracode_supported": engines.ultracode_supported(
            model_ids.get(default_model, "")),
        "autocompact_choices": list(engines.AUTOCOMPACT_CHOICES),
        "default_autocompact": default_autocompact,
        "default_autocompact_supported": engines.autocompact_supported(
            model_ids.get(default_model, "")),
        "advisor_models": advisor_models,
        "default_advisor": default_advisor,
        "agents": agents,
        "groups": groups,
        "default_affected": {
            ext: _global_affected(agents, prompts_dir, ext)
            for ext in ("login", "model", "effort")
        },
    }


def _effective_cli(prompts_dir: Path, agent_id: str) -> str:
    """Moteur effectif d'un agent (override > parent x45 > default)."""
    if agent_id != "default":
        f = _find_agent_config(prompts_dir, agent_id, "cli")
        if f and f.is_symlink():
            return Path(os.readlink(f)).stem
        if "-" in agent_id:
            parent = prompts_dir / f"{agent_id.split('-')[0]}.cli"
            if parent.is_symlink():
                return Path(os.readlink(parent)).stem
    dc = prompts_dir / "default.cli"
    if dc.is_symlink():
        return Path(os.readlink(dc)).stem
    if dc.exists():
        return dc.read_text().strip() or ENGINE_DEFAULT
    return ENGINE_DEFAULT


def _effective_model_id(prompts_dir: Path, agent_id: str) -> str:
    """ID de modèle effectif d'un agent, ou ''.

    Reproduit EXACTEMENT la cascade du GET /api/config/logins-models :
    override agent → override parent (x45/z21) → default. Une cascade
    divergente ferait valider une combinaison que agent.sh refuserait ensuite.
    """
    f = None
    if agent_id != "default":
        f = _find_agent_config(prompts_dir, agent_id, "model")
        if not (f and f.is_symlink()):
            f = None
            if "-" in agent_id:
                parent = prompts_dir / f"{agent_id.split('-')[0]}.model"
                if parent.is_symlink():
                    f = parent
    if f is None:
        f = prompts_dir / "default.model"
    try:
        return f.resolve().read_text().strip()
    except OSError:
        return ""


def _guard_engine_model_compat(prompts_dir: Path, data: LoginModelUpdate) -> None:
    """The model selects the engine; neutral login slots are always compatible."""
    return None


_profile_engine = engines.profile_engine
PROFILE_RE = re.compile(engines.PROFILE_RE)
# E1 : la capacité d'effort d'un modèle vit dans la couche moteur.
_effort_levels_for_model = engines.effort_levels_for_model


def _config_owner_dir(prompts_dir: Path, agent_id: str) -> Path | None:
    """Directory already owning this agent's model/login/effort overrides."""
    owners = set()
    for ext in ("model", "login", "effort", "cli"):
        path = _find_agent_config(prompts_dir, agent_id, ext)
        if path is not None and path.parent != prompts_dir:
            owners.add(path.parent)
    if len(owners) > 1:
        raise AmbiguousAgentConfig(
            f"{agent_id}: config split across directories: "
            + ", ".join(str(path) for path in sorted(owners))
        )
    return next(iter(owners), None)


def _link_path_for(prompts_dir: Path, agent_id: str, ext: str):
    """Chemin du symlink d'override + cible relative — MIROIR de
    _find_agent_config : le répertoire de l'agent (mono comme x45/z21) a
    priorité sur prompts/. Écrire à plat quand l'agent a un répertoire
    produirait un override FANTÔME : le lien du répertoire (ex.
    160-create-x45/160.model → ../default.model) le masque à la lecture
    ET au démarrage (resolve_config d'agent.sh a le même ordre)."""
    if agent_id != "default":
        existing = _find_agent_config(prompts_dir, agent_id, ext)
        if existing is not None:
            prefix = "" if existing.parent == prompts_dir else "../"
            return existing, prefix
        owner = _config_owner_dir(prompts_dir, agent_id)
        if owner is not None:
            return owner / f"{agent_id}.{ext}", "../"
        base_id = agent_id.split("-")[0]
        agent_dir = _resolve_prompts_dir(prompts_dir, base_id)
        if agent_dir:
            return agent_dir / f"{agent_id}.{ext}", "../"
    return prompts_dir / f"{agent_id}.{ext}", ""


def _write_override(prompts_dir: Path, agent_id: str, ext: str, value: str):
    """Pose (ou remplace) le symlink d'override <agent_id>.<ext> → <value>.<ext>."""
    link_path, prefix = _link_path_for(prompts_dir, agent_id, ext)
    target = prompts_dir / f"{value}.{ext}"
    if not target.exists() or target.is_symlink():
        raise HTTPException(status_code=400, detail=f"target {value}.{ext} not found")
    if link_path.is_symlink() or link_path.exists():
        link_path.unlink()
    link_path.symlink_to(f"{prefix}{value}.{ext}")


@router.post("/api/config/engine")
async def update_agent_engine(data: AgentEngineUpdate):
    """E1 — Bascule ATOMIQUE moteur + modèle (+ profil) d'un agent.

    Sans cet endpoint, le garde-fou de compatibilité crée un interblocage :
    un agent `claude` + modèle `claude-*` ne peut passer à `codex` + `gpt-*`
    ni en changeant le moteur d'abord (moteur codex sur modèle claude → 400),
    ni le modèle d'abord (modèle gpt sur moteur claude → 400).

    Ici le TRIPLET est validé d'un bloc, puis écrit. Si une écriture échoue,
    les précédentes sont annulées (l'état partiel serait pire que l'échec :
    agent.sh refuserait de démarrer l'agent).
    """
    prompts_dir = cfg.BASE_DIR / "prompts"

    if data.agent_id != "default" and not cfg.is_valid_agent_id(data.agent_id):
        raise HTTPException(status_code=400, detail="invalid agent_id")
    if data.cli not in ENGINES:
        raise HTTPException(
            status_code=400,
            detail=f"unknown engine '{data.cli}' (expected: {', '.join(ENGINES)})",
        )
    for v in (data.model, data.login):
        if v is not None and not re.match(r"^[a-zA-Z0-9_.-]+$", v):
            raise HTTPException(status_code=400, detail="invalid value")

    # 1. Cohérence modèle ↔ moteur
    try:
        model_id = (prompts_dir / f"{data.model}.model").read_text().strip()
    except OSError:
        raise HTTPException(status_code=400, detail=f"target {data.model}.model not found")
    if not _model_matches_engine(model_id, data.cli):
        raise HTTPException(
            status_code=400,
            detail=(
                f"model '{model_id}' is incompatible with engine '{data.cli}' "
                f"(expected prefix '{ENGINE_MODEL_PREFIX.get(data.cli, '?')}')"
            ),
        )

    # 2. Cohérence profil ↔ moteur (un profil codex en CLAUDE_CONFIG_DIR = auth cassée)
    if data.login:
        if not PROFILE_RE.match(data.login):
            raise HTTPException(status_code=400, detail="invalid login profile name")
        if _profile_engine(data.login) != data.cli:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"login profile '{data.login}' does not belong to engine "
                    f"'{data.cli}' (expected a '{data.cli}*' profile)"
                ),
            )

    # 3. Écriture atomique (rollback des symlinks déjà posés en cas d'échec)
    written = []
    try:
        for ext, value in (("cli", data.cli), ("model", data.model), ("login", data.login)):
            if value is None:
                continue
            link_path, _ = _link_path_for(prompts_dir, data.agent_id, ext)
            previous = os.readlink(link_path) if link_path.is_symlink() else None
            _write_override(prompts_dir, data.agent_id, ext, value)
            written.append((link_path, previous))
    except Exception:
        for link_path, previous in reversed(written):
            if link_path.is_symlink() or link_path.exists():
                link_path.unlink()
            if previous is not None:
                link_path.symlink_to(previous)
        raise

    return {
        "status": "updated",
        "agent_id": data.agent_id,
        "cli": data.cli,
        "model": data.model,
        "login": data.login,
    }


async def _apply_to_live_tui(prompts_dir: Path, agent_id: str,
                             effort_level: str, send_model: bool = False):
    """Applique modèle et/ou effort au TUI d'une session vivante et libre.

    Retourne `(applied, reason)`. N'est appelée QUE lorsque le moteur ne
    change pas : le CLI déjà lancé sait changer de modèle et d'effort par
    ses propres commandes. Un changement de moteur, lui, exige un
    redémarrage — jamais automatique, c'est une décision de l'opérateur.
    """
    session = f"agent-{agent_id}"
    alive = await _run_subprocess(["tmux", "has-session", "-t", session])
    if alive.returncode != 0:
        return False, "session absente"
    busy = False
    if state.redis_pool:
        try:
            pane = await state.redis_pool.hget(f"agent:{agent_id}", "pane_state")
            busy = bool(json.loads(pane).get("busy")) if pane else False
        except Exception:
            busy = False
    if busy:
        return False, "agent occupé — effectif au prochain démarrage"
    model_id = _effective_model_id(prompts_dir, agent_id)
    cli = engines.engine_for_model(model_id)
    # Codex passe toujours par son picker (modèle et niveau dans le même
    # flux) ; Claude ne reçoit `/model` que si le modèle change vraiment.
    model_arg = model_id if (send_model or cli == "codex") else ""
    async with _tui_lock(session):
        res = await _run_subprocess(
            ["bash", "-c",
             'source "$1/scripts/engines.sh" && engine_apply_model_effort "$2" "$3" "$4" "$5"',
             "_", str(cfg.BASE_DIR), session, cli, model_arg, effort_level],
            timeout=40,
        )
    if res.returncode == 0:
        return True, ""
    return False, "échec de la commande TUI (voir logs)"


@router.post("/api/config/logins-models")
async def update_login_model(data: LoginModelUpdate):
    """Create or remove a login/model symlink override for an agent.

    Modèle à moteur constant (`claude-*`→`claude-*`, `gpt-*`→`gpt-*`) :
    appliqué à chaud, l'agent garde sa session et sa mémoire. Changement de
    moteur ou de profil de login : enregistré seulement, avec
    `restart_required` — le redémarrage appartient à l'opérateur et n'est
    JAMAIS déclenché automatiquement.
    """
    prompts_dir = cfg.BASE_DIR / "prompts"

    if data.type not in ("login", "model"):
        raise HTTPException(status_code=400, detail="type must be 'login' or 'model'")

    # E1 : un moteur inconnu ne doit jamais atteindre agent.sh
    if data.type == "cli" and data.value and data.value not in ENGINES:
        raise HTTPException(
            status_code=400,
            detail=f"unknown engine '{data.value}' (expected: {', '.join(ENGINES)})",
        )

    # Validate agent_id format
    if data.agent_id != "default" and not cfg.is_valid_agent_id(data.agent_id):
        raise HTTPException(status_code=400, detail="invalid agent_id")

    # Validate data.value (prevent path traversal)
    if data.value and not re.match(r'^[a-zA-Z0-9_.-]+$', data.value):
        raise HTTPException(status_code=400, detail="invalid value")

    if data.agent_id == "default" and not data.confirm_global:
        raise HTTPException(status_code=409, detail="global default change requires confirm_global=true")

    # Une bascule globale vers Codex ne doit pas rendre tous les héritants
    # indémarrables : sonder le profil ChatGPT effectif avant toute écriture.
    if data.agent_id == "default" and data.value:
        if data.type == "model":
            try:
                model_id = (prompts_dir / f"{data.value}.model").read_text().strip()
            except OSError:
                raise HTTPException(status_code=400, detail=f"target {data.value}.model not found")
        else:
            model_id = _effective_model_id(prompts_dir, "default")
        if engines.engine_for_model(model_id) == "codex":
            login_link = prompts_dir / "default.login"
            login_slot = data.value if data.type == "login" else (
                Path(os.readlink(login_link)).stem if login_link.is_symlink() else "login1a"
            )
            slot = re.sub(r"^(?:login|claude|codex)", "", login_slot)
            profile = f"codex{slot}"
            check = await _run_subprocess(
                ["bash", "-c",
                 'source "$1/scripts/engines.sh" && engine_codex_preflight "$1/login" "$2"',
                 "_", str(cfg.BASE_DIR), profile],
                text=True, timeout=20,
            )
            if check.returncode != 0:
                raise HTTPException(
                    status_code=409,
                    detail=(f"profil {profile} non connecté avec ChatGPT; exécuter "
                            f"CODEX_HOME={cfg.BASE_DIR}/login/{profile} codex login"),
                )

    # Moteur AVANT écriture : c'est lui, pas le modèle, qui décide si le
    # changement est applicable à chaud ou s'il exige un redémarrage.
    previous_engine = engines.engine_for_model(
        _effective_model_id(prompts_dir, data.agent_id))

    # Même résolution que la lecture (_find_agent_config) : répertoire de
    # l'agent d'abord (mono comme x45/z21), prompts/ sinon.
    link_path, _prefix = _link_path_for(prompts_dir, data.agent_id, data.type)
    symlink_target = f"{_prefix}{data.value}.{data.type}" if data.value else ""

    if data.value == "":
        # Remove override (only for non-default)
        if data.agent_id == "default":
            raise HTTPException(status_code=400, detail="cannot remove default")
        # Also check old location in prompts/ for cleanup
        old_path = prompts_dir / f"{data.agent_id}.{data.type}"
        if old_path.is_symlink() or old_path.exists():
            old_path.unlink()
        if link_path.is_symlink() or link_path.exists():
            link_path.unlink()
        return {"status": "removed", "agent_id": data.agent_id, "type": data.type}

    # Validate target exists
    target_file = prompts_dir / f"{data.value}.{data.type}"
    if not target_file.exists() or target_file.is_symlink():
        raise HTTPException(status_code=400, detail=f"target {data.value}.{data.type} not found")

    # E1 : garde-fou modèle ↔ moteur. Sans lui, l'UI laisse assigner un modèle
    # OpenAI à un agent Claude Code : la slash-command /model est alors ignorée
    # par le TUI, l'agent tourne SILENCIEUSEMENT sur son modèle par défaut.
    _guard_engine_model_compat(prompts_dir, data)

    # Create/replace symlink
    if link_path.is_symlink() or link_path.exists():
        link_path.unlink()
    link_path.symlink_to(symlink_target)

    # Nettoyer l'éventuel fantôme à plat (ancien emplacement d'écriture) : il
    # serait masqué par le lien du répertoire mais fausserait tout lecteur
    # qui ne regarde que prompts/.
    ghost = prompts_dir / f"{data.agent_id}.{data.type}"
    if ghost != link_path and (ghost.is_symlink() or ghost.exists()):
        ghost.unlink()

    # ── Application : à chaud à moteur constant, différée sinon ──────────
    new_engine = engines.engine_for_model(
        _effective_model_id(prompts_dir, data.agent_id))
    engine_changed = new_engine != previous_engine
    # Un profil de login est passé au CLI à son lancement
    # (CLAUDE_CONFIG_DIR / CODEX_HOME) : il ne se change pas dans le TUI.
    restart_required = engine_changed or data.type == "login"
    applied = False
    if restart_required:
        reason = (
            f"changement de moteur {previous_engine} → {new_engine} : "
            "redémarrage requis (./scripts/agent.sh restart "
            f"{data.agent_id}) — jamais automatique"
            if engine_changed else
            "changement de profil de login : redémarrage requis "
            f"(./scripts/agent.sh restart {data.agent_id}) — jamais automatique"
        )
    elif data.agent_id == "default":
        reason = "défaut global enregistré — sessions actives inchangées"
    else:
        effort_level = (engines.resolve_agent_config(
            prompts_dir, data.agent_id, "effort", engines.EFFORT_DEFAULT).strip().upper() or engines.EFFORT_DEFAULT)
        applied, reason = await _apply_to_live_tui(
            prompts_dir, data.agent_id, effort_level, send_model=True)
        # /autocompact est un réglage PAR MODÈLE : après /model, renvoyer la
        # valeur configurée pour l'agent (claude uniquement).
        if applied and data.type == "model" and engines.autocompact_supported(
                _effective_model_id(prompts_dir, data.agent_id)):
            ac_applied, ac_reason = await _apply_autocompact_to_live_tui(
                prompts_dir, data.agent_id,
                _effective_autocompact(prompts_dir, data.agent_id))
            if not ac_applied:
                applied, reason = False, f"modèle appliqué, autocompact non renvoyé — {ac_reason}"

    return {
        "status": "updated",
        "agent_id": data.agent_id,
        "type": data.type,
        "value": data.value,
        "engine": new_engine,
        "engine_changed": engine_changed,
        "applied": applied,
        "deferred": not applied,
        "restart_required": restart_required,
        **({"reason": reason} if not applied else {}),
    }


@router.post("/api/config/effort")
async def update_effort(data: EffortUpdate):
    """Create, update, or remove an effort override for an agent.

    Les agents mono et composés écrivent dans leur répertoire lorsqu'il
    existe, comme /api/config/logins-models. La suppression nettoie aussi
    l'ancien emplacement à plat afin qu'aucun fantôme ne masque la lecture.
    """
    prompts_dir = cfg.BASE_DIR / "prompts"

    # Validate agent_id format
    if data.agent_id != "default" and not cfg.is_valid_agent_id(data.agent_id):
        raise HTTPException(status_code=400, detail="invalid agent_id")
    if data.agent_id == "default" and not data.confirm_global:
        raise HTTPException(status_code=409, detail="global default change requires confirm_global=true")

    # Même résolution que la lecture : répertoire de l'agent d'abord
    # (mono comme x45/z21), prompts/ sinon — cf. _link_path_for.
    root_path = prompts_dir / f"{data.agent_id}.effort"
    effort_path, _ = _link_path_for(prompts_dir, data.agent_id, "effort")

    status = "updated"
    if data.level == "":
        # Remove override (only for non-default) — clean BOTH locations
        if data.agent_id == "default":
            raise HTTPException(status_code=400, detail="cannot remove default effort")
        for p in {effort_path, root_path}:
            if p.exists() or p.is_symlink():
                p.unlink()
        status = "removed"
        # Retirer l'override ne signifie pas « ne rien faire » : le TUI doit
        # revenir immédiatement au niveau hérité (groupe puis défaut global).
        effective_level = engines.resolve_agent_config(
            prompts_dir, data.agent_id, "effort", engines.EFFORT_DEFAULT).strip().upper() or engines.EFFORT_DEFAULT
    else:
        model_id = _effective_model_id(prompts_dir, data.agent_id)
        allowed_levels = _effort_levels_for_model(model_id)
        if data.level not in allowed_levels:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"level must be one of {', '.join(allowed_levels)} "
                    f"for model '{model_id or 'unknown'}'"
                ),
            )

        # Write to canonical location, and remove any ghost in the other to keep GET deterministic
        effort_path.parent.mkdir(parents=True, exist_ok=True)
        effort_path.write_text(data.level + "\n")
        if effort_path != root_path and (root_path.exists() or root_path.is_symlink()):
            root_path.unlink()
        effective_level = data.level

    # Application À CHAUD : si la session tourne et que l'agent est libre, la
    # commande du CLI est envoyée au TUI (claude: /effort <niveau> ; codex:
    # picker /model piloté). Une seule implémentation de la danse — celle de
    # scripts/engines.sh, partagée avec agent.sh/infra.sh. Agent occupé ou
    # session absente : le .effort prendra effet au prochain démarrage.
    applied = False
    reason = (
        "défaut global enregistré — sessions actives inchangées"
        if data.agent_id == "default" else "session absente"
    )
    if data.agent_id != "default":
        # Même chemin d'application que le changement de modèle à moteur
        # constant : l'effort se règle par la commande du CLI en cours.
        applied, reason = await _apply_to_live_tui(
            prompts_dir, data.agent_id, effective_level)
        # Claude Code 2.1.337 éteint Ultracode à tout « /effort <niveau> » et à
        # « /effort auto » (« · Ultracode off ») : le renvoyer s'il est
        # configuré « on ». « /effort ultracode on » répond toujours « Ultracode
        # on (this session only) », même déjà actif. [Relevé: binaire Claude
        # Code 2.1.337, 2026-12-06]
        if applied and engines.resolve_agent_config(
                prompts_dir, data.agent_id, "ultracode", "off").strip().lower() == "on":
            uc_applied, uc_reason = await _apply_ultracode_to_live_tui(
                prompts_dir, data.agent_id, "on")
            if not uc_applied:
                applied, reason = False, f"effort appliqué, Ultracode non renvoyé — {uc_reason}"
    return {
        "status": status,
        "agent_id": data.agent_id,
        "level": effective_level,
        "configured_level": data.level or None,
        "applied": applied,
        "deferred": not applied,
        **({"reason": reason} if not applied else {}),
    }


# --- Favoris (persisted JSON per user per project) ---

@router.get("/api/config/favoris")
async def get_favoris(request: Request, project: str = "default"):
    """Get agent favoris config for the authenticated user+project."""
    user = _get_jwt_username(request)
    f = _favoris_file(user, project)
    if f.exists():
        try:
            return json.loads(f.read_text())
        except Exception:
            pass
    return {}


@router.post("/api/config/favoris")
async def set_favoris(request: Request, data: dict):
    """Save agent favoris config. Body: {project, favoris: {agent_id: position (1-6)}}."""
    user = _get_jwt_username(request)
    project = data.get("project", "default")
    favoris = data.get("favoris", {})
    clean = {}
    for k, v in favoris.items():
        if isinstance(v, int) and 1 <= v <= 6:
            clean[k] = v
    _favoris_file(user, project).write_text(json.dumps(clean, indent=2) + "\n")
    return {"status": "ok", "user": user, "project": project, "favoris": clean}


@router.get("/api/config/favoris/projects")
async def get_favoris_projects(request: Request):
    """List all projects for the authenticated user."""
    user = _get_jwt_username(request)
    import glob as g
    safe_user = "".join(c for c in user if c.isalnum() or c in "-_")[:30].strip() or "default"
    pattern = str(cfg.BASE_DIR / "prompts" / f"favoris-{safe_user}-*.json")
    prefix = f"favoris-{safe_user}-"
    projects = []
    for path in sorted(g.glob(pattern)):
        name = Path(path).stem
        if name.startswith(prefix):
            proj = name[len(prefix):]
            if proj:
                projects.append(proj)
    return {"projects": projects}


@router.post("/api/config/favoris/rename")
async def rename_favoris_project(request: Request, data: dict):
    """Rename a favoris project. Body: {old_project, new_project}."""
    user = _get_jwt_username(request)
    old_project = data.get("old_project", "")
    new_project = data.get("new_project", "")
    if not old_project or not new_project:
        raise HTTPException(400, "old_project and new_project required")
    old_f = _favoris_file(user, old_project)
    new_f = _favoris_file(user, new_project)
    if old_f == new_f:
        favoris = {}
        if old_f.exists():
            try:
                favoris = json.loads(old_f.read_text())
            except Exception:
                pass
        return {"status": "ok", "project": new_project, "favoris": favoris}
    if new_f.exists():
        try:
            favoris = json.loads(new_f.read_text())
        except Exception:
            favoris = {}
        return {"status": "switched", "project": new_project, "favoris": favoris}
    favoris = {}
    if old_f.exists():
        old_f.rename(new_f)
        try:
            favoris = json.loads(new_f.read_text())
        except Exception:
            pass
    else:
        new_f.write_text("{}\n")
    return {"status": "renamed", "project": new_project, "favoris": favoris}


@router.post("/api/config/favoris/delete")
async def delete_favoris_project(request: Request, data: dict):
    """Delete a favoris project file. Body: {project}."""
    user = _get_jwt_username(request)
    project = data.get("project", "")
    if not project:
        raise HTTPException(400, "project required")
    f = _favoris_file(user, project)
    removed_dir = cfg.BASE_DIR / "removed"
    removed_dir.mkdir(exist_ok=True)
    if f.exists():
        import shutil
        import datetime
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        shutil.move(str(f), str(removed_dir / f"{ts}_{f.name}"))
    return {"status": "deleted", "project": project}
# Réglages tmux du dashboard : quatre paramètres indépendants, persistés sous
# prompts/tmux.<nom> et relus par scripts/agent.sh et scripts/infra.sh à la
# création de chaque session.
#
#   width      colonnes du pane
#   height     lignes du pane — décisif : le TUI tourne en écran alterné, tmux
#              ne garde alors AUCUN scrollback, donc seule la hauteur décide du
#              nombre de lignes de transcript que le CLI repeint, et donc de ce
#              que le dashboard peut afficher.
#   history    history-limit tmux. tmux ne l'applique qu'aux panes créés APRÈS
#              le réglage (vérifié : `set -g` laisse les panes existants à leur
#              valeur). On pose donc le global, qui prend effet au prochain
#              démarrage de session. Sans effet sur un pane en écran alterné.
#   autoscroll comportement du terminal web : quand on remonte dans la sortie,
#              revenir automatiquement en bas après 5 s, ou rester en place.
TMUX_COLS_MIN, TMUX_COLS_MAX, TMUX_COLS_DEFAULT = 80, 400, 220
# Hauteur max = limite de tmux. [Relevé: tmux 3.6 sur mx3, 2026-10-08 —
# new-session -y 25000 → 10000, resize-window -y 25000 → « height too large »]
# Le panneau ne propose plus que 2k/5k/10k (hauteur = historique).
TMUX_ROWS_MIN, TMUX_ROWS_MAX, TMUX_ROWS_DEFAULT = 24, 10000, 50
TMUX_HIST_MIN, TMUX_HIST_MAX, TMUX_HIST_DEFAULT = 0, 200000, 10000
TMUX_AUTOSCROLL_DEFAULT = True


def _tmux_dim_file(dim: str) -> Path:
    """Fichier de persistance d'un réglage ('width', 'height', 'history'…)."""
    return cfg.BASE_DIR / "prompts" / f"tmux.{dim}"


def _read_tmux_dim(dim: str, lo: int, hi: int):
    """Valeur persistée d'une dimension, ou None si absente/illisible/hors bornes."""
    f = _tmux_dim_file(dim)
    if f.exists():
        try:
            value = int(f.read_text().strip())
            if lo <= value <= hi:
                return value
        except Exception:
            pass
    return None


async def _live_tmux_size():
    """Géométrie de la première session tmux vivante, sinon les défauts."""
    try:
        result = await _run_subprocess(
            ["tmux", "list-sessions", "-F", "#{window_width} #{window_height}"],
            text=True, capture_output=True, timeout=5
        )
        for line in (result.stdout or "").strip().split("\n"):
            parts = line.split()
            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                return int(parts[0]), int(parts[1])
    except Exception:
        pass
    return TMUX_COLS_DEFAULT, TMUX_ROWS_DEFAULT


def _valid_dim(value, lo: int, hi: int) -> bool:
    """Entier strict dans les bornes (bool exclu : isinstance(True, int) est vrai)."""
    return isinstance(value, int) and not isinstance(value, bool) and lo <= value <= hi


def _read_tmux_flag(name: str, default: bool) -> bool:
    """Drapeau persisté ('1'/'0'), ou le défaut si absent ou illisible."""
    f = _tmux_dim_file(name)
    if f.exists():
        try:
            return f.read_text().strip() == "1"
        except Exception:
            pass
    return default


@router.get("/api/config/tmux-size")
@router.get("/api/config/tmux-width")
async def get_tmux_size():
    """Réglages tmux persistés, repli sur les sessions vives pour la géométrie."""
    width = _read_tmux_dim("width", TMUX_COLS_MIN, TMUX_COLS_MAX)
    height = _read_tmux_dim("height", TMUX_ROWS_MIN, TMUX_ROWS_MAX)
    if width is None or height is None:
        live_width, live_height = await _live_tmux_size()
        width = live_width if width is None else width
        height = live_height if height is None else height
    history = _read_tmux_dim("history", TMUX_HIST_MIN, TMUX_HIST_MAX)
    return {
        "width": width,
        "height": height,
        "history": TMUX_HIST_DEFAULT if history is None else history,
        "autoscroll": _read_tmux_flag("autoscroll", TMUX_AUTOSCROLL_DEFAULT),
    }


@router.post("/api/config/tmux-size")
@router.post("/api/config/tmux-width")
async def set_tmux_size(data: dict):
    """Applique et persiste les réglages tmux du dashboard.

    Les quatre réglages sont indépendants : un corps qui n'en porte qu'un laisse
    les autres à leur valeur courante. L'ancien corps {"width": N} reste valide.

    `history_applies` dit la vérité au client : tmux n'applique history-limit
    qu'aux panes créés ensuite, donc la nouvelle valeur ne prendra effet qu'au
    prochain démarrage des sessions.
    """
    current = await get_tmux_size()
    width = data.get("width", current["width"])
    height = data.get("height", current["height"])
    history = data.get("history", current["history"])
    autoscroll = data.get("autoscroll", current["autoscroll"])
    if not _valid_dim(width, TMUX_COLS_MIN, TMUX_COLS_MAX):
        raise HTTPException(
            status_code=400,
            detail=f"width must be {TMUX_COLS_MIN}-{TMUX_COLS_MAX}")
    if not _valid_dim(height, TMUX_ROWS_MIN, TMUX_ROWS_MAX):
        raise HTTPException(
            status_code=400,
            detail=f"height must be {TMUX_ROWS_MIN}-{TMUX_ROWS_MAX}")
    if not _valid_dim(history, TMUX_HIST_MIN, TMUX_HIST_MAX):
        raise HTTPException(
            status_code=400,
            detail=f"history must be {TMUX_HIST_MIN}-{TMUX_HIST_MAX}")
    if not isinstance(autoscroll, bool):
        raise HTTPException(status_code=400, detail="autoscroll must be a boolean")
    try:
        result = await _run_subprocess(
            ["tmux", "list-sessions", "-F", "#{session_name}"],
            text=True, capture_output=True, timeout=5
        )
        sessions = [s.strip() for s in result.stdout.strip().split('\n') if s.strip()]
        resized = 0
        for s in sessions:
            await _run_subprocess(
                ["tmux", "resize-window", "-t", s, "-x", str(width), "-y", str(height)],
                text=True, capture_output=True, timeout=5
            )
            resized += 1
        # Global : hérité par les panes créés ensuite (les existants gardent le leur).
        history_applied = False
        if history != current["history"] and sessions:
            r = await _run_subprocess(
                ["tmux", "set-option", "-g", "history-limit", str(history)],
                text=True, capture_output=True, timeout=5
            )
            history_applied = bool(r) and r.returncode == 0
        # Persist for new agent sessions (lu par agent.sh et infra.sh)
        _tmux_dim_file("width").write_text(f"{width}\n")
        _tmux_dim_file("height").write_text(f"{height}\n")
        _tmux_dim_file("history").write_text(f"{history}\n")
        _tmux_dim_file("autoscroll").write_text("1\n" if autoscroll else "0\n")
        return {
            "status": "ok",
            "width": width,
            "height": height,
            "history": history,
            "autoscroll": autoscroll,
            "sessions": resized,
            "history_applies": "next session start" if history_applied else "persisted",
        }
    except Exception as e:
        logger.error("resize failed: %s", e)
        raise HTTPException(status_code=500, detail="operation failed")


@router.get("/api/config/history-view")
async def get_history_view():
    """Filtre d'affichage de l'historique : user, agent ou both (global)."""
    return {"view": read_history_view(), "views": list(prompt_history.VIEWS),
            "limit": prompt_history.VIEW_LIMIT}


@router.post("/api/config/history-view")
async def set_history_view(data: dict):
    """Persiste le filtre ; le fichier .history reçoit toujours U et A."""
    view = data.get("view")
    if view not in prompt_history.VIEWS:
        raise HTTPException(
            status_code=400,
            detail=f"view must be one of {', '.join(prompt_history.VIEWS)}")
    write_history_view(view)
    return {"status": "ok", "view": view, "limit": prompt_history.VIEW_LIMIT}

@router.get("/api/config/panel")
async def get_panel_config():
    """Return panel overrides and current mode."""
    pcfg = _read_panel_config()
    return {"overrides": pcfg.get("overrides", {}), "mode": state._cache.get("mode", "pipeline")}


@router.post("/api/config/panel")
async def update_panel_config(data: PanelConfigUpdate):
    """Set or remove a panel override for an agent."""
    if not cfg.is_valid_agent_id(data.agent_id):
        raise HTTPException(status_code=400, detail="invalid agent_id")
    if data.panel not in ("control", "agent", ""):
        raise HTTPException(status_code=400, detail="panel must be 'control', 'agent', or ''")

    pcfg = _read_panel_config()
    overrides = pcfg.get("overrides", {})

    if data.panel == "":
        overrides.pop(data.agent_id, None)
    else:
        overrides[data.agent_id] = data.panel

    pcfg["overrides"] = overrides
    _write_panel_config(pcfg)
    return {"status": "ok", "overrides": overrides}


# === Keep Alive Config ===

@router.get("/api/config/keepalive")
async def get_keepalive():
    """List all login profiles with their keepalive and tmux status."""
    cfg.KEEPALIVE_DIR.mkdir(parents=True, exist_ok=True)

    # List profiles from login/ directory — E1 : tous les moteurs, pas que claude
    profiles = []
    if cfg.PROFILES_DIR.exists():
        for d in sorted(cfg.PROFILES_DIR.iterdir()):
            if d.is_dir() and _profile_engine(d.name):
                profiles.append(d.name)

    # Check tmux sessions
    running_sessions = set()
    try:
        result = await _run_subprocess(
            ["tmux", "list-sessions", "-F", "#{session_name}"], text=True
        )
        if result.returncode == 0:
            for line in result.stdout.strip().split("\n"):
                if line.startswith(f"agent-002-"):
                    running_sessions.add(line.replace(f"agent-002-", ""))
    except Exception:
        pass

    # Build entries
    entries = []
    for profile in profiles:
        active_file = cfg.KEEPALIVE_DIR / f"{profile}.active"
        suspended_file = cfg.KEEPALIVE_DIR / f"{profile}.suspended"
        is_active = active_file.exists()
        is_suspended = suspended_file.exists()
        is_running = profile in running_sessions

        entries.append({
            "profile": profile,
            "engine": _profile_engine(profile),
            "running": is_running,
            "keepalive": is_active,
            "suspended": is_suspended,
            "session": f"002-{profile}",
        })

    return {"entries": entries}


@router.post("/api/config/keepalive/start")
async def start_keepalive(data: dict):
    """Démarre le profil puis collecte immédiatement identité et quotas."""
    profile = data.get("profile", "")
    if not PROFILE_RE.match(profile):
        raise HTTPException(status_code=400, detail="invalid profile")

    profile_dir = cfg.PROFILES_DIR / profile
    if not profile_dir.exists():
        raise HTTPException(status_code=404, detail="profile directory not found")

    session = f"agent-002-{profile}"

    # Check if already running
    result = await _run_subprocess(["tmux", "has-session", "-t", session], text=True)
    if result.returncode == 0:
        raise HTTPException(status_code=409, detail="session already running")

    # Jamais spawner le serveur tmux depuis le backend (namespace sandboxé).
    if not await _tmux_server_alive():
        raise HTTPException(status_code=503, detail=TMUX_SERVER_ABSENT_DETAIL)

    # E1 : commande de lancement selon le moteur du profil — un profil codex
    # lancé avec `claude` + CLAUDE_CONFIG_DIR produirait une auth cassée.
    engine = _profile_engine(profile)
    if not engine:
        raise HTTPException(status_code=400, detail="cannot determine engine for profile")
    # TMPDIR privé (Codex) : voir engines.private_tmpdir.
    tmp_prefix = engines.private_tmpdir_prefix(engine, f"keepalive-{profile}")
    cmd = (
        f"cd '{cfg.BASE_DIR}' && {tmp_prefix}{ENGINE_CONFIG_ENV[engine]}='{profile_dir}' "
        f"{engine} {ENGINE_BYPASS_FLAG[engine]}"
    )
    await _run_subprocess([
        "tmux", "new-session", "-d", "-s", session, cmd
    ], text=True)

    # Un échec instantané (moteur hors PATH → exit 127) ferme la session avec
    # la commande : répondre « started » sans revérifier serait un mensonge.
    await asyncio.sleep(2)
    result = await _run_subprocess(["tmux", "has-session", "-t", session], text=True)
    if result.returncode != 0:
        raise HTTPException(
            status_code=500,
            detail=(
                f"session {session} morte au lancement — "
                f"'{engine}' introuvable dans le PATH du service ? "
                "(voir setup/multiagent-dashboard-hardening.conf.example)"
            ),
        )

    # Create keepalive file
    cfg.KEEPALIVE_DIR.mkdir(parents=True, exist_ok=True)
    keepalive_file = cfg.KEEPALIVE_DIR / f"{profile}.active"
    _archive_keepalive_marker(cfg.KEEPALIVE_DIR / f"{profile}.suspended")
    if not keepalive_file.exists():
        keepalive_file.write_text("toujours en vie ?\n")

    # Un Start doit produire un écran exploitable sans attendre le sweep 12 h.
    # Le collecteur partagé connaît les différences de TUI Claude/Codex et
    # publie des caches portant obligatoirement la provenance de cette session.
    collection_ok, detail = await _collect_keepalive_profile(profile)
    if not collection_ok:
        return {
            "status": "started",
            "session": session,
            "collection": "error",
            "detail": detail,
        }
    return {"status": "started", "session": session, "collection": "ok"}


@router.post("/api/config/keepalive/stop")
async def stop_keepalive(data: dict):
    """Stop a Claude login session."""
    profile = data.get("profile", "")
    if not PROFILE_RE.match(profile):
        raise HTTPException(status_code=400, detail="invalid profile")

    session = f"agent-002-{profile}"
    await _run_subprocess(["tmux", "kill-session", "-t", session], text=True)

    # Move keepalive file to suspended
    active = cfg.KEEPALIVE_DIR / f"{profile}.active"
    suspended = cfg.KEEPALIVE_DIR / f"{profile}.suspended"
    if active.exists():
        _archive_keepalive_marker(suspended)
        active.rename(suspended)

    return {"status": "stopped"}


@router.post("/api/config/keepalive/probe")
async def probe_keepalive(data: dict):
    """Retourne le snapshot ; le crée immédiatement s'il manque pour une session live."""
    profile = data.get("profile", "")
    if not PROFILE_RE.match(profile):
        raise HTTPException(status_code=400, detail="invalid profile")

    info_file = cfg.KEEPALIVE_DIR / f"info_{profile}.json"
    expected_session = f"agent-002-{profile}"
    def read_valid_info():
        if not info_file.exists():
            return {}
        try:
            info = json.loads(info_file.read_text())
            # Les fichiers antérieurs à la migration ne portent aucune
            # provenance, et peuvent venir d'une session A-agent-* disparue.
            if info.get("source_session") != expected_session:
                return {}
            return info
        except Exception:
            return {}

    info = read_valid_info()
    if not info:
        running = await _run_subprocess(
            ["tmux", "has-session", "-t", expected_session], text=True,
        )
        if running.returncode == 0:
            await _collect_keepalive_profile(profile)
            info = read_valid_info()

    return {"profile": profile, "info": info}
