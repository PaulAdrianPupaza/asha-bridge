"""Cambia la salida de sonido predeterminada de Windows mientras se usa el audífono.

Windows no tiene una API documentada para esto. Se usa IPolicyConfig, la interfaz que emplea el propio
panel de sonido y también los programas que cambian de salida.
"""

from __future__ import annotations

import winreg
from ctypes import POINTER, c_int, c_wchar_p

import comtypes
from comtypes import COMMETHOD, GUID, HRESULT, IUnknown

ROLES = (0, 1, 2)  # general, multimedia y comunicaciones
_RENDER = r"SOFTWARE\Microsoft\Windows\CurrentVersion\MMDevices\Audio\Render"
_NAME = "{a45c254e-df1c-4efd-8020-67d146a850e0},2"
_INTERFACE = "{b3f8fa53-0004-438e-9003-51a46e139bfc},6"


class _Device(IUnknown):
    _iid_ = GUID("{D666063F-1587-4E43-81F1-B948E807363F}")
    _methods_ = [
        COMMETHOD([], HRESULT, "Activate"),
        COMMETHOD([], HRESULT, "OpenPropertyStore"),
        COMMETHOD([], HRESULT, "GetId", (["out"], POINTER(c_wchar_p), "id")),
    ]


class _Enumerator(IUnknown):
    _iid_ = GUID("{A95664D2-9614-4F35-A746-DE8DB63617E6}")
    _methods_ = [
        COMMETHOD([], HRESULT, "EnumAudioEndpoints"),
        COMMETHOD(
            [], HRESULT, "GetDefaultAudioEndpoint",
            (["in"], c_int, "flow"), (["in"], c_int, "role"), (["out"], POINTER(POINTER(_Device)), "device"),
        ),
    ]


class _PolicyConfig(IUnknown):
    _iid_ = GUID("{F8679F50-850A-41CF-9C72-430F290290C8}")
    _methods_ = [
        COMMETHOD([], HRESULT, name)
        for name in (
            "GetMixFormat", "GetDeviceFormat", "ResetDeviceFormat", "SetDeviceFormat", "GetProcessingPeriod",
            "SetProcessingPeriod", "GetShareMode", "SetShareMode", "GetPropertyValue", "SetPropertyValue",
        )
    ] + [COMMETHOD([], HRESULT, "SetDefaultEndpoint", (["in"], c_wchar_p, "id"), (["in"], c_int, "role"))]


def outputs() -> dict[str, str]:
    """Salidas activas: identificador -> nombre."""
    found = {}
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _RENDER) as root:
        for index in range(winreg.QueryInfoKey(root)[0]):
            guid = winreg.EnumKey(root, index)
            try:
                with winreg.OpenKey(root, guid) as key:
                    if winreg.QueryValueEx(key, "DeviceState")[0] != 1:
                        continue
                    with winreg.OpenKey(key, "Properties") as properties:
                        name = winreg.QueryValueEx(properties, _NAME)[0]
                        interface = winreg.QueryValueEx(properties, _INTERFACE)[0]
            except OSError:
                continue
            found["{0.0.0.00000000}." + guid] = f"{name} ({interface})"
    return found


def get_defaults() -> dict[str, str]:
    """Salida predeterminada de cada uso: papel -> identificador."""
    comtypes.CoInitialize()
    enumerator = comtypes.CoCreateInstance(
        GUID("{BCDE0395-E52F-467C-8E3D-C4579291692E}"), interface=_Enumerator, clsctx=comtypes.CLSCTX_ALL
    )
    defaults = {}
    for role in ROLES:
        try:
            defaults[str(role)] = enumerator.GetDefaultAudioEndpoint(0, role).GetId()
        except comtypes.COMError:
            continue  # no hay ninguna salida para ese uso
    return defaults


def set_defaults(defaults: dict[str, str]) -> None:
    comtypes.CoInitialize()
    config = comtypes.CoCreateInstance(
        GUID("{870AF99C-171D-4F9E-AF0D-E63DF40C2BC9}"), interface=_PolicyConfig, clsctx=comtypes.CLSCTX_ALL
    )
    for role, device in defaults.items():
        config.SetDefaultEndpoint(device, int(role))
