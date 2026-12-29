"""Detección de la tarjeta Bluetooth, con el registro de Windows simulado."""

import json
import os
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))
import asha_radio
import asha_wsl
from asha_config import load_choice, save_choice

INTEL = r"USB\VID_8087&PID_0026\5&1"
REALTEK = r"USB\VID_0BDA&PID_8771\00E0"
MOUSE = r"USB\VID_04D9&PID_A09F\1"
MOUSE_CLASS = "{36fc9e60-c465-11cf-8056-444553540000}"


def fake_driver(instance):
    if "VID_04D9" in instance:
        return MOUSE_CLASS, "Microsoft"
    return asha_radio.BLUETOOTH_CLASS.upper(), "Intel Corporation" if "VID_8087" in instance else "Realtek"


@pytest.fixture(autouse=True)
def registry(monkeypatch):
    monkeypatch.setattr(asha_radio, "read_driver", fake_driver)


def state(*devices):
    return json.dumps({"Devices": [
        {"InstanceId": instance, "BusId": bus, "PersistedGuid": guid, "ClientIPAddress": client, "Description": "Tarjeta"}
        for instance, bus, guid, client in devices
    ]})


def pick(*devices):
    return asha_radio.choose(asha_radio.find_radios(state(*devices)))


@pytest.mark.parametrize("instance, expected", [(INTEL, "8087:0026"), (REALTEK, "0bda:8771")])
def test_finds_the_only_radio_of_any_brand(instance, expected):
    assert pick((MOUSE, "1-2", "otro", None), (instance, "1-10", None, None)).usb_id == expected


def test_ignores_the_trace_of_a_radio_plugged_elsewhere():
    assert pick((INTEL, None, "g-0", None), (INTEL, "1-10", None, None)).bus == "1-10"


def test_no_radio_is_explained():
    with pytest.raises(asha_radio.BridgeError, match="PCIe"):
        pick((MOUSE, "1-2", None, None), (INTEL, None, None, None))


def test_two_radios_need_a_choice():
    both = ((INTEL, "1-10", None, None), (REALTEK, "1-3", None, None))
    with pytest.raises(asha_radio.BridgeError, match="(?s)8087:0026.*0bda:8771"):
        pick(*both)
    save_choice("radio", "0bda:8771")
    assert pick(*both).bus == "1-3"
    assert pick(both[0]).bus == "1-10"  # la elegida ya no está: se usa la que queda


@pytest.mark.parametrize("guid, client, borrowed", [(None, None, False), ("g", None, True), (None, "172.0.0.2", True)])
def test_knows_if_it_is_borrowed(guid, client, borrowed):
    assert pick((INTEL, "1-10", guid, client)).borrowed is borrowed


def test_only_an_existing_radio_can_be_selected(monkeypatch):
    monkeypatch.setattr(asha_wsl, "radios", lambda: asha_radio.find_radios(state((INTEL, "1-10", None, None))))
    for wrong in ("0bda:8771", "intel"):
        with pytest.raises(asha_radio.BridgeError):
            asha_wsl.select_radio(wrong)
    assert load_choice("radio") is None
    asha_wsl.select_radio("8087 0026")
    assert load_choice("radio") == "8087:0026"


def test_broken_choices_are_ignored(tmp_path):
    save_choice("radio", "8087:0026")
    for text in ("roto", "[]", '{"radio": 3}'):
        (tmp_path / "asha-bridge" / "choices.json").write_text(text)
        assert load_choice("radio") is None


@pytest.mark.skipif(os.name != "nt", reason="lee el registro de Windows")
def test_unknown_device_in_the_real_registry(monkeypatch):
    monkeypatch.undo()
    assert asha_radio.read_driver(r"USB\VID_FFFF&PID_FFFF\nada") == ("", "")
