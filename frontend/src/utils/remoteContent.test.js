// Plain Node tests (no runner dependency):
//   cd frontend && node --test src/utils/remoteContent.test.js
import test from 'node:test'
import assert from 'node:assert/strict'
import { cssLoadsRemote, isSameOrigin, stripRemote } from './remoteContent.js'

const BASE = 'https://pantheon.test/chat'

test('only this app counts as same-origin', () => {
  for (const s of ['/api/x.png', 'x.png', 'https://pantheon.test/a']) assert.ok(isSameOrigin(s, BASE), s)
  for (const s of ['https://evil.test/a', '//evil.test/a', '/\\evil.test/a', 'http://pantheon.test/a',
    'https://pantheon.test:8443/a', 'data:image/png;base64,AA', 'javascript:1', 'workspace://a.png', '', null]) {
    assert.ok(!isSameOrigin(s, BASE), String(s))
  }
})

test('CSS that could fetch is recognised', () => {
  for (const css of [
    'fill:url(https://evil.test/a)', 'fill: URL( "//evil.test/a" )', "a{mask:url('http://evil.test')}",
    '@import "https://evil.test/a.css";', '@\\69mport "https://evil.test"', 'a{b:u\\72l(https://evil.test)}',
    'a{b:\\75 rl(https://evil.test)}', 'a{b:u\\\nrl(https://evil.test)}', 'a{b:image-set("https://evil.test/a" 1x)}',
    'a{b:-webkit-image-set("https://evil.test/a" 1x)}', '@font-face{src:src("https://evil.test/f")}',
    'a{b:url(#ok);c:url(https://evil.test)}', '"/*";b:url(https://evil.test);"*/"', 'a{b:url(/api/x.svg#m)}',
    'a{b:url(data:image/svg+xml,%3Csvg/%3E#m)}', 'a{b:url(/**/https://evil.test)}', 'a{b:url("\\68ttps://evil.test")}',
  ]) assert.ok(cssLoadsRemote(css), css)
})

test('ordinary diagram CSS is not', () => {
  for (const css of [
    '', null, 'fill:#f96;stroke:#333;stroke-width:4px', 'marker-end:url(#arrow)', 'filter:url( "#shadow" )',
    'a{background:url(data:image/png;base64,AA==)}', '@font-face{src:url(data:font/woff2;base64,AA)}',
    '@keyframes dash{to{stroke-dashoffset:0}}', 'M10 10 L20 20', 'translate(10, 20) rotate(0)',
  ]) assert.ok(!cssLoadsRemote(css), String(css))
})

// Just enough of an element for stripRemote.
const el = (localName, attrs = {}, text = '') => ({
  localName, textContent: text, removed: false,
  get attributes() { return Object.entries(attrs).map(([name, value]) => ({ name, value })) },
  getAttribute: (n) => attrs[n] ?? null,
  removeAttribute: (n) => { delete attrs[n] },
  remove() { this.removed = true },
  attrs,
})
const strip = (...els) => { stripRemote({ querySelectorAll: () => els }, BASE); return els }

test('references to other hosts are removed, the rest stays', () => {
  const [img, feImage, use, circle, link, styled] = strip(
    el('image', { href: 'https://evil.test/a', 'xlink:href': '//evil.test/a', width: '5' }),
    el('feImage', { href: 'https://evil.test/a' }),
    el('use', { 'xlink:href': '/api/other.svg#x' }),
    el('circle', { fill: 'url(https://evil.test/a)', 'marker-end': 'url(#arrow)' }),
    el('a', { 'xlink:href': 'https://example.test/', ping: 'https://evil.test/', target: '_blank' }),
    el('g', { style: 'background:u\\72l(//evil.test)', class: 'node' }),
  )
  assert.deepEqual(img.attrs, { width: '5' })
  assert.deepEqual(feImage.attrs, {})
  assert.deepEqual(use.attrs, {})
  assert.deepEqual(circle.attrs, { 'marker-end': 'url(#arrow)' })
  assert.deepEqual(link.attrs, { 'xlink:href': 'https://example.test/', target: '_blank' })
  assert.deepEqual(styled.attrs, { class: 'node' })
})

test('pictures from this app or inside the document stay', () => {
  const attrs = { href: '/api/artifacts/1/raw' }
  const [a, b, c, d] = strip(el('image', { ...attrs }), el('img', { src: 'data:image/png;base64,AA', srcset: 'https://evil.test 2x' }),
    el('use', { href: '#symbol' }), el('path', { d: 'M0 0' }))
  assert.deepEqual(a.attrs, attrs)
  assert.deepEqual(b.attrs, { src: 'data:image/png;base64,AA' })
  assert.deepEqual(c.attrs, { href: '#symbol' })
  assert.deepEqual(d.attrs, { d: 'M0 0' })
})

test('elements that load by themselves are removed', () => {
  const els = strip(
    el('style', {}, '@import "https://evil.test"'), el('style', {}, '.a{fill:red}'), el('link', { href: '/a.css' }),
    el('iframe', { src: '/x' }), el('set', { attributeName: 'href', to: 'https://evil.test' }),
    el('animate', { attributeName: 'opacity', values: '0;1' }),
  )
  assert.deepEqual(els.map((e) => e.removed), [true, false, true, true, true, false])
})
