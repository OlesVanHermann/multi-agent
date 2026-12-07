import React, { useState, useRef } from 'react'
import { api } from '../basePath'
import { apiFetch } from '../apiFetch'
import { createLogger } from '../lib/logger'
import { useAuth } from '../AuthProvider'
import { useAgentWebSocket } from './terminal/useAgentWebSocket'
import { getAutoScroll, subscribeAutoScroll } from '../lib/terminalPrefs'
import TerminalHeader from './terminal/TerminalHeader'
import TerminalInput from './terminal/TerminalInput'

// Le TUI repeint tout le pane (écran alterné). Pane plus haut que le
// transcript (lignes/scroll 2k-10k) : des milliers de lignes vides séparent la
// fin du texte de la zone de saisie (codex la colle en bas du pane). Blocs de
// BLANK_RUN lignes vides ou plus → une seule ; vides de tête et de fin retirés :
// la fin du texte arrive en bas de la vue (décision opérateur, 2026-10-08).
const BLANK_RUN = 3
export function compactPaneText(text) {
  if (typeof text !== 'string') return text
  const out = []
  let blanks = 0
  for (const line of text.split('\n')) {
    if (line.trim() === '') { blanks++; continue }
    if (out.length > 0 && blanks > 0) {
      for (let i = 0; i < (blanks >= BLANK_RUN ? 1 : blanks); i++) out.push('')
    }
    blanks = 0
    out.push(line)
  }
  return out.join('\n')
}

function Terminal({ agentId, focused, pollInterval = 1.0 }) {
  const log = createLogger(`Terminal:${agentId}`)
  const { ensureFreshToken } = useAuth()
  const [output, setOutput] = useState('')
  const [input, setInput] = useState('')
  const [sending, setSending] = useState(false)
  const [syncing, setSyncing] = useState(false)
  const [paused, setPaused] = useState(false)
  const [showHistory, setShowHistory] = useState(false)
  const [historyLines, setHistoryLines] = useState(null)
  const [showNotes, setShowNotes] = useState(false)
  const [notesContent, setNotesContent] = useState('')
  const [uploading, setUploading] = useState(false)
  const [updating, setUpdating] = useState(false)
  const [renewing, setRenewing] = useState(false)
  const [notice, setNotice] = useState(null)
  React.useEffect(() => {
    if (!notice || updating) return undefined
    const timer = setTimeout(() => setNotice(null), 10000)
    return () => clearTimeout(timer)
  }, [notice, updating])
  const outputRef = useRef(null)
  const inputRef = useRef(null)
  const fileRef = useRef(null)
  const lastSentInput = useRef('')
  const syncTimeoutRef = useRef(null)

  // Scroll/pause refs
  const userScrolledRef = useRef(false)
  const scrollPauseRef = useRef(null)
  const pendingOutputRef = useRef(null) // latest output while paused
  const selectingRef = useRef(false) // true while user is selecting text
  const selectResumeRef = useRef(null)

  // Sync coordination refs (avoid stale closures in WebSocket handler)
  const lastLocalEditRef = useRef(0)
  const lastSubmitRef = useRef(0)
  const inputValueRef = useRef('')

  // Resume syncing: apply pending output and scroll to bottom
  const resumeSync = () => {
    userScrolledRef.current = false
    setPaused(false)
    if (pendingOutputRef.current !== null) {
      setOutput(pendingOutputRef.current)
      pendingOutputRef.current = null
    }
    requestAnimationFrame(() => {
      if (outputRef.current) {
        outputRef.current.scrollTop = outputRef.current.scrollHeight
      }
    })
  }

  // Detect user scroll
  const handleScroll = () => {
    const el = outputRef.current
    if (!el) return
    const isAtBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 50

    if (!isAtBottom) {
      userScrolledRef.current = true
      setPaused(true)
      // Reset the 5s timer on every scroll movement.
      // Option « auto down scroll » (panneau Login & Model) : sur « non », on
      // reste où l'utilisateur a remonté. Le retour au bas manuel reprend
      // quand même, via la branche else ci-dessous.
      if (scrollPauseRef.current) clearTimeout(scrollPauseRef.current)
      if (getAutoScroll()) {
        scrollPauseRef.current = setTimeout(resumeSync, 5000)
      }
    } else {
      // User scrolled back to bottom manually - resume immediately
      if (userScrolledRef.current) {
        if (scrollPauseRef.current) clearTimeout(scrollPauseRef.current)
        resumeSync()
      }
    }
  }

  // Focus input when this terminal becomes active
  React.useEffect(() => {
    if (focused && inputRef.current) {
      inputRef.current.focus()
    }
  }, [focused])

  // Passer « auto down scroll » à non doit aussi désarmer un retour déjà en
  // vol, sinon la vue redescend une dernière fois après le changement.
  React.useEffect(() => subscribeAutoScroll(enabled => {
    if (!enabled && scrollPauseRef.current) {
      clearTimeout(scrollPauseRef.current)
      scrollPauseRef.current = null
    }
  }), [])

  // Auto-scroll when output changes (only fires when not paused)
  // Double rAF ensures layout is computed before scrolling (avoids oscillation)
  React.useEffect(() => {
    if (userScrolledRef.current) return
    requestAnimationFrame(() => {
      requestAnimationFrame(() => {
        if (outputRef.current && !userScrolledRef.current) {
          outputRef.current.scrollTop = outputRef.current.scrollHeight
        }
      })
    })
  }, [output])

  // --- WebSocket lifecycle (delegated to useAgentWebSocket) ---
  const handlersRef = useRef({})
  handlersRef.current = {
    onReset: () => {
      setOutput('Loading...')
      setPaused(false)
      setInput('')
      inputValueRef.current = ''
      lastSentInput.current = ''
      lastLocalEditRef.current = 0
      lastSubmitRef.current = 0
      userScrolledRef.current = false
      pendingOutputRef.current = null
    },
    fetchInitial: async () => {
      try {
        const res = await fetch(api(`api/agent/${agentId}/output`))
        if (res.ok) {
          const data = await res.json()
          setOutput(compactPaneText(data.output) || '(empty)')
          if (data.current_input) {
            setInput(data.current_input)
            inputValueRef.current = data.current_input
            lastSentInput.current = data.current_input
          }
          // Force scroll to bottom after initial load
          requestAnimationFrame(() => {
            requestAnimationFrame(() => {
              if (outputRef.current) {
                outputRef.current.scrollTop = outputRef.current.scrollHeight
              }
            })
          })
        }
      } catch (err) {
        console.error('Failed to fetch output:', err)
        setOutput('Error loading output')
      }
    },
    onOutput: (raw) => {
      const text = compactPaneText(raw)
      if (userScrolledRef.current || selectingRef.current) {
        pendingOutputRef.current = text
      } else {
        setOutput(text)
        pendingOutputRef.current = null
      }
    },
    onInputSync: (tmuxInput) => {
      const now = Date.now()
      if (now - lastLocalEditRef.current < 800) return
      if (now - lastSubmitRef.current < 3000) return
      if (document.activeElement === inputRef.current &&
          tmuxInput !== inputValueRef.current) return

      setInput(tmuxInput)
      inputValueRef.current = tmuxInput
      lastSentInput.current = tmuxInput
    },
    onError: (message) => setOutput(`Error: ${message}`),
    onCleanup: () => {
      if (syncTimeoutRef.current) clearTimeout(syncTimeoutRef.current)
      if (scrollPauseRef.current) clearTimeout(scrollPauseRef.current)
      if (selectResumeRef.current) clearTimeout(selectResumeRef.current)
      selectingRef.current = false
    },
  }

  const wsState = useAgentWebSocket({ agentId, pollInterval, ensureFreshToken, handlersRef })

  // Sync mutex: prevent concurrent syncs that interleave in tmux
  const syncInFlightRef = useRef(false)
  const pendingSyncValueRef = useRef(null)
  const syncIdleWaitersRef = useRef([])
  const submitInFlightRef = useRef(false)

  const notifySyncIdle = () => {
    if (syncInFlightRef.current || pendingSyncValueRef.current !== null) return
    const waiters = syncIdleWaitersRef.current.splice(0)
    waiters.forEach(resolve => resolve())
  }

  const waitForSyncIdle = () => {
    if (!syncInFlightRef.current && pendingSyncValueRef.current === null) {
      return Promise.resolve()
    }
    return new Promise(resolve => syncIdleWaitersRef.current.push(resolve))
  }

  const doSyncToTmux = async (value) => {
    if (syncInFlightRef.current) {
      pendingSyncValueRef.current = value
      return
    }
    if (value === lastSentInput.current) {
      setSyncing(false)
      return
    }
    syncInFlightRef.current = true
    try {
      const res = await fetch(api(`api/agent/${agentId}/input`), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text: value, previous: lastSentInput.current, submit: false })
      })
      if (!res.ok) {
        const data = await res.json().catch(() => ({}))
        throw new Error(data.detail || `HTTP ${res.status}`)
      }
      lastSentInput.current = value
    } catch (err) {
      console.error('Sync error:', err)
    } finally {
      syncInFlightRef.current = false
      // Process queued value if any
      const pending = pendingSyncValueRef.current
      if (pending !== null && pending !== value) {
        pendingSyncValueRef.current = null
        await doSyncToTmux(pending)
      } else {
        pendingSyncValueRef.current = null
        setSyncing(false)
      }
      notifySyncIdle()
    }
  }

  // Handle input change and mirror it interactively into tmux.
  const handleInputChange = (e) => {
    const newValue = e.target.value
    setInput(newValue)
    inputValueRef.current = newValue
    lastLocalEditRef.current = Date.now()

    if (syncTimeoutRef.current) clearTimeout(syncTimeoutRef.current)
    setSyncing(true)
    syncTimeoutRef.current = setTimeout(() => {
      doSyncToTmux(newValue)
    }, 150)
  }

  // Send raw tmux keys
  const sendKeys = async (...keys) => {
    log.action('send-keys', { agentId, keys: keys.join(',') })
    try {
      await fetch(api(`api/agent/${agentId}/keys`), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ keys })
      })
      lastSubmitRef.current = Date.now()
    } catch (err) {
      console.error('Send keys error:', err)
    }
  }

  // Handle submit
  const handleSubmit = async () => {
    // `sending` est un state React et ne change qu'au prochain rendu. Le ref
    // ferme immédiatement la fenêtre où deux événements Enter peuvent passer.
    if (submitInFlightRef.current) return
    submitInFlightRef.current = true

    setSending(true)
    lastSubmitRef.current = Date.now()
    let submittedDraft = null
    let submittedPrevious = ''

    if (syncTimeoutRef.current) {
      clearTimeout(syncTimeoutRef.current)
      syncTimeoutRef.current = null
      setSyncing(false)
    }

    try {
      // Une synchronisation debounce déjà partie ne peut plus être annulée.
      // Attendre sa fin avant le C-u + collage atomique empêche son delta
      // retardé de réajouter le début du prompt après la soumission.
      await waitForSyncIdle()
      const message = input.trim()
      if (message) {
        log.action('submit', { agentId, len: message.length })
        submittedDraft = input
        submittedPrevious = lastSentInput.current
        const alreadySynced = message === submittedPrevious.trim()
        // Effacement optimiste : l'utilisateur voit immédiatement que Enter a
        // été pris en compte. En cas d'échec, le catch restaure le brouillon
        // seulement si aucune nouvelle saisie ne l'a remplacé entre-temps.
        setInput('')
        inputValueRef.current = ''
        const res = await fetch(api(`api/agent/${agentId}/input`), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            text: message,
            previous: submittedPrevious,
            submit: true,
            already_synced: alreadySynced,
          })
        })
        if (!res.ok) {
          const data = await res.json().catch(() => ({}))
          throw new Error(data.detail || `HTTP ${res.status}`)
        }
      } else {
        // Empty input: just send Enter
        log.action('enter', { agentId })
        await sendKeys('Enter')
      }
      lastSentInput.current = ''
    } catch (err) {
      console.error('Submit error:', err)
      if (submittedDraft !== null && inputValueRef.current === '') {
        setInput(submittedDraft)
        inputValueRef.current = submittedDraft
        lastSentInput.current = submittedPrevious
      }
      alert(`Envoi impossible : ${err.message}`)
    } finally {
      submitInFlightRef.current = false
      setSending(false)
      requestAnimationFrame(() => {
        if (inputRef.current) {
          inputRef.current.style.height = 'auto'
          inputRef.current.focus()
        }
      })
    }
  }

  const handleKeyDown = (e) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault()
      handleSubmit()
    }
  }

  // Pause updates while selecting text in terminal output
  const handleOutputMouseDown = () => {
    selectingRef.current = true
    setPaused(true)
    if (selectResumeRef.current) clearTimeout(selectResumeRef.current)
  }
  const handleOutputMouseUp = () => {
    // Delay resume so user can copy selected text
    if (selectResumeRef.current) clearTimeout(selectResumeRef.current)
    selectResumeRef.current = setTimeout(() => {
      selectingRef.current = false
      if (!userScrolledRef.current) resumeSync()
    }, 3000)
  }

  // Clean wrapped URLs on copy: Claude Code hard-wraps at terminal width
  // producing "...type=c  \n  ode&..." — rejoin those fragments
  const handleOutputCopy = (e) => {
    const sel = window.getSelection()?.toString()
    if (!sel || !/https?:\/\//.test(sel)) return
    // Remove newline + surrounding spaces within URL text
    const cleaned = sel.replace(/\s*\n\s*/g, '')
    if (cleaned !== sel) {
      e.preventDefault()
      navigator.clipboard.writeText(cleaned)
    }
  }

  // Click anywhere in terminal → focus input (unless selecting text)
  const handleTerminalClick = (e) => {
    // Don't steal focus from buttons or if user is selecting text
    if (e.target.closest('button') || e.target.closest('textarea')) return
    if (window.getSelection()?.toString()) return
    inputRef.current?.focus()
  }

  const handleUpload = async (e) => {
    const files = e.target.files
    if (!files || files.length === 0) return
    setUploading(true)
    try {
      let paths = ''
      for (const file of files) {
        const form = new FormData()
        form.append('file', file)
        const res = await apiFetch('api/upload', { method: 'POST', body: form })
        if (!res.ok) {
          const err = await res.json().catch(() => ({}))
          alert(`Upload failed: ${err.detail || res.statusText}`)
          continue
        }
        const data = await res.json()
        paths += data.path + ' '
      }
      if (paths) {
        log.action('upload', { agentId, fileCount: files.length })
        setInput(prev => prev + paths)
        inputValueRef.current += paths
        lastLocalEditRef.current = Date.now()
        setSyncing(true)
        if (syncTimeoutRef.current) clearTimeout(syncTimeoutRef.current)
        syncTimeoutRef.current = setTimeout(() => doSyncToTmux(inputValueRef.current), 150)
      }
    } catch (err) {
      log.error('upload failed', { agentId, error: err.message })
      alert(`Upload error: ${err.message}`)
    } finally {
      setUploading(false)
      e.target.value = ''
    }
  }

  // update : relance le CLI (nouvelle version) en reprenant SA session —
  // agent.sh update. 409 = refus sans effet ; seul « busy » peut être forcé.
  // Popup = confirmation OK/Annuler seulement. Le résultat s'affiche dans
  // l'en-tête de CETTE fenêtre, même format que Login & Model (« <agent> :
  // <message> », ok / warning / error, effacé après 10 s) — décision
  // opérateur 2026-11-13.
  const cleanUpdateMessage = (text) => String(text || '')
    .split('\n').map(l => l.trim()).filter(Boolean).pop()?.replace(/^\[(WARN|ERROR|OK|INFO)\]\s*/, '')
    .replace(new RegExp(`^${agentId}\\s*:\\s*`), '') || ''
  const handleUpdate = async () => {
    if (!window.confirm(`Relancer le CLI de ${agentId} en reprenant sa session ?`)) return
    setUpdating(true)
    setNotice({ kind: 'ok', text: `${agentId} : update en cours…` })
    try {
      const res = await apiFetch(`api/agent/${agentId}/update`, { method: 'POST' })
      if (res.status === 409) {
        // Refus sans effet, jamais forcé : agent pas au repos, bridge à
        // recharger, ou profil/moteur changé (restart).
        const refused = (await res.json().catch(() => ({}))).detail || {}
        setNotice({ kind: 'warning', text: `${agentId} : update refusé, rien n'a été touché — ${cleanUpdateMessage(refused.message) || res.statusText}` })
        return
      }
      const data = await res.json().catch(() => ({}))
      if (!res.ok) {
        const detail = typeof data.detail === 'string' ? data.detail : data.detail?.message
        setNotice({ kind: 'error', text: `${agentId} : update KO — ${cleanUpdateMessage(detail) || res.statusText}` })
        return
      }
      const result = (data.results || []).find(r => r.agent_id === agentId) || (data.results || [])[0]
      log.action('update', { agentId, mode: result?.mode })
      setNotice({ kind: 'ok', text: result?.mode === 'resumed'
        ? `${agentId} : CLI relancé, session ${result.session_id} reprise`
        : `${agentId} : aucune session à reprendre — redémarrage complet (nouvelle session)` })
    } catch (err) {
      log.error('update failed', { agentId, error: err.message })
      setNotice({ kind: 'error', text: `${agentId} : update KO — ${err.message}` })
    } finally {
      setUpdating(false)
    }
  }

  // « new session » : /exit, session sauvegardée archivée (jamais reprise),
  // nouvelle conversation. Mêmes refus sans effet que l'update (409).
  const handleNewSession = async () => {
    if (!window.confirm(`Nouvelle session pour ${agentId} ? La conversation en cours sera archivée et ne sera plus reprise.`)) return
    setRenewing(true)
    setNotice({ kind: 'ok', text: `${agentId} : nouvelle session en cours…` })
    try {
      const res = await apiFetch(`api/agent/${agentId}/new-session`, { method: 'POST' })
      if (res.status === 409) {
        const refused = (await res.json().catch(() => ({}))).detail || {}
        setNotice({ kind: 'warning', text: `${agentId} : nouvelle session refusée, rien n'a été touché — ${cleanUpdateMessage(refused.message) || res.statusText}` })
        return
      }
      const data = await res.json().catch(() => ({}))
      if (!res.ok) {
        const detail = typeof data.detail === 'string' ? data.detail : data.detail?.message
        setNotice({ kind: 'error', text: `${agentId} : nouvelle session KO — ${cleanUpdateMessage(detail) || res.statusText}` })
        return
      }
      const result = (data.results || []).find(r => r.agent_id === agentId) || (data.results || [])[0]
      log.action('new-session', { agentId, session: result?.session_id })
      setNotice({ kind: 'ok', text: result?.session_id
        ? `${agentId} : nouvelle session ${result.session_id}`
        : `${agentId} : nouvelle session démarrée` })
    } catch (err) {
      log.error('new-session failed', { agentId, error: err.message })
      setNotice({ kind: 'error', text: `${agentId} : nouvelle session KO — ${err.message}` })
    } finally {
      setRenewing(false)
    }
  }

  const toggleHistory = async () => {
    if (showHistory) {
      setShowHistory(false)
      return
    }
    log.action('toggle-history', { agentId, show: true })
    setShowNotes(false)
    try {
      const res = await fetch(api(`api/agent/${agentId}/history`))
      const data = await res.json()
      // Filtre user/agent/both appliqué par le serveur (réglage [login & model]).
      const lines = data.lines || []
      setHistoryLines(lines.length > 0 || !data.view ? lines : [`(aucun historique — filtre ${data.view})`])
      setShowHistory(true)
      setTimeout(() => { if (outputRef.current) outputRef.current.scrollTop = outputRef.current.scrollHeight }, 50)
    } catch {
      setHistoryLines(['(erreur lecture historique)'])
      setShowHistory(true)
    }
  }

  const toggleNotes = async () => {
    if (showNotes) {
      log.action('toggle-notes', { agentId, show: false })
      try {
        await fetch(api(`api/agent/${agentId}/notes`), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ content: notesContent }),
        })
      } catch {}
      setShowNotes(false)
      return
    }
    log.action('toggle-notes', { agentId, show: true })
    setShowHistory(false)
    try {
      const res = await fetch(api(`api/agent/${agentId}/notes`))
      const data = await res.json()
      setNotesContent(data.content || '')
      setShowNotes(true)
    } catch {
      setNotesContent('')
      setShowNotes(true)
    }
  }

  return (
    <div className="terminal" onClick={handleTerminalClick}>
      <TerminalHeader
        agentId={agentId}
        wsState={wsState}
        syncing={syncing}
        paused={paused}
        showHistory={showHistory}
        onToggleHistory={toggleHistory}
        showNotes={showNotes}
        onToggleNotes={toggleNotes}
        fileRef={fileRef}
        uploading={uploading}
        onUpload={handleUpload}
        updating={updating}
        onUpdate={handleUpdate}
        renewing={renewing}
        onNewSession={handleNewSession}
        notice={notice}
      />
      {showNotes ? (
        <textarea className="terminal-notes" value={notesContent}
          onChange={(e) => setNotesContent(e.target.value)}
          placeholder="Notes pour cet agent..." />
      ) : (
        <pre className="terminal-output" ref={outputRef} onScroll={handleScroll}
          onMouseDown={handleOutputMouseDown} onMouseUp={handleOutputMouseUp} onCopy={handleOutputCopy}>
          {showHistory ? (historyLines && historyLines.length > 0 ? historyLines.join('\n') : '(aucun historique)') : output}
        </pre>
      )}
      <TerminalInput
        inputRef={inputRef}
        input={input}
        onInputChange={handleInputChange}
        onKeyDown={handleKeyDown}
        onSubmit={handleSubmit}
        sendKeys={sendKeys}
        sending={sending}
      />
    </div>
  )
}

export default Terminal
