"""La ventana de verdad (necesita pantalla) con un audífono simulado."""

import contextlib
import os
import pathlib
import subprocess
import sys
import threading
import time

import pytest

ROOT = pathlib.Path(__file__).parent.parent
sys.path[:0] = [str(ROOT), str(pathlib.Path(__file__).parent)]
pytest.importorskip("customtkinter")
if os.name != "nt" and not os.environ.get("DISPLAY"):
    pytest.skip("sin pantalla", allow_module_level=True)
import asha_app
import asha_session
import asha_wsl
from asha_config import load_choice
from test_session import NAMES, FakeOutput
from test_wsl import FAKE_AID, FakeCapture


@pytest.fixture(autouse=True)
def prepared(monkeypatch):
    monkeypatch.setattr(asha_wsl, "is_prepared", lambda: True)
    monkeypatch.setattr(asha_wsl, "radios", list)
    monkeypatch.setattr(asha_wsl, "in_use", lambda: False)
    monkeypatch.setattr(asha_wsl, "say", print)


def pump(app, condition, seconds=30):
    limit = time.time() + seconds
    while not condition():
        assert time.time() < limit, "no ha llegado a tiempo"
        app.update()
        time.sleep(0.02)


def test_connect_use_and_close_with_the_x(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    returned = []

    @contextlib.contextmanager
    def fake_radio(meanwhile):
        meanwhile()
        try:
            yield
        finally:
            time.sleep(0.5)
            returned.append(True)

    monkeypatch.setattr(asha_wsl, "borrowed_radio", fake_radio)
    monkeypatch.setattr(asha_wsl, "in_use", lambda: False)
    monkeypatch.setattr(asha_wsl, "restore_windows_bluetooth", lambda: None)
    monkeypatch.setattr(asha_wsl, "say", print)
    monkeypatch.setattr(asha_wsl, "wsl_command", lambda *command: list(command))
    monkeypatch.setattr(asha_wsl, "bridge_command", lambda volume, *extra: [
        sys.executable, "-u", str(ROOT / "asha_bridge.py"), "puente", "--radio", "tcp-client:127.0.0.1:9127",
        f"--volumen={volume}", "--tuberia", *extra])
    aid = subprocess.Popen([sys.executable, "-c", FAKE_AID, str(ROOT), "9127"], stdout=subprocess.PIPE, text=True)
    try:
        assert aid.stdout.readline().strip() == "ready"
        threading.Thread(target=aid.stdout.read, daemon=True).start()
        output = FakeOutput({"0": "v", "1": "v", "2": "alt"})
        app = asha_app.App(output, lambda *a: asha_session.Session(*a, make_source=FakeCapture))
        button = lambda: (app._main_button.cget("text"), app._main_button.cget("state"))
        pump(app, lambda: button() == ("Conectar", "normal"))
        app._main_button.invoke()
        assert button()[0] == "Desconectar"
        pump(app, lambda: app._state == "connected" and "Llega sonido" in app._sound_text.cget("text"))
        assert output.defaults["2"] == "v"
        app._slider.set(-20)
        app._volume_moved(-20)
        pump(app, lambda: app._settings.volume_db == -20)
        app._main_button.invoke()  # desconectar
        assert button() == ("Desconectando…", "disabled")
        pump(app, lambda: button() == ("Conectar", "normal"))
        assert returned == [True] and output.defaults == {"0": "alt", "1": "alt", "2": "alt"}
        app._main_button.invoke()  # se puede volver a conectar
        pump(app, lambda: app._state == "searching")
        app._close()
        assert app.winfo_exists()  # espera a devolver el Bluetooth
        with contextlib.suppress(asha_app.tkinter.TclError):
            pump(app, lambda: not app.winfo_exists())
        assert returned == [True, True]
        assert asha_session.Settings(tmp_path / "asha-bridge" / "app.json").volume_db == -20
    finally:
        aid.kill()


def test_errors_are_short_and_allow_retrying(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))

    @contextlib.contextmanager
    def broken(meanwhile):
        raise asha_wsl.BridgeError("Windows no suelta la tarjeta. Bloquea: X (BTHENUM\\" + "a" * 200 + ")\nusbipd: error")
        yield

    monkeypatch.setattr(asha_wsl, "borrowed_radio", broken)
    monkeypatch.setattr(asha_wsl, "in_use", lambda: True)
    monkeypatch.setattr(asha_wsl, "say", print)
    monkeypatch.setattr(asha_wsl, "wsl_command", lambda *command: list(command))
    app = asha_app.App()
    pump(app, lambda: app._state == "in_use" and app._main_button.cget("state") == "normal")
    app._main_button.invoke()
    pump(app, lambda: app._state == "error" and app._main_button.cget("state") == "normal")
    assert "aaaa" not in app._detail.cget("text")
    assert "usbipd: error" in (tmp_path / "asha-bridge" / "app.log").read_text("utf-8")
    app._close()


def test_prepares_from_the_window(monkeypatch):
    outcomes = [asha_wsl.BridgeError("Sin Internet"), None]
    answers = [False, True, True]
    monkeypatch.setattr(asha_app.messagebox, "askokcancel", lambda *a, **k: answers.pop(0))
    monkeypatch.setattr(asha_wsl, "is_prepared", lambda: not outcomes)

    def prepare(step, cancelled):
        step("Descargando Ubuntu...")
        time.sleep(0.3)
        assert not cancelled()
        if problem := outcomes.pop(0):
            raise problem

    monkeypatch.setattr(asha_wsl, "prepare", prepare)
    app = asha_app.App()
    button = lambda: (app._main_button.cget("text"), app._main_button.cget("state"))
    pump(app, lambda: button() == ("Preparar", "normal"))
    app._main_button.invoke()  # el usuario dice que no
    assert len(outcomes) == 2 and button()[0] == "Preparar"
    app._main_button.invoke()
    pump(app, lambda: "Descargando" in app._detail.cget("text"))
    assert button() == ("Preparando…", "disabled")
    pump(app, lambda: button() == ("Preparar", "normal"))
    assert "Sin Internet" in app._detail.cget("text")
    app._main_button.invoke()
    pump(app, lambda: button() == ("Conectar", "normal"))
    app._close()


def test_choosing_the_output_and_the_radio(monkeypatch):
    two = [asha_wsl.Radio("8087:0026", "1-10", None, False, "Intel", ""), asha_wsl.Radio("0bda:8771", "1-3", None, False, "Realtek", "")]
    monkeypatch.setattr(asha_wsl, "radios", lambda: two)
    app = asha_app.App(FakeOutput({"0": "alt", "1": "alt", "2": "alt"}))
    pump(app, lambda: app._radio_menu.winfo_ismapped())
    assert app._output_menu.get() == NAMES["v"]
    app._output_menu._dropdown_callback(NAMES["alt"])
    assert load_choice("output") == NAMES["alt"] and "también" in app._sound_text.cget("text")
    app._radio_menu._dropdown_callback("Realtek (0bda:8771)")
    assert asha_wsl.choose(two).usb_id == "0bda:8771"
    app._close()
