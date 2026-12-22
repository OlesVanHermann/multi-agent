// Forme d'un ID d'agent tel que le backend en émet : 300, 300-300,
// 002-claude1a. Ces IDs sont insérés dans des chemins d'URL (fetch,
// WebSocket) : un ID venu de l'API avec « / », « ? », « # », « \ » ou « . »
// détournerait la requête de l'opérateur vers une autre route. Tout ID hors
// de cette forme est écarté à l'entrée, une fois, pour tout le dashboard.
const SAFE_AGENT_ID = /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/

export const isSafeAgentId = (id) => typeof id === 'string' && SAFE_AGENT_ID.test(id)

// triangles = { "300": { worker: "300-300", echo: "300-200", type: "x45", … } }
// Les clés et chaque membre (tout sauf « type ») doivent avoir la forme d'un ID.
export function safeTriangles(triangles) {
  const out = {}
  if (!triangles || typeof triangles !== 'object') return out
  for (const [key, tri] of Object.entries(triangles)) {
    if (!isSafeAgentId(key) || !tri || typeof tri !== 'object') continue
    const clean = {}
    for (const [role, value] of Object.entries(tri)) {
      if (role !== 'type' && typeof value === 'string' && !isSafeAgentId(value)) continue
      clean[role] = value
    }
    out[key] = clean
  }
  return out
}
