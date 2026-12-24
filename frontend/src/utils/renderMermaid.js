// Diagram code -> SVG text, laid out inside a hidden same-origin frame
// (mermaid-frame.html) whose Content-Security-Policy allows no outside request.
//
// Diagrams are written by the agent and by ingested documents. Mermaid loads the
// image of `A@{ img: "https://…" }` and any CSS url() while it measures the
// diagram, so cleaning its output comes too late: by then the browser has already
// sent the address, with whatever text was put in it. The policy can't be set on
// the app's page instead, because the HTML preview frames would inherit it.
//
// The returned SVG still names those addresses. Pass it through
// remoteContent.stripRemote before it goes into the page.

let framePromise = null

function loadFrame() {
  if (!framePromise) {
    framePromise = new Promise((resolve, reject) => {
      const frame = document.createElement('iframe')
      frame.src = '/mermaid-frame.html'
      frame.title = 'Diagram renderer'
      frame.tabIndex = -1
      frame.setAttribute('aria-hidden', 'true')
      // Laid out but not visible: with display:none nothing can be measured.
      Object.assign(frame.style, {
        position: 'fixed', left: '-10000px', top: '0', height: '800px', border: '0',
        visibility: 'hidden', pointerEvents: 'none',
      })
      const fail = () => { frame.remove(); framePromise = null; reject(new Error('The diagram renderer did not load. Reload the page and try again.')) }
      // `load` waits for the frame's module script, which sets renderMermaid.
      frame.onload = () => (typeof frame.contentWindow?.renderMermaid === 'function' ? resolve(frame) : fail())
      frame.onerror = fail
      document.body.appendChild(frame)
    })
  }
  return framePromise
}

export async function renderMermaid(id, code) {
  const frame = await loadFrame()
  frame.style.width = `${window.innerWidth}px`   // some diagrams (gantt) fill the width they are given
  return frame.contentWindow.renderMermaid(id, code)
}
