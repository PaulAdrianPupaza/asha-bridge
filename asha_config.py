"""Carpeta de datos y lo que el usuario ha elegido: tarjeta Bluetooth y salida de sonido."""

from __future__ import annotations

import json
import os
import pathlib


def state_dir() -> pathlib.Path:
    base = os.environ.get("LOCALAPPDATA") or pathlib.Path.home() / ".local" / "share"
    path = pathlib.Path(base) / "asha-bridge"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _choices() -> dict[str, str]:
    try:
        stored = json.loads((state_dir() / "choices.json").read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    return {key: value for key, value in stored.items() if isinstance(value, str)} if isinstance(stored, dict) else {}


def load_choice(name: str) -> str | None:
    return _choices().get(name)


def save_choice(name: str, value: str) -> None:
    (state_dir() / "choices.json").write_text(json.dumps({**_choices(), name: value}), "utf-8")
