import { useCallback, useEffect, useRef, useState } from 'react'
import { X } from 'lucide-react'
import { chatRoutingApi, llmApi } from '../../api/client'

// Per-conversation routing: follow the global setting, Auto, Manual routes,
// or one fixed model, plus how sensitive the conversation is. Hidden until
// auto routing has been set up in Settings -> LLMs, so chat looks the same
// as before for anyone who never turns it on.
//
// A conversation with no messages yet has no row to store this on, so the
// choice is held here and sent with the first message.

const EMPTY = { mode: null, model: null, sensitivity: null, urgency: null }

export function useConversationRouting(sessionId, projectId, hasMessages) {
  const [info, setInfo] = useState(null)       // GET /api/chat/sessions/{id}/routing
  const [pending, setPending] = useState(null)  // set before the first message
  const [error, setError] = useState('')

  useEffect(() => {
    setPending(null)
    setError('')
    let live = true
    chatRoutingApi.get(sessionId).then((v) => { if (live) setInfo(v) }).catch(() => { if (live) setInfo(null) })
    return () => { live = false }
  }, [sessionId])

  const routing = pending || info?.routing || EMPTY

  const setRouting = useCallback(async (block) => {
    setError('')
    const next = { ...EMPTY, ...block }
    if (!hasMessages) {
      setPending(next)
      return
    }
    try {
      const r = await chatRoutingApi.set(sessionId, next, projectId)
      setInfo((prev) => ({ ...(prev || {}), routing: r.routing }))
    } catch (e) {
      setError(e?.response?.data?.detail || e.message)
    }
  }, [hasMessages, sessionId, projectId])

  // The block to send with this message (then it is stored server-side).
  const takePending = useCallback(() => {
    if (!pending) return null
    const p = pending
    setPending(null)
    setInfo((prev) => ({ ...(prev || {}), routing: p }))
    return p
  }, [pending])

  const visible = !!info && (info.auto_configured || Object.values(routing).some((v) => v))
  return { info, routing, setRouting, takePending, visible, error }
}

function label(routing, info) {
  const g = info?.global_mode === 'auto' ? 'Auto' : 'Manual'
  let mode = routing.mode === 'auto' ? 'Auto' : routing.mode === 'manual' ? 'Manual' : `Default (${g})`
  if (routing.model) mode = routing.model.model
  const sens = routing.sensitivity ? ` · ${routing.sensitivity}` : ''
  return mode + sens
}

export default function ConversationRoutingChip({ state, disabled }) {
  const { info, routing, setRouting, visible, error } = state
  const [open, setOpen] = useState(false)
  const [models, setModels] = useState(null)
  const [zones, setZones] = useState({})       // endpoint -> data zone
  const boxRef = useRef(null)

  useEffect(() => {
    if (!open || models) return
    llmApi.registry()
      .then((v) => {
        setModels((v.models || []).filter((m) => m.present && m.profile?.tools))
        setZones(Object.fromEntries((v.endpoints || []).map((e) => [e.name, e.effective?.data_zone])))
      })
      .catch(() => setModels([]))
  }, [open, models])

  useEffect(() => {
    if (!open) return
    const onDoc = (e) => { if (boxRef.current && !boxRef.current.contains(e.target)) setOpen(false) }
    document.addEventListener('mousedown', onDoc)
    return () => document.removeEventListener('mousedown', onDoc)
  }, [open])

  if (!visible) return null
  // Sensitivity limits Auto only. Say so when the one model picked here sits
  // in a data zone this conversation's sensitivity wouldn't allow.
  const sens = routing.sensitivity || info?.default_sensitivity
  const zone = routing.model ? zones[routing.model.endpoint] : null
  const allowed = info?.sensitivity_zones?.[sens]
  const zoneWarning = routing.model && zone && allowed && !allowed.includes(zone)
    ? `${routing.model.model} is on a ${zone.replace('_', ' ')} endpoint, which ${sens} work doesn't allow in Auto. A model you pick here is used anyway.`
    : ''

  const choice = routing.model ? `one:${routing.model.endpoint}/${routing.model.model}` : (routing.mode || 'default')
  const custom = Object.values(routing).some((v) => v)

  const pick = (value) => {
    if (value === 'default') return setRouting({ ...routing, mode: null, model: null })
    if (value === 'auto' || value === 'manual') return setRouting({ ...routing, mode: value, model: null })
    const [endpoint, ...rest] = value.slice(4).split('/')
    setRouting({ ...routing, mode: 'manual', model: { endpoint, model: rest.join('/') } })
  }

  return (
    <div ref={boxRef} className='relative'>
      <span className='inline-flex items-center gap-1.5 rounded-full bg-gray-800 border border-gray-700 pl-3 pr-1 py-0.5 text-xs text-gray-300'>
        <button type='button' disabled={disabled} onClick={() => setOpen((o) => !o)}
          title='How this conversation picks its model' className='disabled:opacity-40'>
          Routing: <span className='text-gray-100'>{label(routing, info)}</span>
        </button>
        {custom ? (
          <button type='button' disabled={disabled} onClick={() => setRouting({})}
            title='Back to the default setting' aria-label='Back to the default routing'
            className='ml-1 rounded-full p-0.5 hover:bg-gray-700 disabled:opacity-40'>
            <X className='w-3 h-3' aria-hidden='true' />
          </button>
        ) : <span className='w-1' />}
      </span>
      {open && (
        <div className='absolute bottom-full mb-2 left-0 z-20 w-72 rounded-lg border border-gray-700 bg-gray-900 p-3 text-xs text-gray-300 shadow-xl space-y-2'>
          <label className='block space-y-1'>
            <span className='text-gray-400'>Model for this conversation</span>
            <select value={choice} onChange={(e) => pick(e.target.value)}
              className='w-full bg-gray-800 border border-gray-700 rounded px-1 py-1'>
              <option value='default'>Default ({info?.global_mode === 'auto' ? 'Auto' : 'Manual routes'})</option>
              <option value='auto'>Auto</option>
              <option value='manual'>Manual routes</option>
              {(models || []).map((m) => (
                <option key={`${m.endpoint}/${m.model}`} value={`one:${m.endpoint}/${m.model}`}>
                  Only {m.model} @ {m.endpoint}
                </option>
              ))}
            </select>
          </label>
          <label className='block space-y-1'>
            <span className='text-gray-400'>Sensitivity</span>
            <select value={routing.sensitivity || ''} onChange={(e) => setRouting({ ...routing, sensitivity: e.target.value || null })}
              className='w-full bg-gray-800 border border-gray-700 rounded px-1 py-1'>
              <option value=''>Default</option>
              {(info?.sensitivities || ['public', 'internal', 'confidential', 'restricted']).map((s) => (
                <option key={s} value={s}>{s}{s === 'restricted' ? ' (local models only)' : s === 'confidential' ? ' (no public cloud)' : ''}</option>
              ))}
            </select>
          </label>
          <p className='text-gray-500'>
            Sensitivity is a hard limit in Auto: if no allowed model is opted in, the reply fails rather than go to a cloud model.
          </p>
          {zoneWarning && <div className='text-amber-300'>{zoneWarning}</div>}
          {error && <div className='text-red-300'>{error}</div>}
        </div>
      )}
    </div>
  )
}
