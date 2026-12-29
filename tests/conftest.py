import pytest


@pytest.fixture(autouse=True)
def own_folder(tmp_path, monkeypatch):
    """Ninguna prueba lee ni cambia los ajustes de verdad."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
