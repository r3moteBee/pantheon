// What untrusted markup may load by itself.
//
// Markdown, SVG and HTML here come from the agent and from ingested documents.
// Anything the browser fetches when they are shown - an image, a CSS url(), an
// SVG reference - tells its host whatever the address carries, with no click. So
// shown content may load only from this app, or from data inside the document.
// Links are left alone: following one is the user's choice.

/** Does `src` point at this app over http(s)? `base` is the page's address. */
export function isSameOrigin(src, base = globalThis.location?.href) {
  if (!src || typeof src !== 'string') return false
  try {
    const u = new URL(src, base)
    return (u.protocol === 'http:' || u.protocol === 'https:') && u.origin === new URL(base).origin
  } catch {
    return false
  }
}

// \72 and \r in CSS are both "r"; a browser decodes them before it reads url(.
const decodeCss = (css) => css.replace(
  /\\(?:([0-9a-f]{1,6})(?:\r\n|[ \t\r\n\f])?|(\r\n|[\n\r\f])|([\s\S]))/gi,
  (_, hex, newline, ch) => {
    if (newline) return ''
    if (!hex) return ch
    const n = parseInt(hex, 16)
    return n && n <= 0x10ffff ? String.fromCodePoint(n) : '\ufffd'
  },
)
const CSS_LOADER = /@import|(?:url|src|image|image-set|cross-fade|element|paint)\s*\(/gi
const CSS_LOCAL = /^url\(\s*["']?\s*(?:#|data:(?:image\/(?:png|gif|jpe?g|webp|avif|bmp)|font\/|application\/(?:x-)?font))/i

/** Could this CSS (a stylesheet, a style attribute, an SVG paint value) fetch
 *  something? Only url(#id) and embedded pictures and fonts are known not to. */
export function cssLoadsRemote(css) {
  const text = decodeCss(String(css || ''))
  for (const m of text.matchAll(CSS_LOADER)) {
    if (!CSS_LOCAL.test(text.slice(m.index, m.index + 80))) return true
  }
  return false
}

const DROP = new Set(['script', 'iframe', 'frame', 'object', 'embed', 'link', 'meta', 'base'])
const ANIMATION = new Set(['animate', 'set', 'animatemotion', 'animatetransform', 'animatecolor'])
const URL_ATTRS = new Set(['href', 'src', 'poster', 'data', 'background', 'action', 'formaction', 'longdesc'])
const ALWAYS_DROP_ATTRS = new Set(['srcset', 'imagesrcset', 'ping', 'lowsrc'])
const IMAGES = new Set(['img', 'image'])

const local = (name) => String(name || '').toLowerCase().split(':').pop()

function keepAttr(tag, name, value, base) {
  const attr = local(name)
  if (ALWAYS_DROP_ATTRS.has(attr)) return false
  if (!URL_ATTRS.has(attr)) return !cssLoadsRemote(value)
  if (attr === 'href' && (tag === 'a' || tag === 'area')) return true
  const v = String(value || '').trim()
  if (v === '' || v.startsWith('#')) return true
  // Only for pictures: an SVG <use> of another file would bring that file's references along.
  return IMAGES.has(tag) && (/^data:image\//i.test(v) || isSameOrigin(v, base))
}

/** Remove from `root`'s tree everything that would load from elsewhere. Run it on
 *  markup parsed into an inert document (parseInert), before it enters the page. */
export function stripRemote(root, base = globalThis.location?.href) {
  for (const el of [...root.querySelectorAll('*')]) {
    const tag = local(el.localName)
    const animates = ANIMATION.has(tag) ? local(el.getAttribute('attributeName')) : ''
    if (DROP.has(tag) || ['href', 'src', 'style'].includes(animates)
        || (tag === 'style' && cssLoadsRemote(el.textContent))) {
      el.remove()
      continue
    }
    for (const { name, value } of [...el.attributes]) {
      if (!keepAttr(tag, name, value, base)) el.removeAttribute(name)
    }
  }
  return root
}

/** Parse HTML/SVG text into nodes that load nothing and run nothing: a document
 *  without a window. Adding it to the page with innerHTML first would already fetch. */
export function parseInert(markup) {
  const body = document.implementation.createHTMLDocument('').body
  body.innerHTML = markup
  return body
}

/** Put untrusted (already script-free) markup into `container` without letting it
 *  load anything from elsewhere. The nodes are moved, not re-parsed. */
export function mountWithoutRemote(container, markup) {
  container.replaceChildren(...stripRemote(parseInert(markup)).childNodes)
}
