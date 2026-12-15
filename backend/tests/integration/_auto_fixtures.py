"""Shared fixtures for the auto-routing tests: a fresh vault and fresh
registry / usage databases per test."""
from __future__ import annotations

import os
import tempfile
from types import SimpleNamespace

import pytest

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="pantheon-tests-"))


@pytest.fixture
def fresh(monkeypatch, tmp_path):
    from secrets import vault as _v
    from llm_config import auto, registry, usage
    import models.provider as mp
    vault = _v.SecretsVault(db_path=str(tmp_path / "vault.db"), master_key="k")
    monkeypatch.setattr(_v, "_vault_instance", vault)
    monkeypatch.setattr(_v, "_cache", {})
    vault.set_secret("llm_config_migrated_v1", "true")
    db = SimpleNamespace(db_dir=tmp_path)
    monkeypatch.setattr(registry, "get_settings", lambda: db)
    monkeypatch.setattr(usage, "get_settings", lambda: db)
    registry._versions["registry"] = None
    registry._health.clear()
    auto.clear_cache()
    mp.reset_provider()
    yield vault
    registry._health.clear()
    registry._versions["registry"] = None
    auto.clear_cache()
    mp.reset_provider()


def fake_probe(monkeypatch, listing: dict[str, list[str]], caps: dict | None = None,
               loaded: list[str] | None = None, fail: set[str] | None = None):
    """probe_models returns ``listing[base_url]`` models (or fails)."""
    from llm_config import probe

    async def _probe(*, base_url, api_type, api_key):
        if fail and base_url in fail:
            return probe.ProbeResult(ok=False, error="connection refused", base_url=base_url, api_type=api_type)
        models = listing.get(base_url, [])
        return probe.ProbeResult(ok=True, models=list(models), base_url=base_url, api_type=api_type,
                                 capabilities={m: c for m, c in (caps or {}).items() if m in models},
                                 loaded=loaded)
    monkeypatch.setattr(probe, "probe_models", _probe)
