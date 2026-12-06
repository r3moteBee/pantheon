"""HTML Preview bundling: a page plus the folder files it uses, as one document.

Run: pytest backend/tests/integration/test_site_preview.py -v
"""
from __future__ import annotations

import base64
import json
import os
import re
import tempfile

import pytest

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="pantheon-tests-"))

from artifacts import site_preview  # noqa: E402
from artifacts.store import ArtifactStore  # noqa: E402

VB = site_preview.VBASE


@pytest.fixture
def store(tmp_path):
    blobs = tmp_path / "blobs"
    blobs.mkdir()
    return ArtifactStore(db_path=str(tmp_path / "a.db"), blobs_dir=blobs)


def put(store, path, content, ct="text/plain"):
    return store.create(project_id="p", path=path, content=content, content_type=ct)


def _cfg(doc):
    m = re.search(r"var C=(\{.*?\}),B=C\.base", doc, re.S)
    return json.loads(m.group(1).replace("<\\/", "</"))


def test_inlines_stylesheet_and_classic_script(store):
    put(store, "game/index.html",
        '<!doctype html><html><head><link rel="stylesheet" href="style.css"></head>'
        '<body><canvas></canvas><script src="game.js"></script></body></html>', "text/html")
    put(store, "game/style.css", "body{background:url(img/bg.png)}", "text/css")
    put(store, "game/game.js", "const s='</script>';console.log(1)", "text/javascript")
    put(store, "game/img/bg.png", b"\x89PNG\r\n\x1a\nfake", "image/png")
    r = site_preview.build(store, "p", "game/index.html")
    doc = r["html"]
    assert "<link" not in doc and 'src="game.js"' not in doc
    assert "<style>" in doc and "data:image/png;base64," in doc
    assert "console.log(1)" in doc and "<\\/script>" in doc   # can't close the inline tag early
    # the shim runs before anything in the page
    assert doc.index("__pantheonPreviewUrl") < doc.index("<style>")
    assert r["files"] == 4 and r["warnings"] == []
    cfg = _cfg(doc)
    assert cfg["root"] == "game" and cfg["here"] == "game/index.html"
    assert base64.b64decode(cfg["files"]["game/img/bg.png"][1]).startswith(b"\x89PNG")


def test_es_modules_go_through_an_import_map(store):
    put(store, "app/index.html",
        '<html><head></head><body><script type="module" src="./src/main.js"></script>'
        '<script type="module">import {x} from "./src/util.js"; console.log(x)</script></body></html>', "text/html")
    put(store, "app/src/main.js", "import { x } from './util.js';\nimport('./lazy.js');\nimport 'three';")
    put(store, "app/src/util.js", "export const x = 1;\nexport * from '../lib/more.js'")
    put(store, "app/src/lazy.js", "export default 2")
    put(store, "app/lib/more.js", "export const y = 3")
    doc = site_preview.build(store, "p", "app/index.html")["html"]
    imap = json.loads(re.search(r'<script type="importmap">(.*?)</script>', doc, re.S).group(1))["imports"]
    assert set(imap) == {VB + p for p in ("app/src/main.js", "app/src/util.js", "app/src/lazy.js", "app/lib/more.js")}
    main = base64.b64decode(imap[VB + "app/src/main.js"].split(",", 1)[1]).decode()
    assert f"from '{VB}app/src/util.js'" in main and f"import('{VB}app/src/lazy.js')" in main
    util = base64.b64decode(imap[VB + "app/src/util.js"].split(",", 1)[1]).decode()
    assert f"from '{VB}app/lib/more.js'" in util
    assert f'import "{VB}app/src/main.js";' in doc          # external module -> inline import
    assert f'from "{VB}app/src/util.js"' in doc             # inline module rewritten too
    assert doc.index('type="importmap"') < doc.index('type="module"')


def test_bare_imports_and_missing_files_are_reported(store):
    put(store, "s/index.html",
        '<html><head><link rel="stylesheet" href="nope.css"></head><body>'
        '<script type="module">import React from "react"</script></body></html>', "text/html")
    w = site_preview.build(store, "p", "s/index.html")["warnings"]
    assert any("s/nope.css" in x for x in w)
    assert any("react" in x and "build step" in x for x in w)


def test_root_relative_refs_mean_the_site_folder_and_cannot_escape(store):
    put(store, "site/index.html",
        '<html><head><link rel="stylesheet" href="/css/a.css"></head><body>'
        '<img src="../../etc/passwd"><img src="https://x.test/a.png"><img src="data:image/gif;base64,R0"></body></html>',
        "text/html")
    put(store, "site/css/a.css", "h1{color:red}")
    doc = site_preview.build(store, "p", "site/index.html")["html"]
    assert "h1{color:red}" in doc
    assert 'src="../../etc/passwd"' in doc and 'src="https://x.test/a.png"' in doc


def test_html_inside_inline_scripts_is_left_alone(store):
    put(store, "t/index.html",
        '<html><head></head><body><script>el.innerHTML = \'<img src="pic.png">\'</script>'
        '<img src="pic.png"></body></html>', "text/html")
    put(store, "t/pic.png", b"PNGDATA", "image/png")
    doc = site_preview.build(store, "p", "t/index.html")["html"]
    assert '\'<img src="pic.png">\'' in doc            # string in JS untouched (the shim handles it)
    assert '<img src="data:image/png;base64,' in doc


def test_large_files_are_left_out_with_a_note(store, monkeypatch):
    monkeypatch.setattr(site_preview, "MAX_FILE", 10)
    put(store, "g/index.html", "<html><body>hi</body></html>", "text/html")
    put(store, "g/big.bin", b"x" * 50, "application/octet-stream")
    r = site_preview.build(store, "p", "g/index.html")
    assert "g/big.bin" not in _cfg(r["html"])["files"]
    assert any("big.bin" in w for w in r["warnings"])


def test_errors(store):
    put(store, "n/readme.md", "# hi", "text/markdown")
    with pytest.raises(LookupError):
        site_preview.build(store, "p", "n/missing.html")
    with pytest.raises(ValueError):
        site_preview.build(store, "p", "n/readme.md")


def test_endpoint(store, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import api.artifacts as api_mod
    monkeypatch.setattr(api_mod, "get_store", lambda: store)
    put(store, "w/index.html", "<html><head></head><body>ok</body></html>", "text/html")
    app = FastAPI()
    app.include_router(api_mod.router, prefix="/api")
    c = TestClient(app)
    r = c.get("/api/artifacts/site-preview", params={"project_id": "p", "path": "w/index.html"})
    assert r.status_code == 200 and "ok" in r.json()["html"]
    assert c.get("/api/artifacts/site-preview", params={"project_id": "p", "path": "w/x.html"}).status_code == 404
