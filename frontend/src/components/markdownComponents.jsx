import React from 'react'
import Mermaid from './Mermaid'
import CodeBlock, { nodeText } from './chat/CodeBlock'
import { isSameOrigin } from '../utils/remoteContent'

// Fenced code: ```mermaid renders as a diagram; everything else as a
// CodeBlock (language label, copy button, syntax highlighting). With
// react-markdown 9 the <pre> wrapper is the only reliable block-vs-inline
// signal (the `inline` prop is gone), so block handling lives here and a
// call site's `code` override only styles inline code.
function PreOverride({ children, node, ...rest }) {
  const child = React.Children.toArray(children)[0]
  const className = child?.props?.className || ''
  const code = nodeText(child?.props?.children).replace(/\n$/, '')
  if (className.includes('language-mermaid')) return <Mermaid code={code} />
  if (child?.props) {
    const lang = (className.match(/language-([\w+#.-]+)/) || [])[1] || ''
    return <CodeBlock code={code} lang={lang} />
  }
  return <pre {...rest}>{children}</pre>
}

const webUrl = (src) => {
  try {
    const u = new URL(src, window.location.href)
    return /^https?:$/.test(u.protocol) ? u : null
  } catch {
    return null
  }
}

// Images load only from this app. Any other address becomes a link: loading it
// would tell that host whatever the text's author put in the address, as soon as
// the text is shown (chat replies, artifacts, previewed files, memory, plans).
export function MarkdownImage({ src, alt, node, ...props }) {
  if (isSameOrigin(src)) return <img src={src} alt={alt} {...props} />
  const url = src ? webUrl(src) : null
  const label = `image not loaded: ${alt || 'image'}${src ? ` (${url ? url.host : 'not a web address'})` : ''}`
  return url
    ? <a href={src} target="_blank" rel="noopener noreferrer nofollow" className="italic text-gray-400 underline">{label}</a>
    : <span className="italic text-gray-400">{label}</span>
}

export const defaultMarkdownComponents = {
  pre: PreOverride,
  img: MarkdownImage,
}
