"""Qué tarjetas Bluetooth tiene el PC y cuál se usa."""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass

from asha_config import load_choice

if sys.platform == "win32":
    import winreg

BLUETOOTH_CLASS = "{e0cbf06c-cd8b-4647-bb8a-263b43f0f974}"
_ENUM = r"SYSTEM\CurrentControlSet\Enum"
_CLASS = r"SYSTEM\CurrentControlSet\Control\Class"


class BridgeError(Exception):
    pass


@dataclass(frozen=True)
class Radio:
    usb_id: str  # "8087:0026", como lo escribe Linux
    bus: str | None  # None si no está conectada en este momento
    guid: str | None  # lo tiene mientras usbipd la reserva
    attached: bool  # la está usando WSL
    name: str
    maker: str  # quien firma el controlador de Windows

    @property
    def borrowed(self) -> bool:
        return bool(self.guid) or self.attached


def usb_id(text: str) -> str:
    """Normaliza "VID_8087&PID_0026", "8087:0026" o "8087 0026"."""
    match = re.search(r"(?:VID_)?([0-9A-F]{4})(?:&PID_|[: ])([0-9A-F]{4})", text.upper())
    if not match:
        raise BridgeError(f"'{text}' no es un identificador USB como 8087:0026")
    return f"{match[1]}:{match[2]}".lower()


def read_driver(instance: str) -> tuple[str, str]:
    """Clase de dispositivo y fabricante del controlador. Windows los recuerda aunque la tarjeta esté prestada."""
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, rf"{_ENUM}\{instance}") as key:
            kind = winreg.QueryValueEx(key, "ClassGUID")[0]
            driver = winreg.QueryValueEx(key, "Driver")[0]
    except OSError:
        return "", ""
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, rf"{_CLASS}\{driver}") as key:
            return kind, winreg.QueryValueEx(key, "ProviderName")[0]
    except OSError:
        return kind, ""


def find_radios(state: str) -> list[Radio]:
    """Las tarjetas Bluetooth que hay en la salida JSON de `usbipd state`."""
    radios = []
    for device in json.loads(state)["Devices"]:
        instance = device.get("InstanceId") or ""
        if not instance.upper().startswith("USB\\VID_"):
            continue
        kind, maker = read_driver(instance)
        if kind.lower() == BLUETOOTH_CLASS:
            radios.append(Radio(
                usb_id(instance), device.get("BusId"), device.get("PersistedGuid"), bool(device.get("ClientIPAddress")),
                device.get("Description") or "Bluetooth", maker,
            ))
    return radios


def choose(radios: list[Radio]) -> Radio:
    """La tarjeta que se usa: la elegida por el usuario o la única que haya."""
    connected = [radio for radio in radios if radio.bus]
    if not connected:
        raise BridgeError(
            "No se encuentra ninguna tarjeta Bluetooth USB. Comprueba que el Bluetooth de Windows está encendido y "
            "sin el modo avión. Las tarjetas Bluetooth conectadas por PCIe no se pueden usar."
        )
    wanted = load_choice("radio")
    matches = [radio for radio in connected if radio.usb_id == wanted] or connected
    if len(matches) > 1:
        listed = "\n".join(f"  {radio.usb_id}  {radio.name}" for radio in matches)
        raise BridgeError(f"Hay {len(matches)} tarjetas Bluetooth. Elige una en la ventana (o con --tarjeta en la consola):\n{listed}")
    return matches[0]
