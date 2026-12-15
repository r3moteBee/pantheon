import { useEffect, useMemo, useState } from 'react'
import { RefreshCw } from 'lucide-react'
import { llmApi } from '../../api/client'
import InfoTooltip from '../help/InfoTooltip'

// Every model every endpoint lists, and which of them auto routing may use.
// Nothing is used until you opt it in. Opting a local endpoint in also lets
// models that appear on it later join; a cloud endpoint's new models wait.

const ZONES = ['local', 'trusted_cloud', 'public_cloud']

const fmtCost = (p) => (p?.cost_in == null && p?.cost_out == null)
  ? '—'
  : `$${p.cost_in ?? '?'} / $${p.cost_out ?? '?'}`
const fmtCtx = (n) => (n ? (n >= 1000 ? `${Math.round(n / 1000)}k` : String(n)) : '—')
const fmtSize = (p) => [p?.params_b ? `${p.params_b}B` : null, p?.quantization].filter(Boolean).join(' ') || '—'
const caps = (p) => ['tools', 'vision', 'reasoning', 'embedding', 'image_gen'].filter((k) => p?.[k])

function statusOf(m, ep) {
  if (!m.present) return { label: 'missing', tone: 'text-gray-500', title: m.missing_reason || 'No longer listed by the endpoint' }
  if (ep?.health?.state === 'down') return { label: 'endpoint down', tone: 'text-red-300', title: ep.health.last_error || '' }
  if (m.rate_limited) return { label: 'rate-limited', tone: 'text-amber-300', title: 'At its rate limit for now' }
  if (m.opted_in) return { label: 'opted in', tone: 'text-emerald-300', title: '' }
  if (m.auto === false) return { label: 'switched off', tone: 'text-gray-400', title: 'You switched this model off' }
  if (!m.endpoint_opted_in) return { label: 'endpoint not opted in', tone: 'text-gray-400', title: '' }
  return { label: 'not opted in', tone: 'text-gray-400', title: 'Appeared after you opted the endpoint in' }
}

export default function ModelRegistry({ refreshKey, onChange }) {
  const [view, setView] = useState(null)
  const [busy, setBusy] = useState('')
  const [status, setStatus] = useState('')
  const [q, setQ] = useState('')
  const [epFilter, setEpFilter] = useState('')
  const [where, setWhere] = useState('')       // '' | local | cloud
  const [onlyOn, setOnlyOn] = useState(false)
  const [maxCost, setMaxCost] = useState('')

  const load = async () => {
    try { setView(await llmApi.registry()) } catch (e) { setStatus(`Error: ${e.message}`) }
  }
  useEffect(() => { load() }, [refreshKey])

  const run = async (label, fn) => {
    setBusy(label)
    setStatus('')
    try {
      await fn()
      await load()
      onChange?.()
    } catch (e) {
      setStatus(`Error: ${e?.response?.data?.detail || e.message}`)
    } finally {
      setBusy('')
    }
  }

  const eps = useMemo(() => Object.fromEntries((view?.endpoints || []).map((e) => [e.name, e])), [view])
  const rows = useMemo(() => {
    const needle = q.trim().toLowerCase()
    return (view?.models || []).filter((m) => {
      const ep = eps[m.endpoint]
      if (epFilter && m.endpoint !== epFilter) return false
      if (where && ep?.effective?.locality !== where) return false
      if (onlyOn && !m.opted_in) return false
      if (needle && !`${m.endpoint}/${m.model}`.toLowerCase().includes(needle)) return false
      return true
    })
  }, [view, eps, q, epFilter, where, onlyOn])

  if (!view) return null
  const onCount = (view.models || []).filter((m) => m.opted_in && m.present).length

  return (
    <section className='space-y-2'>
      <header className='flex items-center justify-between'>
        <h3 className='text-sm font-semibold text-gray-200'>
          Model registry
          <InfoTooltip text='Every model your endpoints list. Auto routing only uses models you opt in here; manual routes are not affected. Opting in a local endpoint also admits models that appear on it later; a cloud endpoint’s new models wait for you. The data zone decides which sensitivity levels may use an endpoint (restricted work only goes to local).' />
        </h3>
        <div className='flex items-center gap-2 text-xs text-gray-400'>
          <span>{onCount} of {(view.models || []).length} opted in</span>
          <button type='button' disabled={!!busy} onClick={() => run('refresh', () => llmApi.refreshRegistry())}
            title='List every endpoint’s models again' className='p-1 hover:text-gray-200 disabled:opacity-40'>
            <RefreshCw className={`w-3 h-3 ${busy === 'refresh' ? 'animate-spin' : ''}`} />
          </button>
        </div>
      </header>

      {/* Endpoints: opt-in, admit new models, where the data goes */}
      <div className='border border-gray-700 rounded-md bg-gray-900/40 divide-y divide-gray-800'>
        {(view.endpoints || []).map((ep) => (
          <div key={ep.name} className='flex flex-wrap items-center gap-3 px-3 py-2 text-xs text-gray-300'>
            <span className='font-medium text-gray-100 w-28 truncate' title={ep.base_url}>{ep.name}</span>
            <label className='flex items-center gap-1'>
              <input type='checkbox' checked={!!ep.opted_in} disabled={!!busy}
                onChange={(e) => run(`ep-${ep.name}`, () => llmApi.setEndpointRouting(ep.name, { opted_in: e.target.checked }))} />
              Opted in
            </label>
            <label className='flex items-center gap-1' title='Let models that appear on this endpoint later join auto routing by themselves'>
              <input type='checkbox' checked={!!ep.effective?.admit_new} disabled={!!busy}
                onChange={(e) => run(`ep-${ep.name}`, () => llmApi.setEndpointRouting(ep.name, { admit_new: e.target.checked }))} />
              New models join
            </label>
            <label className='flex items-center gap-1'>
              Where
              <select value={ep.locality || ''} disabled={!!busy}
                onChange={(e) => run(`ep-${ep.name}`, () => llmApi.setEndpointRouting(ep.name, { locality: e.target.value || null }))}
                className='bg-gray-800 border border-gray-700 rounded px-1 py-0.5'>
                <option value=''>guess ({ep.effective?.locality})</option>
                <option value='local'>local</option>
                <option value='cloud'>cloud</option>
              </select>
            </label>
            <label className='flex items-center gap-1' title='Which sensitivity levels may use this endpoint'>
              Data zone
              <select value={ep.data_zone || ''} disabled={!!busy}
                onChange={(e) => run(`ep-${ep.name}`, () => llmApi.setEndpointRouting(ep.name, { data_zone: e.target.value || null }))}
                className='bg-gray-800 border border-gray-700 rounded px-1 py-0.5'>
                <option value=''>default ({ep.effective?.data_zone})</option>
                {ZONES.map((z) => <option key={z} value={z}>{z.replace('_', ' ')}</option>)}
              </select>
            </label>
            <label className='flex items-center gap-1' title='Where the provider processes data, e.g. us or eu (optional)'>
              Jurisdiction
              <input defaultValue={ep.jurisdiction || ''} placeholder='any' disabled={!!busy}
                onBlur={(e) => {
                  const v = e.target.value.trim() || null
                  if (v !== (ep.jurisdiction || null)) run(`ep-${ep.name}`, () => llmApi.setEndpointRouting(ep.name, { jurisdiction: v }))
                }}
                className='w-14 bg-gray-800 border border-gray-700 rounded px-1 py-0.5' />
            </label>
            <span className={`ml-auto ${ep.health?.state === 'down' ? 'text-red-300' : ep.probe && !ep.probe.probe_ok ? 'text-amber-300' : 'text-gray-500'}`}
              title={ep.health?.last_error || ep.probe?.last_error || ''}>
              {ep.health?.state === 'down' ? 'down' : ep.probe && !ep.probe.probe_ok ? 'last listing failed' : ep.health?.state || ''}
            </span>
          </div>
        ))}
      </div>

      {/* Filters and bulk actions */}
      <div className='flex flex-wrap items-center gap-2 text-xs text-gray-300'>
        <input value={q} onChange={(e) => setQ(e.target.value)} placeholder='Search models'
          className='bg-gray-800 border border-gray-700 rounded px-2 py-0.5 w-40' />
        <select value={epFilter} onChange={(e) => setEpFilter(e.target.value)}
          className='bg-gray-800 border border-gray-700 rounded px-1 py-0.5'>
          <option value=''>All endpoints</option>
          {(view.endpoints || []).map((e) => <option key={e.name} value={e.name}>{e.name}</option>)}
        </select>
        <select value={where} onChange={(e) => setWhere(e.target.value)}
          className='bg-gray-800 border border-gray-700 rounded px-1 py-0.5'>
          <option value=''>Local and cloud</option>
          <option value='local'>Local</option>
          <option value='cloud'>Cloud</option>
        </select>
        <label className='flex items-center gap-1'>
          <input type='checkbox' checked={onlyOn} onChange={(e) => setOnlyOn(e.target.checked)} /> Opted in only
        </label>
        <span className='ml-auto flex items-center gap-1'>
          Switch off models over $
          <input value={maxCost} onChange={(e) => setMaxCost(e.target.value)} placeholder='15'
            className='w-12 bg-gray-800 border border-gray-700 rounded px-1 py-0.5' />
          /M out
          <button type='button' disabled={!!busy || !(Number(maxCost) > 0)}
            onClick={() => run('bulk', () => llmApi.registryBulk({ action: 'opt_out', endpoint: epFilter || null, max_cost_out_per_mtok: Number(maxCost) }))}
            className='px-2 py-0.5 rounded border border-gray-600 hover:bg-gray-800 disabled:opacity-40'>Apply</button>
        </span>
      </div>

      {rows.length === 0 ? (
        <div className='text-xs text-gray-400 italic'>No models match. Add an endpoint above, or refresh.</div>
      ) : (
        <div className='overflow-x-auto border border-gray-700 rounded-md'>
          <table className='w-full text-xs'>
            <thead className='bg-gray-900 text-gray-400'>
              <tr>
                {['Use', 'Model', 'Endpoint', 'Status', 'Tier', 'Context', 'Can do', 'Size', '$ in/out per M', 'Limits', '24h calls'].map((h) => (
                  <th key={h} className='text-left font-normal px-2 py-1 whitespace-nowrap'>{h}</th>
                ))}
              </tr>
            </thead>
            <tbody className='divide-y divide-gray-800 text-gray-300'>
              {rows.map((m) => {
                const st = statusOf(m, eps[m.endpoint])
                const p = m.profile || {}
                const lim = m.limits || {}
                const rpm = p.rpm || lim['x-ratelimit-limit-requests'] || lim['anthropic-ratelimit-requests-limit']
                const tpm = p.tpm || lim['x-ratelimit-limit-tokens'] || lim['anthropic-ratelimit-tokens-limit']
                return (
                  <tr key={`${m.endpoint}/${m.model}`} className={m.present ? '' : 'opacity-50'}>
                    <td className='px-2 py-1'>
                      <select value={m.auto == null ? 'follow' : m.auto ? 'on' : 'off'} disabled={!!busy}
                        onChange={(e) => {
                          const v = e.target.value === 'follow' ? null : e.target.value === 'on'
                          run(`m-${m.endpoint}/${m.model}`, () => llmApi.setModelOptIn(m.endpoint, m.model, v))
                        }}
                        className='bg-gray-800 border border-gray-700 rounded px-1 py-0.5'>
                        <option value='follow'>Follow endpoint</option>
                        <option value='on'>On</option>
                        <option value='off'>Off</option>
                      </select>
                    </td>
                    <td className='px-2 py-1 text-gray-100 whitespace-nowrap'>
                      {m.model}{m.loaded && <span className='ml-1 text-emerald-400' title='Loaded in memory now'>●</span>}
                    </td>
                    <td className='px-2 py-1 whitespace-nowrap'>
                      {m.endpoint} <span className='text-gray-500'>({eps[m.endpoint]?.effective?.data_zone?.replace('_', ' ')})</span>
                    </td>
                    <td className={`px-2 py-1 whitespace-nowrap ${st.tone}`} title={st.title}>{st.label}</td>
                    <td className='px-2 py-1'>{p.tier || '—'}{p.source === 'known' || p.source === 'unknown' ? <span className='text-gray-500' title='Guessed from the name; edit it in Model routing'> ?</span> : null}</td>
                    <td className='px-2 py-1'>{fmtCtx(p.context_window)}</td>
                    <td className='px-2 py-1 whitespace-nowrap'>{caps(p).join(', ') || '—'}</td>
                    <td className='px-2 py-1 whitespace-nowrap'>{fmtSize(p)}</td>
                    <td className='px-2 py-1 whitespace-nowrap'>{fmtCost(p)}</td>
                    <td className='px-2 py-1 whitespace-nowrap'>
                      {[rpm ? `${rpm} rpm` : null, tpm ? `${tpm} tpm` : null].filter(Boolean).join(', ') || '—'}
                    </td>
                    <td className='px-2 py-1'>
                      {m.stats_24h?.calls || 0}
                      {m.stats_24h?.error_rate ? <span className='text-amber-300'> ({Math.round(m.stats_24h.error_rate * 100)}% err)</span> : null}
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      )}
      {status && <div className='text-xs text-red-300'>{status}</div>}
    </section>
  )
}
