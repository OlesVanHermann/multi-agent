"""Modèles Pydantic des requêtes/réponses API (B1)."""

from typing import Optional

from pydantic import BaseModel


class AgentStatus(BaseModel):
    id: str
    status: str = "unknown"
    last_seen: int = 0
    queue_size: int = 0
    tasks_completed: int = 0
    mode: str = "unknown"


class SendMessage(BaseModel):
    message: str
    from_agent: str = "web"


class LoginModelUpdate(BaseModel):
    agent_id: str      # "300" or "default"
    type: str          # "login" or "model"; engine is inferred from model
    value: str         # "claude2a", "gpt-5-6-sol", "codex"... or "" to remove override
    confirm_global: bool = False


class AgentEngineUpdate(BaseModel):
    """E1 — Bascule ATOMIQUE moteur + modèle (+ profil) d'un agent.

    Indispensable : le garde-fou de compatibilité rend toute bascule en deux
    POST séparés impossible (chaque étape isolée est incohérente, donc rejetée).
    """
    agent_id: str                    # "301" ou "default"
    cli: str                         # "claude" | "codex"
    model: str                       # nom de fichier .model (ex. "gpt-5-6-sol")
    login: Optional[str] = None      # nom de fichier .login ; None = inchangé


class EffortUpdate(BaseModel):
    agent_id: str      # "300" or "default"
    level: str         # AUTO=auto (claude) L=low M=medium H=high X=xhigh MAX=max ; "" retire l'override
    confirm_global: bool = False


class AutocompactUpdate(BaseModel):
    """Seuil /autocompact d'un agent claude.

    prompts/<id>.autocompact contient « auto » ou une taille (« 200k », « 1m ») ;
    « » retire l'override.
    """
    agent_id: str      # "300" ou "default"
    value: str         # "auto" | "100k"…"900k" | "1m" | ""
    confirm_global: bool = False


class UltracodeUpdate(BaseModel):
    """Interrupteur Ultracode d'un agent claude (indépendant de l'effort).

    prompts/<id>.ultracode contient « on » ou « off » ; « » retire l'override.
    """
    agent_id: str      # "300" ou "default"
    value: str         # "on" | "off" | ""
    confirm_global: bool = False


class AdvisorUpdate(BaseModel):
    """Modèle de l'advisor d'un agent — propre au moteur claude.

    prompts/<id>.advisor est un symlink vers une entrée du catalogue
    prompts/<nom>.advisor, elle-même symlink vers <nom>.model.
    """
    agent_id: str                 # "300" ou "default"
    value: str                    # entrée du catalogue (fable-5-2), ou "" pour aucun advisor
    confirm_global: bool = False


class PanelConfigUpdate(BaseModel):
    agent_id: str      # "301", "500", etc.
    panel: str         # "control", "agent", or "" to remove override


class CrontabCreate(BaseModel):
    agent_id: str      # "300", "309", etc.
    period: int        # minutes: 10, 30, 60, 120, or 360 (6 h)
    prompt: str        # prompt content


class CrontabUpdate(BaseModel):
    agent_id: str
    period: int
    prompt: Optional[str] = None
    action: Optional[str] = None  # "suspend" or "resume"


class CrontabDelete(BaseModel):
    agent_id: str
    period: int


class UpdateInput(BaseModel):
    text: str
    previous: str = ""
    submit: bool = False
    already_synced: bool = False


class SendKeys(BaseModel):
    keys: list[str]  # tmux key names: "Enter", "C-c", "Escape", etc.


class ChatMessage(BaseModel):
    text: str
    user: str = "anon"


class EchoObservationRequest(BaseModel):
    """Demande opérateur de constitution d'un paquet de preuves Contradictor."""

    target_agent: str
    task_id: Optional[str] = None
    correlation_id: Optional[str] = None
    cycles: Optional[str] = None
    pane_lines: int = 1000
    history_lines: int = 200
    log_lines: int = 500
    stream_entries: int = 200
