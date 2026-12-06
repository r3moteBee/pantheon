"""Run an HTML artifact as a page: bundle it with the files it uses.

The Artifacts page shows the result in an ``<iframe sandbox="allow-scripts"
srcdoc=…>``: an opaque origin that can run the page's scripts but can't read
the user's session or call the Pantheon API. A srcdoc page has no URL of its
own, so a plain ``<script src="game.js">`` would point nowhere. This module
makes the page self-contained:

* stylesheets, classic scripts and media referenced by the HTML are inlined
  (CSS ``url()`` and ``@import`` too);
* ES modules are served through an import map: every local import is
  rewritten to an absolute URL under ``VBASE``, mapped to a ``data:`` module;
* the folder's files are embedded as a small virtual file system, and a shim
  sends the page's own requests for them (``fetch``, XHR, ``img.src``,
  ``new Audio``, dynamic ``<script>``/``<link>``, workers) to blob: URLs;
* links to other local ``.html`` pages ask the parent to open that page.

Not covered: projects that need a build step (bare imports such as
``import 'react'``), server code, and ``new Request('relative')``.
"""
from __future__ import annotations

import base64
import html as html_mod
import json
import mimetypes
import posixpath
import re
from typing import Any
from urllib.parse import unquote

VBASE = "https://preview.pantheon.invalid/"
MAX_FILE = 8 * 1024 * 1024        # one embedded file
MAX_TOTAL = 24 * 1024 * 1024      # all embedded files together
SKIP_DIRS = ("node_modules/", ".git/", "__pycache__/")

_EXTRA_TYPES = {
    ".js": "text/javascript", ".mjs": "text/javascript", ".cjs": "text/javascript",
    ".css": "text/css", ".json": "application/json", ".wasm": "application/wasm",
    ".svg": "image/svg+xml", ".webp": "image/webp", ".ico": "image/x-icon",
    ".woff": "font/woff", ".woff2": "font/woff2", ".ttf": "font/ttf", ".otf": "font/otf",
    ".mp3": "audio/mpeg", ".ogg": "audio/ogg", ".wav": "audio/wav", ".m4a": "audio/mp4",
    ".mp4": "video/mp4", ".webm": "video/webm", ".txt": "text/plain", ".md": "text/markdown",
    ".csv": "text/csv", ".xml": "application/xml", ".glsl": "text/plain", ".map": "application/json",
}

_ATTR = r"""(?:\s+(?:[^\s"'>/=]+(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s"'>]+))?|/))*\s*/?"""
_TOKEN_RE = re.compile(
    r"(<!--.*?-->)"
    r"|(<script\b" + _ATTR + r">)(.*?)(</script\s*>)"
    r"|(<style\b" + _ATTR + r">)(.*?)(</style\s*>)"
    r"|(<[a-zA-Z][^\s/>]*" + _ATTR + r">)",
    re.S | re.I,
)
_ATTR_RE = re.compile(r"""([^\s"'>/=]+)(?:\s*=\s*("[^"]*"|'[^']*'|[^\s"'>]+))?""")
_CSS_URL_RE = re.compile(r"""url\(\s*(['"]?)([^'")]+?)\1\s*\)""", re.I)
_CSS_IMPORT_RE = re.compile(r"""@import\s+(?:url\(\s*)?(['"]?)([^'")\s;]+)\1\s*\)?([^;]*);""", re.I)
# static import/export ... from 'x', side-effect import 'x', dynamic import('x')
_JS_IMPORT_RE = re.compile(
    r"""(\bimport\s*(?:[\w$*{}\s,]+?\s*from\s*)?|\bexport\s*(?:[\w$*{}\s,]+?\s*from\s*)|\bimport\s*\(\s*)(['"])([^'"\n]+)\2"""
)
_MEDIA_TAGS = {"img", "audio", "video", "source", "track", "embed", "input"}


def _mime(path: str) -> str:
    ext = posixpath.splitext(path)[1].lower()
    return _EXTRA_TYPES.get(ext) or mimetypes.guess_type(path)[0] or "application/octet-stream"


def is_html_path(path: str) -> bool:
    return path.lower().endswith((".html", ".htm"))


def _data_url(data: bytes, mime: str) -> str:
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


def _attrs(tag: str) -> dict[str, str]:
    inner = re.sub(r"^<[^\s/>]+", "", tag)
    out: dict[str, str] = {}
    for m in _ATTR_RE.finditer(inner.rstrip("/>")):
        name, val = m.group(1).lower(), m.group(2)
        if val is None:
            out.setdefault(name, "")
            continue
        if val[:1] in "\"'":
            val = val[1:-1]
        out.setdefault(name, html_mod.unescape(val))
    return out


def _set_attr(tag: str, name: str, value: str | None) -> str:
    """Replace (value) or drop (None) one attribute in a start tag."""
    pat = re.compile(r"""(\s)%s(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s"'>]+))?(?=[\s/>])""" % re.escape(name), re.I)
    if value is None:
        return pat.sub("", tag, count=1)
    new = f'{name}="{html_mod.escape(value, quote=True)}"'
    return pat.sub(lambda m: m.group(1) + new, tag, count=1)


class _Bundler:
    def __init__(self, store: Any, project_id: str, html_path: str):
        self.store = store
        self.project_id = project_id
        self.html_path = html_path
        self.site_root = posixpath.dirname(html_path)
        self.warnings: list[str] = []
        self._cache: dict[str, bytes | None] = {}
        self.vfs: dict[str, bytes] = {}
        self.modules: dict[str, str] = {}      # path -> rewritten module source
        self._missing: set[str] = set()
        self._bare: set[str] = set()

    # ---- files -------------------------------------------------------
    def load_vfs(self) -> None:
        prefix = self.site_root + "/" if self.site_root else ""
        files = self.store.files_under(self.project_id, prefix)
        total, skipped = 0, []
        for rel, data in sorted(files.items()):
            path = prefix + rel
            if any(f"/{d}" in f"/{rel}" for d in SKIP_DIRS):
                continue
            self._cache[path] = data
            if len(data) > MAX_FILE or total + len(data) > MAX_TOTAL:
                skipped.append(rel)
                continue
            total += len(data)
            self.vfs[path] = data
        if skipped:
            self.warnings.append(
                f"{len(skipped)} large file(s) were left out of the preview ({', '.join(skipped[:3])}"
                f"{'…' if len(skipped) > 3 else ''}); the page can't load them at run time.")

    def store_bytes(self, path: str) -> bytes | None:
        a = self.store.get_by_path(self.project_id, path)
        if not a:
            return None
        if a.get("content") is not None:
            return a["content"].encode("utf-8")
        if a.get("blob_path"):
            return self.store._load_blob(a["blob_path"])
        return None

    def read(self, path: str) -> bytes | None:
        if path not in self._cache:
            self._cache[path] = self.store_bytes(path)
        data = self._cache[path]
        if data is None:
            self._missing.add(path)
        return data

    def resolve(self, ref: str, from_path: str) -> str | None:
        """Project path for a local reference, or None for external/inline ones."""
        ref = (ref or "").strip()
        if not ref or ref.startswith(("#", "//")) or re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", ref):
            return None
        ref = unquote(re.split(r"[?#]", ref, maxsplit=1)[0])
        if not ref:
            return None
        if ref.startswith("/"):
            p = posixpath.join(self.site_root, ref.lstrip("/"))
        else:
            p = posixpath.join(posixpath.dirname(from_path), ref)
        p = posixpath.normpath(p)
        if p in (".", "..") or p.startswith("../") or p.startswith("/"):
            return None
        return p

    # ---- CSS ---------------------------------------------------------
    def css(self, text: str, from_path: str, depth: int = 0) -> str:
        def imp(m: re.Match) -> str:
            p = self.resolve(m.group(2), from_path)
            data = self.read(p) if p and depth < 4 else None
            if data is None:
                return m.group(0)
            body = self.css(data.decode("utf-8", "replace"), p, depth + 1)
            media = m.group(3).strip()
            return f"@media {media} {{\n{body}\n}}" if media else body

        def url(m: re.Match) -> str:
            p = self.resolve(m.group(2), from_path)
            data = self.read(p) if p else None
            return f'url("{_data_url(data, _mime(p))}")' if data is not None else m.group(0)

        return _CSS_URL_RE.sub(url, _CSS_IMPORT_RE.sub(imp, text))

    # ---- ES modules --------------------------------------------------
    def rewrite_module(self, src: str, from_path: str) -> str:
        def sub(m: re.Match) -> str:
            spec = m.group(3)
            if not spec.startswith(("./", "../", "/")):
                if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", spec):
                    self._bare.add(spec)
                return m.group(0)
            p = self.resolve(spec, from_path)
            if p is None:
                return m.group(0)
            self.add_module(p)
            return f"{m.group(1)}{m.group(2)}{VBASE}{p}{m.group(2)}"
        return _JS_IMPORT_RE.sub(sub, src)

    def add_module(self, path: str) -> None:
        if path in self.modules:
            return
        data = self.read(path)
        if data is None:
            return
        self.modules[path] = ""            # mark before recursing (import cycles)
        text = data.decode("utf-8", "replace")
        self.modules[path] = self.rewrite_module(text, path) if _mime(path) == "text/javascript" else text

    # ---- HTML --------------------------------------------------------
    def media_url(self, ref: str) -> str | None:
        p = self.resolve(ref, self.html_path)
        data = self.read(p) if p else None
        return _data_url(data, _mime(p)) if data is not None else None

    def html(self, text: str) -> str:
        out: list[str] = []
        pos = 0
        for m in _TOKEN_RE.finditer(text):
            out.append(text[pos:m.start()])
            pos = m.end()
            if m.group(1):                                  # comment
                out.append(m.group(1))
            elif m.group(2):                                # <script>…</script>
                out.append(self.script(m.group(2), m.group(3), m.group(4)))
            elif m.group(5):                                # <style>…</style>
                out.append(m.group(5) + self.css(m.group(6), self.html_path) + m.group(7))
            else:
                out.append(self.tag(m.group(8)))
        out.append(text[pos:])
        return "".join(out)

    def script(self, open_tag: str, body: str, close: str) -> str:
        a = _attrs(open_tag)
        typ = a.get("type", "").lower()
        is_module = typ == "module"
        if "src" in a:
            p = self.resolve(a["src"], self.html_path)
            if p is None:
                return open_tag + body + close
            if is_module:
                self.add_module(p)
                if p not in self.modules:
                    return open_tag + body + close
                return _set_attr(open_tag, "src", None) + f'import "{VBASE}{p}";' + close
            data = self.read(p)
            if data is None:
                return open_tag + body + close
            code = data.decode("utf-8", "replace")
            return _set_attr(open_tag, "src", None) + re.sub(r"</(script)", r"<\\/\1", code, flags=re.I) + close
        if is_module:
            body = self.rewrite_module(body, self.html_path)
        return open_tag + body + close

    def tag(self, tag: str) -> str:
        name = re.match(r"<([^\s/>]+)", tag).group(1).lower()
        a = _attrs(tag)
        if "style" in a and "url(" in a["style"].lower():
            tag = _set_attr(tag, "style", self.css(a["style"], self.html_path))
        if name == "link" and a.get("href"):
            rel = a.get("rel", "").lower().split()
            p = self.resolve(a["href"], self.html_path)
            if p is None:
                return tag
            if "stylesheet" in rel:
                data = self.read(p)
                if data is None:
                    return tag
                media = a.get("media")
                media_attr = f' media="{html_mod.escape(media, quote=True)}"' if media else ""
                css = re.sub(r"</(style)", r"<\\/\1", self.css(data.decode("utf-8", "replace"), p), flags=re.I)
                return f"<style{media_attr}>\n{css}\n</style>"
            if rel and rel[0] in ("icon", "shortcut", "apple-touch-icon"):
                u = self.media_url(a["href"])
                return _set_attr(tag, "href", u) if u else tag
            return tag
        if name in _MEDIA_TAGS or name == "video":
            for attr in ("src", "poster"):
                if a.get(attr):
                    u = self.media_url(a[attr])
                    if u:
                        tag = _set_attr(tag, attr, u)
        if name == "object" and a.get("data"):
            u = self.media_url(a["data"])
            if u:
                tag = _set_attr(tag, "data", u)
        return tag

    # ---- assembly ----------------------------------------------------
    def head(self) -> str:
        files = {p: [_mime(p), base64.b64encode(d).decode("ascii")] for p, d in self.vfs.items()}
        cfg = {"base": VBASE, "root": self.site_root, "here": self.html_path, "files": files}
        shim = _SHIM.replace("__CFG__", json.dumps(cfg).replace("</", "<\\/"))
        parts = [f"<script>{shim}</script>"]
        if self.modules:
            imports = {f"{VBASE}{p}": _data_url(src.encode("utf-8"), _mime(p)) for p, src in self.modules.items()}
            parts.append('<script type="importmap">' + json.dumps({"imports": imports}).replace("</", "<\\/") + "</script>")
        return "".join(parts)


def build(store: Any, project_id: str, html_path: str) -> dict[str, Any]:
    """Bundle ``html_path`` (a project artifact path) into one runnable document.

    Raises LookupError when the artifact doesn't exist, ValueError when it
    isn't an HTML file.
    """
    a = store.get_by_path(project_id, html_path)
    if not a:
        raise LookupError(html_path)
    if not is_html_path(html_path) and "html" not in (a.get("content_type") or ""):
        raise ValueError("only HTML files can be previewed")
    b = _Bundler(store, project_id, html_path)
    b.load_vfs()
    raw = b.read(html_path) or b""
    body = b.html(raw.decode("utf-8", "replace"))
    head = b.head()
    m = re.search(r"<head\b[^>]*>", body, re.I) or re.search(r"<html\b[^>]*>", body, re.I)
    if m:
        doc = body[:m.end()] + head + body[m.end():]
    else:
        doc = head + body
    missing = sorted(p for p in b._missing if p != html_path)
    if missing:
        b.warnings.append("Not found: " + ", ".join(missing[:5]) + ("…" if len(missing) > 5 else ""))
    if b._bare:
        b.warnings.append(
            "This page imports packages (" + ", ".join(sorted(b._bare)[:4]) +
            ") that need a build step (npm, Vite…); the preview can't run that part.")
    return {
        "html": doc,
        "path": html_path,
        "site_root": b.site_root,
        "files": len(b.vfs),
        "bytes": len(doc.encode("utf-8")),
        "warnings": b.warnings,
    }


# Runs first in the previewed page. Sends the page's own requests for local
# files to blob: URLs made from the embedded copies.
_SHIM = r"""(function(){
var C=__CFG__,B=C.base,F=C.files,U={};
function path(u){try{u=String(u);if(u.indexOf(B)===0)return decodeURIComponent(u.slice(B.length).split(/[?#]/)[0]);
if(/^[a-z][a-z0-9+.-]*:/i.test(u)||u.indexOf('//')===0)return null;var base=B+C.here;
if(u.charAt(0)==='/'){u=u.slice(1);base=B+(C.root?C.root+'/':'')}var x=new URL(u,base);
if(x.href.indexOf(B)!==0)return null;return decodeURIComponent(x.pathname.slice(1))}catch(e){return null}}
function blob(p){if(U[p])return U[p];var b=atob(F[p][1]),a=new Uint8Array(b.length);for(var i=0;i<b.length;i++)a[i]=b.charCodeAt(i);
return U[p]=URL.createObjectURL(new Blob([a],{type:F[p][0]}))}
function map(u){if(u==null)return u;var p=path(u);if(p===null)return u;if(F[p])return blob(p);
console.warn('[Pantheon preview] not in the preview: '+p);return u}
window.__pantheonPreviewUrl=map;
var of=window.fetch;if(of)window.fetch=function(i,o){if(typeof i==='string'||i instanceof URL)i=map(String(i));return of.call(this,i,o)};
var xo=XMLHttpRequest.prototype.open;XMLHttpRequest.prototype.open=function(m,u){var a=[].slice.call(arguments);a[1]=map(u);return xo.apply(this,a)};
function hook(proto,attr){var d=proto&&Object.getOwnPropertyDescriptor(proto,attr);if(!d||!d.set)return;
Object.defineProperty(proto,attr,{configurable:true,enumerable:d.enumerable,get:d.get,set:function(v){d.set.call(this,map(v))}})}
hook(HTMLImageElement.prototype,'src');hook(HTMLMediaElement.prototype,'src');hook(HTMLSourceElement.prototype,'src');
hook(HTMLScriptElement.prototype,'src');hook(HTMLLinkElement.prototype,'href');hook(HTMLMediaElement.prototype,'poster');
var sa=Element.prototype.setAttribute;Element.prototype.setAttribute=function(n,v){var t=this.tagName,l=String(n).toLowerCase();
if((l==='src'&&/^(IMG|AUDIO|VIDEO|SOURCE|SCRIPT|TRACK|EMBED)$/.test(t))||(l==='href'&&t==='LINK'))v=map(v);return sa.call(this,n,v)};
if(window.Audio){var OA=window.Audio;window.Audio=function(u){var a=new OA();if(u!==undefined)a.src=u;return a};window.Audio.prototype=OA.prototype}
if(window.Worker){var OW=window.Worker;window.Worker=function(u,o){return new OW(map(u),o)};window.Worker.prototype=OW.prototype}
document.addEventListener('click',function(e){var a=e.target&&e.target.closest&&e.target.closest('a[href]');if(!a||e.defaultPrevented)return;
var h=a.getAttribute('href');if(!h||h.charAt(0)==='#')return;var p=path(h);if(p===null)return;e.preventDefault();
if(/\.html?$/i.test(p))parent.postMessage({type:'pantheon-preview-open',path:p},'*');else if(F[p])window.open(blob(p),'_blank')},true);
})();"""
