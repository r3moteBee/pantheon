import { useEffect, useMemo, useState } from 'react'
import { X, Plus } from 'lucide-react'
import { llmApi } from '../../api/client'
import InfoTooltip from '../help/InfoTooltip'

// The auto-routing switch and its policy: routing profiles, per-class pins
// and limits, sensitivity, and a preview of the route it would build.
// Manual routes (Model routing, above) stay in charge unless Auto is on.

const FACTORS = ['quality', 'cost', 'local', 'speed', 'reliability']
const SENSITIVITIES = ['public', 'internal', 'confidential', 'restricted']
const TIERS = ['fast', 'standard', 'frontier']
const listText = (xs) => (xs || []).join(', ')
const parseList = (s) => s.split(',').map((x) => x.trim()).filter(Boolean)

export default function AutoRouting({ refreshKey, onChange }) {
  const [view, setView] = useState(null)
  const [classes, setClasses] = useState([])
  const [models, setModels] = useState([])       // registry rows, for pins
  const [status, setStatus] = useState('')
  const [newProfile, setNewProfile] = useState('')
  const [preview, setPreview] = useState(null)
  const [pv, setPv] = useState({ task_class: 'agent', sensitivity: '', profile: '' })
  const [log, setLog] = useState([])

  const load = async () => {
    try {
      const [v, tc, reg, res] = await Promise.all([
        llmApi.getAutoPolicy(), llmApi.taskClasses(), llmApi.registry(),
        llmApi.autoResolutions({ hours: 24, limit: 10 }).catch(() => []),
      ])
      setView(v)
      setClasses(tc.filter((c) => !(v.never_auto || []).includes(c.id)))
      setModels((reg.models || []).filter((m) => m.present))
      setLog(res)
    } catch (e) {
      setStatus(`Error: ${e.message}`)
    }
  }
  useEffect(() => { load() }, [refreshKey])

  const save = async (update) => {
    setStatus('')
    try {
      setView(await llmApi.setAutoPolicy(update))
      setPreview(null)
      onChange?.()
    } catch (e) {
      setStatus(`Error: ${e?.response?.data?.detail || e.message}`)
    }
  }

  const pol = view?.policy
  const profiles = useMemo(() => Object.keys(pol?.profiles || {}), [pol])
  if (!pol) return null

  const saveClass = (cls, patch) => save({ classes: { [cls]: { ...(pol.classes[cls] || {}), ...patch } } })
  const saveProfile = (name, patch) => save({ profiles: { [name]: { ...(pol.profiles[name] || {}), ...patch } } })

  const runPreview = async () => {
    setStatus('')
    try {
      const params = Object.fromEntries(Object.entries(pv).filter(([, v]) => v))
      setPreview(await llmApi.autoPreview(params))
    } catch (e) {
      setStatus(`Error: ${e?.response?.data?.detail || e.message}`)
    }
  }

  const reseed = async () => {
    setStatus('')
    try { setView(await llmApi.reseedPins()) } catch (e) { setStatus(`Error: ${e.message}`) }
  }

  return (
    <section className='space-y-3'>
      <header className='flex items-center justify-between'>
        <h3 className='text-sm font-semibold text-gray-200'>
          Auto routing
          <InfoTooltip text='Off by default. When on, each class’s route is built from the models you opted in under Model registry, ranked by a routing profile, with pinned models first. Shadow logs what auto routing would pick while your manual routes keep serving. Sensitivity is a hard limit: restricted work only goes to local models and fails rather than reach a cloud model. Embeddings and reranking never change automatically.' />
        </h3>
      </header>

      {/* The switch */}
      <div className='flex flex-wrap items-center gap-4 text-xs text-gray-300'>
        <div className='flex rounded border border-gray-700 overflow-hidden'>
          {['manual', 'auto'].map((m) => (
            <button key={m} type='button' onClick={() => save({ mode: m })}
              className={`px-3 py-1 ${pol.mode === m ? 'bg-gray-700 text-gray-100' : 'text-gray-400 hover:text-gray-200'}`}>
              {m === 'manual' ? 'Manual routes' : 'Auto'}
            </button>
          ))}
        </div>
        <label className='flex items-center gap-1.5' title='Log what auto routing would pick while manual routes keep serving'>
          <input type='checkbox' checked={!!pol.shadow} disabled={pol.mode === 'auto'}
            onChange={(e) => save({ shadow: e.target.checked })} />
          Shadow (log only)
        </label>
        <label className='flex items-center gap-1.5'>
          Default sensitivity
          <select value={pol.default_sensitivity} onChange={(e) => save({ default_sensitivity: e.target.value })}
            className='bg-gray-800 border border-gray-700 rounded px-1 py-0.5'>
            {SENSITIVITIES.map((s) => <option key={s} value={s}>{s}</option>)}
          </select>
        </label>
        <label className='flex items-center gap-1.5' title='Use models whose capabilities were only guessed from their name'>
          <input type='checkbox' checked={!!pol.global?.allow_unverified}
            onChange={(e) => save({ global: { allow_unverified: e.target.checked } })} />
          Use guessed profiles
        </label>
      </div>

      {/* Profiles */}
      <div className='space-y-1'>
        <div className='text-xs text-gray-400'>
          Routing profiles
          <InfoTooltip text='What a good fit means: weights for quality, cost, local, speed and reliability (0 to 5), plus limits. Deleting a starter profile puts its defaults back.' />
        </div>
        <div className='overflow-x-auto border border-gray-700 rounded-md'>
          <table className='w-full text-xs'>
            <thead className='bg-gray-900 text-gray-400'>
              <tr>
                {['Profile', ...FACTORS, 'Max $/M out', 'Local only', ''].map((h) => (
                  <th key={h} className='text-left font-normal px-2 py-1 whitespace-nowrap'>{h}</th>
                ))}
              </tr>
            </thead>
            <tbody className='divide-y divide-gray-800 text-gray-300'>
              {profiles.map((name) => {
                const p = pol.profiles[name]
                return (
                  // keyed on the saved values so the inputs show a reset or another change
                  <tr key={`${name}:${JSON.stringify(p)}`}>
                    <td className='px-2 py-1 text-gray-100'>{p.label || name}</td>
                    {FACTORS.map((f) => (
                      <td key={f} className='px-2 py-1'>
                        <input type='number' min='0' max='5' step='0.5' defaultValue={p.weights?.[f] ?? 0}
                          onBlur={(e) => {
                            const v = Number(e.target.value) || 0
                            if (v !== (p.weights?.[f] ?? 0)) saveProfile(name, { weights: { ...(p.weights || {}), [f]: v } })
                          }}
                          className='w-12 bg-gray-800 border border-gray-700 rounded px-1 py-0.5' />
                      </td>
                    ))}
                    <td className='px-2 py-1'>
                      <input defaultValue={p.max_cost_out_per_mtok ?? ''} placeholder='any'
                        onBlur={(e) => {
                          const v = e.target.value.trim() === '' ? null : Number(e.target.value)
                          if (v !== (p.max_cost_out_per_mtok ?? null)) saveProfile(name, { max_cost_out_per_mtok: v })
                        }}
                        className='w-14 bg-gray-800 border border-gray-700 rounded px-1 py-0.5' />
                    </td>
                    <td className='px-2 py-1'>
                      <input type='checkbox' checked={!!p.local_only} onChange={(e) => saveProfile(name, { local_only: e.target.checked })} />
                    </td>
                    <td className='px-2 py-1 text-right'>
                      <button type='button' onClick={() => save({ profiles: { [name]: null } })}
                        title={['balanced', 'frugal', 'private', 'urgent'].includes(name) ? 'Reset to its defaults' : 'Delete'}
                        className='p-0.5 text-gray-500 hover:text-gray-200'><X className='w-3 h-3' /></button>
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
        <div className='flex items-center gap-1 text-xs'>
          <input value={newProfile} onChange={(e) => setNewProfile(e.target.value)} placeholder='new profile name'
            className='bg-gray-800 border border-gray-700 rounded px-2 py-0.5 w-40 text-gray-300' />
          <button type='button' disabled={!newProfile.trim() || profiles.includes(newProfile.trim().toLowerCase())}
            title={profiles.includes(newProfile.trim().toLowerCase()) ? 'A profile with that name exists' : ''}
            onClick={() => {
              const label = newProfile.trim()
              save({ profiles: { [label.toLowerCase()]: { label, weights: { quality: 2, cost: 2, local: 2, speed: 1, reliability: 1 } } } })
              setNewProfile('')
            }}
            className='flex items-center gap-1 px-2 py-0.5 rounded border border-gray-600 text-gray-300 hover:bg-gray-800 disabled:opacity-40'>
            <Plus className='w-3 h-3' /> Add
          </button>
        </div>
      </div>

      {/* Classes */}
      <div className='space-y-1'>
        <div className='flex items-center justify-between text-xs text-gray-400'>
          <span>
            Per class
            <InfoTooltip text='Pinned models go first, in order. "Pins only" uses nothing but the pins (Quick chat and Long context start that way so the chat router does not start using them by surprise). Deny keeps models off a class: endpoint/model, endpoint/* or a model name.' />
          </span>
          <button type='button' onClick={reseed} className='text-gray-400 hover:text-gray-200 underline'>
            Copy my manual routes into the pins again
          </button>
        </div>
        <div className='border border-gray-700 rounded-md bg-gray-900/40 divide-y divide-gray-800'>
          {classes.map((tc) => {
            const cp = pol.classes[tc.id] || {}
            const def = view.class_defaults?.[tc.id] || {}
            return (
              <div key={tc.id} className='px-3 py-2 space-y-1 text-xs text-gray-300'>
                <div className='flex flex-wrap items-center gap-3'>
                  <span className='font-medium text-gray-100 w-32'>{tc.label}</span>
                  <label className='flex items-center gap-1'>
                    Profile
                    <select value={cp.profile || ''} onChange={(e) => saveClass(tc.id, { profile: e.target.value || null })}
                      className='bg-gray-800 border border-gray-700 rounded px-1 py-0.5'>
                      <option value=''>default ({def.profile || 'balanced'})</option>
                      {profiles.map((p) => <option key={p} value={p}>{p}</option>)}
                    </select>
                  </label>
                  <label className='flex items-center gap-1'>
                    Min tier
                    <select value={cp.min_tier || ''} onChange={(e) => saveClass(tc.id, { min_tier: e.target.value || null })}
                      className='bg-gray-800 border border-gray-700 rounded px-1 py-0.5'>
                      <option value=''>default ({def.min_tier || 'none'})</option>
                      {TIERS.map((t) => <option key={t} value={t}>{t}</option>)}
                    </select>
                  </label>
                  <label className='flex items-center gap-1'>
                    <input type='checkbox' checked={!!cp.pins_only} onChange={(e) => saveClass(tc.id, { pins_only: e.target.checked })} />
                    Pins only
                  </label>
                  <label className='flex items-center gap-1'>
                    Sensitivity
                    <select value={cp.sensitivity || ''} onChange={(e) => saveClass(tc.id, { sensitivity: e.target.value || null })}
                      className='bg-gray-800 border border-gray-700 rounded px-1 py-0.5'>
                      <option value=''>default</option>
                      {SENSITIVITIES.map((s) => <option key={s} value={s}>{s}</option>)}
                    </select>
                  </label>
                </div>
                <div className='flex flex-wrap items-center gap-1'>
                  <span className='text-gray-500 w-32'>Pins</span>
                  {(cp.pins || []).map((p, i) => (
                    <span key={`${p.endpoint}/${p.model}`} className='inline-flex items-center gap-1 rounded bg-gray-800 border border-gray-700 pl-2 pr-0.5'>
                      {i + 1}. {p.model} <span className='text-gray-500'>@ {p.endpoint}</span>
                      <button type='button' onClick={() => saveClass(tc.id, { pins: cp.pins.filter((_, j) => j !== i) })}
                        className='p-0.5 text-gray-500 hover:text-gray-200'><X className='w-3 h-3' /></button>
                    </span>
                  ))}
                  <select value='' onChange={(e) => {
                    if (!e.target.value) return
                    const [endpoint, ...rest] = e.target.value.split('/')
                    saveClass(tc.id, { pins: [...(cp.pins || []), { endpoint, model: rest.join('/') }] })
                  }} className='bg-gray-800 border border-gray-700 rounded px-1 py-0.5'>
                    <option value=''>+ pin a model</option>
                    {models.map((m) => <option key={`${m.endpoint}/${m.model}`} value={`${m.endpoint}/${m.model}`}>{m.model} @ {m.endpoint}</option>)}
                  </select>
                </div>
                <div className='flex flex-wrap items-center gap-1'>
                  <span className='text-gray-500 w-32'>Deny / allow</span>
                  <input key={`deny:${listText(cp.deny)}`} defaultValue={listText(cp.deny)} placeholder='deny: endpoint/model, …'
                    onBlur={(e) => { const v = parseList(e.target.value); if (listText(v) !== listText(cp.deny)) saveClass(tc.id, { deny: v }) }}
                    className='flex-1 min-w-[10rem] bg-gray-800 border border-gray-700 rounded px-1 py-0.5' />
                  <input key={`allow:${listText(cp.allow)}`} defaultValue={listText(cp.allow)} placeholder='allow only (empty = any)'
                    onBlur={(e) => { const v = parseList(e.target.value); if (listText(v) !== listText(cp.allow)) saveClass(tc.id, { allow: v }) }}
                    className='flex-1 min-w-[10rem] bg-gray-800 border border-gray-700 rounded px-1 py-0.5' />
                </div>
              </div>
            )
          })}
        </div>
      </div>

      {/* Preview */}
      <div className='space-y-1'>
        <div className='flex flex-wrap items-center gap-2 text-xs text-gray-300'>
          <span className='text-gray-400'>Preview</span>
          <select value={pv.task_class} onChange={(e) => setPv({ ...pv, task_class: e.target.value })}
            className='bg-gray-800 border border-gray-700 rounded px-1 py-0.5'>
            {classes.map((c) => <option key={c.id} value={c.id}>{c.label}</option>)}
          </select>
          <select value={pv.sensitivity} onChange={(e) => setPv({ ...pv, sensitivity: e.target.value })}
            className='bg-gray-800 border border-gray-700 rounded px-1 py-0.5'>
            <option value=''>default sensitivity</option>
            {SENSITIVITIES.map((s) => <option key={s} value={s}>{s}</option>)}
          </select>
          <select value={pv.profile} onChange={(e) => setPv({ ...pv, profile: e.target.value })}
            className='bg-gray-800 border border-gray-700 rounded px-1 py-0.5'>
            <option value=''>class profile</option>
            {profiles.map((p) => <option key={p} value={p}>{p}</option>)}
          </select>
          <button type='button' onClick={runPreview}
            className='px-2 py-0.5 rounded border border-gray-600 hover:bg-gray-800'>Show route</button>
        </div>
        {preview && <ResolutionView r={preview} />}
      </div>

      {log.length > 0 && (
        <details className='text-xs text-gray-300'>
          <summary className='cursor-pointer text-gray-400'>Recent routes built ({log.length})</summary>
          <div className='mt-1 space-y-2'>
            {log.map((r) => <ResolutionView key={r.id} r={r} compact />)}
          </div>
        </details>
      )}
      {status && <div className='text-xs text-red-300'>{status}</div>}
    </section>
  )
}

function ResolutionView({ r, compact }) {
  const excluded = Object.entries(r.excluded || {})
  return (
    <div className='border border-gray-700 rounded-md bg-gray-900/40 px-3 py-2 text-xs text-gray-300 space-y-1'>
      <div className='text-gray-400'>
        {r.task_class} · profile {r.profile} · {r.hints?.sensitivity || 'internal'}
        {r.shadow ? ' · shadow, logged only' : ''}
        {compact && r.ts ? ` · ${new Date(r.ts * 1000).toLocaleString()}` : ''}
        {!compact && r.mode === 'manual' ? ' · auto routing is off for this class, so your manual route serves it' : ''}
        {r.fallback === 'manual' ? ' · nothing opted in passed, manual route used' : ''}
      </div>
      {!r.blocked && !(r.route || []).length && (
        <div className='text-amber-300'>No model fits, and this class has no manual route, so nothing is routed here.</div>
      )}
      {r.blocked ? (
        <div className='text-red-300'>Blocked: {r.blocked}</div>
      ) : (
        <ol className='list-decimal list-inside space-y-0.5'>
          {(r.route || []).map((e) => (
            <li key={`${e.endpoint}/${e.model}`}>
              <span className='text-gray-100'>{e.model}</span> @ {e.endpoint}
              <span className='text-gray-500'> - {e.reason}</span>
            </li>
          ))}
        </ol>
      )}
      {!compact && excluded.length > 0 && (
        <div className='text-gray-500'>
          Left out: {excluded.map(([why, n]) => `${n} ${why}`).join('; ')}
        </div>
      )}
    </div>
  )
}
