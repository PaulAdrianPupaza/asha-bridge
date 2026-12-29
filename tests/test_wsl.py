"""Modo WSL: tubería Windows -> Ubuntu y selección de la tarjeta, sin tocar ninguna radio."""

import contextlib
import json
import os
import pathlib
import signal
import subprocess
import sys
import threading
import time

import numpy as np
import pytest

ROOT = pathlib.Path(__file__).parent.parent
sys.path[:0] = [str(ROOT), str(pathlib.Path(__file__).parent)]
import asha_radio
import asha_wsl
from test_radio import fake_driver

FAKE_AID = r'''
import asyncio, sys
sys.path.insert(0, sys.argv[1])
from bumble import hci
from bumble.controller import Controller
from bumble.device import Device, DeviceConfiguration
from bumble.host import Host
from bumble.link import LocalLink
from bumble.profiles.asha import AshaService
from bumble.transport.tcp_server import open_tcp_server_transport
from bumble.transport.common import AsyncPipeSink
import asha_link

async def main():
    link = LocalLink()
    transport = await open_tcp_server_transport("127.0.0.1:" + sys.argv[2])
    Controller("PC", host_source=transport.source, host_sink=transport.sink, link=link, public_address="22:22:22:22:22:22/P")
    controller = Controller("AID", link=link, public_address="11:11:11:11:11:11/P")
    host = Host(); host.controller = controller; controller.host = AsyncPipeSink(host)
    aid = Device(config=DeviceConfiguration(name="Sim", address=hci.Address("F0:F1:F2:F3:F4:F5")), host=host)
    asha_link.allow_bonding(aid)
    received = []
    service = AshaService(4, bytes(range(8)), aid, audio_sink=received.append)
    aid.add_service(service)
    service.on("started", lambda: print("started", flush=True))
    service.on("volume_changed", lambda: print("volume", service.volume, flush=True))
    service.on("stopped", lambda: print("stopped", len(received), b"".join(p[1:] for p in received).hex(), flush=True))
    await aid.power_on()
    await aid.start_advertising(advertising_data=service.get_advertising_data(), auto_restart=True)
    print("ready", flush=True)
    await asyncio.sleep(90)
asyncio.run(main())
'''


class FakeCapture:
    """Hace de WASAPI: tono de 440 Hz en bloques de 10 ms a tiempo real."""

    name = "simulada"

    def __init__(self, _name, sink):
        self._stop = threading.Event()
        samples = (6000 * np.sin(2 * np.pi * 440 * np.arange(16000) / 16000)).astype(np.int16)

        def run():
            start, sent = time.perf_counter(), 0
            while not self._stop.is_set():
                while sent < (time.perf_counter() - start) * 100:
                    at = (sent % 100) * 160
                    sink(samples[at : at + 160])
                    sent += 1
                time.sleep(0.005)

        threading.Thread(target=run, daemon=True).start()

    def close(self):
        self._stop.set()


def test_pipe_to_hearing_aid_and_clean_stop(tmp_path, monkeypatch):
    from test_bridge import decode

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    aid = subprocess.Popen([sys.executable, "-c", FAKE_AID, str(ROOT), "9107"], stdout=subprocess.PIPE, text=True)
    try:
        assert aid.stdout.readline().strip() == "ready"
        lines = []
        read, write = os.pipe()

        def watch():
            for line in aid.stdout:
                lines.append(line.split())
                if line.startswith("started"):
                    threading.Timer(2, lambda: os.write(write, b"+\n")).start()
                    threading.Timer(4, lambda: signal.raise_signal(signal.SIGINT)).start()  # Ctrl+C

        threading.Thread(target=watch, daemon=True).start()
        monkeypatch.setattr(sys, "stdin", open(read))
        # start_new_session equivale a CREATE_NEW_PROCESS_GROUP: Ctrl+C no llega al hijo.
        original = subprocess.Popen
        monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: original(*a, start_new_session=True, **k))
        command = [sys.executable, "-u", str(ROOT / "asha_bridge.py"), "puente", "--radio", "tcp-client:127.0.0.1:9107", "--volumen=-30", "--tuberia"]
        code = asha_wsl.run_bridge(command, None, make_source=FakeCapture)
        time.sleep(0.5)
        assert code == 0
        kinds = [line[0] for line in lines]
        assert kinds[0] == "started" and kinds[-1] == "stopped" and "volume" in kinds
        _, count, payload = lines[-1]
        assert abs(int(count) - 200) < 15
        data = bytes.fromhex(payload)
        pcm = decode(data[i : i + 160] for i in range(0, len(data), 160))[8000:].astype(float)
        spectrum = np.abs(np.fft.rfft(pcm * np.hanning(len(pcm))))
        assert abs(np.argmax(spectrum) * 16000 / len(pcm) - 440) < 2
        assert 4000 < np.abs(pcm).max() < 8000
    finally:
        aid.kill()


def device(instance, bus="2-10", guid=None):
    return {"BusId": bus, "InstanceId": instance, "PersistedGuid": guid}


class FakeWindows:
    """usbipd y PowerShell simulados. `stubborn`: Windows nunca suelta la tarjeta."""

    def __init__(self, monkeypatch, stubborn=False, refusals=0):
        self.stubborn, self.refusals, self.calls, self.guid = stubborn, refusals, [], None
        self.services, self.offload = True, True
        self.unbind_failures = 2  # la tarjeta tarda en reaparecer
        monkeypatch.setattr(asha_radio, "read_driver", fake_driver)
        monkeypatch.setattr(asha_wsl, "usbipd", self.usbipd)
        monkeypatch.setattr(asha_wsl, "powershell", self.powershell)
        monkeypatch.setattr(asha_wsl.time, "sleep", lambda _s: None)
        monkeypatch.setattr(asha_wsl, "running_distro", contextlib.nullcontext)
        monkeypatch.setattr(asha_wsl, "wsl_command", lambda *command: list(command))
        monkeypatch.setattr(asha_wsl.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0))

    def usbipd(self, *args, check=True):
        self.calls.append(args)
        assert "--force" not in args
        failed = False
        if args[0] == "bind":
            self.guid = "g-1"
        if args[0] == "attach":
            assert args == ("attach", "--wsl", asha_wsl.DISTRO, "--busid", "2-10")
            failed = self.stubborn or self.services or self.offload or self.refusals > 0
            self.refusals -= 1
        if args[0] == "unbind":
            assert args == ("unbind", "--guid", "g-1")
            failed = self.unbind_failures > 0
            self.unbind_failures -= 1
            self.guid = self.guid if failed else None
        out = json.dumps({"Devices": [device(r"USB\VID_8087&PID_0026\5", guid=self.guid), device(r"USB\VID_04D9&PID_A09F\1", "1-2", "otro")]})
        if failed and check:
            raise asha_wsl.BridgeError("ocupada")
        return subprocess.CompletedProcess(args, int(failed), out, "ocupada" if failed else "")

    def powershell(self, script):
        out = ""
        if script == asha_wsl.RELEASE:
            self.services = self.offload = False
        elif script == asha_wsl.STOP_SERVICES:
            self.services = False
        elif script == asha_wsl.RESTORE:
            self.services = self.offload = True
        elif script == asha_wsl.WHO_BLOCKS:
            out = "PNP_VetoOutstandingOpen en Auriculares"
        else:
            raise AssertionError(script)
        return subprocess.CompletedProcess([], 0, out, "")


@pytest.mark.parametrize("refusals", [0, 2])
def test_everything_is_restored(monkeypatch, refusals):
    windows = FakeWindows(monkeypatch, refusals=refusals)
    launched = []
    with pytest.raises(KeyboardInterrupt):
        with asha_wsl.borrowed_radio(lambda: launched.append(windows.services)):
            assert not windows.services and not windows.offload
            raise KeyboardInterrupt
    assert launched == [True]  # el puente arranca antes de esperar a Windows
    assert [c[0] for c in windows.calls].count("attach") == refusals + 1  # sin intentos inútiles
    assert windows.guid is None and windows.services and windows.offload


def test_stubborn_windows_is_explained_and_restored(monkeypatch):
    windows = FakeWindows(monkeypatch, stubborn=True)
    with pytest.raises(asha_wsl.BridgeError, match="Auriculares"):
        with asha_wsl.borrowed_radio():
            pass
    assert windows.guid is None and windows.services and windows.offload


@pytest.mark.parametrize("window_alive", [True, False])
def test_previous_session_is_closed_first(monkeypatch, window_alive):
    windows = FakeWindows(monkeypatch)
    windows.guid = "g-1"
    asked = []

    def run(command, **_):
        if command[0] == "pkill":
            asked.append(command)
            if window_alive:
                windows.guid = None  # la otra ventana la devuelve sola
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(asha_wsl.subprocess, "run", run)
    with asha_wsl.borrowed_radio():
        assert not windows.services
    assert len(asked) == 1
    names = [c[0] for c in windows.calls]
    assert ("unbind" in names[: names.index("bind")]) != window_alive
    assert windows.guid is None and windows.services


@pytest.mark.parametrize("version, answer, error", [
    (None, "", asha_wsl.NotPrepared),
    (2, "sin-preparar", asha_wsl.NotPrepared),
    (2, "sin-mediatek", asha_wsl.BridgeError),
    (2, "No hay ninguna distribución", asha_wsl.BridgeError),
])
def test_not_prepared_never_takes_the_radio(monkeypatch, version, answer, error):
    calls = []

    def fake_usbipd(*args, check=True):
        calls.append(args[0])
        return subprocess.CompletedProcess(args, 0, json.dumps({"Devices": [device(r"USB\VID_8087&PID_0026\5")]}), "")

    monkeypatch.setattr(asha_radio, "read_driver", fake_driver)
    monkeypatch.setattr(asha_wsl, "usbipd", fake_usbipd)
    monkeypatch.setattr(asha_wsl, "distro_version", lambda: version)
    monkeypatch.setattr(asha_wsl, "wsl_command", lambda *command: [sys.executable, "-c", f"print({answer!r})"])
    with pytest.raises(error):
        with asha_wsl.borrowed_radio():
            pass
    assert set(calls) == {"state"}


@pytest.mark.parametrize("usb_id, maker, brand", [
    ("8087:0026", "Intel Corporation", "intel"),  # enseñarle el firmware a una AX201 la desconecta
    ("8087:0033", "Microsoft", "intel"),
    ("0e8d:e616", "MediaTek, Inc.", "mediatek"),
    ("0bda:8771", "Realtek", "otra"),
])
def test_the_distro_is_told_the_brand(monkeypatch, usb_id, maker, brand):
    asked = []

    def wsl_command(*command):
        asked.append(command)
        return [sys.executable, "-c", "print('listo'); input()"]

    monkeypatch.setattr(asha_wsl, "distro_version", lambda: 2)
    monkeypatch.setattr(asha_wsl, "wsl_command", wsl_command)
    monkeypatch.setattr(asha_wsl, "clear_ghosts", lambda _radio: None)
    with asha_wsl.running_distro(asha_wsl.Radio(usb_id, "1-10", None, False, "Bluetooth", maker)):
        pass
    assert asked == [("sh", "arrancar.sh", asha_wsl.ready_mark(), brand)]


class FakeInstaller:
    """Órdenes de instalación simuladas; `broken` es la que falla."""

    def __init__(self, monkeypatch, usbipd=False, distro=None, broken=None):
        self.has_usbipd, self.distro, self.broken, self.done = usbipd, distro, broken, []
        monkeypatch.setattr(asha_wsl, "usbipd_path", self.usbipd_path)
        monkeypatch.setattr(asha_wsl, "distro_version", lambda: self.distro)
        monkeypatch.setattr(asha_wsl, "follow", self.follow)
        monkeypatch.setattr(asha_wsl, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, b""))

    def usbipd_path(self):
        if not self.has_usbipd:
            raise asha_wsl.NotPrepared("falta")

    def follow(self, command, _cancelled, script=b""):
        what = "usbipd" if command[0] == "winget" else "script" if script else command[1].strip("-")
        self.done.append(what)
        if what == self.broken:
            return 1
        self.has_usbipd |= what == "usbipd"
        self.distro = {"install": 2, "set-version": 2}.get(what, self.distro)
        return 0


@pytest.mark.parametrize("before, done", [
    ({}, ["usbipd", "install", "script"]),
    ({"usbipd": True, "distro": 2}, ["script"]),
    ({"usbipd": True, "distro": 1}, ["set-version", "script"]),
])
def test_prepares_only_what_is_missing(monkeypatch, before, done):
    installer = FakeInstaller(monkeypatch, **before)
    asha_wsl.prepare(lambda _text: None)
    assert installer.done == done


@pytest.mark.parametrize("broken", ["usbipd", "install", "script"])
def test_a_failed_preparation_stops_and_can_be_repeated(monkeypatch, broken):
    installer = FakeInstaller(monkeypatch, broken=broken)
    with pytest.raises(asha_wsl.BridgeError):
        asha_wsl.prepare(lambda _text: None)
    assert installer.done[-1] == broken
    installer.broken = None
    asha_wsl.prepare(lambda _text: None)
    assert installer.done[-1] == "script" and installer.distro == 2


def test_long_commands_are_reported_and_can_be_cancelled(monkeypatch):
    said = []
    monkeypatch.setattr(asha_wsl, "say", said.append)
    show = "import sys; print('10 %\\r███\\rListo ñ'); print('███ 40 %'); print(sys.stdin.read()); sys.exit(4)"
    environment = [sys.executable, "-X", "utf8", "-u", "-c"]
    assert asha_wsl.follow([*environment, show], lambda: False, b"guion") == 4
    assert said == ["Listo ñ", "guion"]
    began = time.monotonic()
    with pytest.raises(asha_wsl.BridgeError, match="cancelada"):
        asha_wsl.follow([*environment, "import time; print('hola'); time.sleep(60)"], lambda: True)
    assert time.monotonic() - began < 20


def test_admin_window_starts_in_the_project_folder():
    text = asha_wsl.admin_arguments(["puente", "--salida", "Virtual Speakers"])
    assert text.startswith(f'/k "cd /d "{ROOT}" && ')
    assert text.endswith('puente --salida "Virtual Speakers""')


def test_no_window_and_released_text():
    assert asha_wsl.RELEASE.index("Stop-Service") < asha_wsl.RELEASE.index("Disable-PnpDevice")
    assert "{OFFLOAD}" not in asha_wsl.RELEASE + asha_wsl.RESTORE


@pytest.mark.parametrize("failures", [0, 2, 99])
def test_quick_return_after_sleep(monkeypatch, failures):
    windows = FakeWindows(monkeypatch)
    order = []
    monkeypatch.setattr(asha_wsl, "clear_ghosts", lambda _radio: order.append("clear"))
    with contextlib.ExitStack() as stack:
        again = stack.enter_context(asha_wsl.borrowed_radio(lambda: order.append("launch")))
        windows.calls.clear()
        order.clear()
        windows.refusals = failures
        if failures == 99:
            with pytest.raises(asha_wsl.BridgeError, match="no vuelve"):
                again()
        else:
            again()
            assert [c[0] for c in windows.calls] == ["detach"] + ["attach"] * (failures + 1)
        assert order == ["clear", "launch"]  # el puente nuevo no debe llegar a ver la fantasma
    assert windows.guid is None and windows.services and windows.offload


@pytest.mark.skipif(os.name == "nt", reason="el guion es para Ubuntu")
def test_clears_only_the_ghost_of_the_radio(tmp_path):
    vhci = tmp_path / "devices/platform/vhci_hcd.0"
    vhci.mkdir(parents=True)
    # Copiado del PC real con la tarjeta fantasma, más un dispositivo USB ajeno.
    (vhci / "status").write_text(
        "hub port sta spd dev      sockfd local_busid\n"
        "hs  0000 004 000 00000000 000000 0-0\n"
        "hs  0001 006 002 0001000b 000003 1-2\n"
        "hs  0002 006 002 0001000a 000003 1-3\n"
        "ss  0008 004 000 00000000 000000 0-0\n"
    )
    for name, vendor, product in (("1-2", "04d9", "a09f"), ("1-3", "8087", "0026")):
        folder = tmp_path / "bus/usb/devices" / name
        folder.mkdir(parents=True)
        (folder / "idVendor").write_text(vendor + "\n")
        (folder / "idProduct").write_text(product + "\n")
    subprocess.run(["sh", "-s", "8087:0026"], input=asha_wsl.CLEAR_GHOSTS.replace("/sys/", f"{tmp_path}/").encode(), check=True)
    assert (vhci / "detach").read_text() == "2\n"
