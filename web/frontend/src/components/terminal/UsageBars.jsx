import React, { useState, useEffect } from 'react'
import { apiFetch } from '../../apiFetch'
import { loginShort, usageColor, usageTitle, usageUsed } from '../../lib/usage'

// Barres d'usage du forfait pour le login de l'agent (api/usage/{id}) :
// % utilisé pour Claude comme pour Codex, couleur selon lib/usage.
function UsageBars({ agentId }) {
  const initialLogin = agentId?.startsWith('002-') ? agentId.slice(4) : ''
  const [usage, setUsage] = useState(
    initialLogin ? { login: initialLogin, bars: [], status: 'loading' } : null
  )

  useEffect(() => {
    if (!agentId) return
    let active = true
    const refresh = () => apiFetch(`api/usage/${agentId}`, { cache: 'no-store' })
      .then(r => r.ok ? r.json() : null)
      .then(d => { if (active && d?.login) setUsage(d) })
      .catch(() => {})
    refresh()
    const timer = window.setInterval(refresh, 15000)
    return () => {
      active = false
      window.clearInterval(timer)
    }
  }, [agentId])

  if (!usage) return null
  return (
    <span className="usage-bars">
      <span className="usage-bar-name" title={usage.login}>{loginShort(usage.login)}</span>
      {usage.bars?.length ? usage.bars.map((b, i) => (
        <span key={i} className="usage-bar-item" title={usageTitle(b)}>
          <span className="usage-bar-track">
            <span className="usage-bar-fill" style={{
              width: `${usageUsed(b.percent)}%`,
              background: usageColor(b.percent),
            }} />
            {/* Le pourcentage est écrit DANS la jauge (consigne opérateur 2026-12-08). */}
            <span className="usage-bar-pct">{usageUsed(b.percent)}%</span>
          </span>
        </span>
      )) : <span className="usage-bar-status" title={usage.status || 'Usage indisponible'}>
        {usage.status === 'loading' ? '…' : usage.status === 'login_required' ? 'login requis' : 'N/A'}
      </span>}
    </span>
  )
}

export default UsageBars
