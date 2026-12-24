// The document behind mermaid-frame.html. It only turns diagram code into SVG
// text for utils/renderMermaid.js; it never shows anything.
import mermaid from 'mermaid'
import './index.css'   // the app's base styles, so labels measure the same as where they are shown

mermaid.initialize({
  startOnLoad: false,
  theme: 'dark',
  securityLevel: 'strict',
  // Options a diagram may not set for itself: mermaid's own list plus themeCSS (free-form CSS).
  secure: ['secure', 'securityLevel', 'startOnLoad', 'maxTextSize', 'suppressErrorRendering', 'maxEdges', 'themeCSS'],
  fontFamily: 'ui-sans-serif, system-ui, sans-serif',
  // htmlLabels: false renders text as plain <text> instead of
  // <foreignObject> + <div xhtml>. This is what makes the SVG
  // self-contained — foreignObject breaks SVG viewers, taints
  // <canvas> on rasterize, and is unsupported by svg2pdf.js.
  flowchart: { htmlLabels: false, useMaxWidth: true },
  class: { htmlLabels: false },
  state: { htmlLabels: false },
  themeVariables: {
    background: '#0f172a',
    primaryColor: '#1f2937',
    primaryTextColor: '#e5e7eb',
    primaryBorderColor: '#374151',
    lineColor: '#9ca3af',
    secondaryColor: '#111827',
    tertiaryColor: '#1e293b',
  },
})

window.renderMermaid = async (id, code) => (await mermaid.render(id, code)).svg
