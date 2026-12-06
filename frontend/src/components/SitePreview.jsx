import React, { useCallback, useEffect, useRef, useState } from 'react'
import { AlertTriangle, ExternalLink, Loader, Maximize2, Play, RefreshCw, X } from 'lucide-react'
import { artifactsApi } from '../api/client'

/**
 * Run an HTML artifact (and the CSS/JS/images next to it) as a page.
 *
 * The backend bundles the page into one document (see artifacts/site_preview.py)
 * and it runs in an opaque-origin sandbox: scripts work, but the page can't read
 * the user's session or call the Pantheon API. Links to other local .html pages
 * arrive as a postMessage and open that page here.
 */
export const SANDBOX = 'allow-scripts allow-modals allow-pointer-lock allow-popups allow-forms'
const ALLOW = 'fullscreen; autoplay; gamepad; clipboard-write'

export const isHtmlPath = (p) => /\.html?$/i.test(p || '')

function popOut(doc, title) {
  // The new tab holds only a sandboxed frame, so the page still can't reach Pantheon.
  const w = window.open('', '_blank')
  if (!w) { alert('The browser blocked the new tab. Allow pop-ups for Pantheon and try again.'); return }
  w.opener = null
  w.document.title = `${title} · Preview`
  Object.assign(w.document.body.style, { margin: '0', background: '#fff' })
  const f = w.document.createElement('iframe')
  f.setAttribute('sandbox', SANDBOX)
  f.setAttribute('allow', ALLOW)
  f.setAttribute('referrerpolicy', 'no-referrer')
  f.title = title
  Object.assign(f.style, { border: '0', width: '100vw', height: '100vh', display: 'block' })
  f.srcdoc = doc
  w.document.body.appendChild(f)
}

/** The running page plus a slim toolbar. `reloadKey` re-bundles when the files change. */
export function SiteFrame({ projectId, path, reloadKey, onOpenPath, onExpand, className = '' }) {
  const [state, setState] = useState({ loading: true })
  const [run, setRun] = useState(0)
  const frame = useRef(null)

  useEffect(() => {
    let cancelled = false
    setState({ loading: true })
    artifactsApi.sitePreview(projectId, path)
      .then((r) => { if (!cancelled) setState({ data: r.data }) })
      .catch((e) => { if (!cancelled) setState({ error: e.response?.data?.detail || e.message }) })
    return () => { cancelled = true }
  }, [projectId, path, reloadKey, run])

  useEffect(() => {
    const onMsg = (e) => {
      if (!frame.current || e.source !== frame.current.contentWindow) return
      if (e.data?.type === 'pantheon-preview-open' && typeof e.data.path === 'string') onOpenPath?.(e.data.path)
    }
    window.addEventListener('message', onMsg)
    return () => window.removeEventListener('message', onMsg)
  }, [onOpenPath])

  const data = state.data
  const btn = 'p-1 rounded text-gray-400 hover:text-gray-200 hover:bg-gray-800 disabled:opacity-40'
  return (
    <div className={`flex flex-col min-h-0 ${className}`}>
      <div className="flex items-center gap-2 px-3 py-1.5 border-b border-gray-800 bg-gray-900/60 text-xs text-gray-400">
        <Play className="w-3 h-3 text-brand-400 shrink-0" />
        <span className="truncate min-w-0" title={path}>{path}</span>
        {data && <span className="shrink-0 text-gray-500">· {data.files} file{data.files === 1 ? '' : 's'}</span>}
        <span className="ml-auto" />
        <button onClick={() => setRun((n) => n + 1)} className={btn} title="Run again (picks up saved changes)" aria-label="Run again">
          <RefreshCw className={`w-3.5 h-3.5 ${state.loading ? 'animate-spin' : ''}`} />
        </button>
        {onExpand && (
          <button onClick={onExpand} className={btn} title="Full size" aria-label="Full size"><Maximize2 className="w-3.5 h-3.5" /></button>
        )}
        <button onClick={() => data && popOut(data.html, path.split('/').pop())} disabled={!data} className={btn}
                title="Open in a new tab" aria-label="Open in a new tab">
          <ExternalLink className="w-3.5 h-3.5" />
        </button>
      </div>
      {data?.warnings?.length > 0 && (
        <div className="px-3 py-1.5 border-b border-amber-900/50 bg-amber-950/40 text-xs text-amber-200 space-y-0.5">
          {data.warnings.map((w) => (
            <div key={w} className="flex gap-1.5"><AlertTriangle className="w-3 h-3 mt-0.5 shrink-0" /> {w}</div>
          ))}
        </div>
      )}
      <div className="flex-1 min-h-0 bg-white">
        {state.loading && <div className="h-full flex items-center justify-center bg-gray-950 text-xs text-gray-400"><Loader className="w-4 h-4 animate-spin mr-2" /> Building preview…</div>}
        {state.error && <div className="p-4 bg-gray-950 text-xs text-red-300 h-full">Preview failed: {String(state.error)}</div>}
        {data && (
          <iframe
            ref={frame}
            key={`${run}:${reloadKey}:${path}`}
            srcDoc={data.html}
            title={`Preview of ${path}`}
            sandbox={SANDBOX}
            allow={ALLOW}
            referrerPolicy="no-referrer"
            className="w-full h-full border-0 block"
          />
        )}
      </div>
    </div>
  )
}

/** Full-window preview. Follows links between the folder's pages. */
export function SitePreviewModal({ projectId, path: startPath, onClose }) {
  const [path, setPath] = useState(startPath)
  useEffect(() => setPath(startPath), [startPath])
  useEffect(() => {
    const onKey = (e) => { if (e.key === 'Escape') onClose() }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose])
  const open = useCallback((p) => setPath(p), [])
  return (
    <div className="fixed inset-0 z-50 bg-black/70 flex p-2 sm:p-6" role="dialog" aria-modal="true" aria-label={`Preview of ${path}`}>
      <div className="flex-1 flex flex-col min-w-0 rounded-lg overflow-hidden border border-gray-700 bg-gray-950 shadow-2xl">
        <div className="flex items-center px-3 py-2 border-b border-gray-800">
          <span className="text-sm text-gray-100 font-medium">Preview</span>
          {path !== startPath && (
            <button onClick={() => setPath(startPath)} className="ml-3 text-xs text-brand-300 hover:underline">Back to {startPath.split('/').pop()}</button>
          )}
          <button onClick={onClose} className="ml-auto p-1 rounded text-gray-400 hover:text-gray-200 hover:bg-gray-800" aria-label="Close preview" title="Close (Esc)">
            <X className="w-4 h-4" />
          </button>
        </div>
        <SiteFrame projectId={projectId} path={path} onOpenPath={open} className="flex-1" />
      </div>
    </div>
  )
}
