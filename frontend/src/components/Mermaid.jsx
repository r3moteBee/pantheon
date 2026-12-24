import React, { useEffect, useRef, useState } from 'react'
import ExportMenu from './ExportMenu'
import { renderMermaid } from '../utils/renderMermaid'
import { mountWithoutRemote } from '../utils/remoteContent'

let _idCounter = 0
function nextId() {
  _idCounter += 1
  return `mermaid-${Date.now().toString(36)}-${_idCounter}`
}

export default function Mermaid({ code, basename = 'mermaid-diagram' }) {
  const [error, setError] = useState(null)
  const [hasSvg, setHasSvg] = useState(false)
  const containerRef = useRef(null)
  const svgRef = useRef(null)
  const idRef = useRef(nextId())

  useEffect(() => {
    let cancelled = false
    setError(null)
    setHasSvg(false)
    svgRef.current = null
    if (containerRef.current) containerRef.current.innerHTML = ''
    if (!code || !code.trim()) return
    // Rendered off to the side, then cleaned: neither step may fetch what the
    // diagram names (utils/renderMermaid.js, utils/remoteContent.js).
    renderMermaid(idRef.current, code)
      .then((svg) => {
        if (cancelled || !containerRef.current) return
        mountWithoutRemote(containerRef.current, svg)
        svgRef.current = containerRef.current.querySelector('svg')
        setHasSvg(!!svgRef.current)
      })
      .catch((err) => {
        const message = err?.message || String(err)
        if (!cancelled) {
          setError(/source image cannot be decoded/i.test(message)
            ? 'This diagram uses a picture from another site, or one that is missing. Pantheon loads only its own pictures.'
            : message)
        }
      })
    return () => { cancelled = true }
  }, [code])

  if (error) {
    return (
      <div className="my-4 rounded border border-red-900/50 bg-red-950/30 p-3">
        <div className="text-xs font-semibold text-red-300 mb-1">
          Mermaid render error
        </div>
        <pre className="text-xs text-red-200 whitespace-pre-wrap mb-2">{error}</pre>
        <pre className="text-xs text-gray-400 whitespace-pre-wrap font-mono bg-gray-950/50 rounded p-2 overflow-x-auto">{code}</pre>
      </div>
    )
  }

  return (
    <div className="my-4 group relative rounded border border-gray-800 bg-gray-950/40 p-3">
      <div ref={containerRef} className="flex justify-center overflow-x-auto" />
      {!hasSvg && (
        <div className="text-xs text-gray-400 italic text-center">Rendering diagram…</div>
      )}
      {hasSvg && (
        <div className="absolute top-2 right-2 opacity-0 group-hover:opacity-100 focus-within:opacity-100 transition">
          <ExportMenu getSvgEl={() => svgRef.current} basename={basename} />
        </div>
      )}
    </div>
  )
}
