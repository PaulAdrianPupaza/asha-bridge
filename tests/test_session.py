"""La sesión de la aplicación contra un audífono simulado, con Windows simulado."""

import contextlib
import json
import pathlib
import subprocess
import sys
import threading
import time

import pytest

ROOT = pathlib.Path(__file__).parent.parent
sys.path[:0] = [str(ROOT), str(pathlib.Path(__file__).parent)]
import asha_session
import asha_wsl
from asha_config import save_choice
from test_wsl import FAKE_AID, FakeCapture

NAMES = {"v": "Virtual Speakers (Virtual Speakers for AudioRelay)", "ai": "AI Noise-cancelling Output (ASUS Utility)", "alt": "Altavoces (Realtek(R) Audio)"}


class FakeOutput:
    def __init__(self, defaults):
        self.defaults = dict(defaults)

    def outputs(self):
        return NAMES

    def get_defaults(self):
        return dict(self.defaults)

    def set_defaults(self, defaults):
        self.defaults.update(defaults)


def wait_for(condition, seconds=30):
    limit = time.time() + seconds
    while not condition():
        assert time.time() < limit, "no ha llegado a tiempo"
        time.sleep(0.05)


def test_outputs_to_restore():
    restore = asha_session.outputs_to_restore
    assert restore({"0": "alt", "1": "alt", "2": "alt"}, NAMES) == {"0": "alt", "1": "alt", "2": "alt"}
    # El virtual ya estaba puesto a mano: no se vuelve a él.
    assert restore({"0": "v", "1": "v", "2": "alt"}, NAMES) == {"0": "alt", "1": "alt", "2": "alt"}
    assert restore({"0": "v", "1": "v", "2": "v"}, NAMES)["0"] == "alt"
    assert restore({"0": "v"}, {"v": NAMES["v"]}) == {}


def test_which_output_is_captured():
    capture, everything_on_speakers = asha_session.output_to_capture, {"0": "alt", "1": "alt", "2": "alt"}
    assert capture(NAMES, everything_on_speakers) == "v"
    cable = {"alt": NAMES["alt"], "c": "CABLE Input (VB-Audio Virtual Cable)"}
    assert capture(cable, everything_on_speakers) == "c"
    assert capture({"otro": "HDMI", "alt": NAMES["alt"]}, everything_on_speakers) == "alt"  # sin altavoz virtual
    assert capture({}, {}) is None
    save_choice("output", NAMES["alt"])
    assert capture(NAMES, everything_on_speakers) == "alt"
    assert capture({"v": NAMES["v"]}, {}) == "v"  # la elegida ya no existe


def test_full_session(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    aid = subprocess.Popen([sys.executable, "-c", FAKE_AID, str(ROOT), "9117"], stdout=subprocess.PIPE, text=True)
    borrowed = []

    @contextlib.contextmanager
    def fake_radio(meanwhile):
        borrowed.append(True)
        meanwhile()
        try:
            yield
        finally:
            borrowed.append(False)

    monkeypatch.setattr(asha_wsl, "borrowed_radio", fake_radio)
    monkeypatch.setattr(asha_wsl, "bridge_command", lambda volume, *extra: [
        sys.executable, "-u", str(ROOT / "asha_bridge.py"), "puente", "--radio", "tcp-client:127.0.0.1:9117",
        f"--volumen={volume}", "--tuberia", *extra])
    events = []
    output = FakeOutput({"0": "alt", "1": "alt", "2": "alt"})
    settings = asha_session.Settings(tmp_path / "app.json")
    session = asha_session.Session(settings, events.append, output, FakeCapture)
    kinds = lambda: [e["event"] for e in events]
    try:
        assert aid.stdout.readline().strip() == "ready"
        threading.Thread(target=aid.stdout.read, daemon=True).start()
        session.start()
        session.start()  # un doble clic no abre dos
        wait_for(lambda: any(e.get("sounding") for e in events))
        assert output.defaults == {"0": "v", "1": "v", "2": "v"}
        assert json.loads((tmp_path / "app.json").read_text())["restore_output"]["0"] == "alt"
        session.set_volume(-21)
        wait_for(lambda: "volume" in kinds())
        assert next(e for e in events if e["event"] == "volume")["db"] == -21
        session.beep()
        wait_for(lambda: "beep" in kinds())
        session.stop()
        wait_for(lambda: not session.busy)
    finally:
        aid.kill()
    order = [k for k in kinds() if k != "log"]
    assert order[:4] == ["starting", "searching", "pairing", "connected"] and order[-1] == "idle"
    assert "error" not in order
    assert borrowed == [True, False]
    assert output.defaults == {"0": "alt", "1": "alt", "2": "alt"} and settings.restore_output is None


def test_errors_reach_the_window_and_everything_is_restored(tmp_path, monkeypatch):
    @contextlib.contextmanager
    def broken(meanwhile):
        raise asha_wsl.BridgeError("Windows no suelta la tarjeta")
        yield

    monkeypatch.setattr(asha_wsl, "borrowed_radio", broken)
    events = []
    session = asha_session.Session(asha_session.Settings(tmp_path / "a.json"), events.append)
    session.start()
    wait_for(lambda: not session.busy)
    assert [e["event"] for e in events if e["event"] != "log"] == ["starting", "error", "idle"]
    assert "no suelta" in events[1]["text"]


class FakeBridge:
    """Un puente que acaba con el código que se le diga."""

    codes: list = []

    def __init__(self, _command, _on_line):
        self.code = FakeBridge.codes.pop(0)

    def capture(self, _output, _make_source):
        pass

    def running(self):
        return self.code is None

    def stop(self):
        return self.code or 0


@pytest.mark.parametrize("failures", [0, 2])
def test_reconnects_after_sleep(tmp_path, monkeypatch, failures):
    attempts = []

    @contextlib.contextmanager
    def radio(meanwhile):
        attempts.append(True)
        if 1 < len(attempts) <= 1 + failures:
            raise asha_wsl.BridgeError("Windows aún no ve la tarjeta")
        meanwhile()
        yield

    FakeBridge.codes = [asha_session.EXIT_RADIO_GONE, None]
    monkeypatch.setattr(asha_wsl, "borrowed_radio", radio)
    monkeypatch.setattr(asha_wsl, "BridgeProcess", FakeBridge)
    monkeypatch.setattr(asha_wsl, "bridge_command", lambda *a: [])
    events = []
    settings = asha_session.Settings(tmp_path / "a.json")
    session = asha_session.Session(settings, events.append)
    session.start()
    wait_for(lambda: len(attempts) == 2 + failures and not FakeBridge.codes)
    assert settings.radio_borrowed
    session.stop()
    wait_for(lambda: not session.busy)
    kinds = [e["event"] for e in events]
    assert kinds.count("resuming") == 1 + failures and "error" not in kinds
    assert not settings.radio_borrowed


@pytest.mark.parametrize("code, reported", [(3, True), (1, True), (1, False)])
def test_quick_recovery_after_sleep(tmp_path, monkeypatch, code, reported):
    """Visto en el PC real: tras el reposo, wsl.exe acaba con otro código aunque el puente avise bien."""
    borrowed, quick, awake = [], [], []

    class Bridge(FakeBridge):
        def __init__(self, _command, on_line):
            super().__init__(_command, on_line)
            on_line(json.dumps({"event": "connected", "text": ""}))
            if self.code and reported:
                on_line(json.dumps({"event": "radio_gone", "text": ""}))

    @contextlib.contextmanager
    def radio(meanwhile):
        borrowed.append(True)
        meanwhile()
        yield lambda: (quick.append(True), meanwhile())

    Bridge.codes = FakeBridge.codes = [code, None]
    monkeypatch.setattr(asha_session, "STEADY_SECONDS", 0)
    monkeypatch.setattr(asha_session, "keep_awake", awake.append)
    monkeypatch.setattr(asha_wsl, "borrowed_radio", radio)
    monkeypatch.setattr(asha_wsl, "BridgeProcess", Bridge)
    monkeypatch.setattr(asha_wsl, "bridge_command", lambda *a: [])
    events = []
    session = asha_session.Session(asha_session.Settings(tmp_path / "a.json"), events.append)
    session.start()
    wait_for(lambda: awake[-1:] == [True])
    session.stop()
    wait_for(lambda: not session.busy)
    assert (len(borrowed), len(quick)) == (1, 1)  # sin devolver la tarjeta a Windows entre medias
    assert awake[-1] is False
    kinds = [e["event"] for e in events]
    assert kinds.count("resuming") == 1 and "error" not in kinds


def test_lets_the_pc_sleep_after_a_long_silence(tmp_path, monkeypatch):
    session = asha_session.Session(asha_session.Settings(tmp_path / "a.json"), lambda e: None)
    now = [1000.0]
    monkeypatch.setattr(asha_session.time, "monotonic", lambda: now[0])
    quiet = lambda: asha_session.time.monotonic() - session._last_sound >= asha_session.AWAKE_SECONDS
    say = lambda event, **data: session._on_line(json.dumps({"event": event, "text": "", **data}))
    say("connected", side="izquierdo")
    say("sounding", sounding=True)
    now[0] += 9999
    assert not quiet()
    say("sounding", sounding=False)
    now[0] += 60
    assert not quiet()
    now[0] += asha_session.AWAKE_SECONDS
    assert quiet()
    say("sounding", sounding=True)
    say("searching")  # el audífono se ha ido
    now[0] += asha_session.AWAKE_SECONDS
    assert quiet()


def test_other_crashes_are_not_retried(tmp_path, monkeypatch):
    @contextlib.contextmanager
    def radio(meanwhile):
        meanwhile()
        yield

    FakeBridge.codes = [1]
    monkeypatch.setattr(asha_wsl, "borrowed_radio", radio)
    monkeypatch.setattr(asha_wsl, "BridgeProcess", FakeBridge)
    monkeypatch.setattr(asha_wsl, "bridge_command", lambda *a: [])
    monkeypatch.setattr(asha_wsl, "show_kernel_log", lambda: None)
    events = []
    session = asha_session.Session(asha_session.Settings(tmp_path / "a.json"), events.append)
    session.start()
    wait_for(lambda: not session.busy)
    assert [e["event"] for e in events if e["event"] != "log"] == ["starting", "error", "idle"]


@pytest.mark.parametrize("in_use", [False, True])
def test_recovers_after_a_crash(tmp_path, monkeypatch, in_use):
    restored = []
    monkeypatch.setattr(asha_wsl, "in_use", lambda: in_use)
    monkeypatch.setattr(asha_wsl, "restore_windows_bluetooth", lambda: restored.append(True))
    settings = asha_session.Settings(tmp_path / "a.json")
    settings.restore_output = {"0": "alt"}
    settings.radio_borrowed = True
    settings.save()
    output = FakeOutput({"0": "v"})
    session = asha_session.Session(asha_session.Settings(tmp_path / "a.json"), lambda e: None, output)
    session.recover()
    wait_for(lambda: not session.busy)
    # Si otro puente está en marcha no se le quita el sonido ni la radio.
    assert output.defaults == {"0": "v" if in_use else "alt"} and bool(restored) != in_use


def test_bad_settings_are_ignored(tmp_path):
    (tmp_path / "a.json").write_text('{"volume_db": 40, "switch_output": false, "restore_output": null}')
    assert asha_session.Settings(tmp_path / "a.json").volume_db == -6
    (tmp_path / "a.json").write_text("roto")
    assert asha_session.Settings(tmp_path / "a.json").volume_db == -30
