import pytest


@pytest.fixture(autouse=True)
def isolate_decompile_cache(tmp_path, monkeypatch):
    monkeypatch.setenv('FASTSEARCH_DECOMPILE_DIR', str(tmp_path / 'decompile'))
