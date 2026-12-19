"""Dépendances FastAPI communes : validation d'ID agent, lecture bornée du corps (B1)."""

from fastapi import Depends, HTTPException, Request

from .config import AGENT_ID_RE


def _validated_agent_id(agent_id: str) -> str:
    """Validate agent_id format. Reject path traversal and injection attempts."""
    if not AGENT_ID_RE.match(agent_id):
        raise HTTPException(status_code=400, detail="Invalid agent_id format")
    return agent_id


ValidAgentId = Depends(lambda agent_id: _validated_agent_id(agent_id))


async def read_body_capped(request: Request, limit: int) -> bytes:
    """Corps de la requête, refusé (413) dès qu'il dépasse `limit` octets.

    `await request.body()` charge TOUT le corps en mémoire avant le moindre
    contrôle de taille : sur le relais /auth/*, joignable sans authentification,
    quelques envois de plusieurs Go suffisaient à épuiser la mémoire du
    backend. Ici le Content-Length annoncé est refusé d'emblée et un corps
    sans longueur (chunked) est abandonné au premier octet de trop.
    """
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            too_large = int(declared) > limit
        except ValueError:
            raise HTTPException(status_code=400, detail="invalid content-length")
        if too_large:
            raise HTTPException(status_code=413, detail="payload too large")
    chunks = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise HTTPException(status_code=413, detail="payload too large")
        chunks.append(chunk)
    return b"".join(chunks)
