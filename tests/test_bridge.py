"""Prueba de extremo a extremo contra un audífono ASHA simulado (sin radio)."""

import asyncio
import pathlib
import sys
import time

import av
import numpy as np
import pytest
from bumble import hci
from bumble.controller import Controller
from bumble.device import Device, DeviceConfiguration
from bumble.host import Host
from bumble.link import LocalLink
from bumble.profiles.asha import AshaService
from bumble.transport.common import AsyncPipeSink

sys.path.insert(0, str(pathlib.Path(__file__).parent.parent))
import asha_audio as audio
import asha_link as link_module
from asha_bridge import load_config


class SteadyClock:
    """Avanza como mucho una trama por consulta: un tirón del PC no debe parecer un atasco de la radio."""

    def __init__(self):
        self._real = self._now = time.perf_counter()

    def perf_counter(self):
        real = time.perf_counter()
        self._now += min(real - self._real, link_module.FRAME_SECONDS)
        self._real = real
        return self._now

    def jump(self, seconds):
        self._now += seconds


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    steady = SteadyClock()
    monkeypatch.setattr(link_module, "time", steady)
    return steady


def make_device(link, config, public):
    controller = Controller("C", link=link, public_address=public)
    host = Host()
    host.controller = controller
    controller.host = AsyncPipeSink(host)
    return Device(config=config, host=host)


def decode(frames):
    codec = av.codec.CodecContext.create("g722", "r")
    codec.sample_rate, codec.layout = 16000, "mono"
    out = []
    for data in frames:
        out += [f.to_ndarray().reshape(-1) for f in codec.decode(av.Packet(data))]
    return np.concatenate(out)


async def setup(tmp_path):
    link = LocalLink()
    aid = make_device(link, DeviceConfiguration(name="Audífonos", address=hci.Address("F0:F1:F2:F3:F4:F5")), "11:11:11:11:11:11/P")
    link_module.allow_bonding(aid)
    received, events = [], []
    service = AshaService(capability=0x04, hisyncid=bytes(range(8)), device=aid, audio_sink=received.append)
    for name in ("started", "stopped", "volume_changed"):
        service.on(name, lambda n=name: events.append((n, service.volume)))
    aid.add_service(service)
    bridge = make_device(link, load_config(tmp_path), "22:22:22:22:22:22/P")
    link_module.allow_bonding(bridge)
    await aid.power_on()
    await bridge.power_on()
    advertise = lambda: aid.start_advertising(advertising_data=service.get_advertising_data(), auto_restart=True)
    await advertise()
    return aid, bridge, received, events


@pytest.mark.parametrize("sessions", [1, 2])
def test_end_to_end(tmp_path, sessions):
    async def run():
        _, bridge, received, events = await setup(tmp_path)
        for session in range(sessions):
            received.clear()
            events.clear()
            found = await link_module.scan(bridge, 2.5)
            assert len(found) == 1 and found[0].side == "izquierdo"
            link = link_module.AshaLink(bridge, -30)
            properties = await link.connect(found[0].address)
            assert properties.hisync_id == bytes(range(8))
            assert link.connection.is_encrypted
            await link.stream(audio.ToneSource(440), 6 if session == 0 else 1)
            await link.set_volume(20)  # el tope de seguridad debe recortarlo
            await asyncio.sleep(0.1)
            await link.close()
            await asyncio.sleep(0.1)

            assert events[0] == ("started", (-80) & 0xFF)
            assert ("volume_changed", (-16) & 0xFF) in events
            assert events[-1][0] == "stopped"
            assert all(len(p) == 161 for p in received)
            assert [p[0] for p in received] == [i & 0xFF for i in range(len(received))]
            expected = 300 if session == 0 else 50
            assert abs(len(received) - expected) <= 3
            assert link.skipped == 0

            pcm = decode(p[1:] for p in received)[1600:].astype(float)
            spectrum = np.abs(np.fft.rfft(pcm * np.hanning(len(pcm))))
            assert abs(np.argmax(spectrum) * 16000 / len(pcm) - 440) < 2
        assert "ltk" in (tmp_path / "keys.json").read_text()

    asyncio.run(run())


def test_stall_never_merges_frames(tmp_path):
    async def run():
        _, bridge, received, _ = await setup(tmp_path)
        found = await link_module.scan(bridge, 2.5)
        link = link_module.AshaLink(bridge, -30)
        await link.connect(found[0].address)
        task = asyncio.create_task(link.stream(audio.ToneSource(), 1.5))
        await asyncio.sleep(0.5)
        saved, link._channel.credits = link._channel.credits, -1000  # radio atascada
        await asyncio.sleep(0.6)
        link._channel.credits = saved
        await task
        await link.close()
        assert link.skipped > 10
        assert all(len(p) == 161 for p in received)
        assert [p[0] for p in received] == [i & 0xFF for i in range(len(received))]

    asyncio.run(run())


@pytest.mark.parametrize("cause", ["stall", "short_stall", "beep"])
def test_wakes_up_an_aid_that_went_mute(tmp_path, clock, cause):
    """Visto en el audífono real: tras un atasco confirma las tramas pero calla hasta el siguiente Start."""

    async def run():
        aid, bridge, received, events = await setup(tmp_path)
        link = link_module.AshaLink(bridge, -30)
        restarts = []
        # El aviso llega entre el nuevo Start y la primera trama.
        link.on_restart = lambda text: (restarts.append(text), received.clear())
        await link.connect((await link_module.scan(bridge, 2.5))[0].address)
        task = asyncio.create_task(link.stream(audio.ToneSource(), 4))
        await asyncio.sleep(2.2)
        assert [name for name, _ in events] == ["started"]  # sin motivo no se reinicia
        if cause == "stall":
            saved, link._channel.credits = link._channel.credits, -1000
            await asyncio.sleep(0.5)
            link._channel.credits = saved
        elif cause == "short_stall":
            clock.jump(0.12)  # se envía todo con retraso, sin perder ninguna trama
        else:
            link.play_test_tone(0.5)
        await task
        await link.close()
        assert events[:3] == [("started", 0xB0), ("stopped", None), ("started", 0xB0)]  # mismo volumen
        assert len(restarts) == 1
        assert len(received) > 50
        assert [p[0] for p in received] == list(range(len(received)))  # cuenta desde 0, como al empezar
        assert np.abs(decode(p[1:] for p in received)[800:]).max() > 2000

    asyncio.run(asyncio.wait_for(run(), 20))


def test_disconnect_ends_stream(tmp_path):
    async def run():
        aid, bridge, _, _ = await setup(tmp_path)
        found = await link_module.scan(bridge, 2.5)
        link = link_module.AshaLink(bridge, -30)
        await link.connect(found[0].address)
        task = asyncio.create_task(link.stream(audio.ToneSource()))
        await asyncio.sleep(0.3)
        await list(aid.connections.values())[0].disconnect()
        await asyncio.wait_for(task, 2)
        await link.close()

    asyncio.run(run())


def test_downmix_from_windows_format():
    t = np.arange(48000) / 48000
    left = (8000 * np.sin(2 * np.pi * 1000 * t)).astype(np.int16)
    stereo = np.column_stack((left, left))
    mixer = audio.Downmixer(48000, 2)
    out = np.concatenate([mixer.process(stereo[i : i + 480].tobytes()) for i in range(0, 48000, 480)])
    assert abs(len(out) - 16000) < 100
    spectrum = np.abs(np.fft.rfft(out[2000:14000].astype(float)))
    assert abs(np.argmax(spectrum) * 16000 / 12000 - 1000) < 3
    assert 7000 < np.abs(out[2000:14000]).max() < 9000


def test_buffer_pads_and_trims():
    buffer = audio.PcmBuffer()
    assert not buffer.pull().any()
    buffer.push(np.ones(16000, np.int16))
    assert buffer.trims == 1
    assert buffer.pull().all()
    for _ in range(10):
        assert len(buffer.pull()) == 320


def test_volume_is_capped():
    assert link_module.volume_byte(0) == -16
    assert link_module.volume_byte(-30) == -80
    assert link_module.volume_byte(-200) == -125


@pytest.mark.parametrize("options", [{}, {"active": False}, {"coded": True}])
def test_finds_the_real_advertisement(tmp_path, options):
    """Anuncio real de un audífono, tal como lo recibió Windows (identificador cambiado)."""
    real = bytes.fromhex("020106" "0916F0FD010401020304" "110792153784E8CC2C8631444AC7BDF4747D")

    async def run():
        aid, bridge, _, _ = await setup(tmp_path)
        await aid.stop_advertising()
        await aid.start_advertising(advertising_data=real, auto_restart=True)
        stats = link_module.ScanStats()
        found = await link_module.scan(bridge, 3, stats=stats, **options)
        assert [f.side for f in found] == ["izquierdo"]
        assert stats.reports >= 1 and len(stats.devices) == 1

    asyncio.run(run())


def test_aid_recognises_the_pc_after_reconnecting(tmp_path):
    """El audífono debe guardar la misma dirección con la que el PC se conecta después."""

    async def run():
        aid, bridge, _, _ = await setup(tmp_path)
        link = link_module.AshaLink(bridge, -30)
        await link.connect((await link_module.scan(bridge, 2.5))[0].address)
        await link.close()
        assert [name for name, _ in await aid.keystore.get_all()] == [str(bridge.static_address)]

        # Ya emparejado, puede anunciarse sin ASHA: se le reconoce por su dirección.
        await aid.stop_advertising()
        await aid.start_advertising(advertising_data=bytes.fromhex("020106"), auto_restart=True)
        found = await link_module.scan(bridge, 20, stop_early=True)
        assert [f.bonded for f in found] == [True]
        aid.smp_manager.sessions.clear()  # como tras reiniciar: solo queda lo guardado
        again = link_module.AshaLink(bridge, -30)
        await again.connect(found[0].address)
        assert again.connection.is_encrypted
        await again.close()

    asyncio.run(asyncio.wait_for(run(), 30))


def test_forget_command(tmp_path, monkeypatch, capsys):
    import asha_bridge

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    folder = asha_bridge.state_dir()
    (folder / "keys.json").write_text("{}")
    (folder / "identity.json").write_text("{}")
    monkeypatch.setattr(sys, "argv", ["asha_bridge.py", "olvidar"])
    assert asha_bridge.main() == 0
    assert not (folder / "keys.json").exists()
    assert (folder / "identity.json").exists()  # la identidad del PC no cambia
    assert "borrado" in capsys.readouterr().out


def test_reports_silence_and_plays_test_tone(tmp_path):
    class Switchable(audio.ToneSource):
        on = False

        def pull(self):
            pcm = super().pull()
            return pcm if self.on else pcm * 0

    async def run():
        import asha_bridge

        _, bridge, received, events = await setup(tmp_path)
        link = link_module.AshaLink(bridge, -30)
        seen = []
        link.on_sounding = lambda sounding, peak: seen.append((sounding, peak and round(peak)))
        await link.connect((await link_module.scan(bridge, 2.5))[0].address)
        keys = asyncio.Queue()
        source = Switchable()
        task = asyncio.create_task(link.stream(source))
        keyboard = asyncio.create_task(asha_bridge.handle_keyboard(link, keys))
        await asyncio.sleep(3.5)
        assert seen == [(False, None)]
        keys.put_nowait("+")  # en silencio no se sube el volumen
        await asyncio.sleep(0.1)
        assert link.volume_db == -30
        start = len(received)
        keys.put_nowait("t")
        await asyncio.sleep(1)
        assert np.abs(decode(p[1:] for p in received[start + 5 :])).max() > 2000
        source.on = True
        await asyncio.sleep(0.2)
        assert seen[-1] == (True, -20)
        keys.put_nowait("+")
        await asyncio.sleep(0.1)
        assert link.volume_db == -27
        keyboard.cancel()
        link.disconnected.set()
        await task

    asyncio.run(run())


@pytest.mark.parametrize("bonded", [False, True])
@pytest.mark.parametrize("command", ["tono", "puente"])
def test_retries_when_the_link_drops_at_once(tmp_path, monkeypatch, capsys, bonded, command):
    """El audífono corta nada más conectar (dos veces) y a la tercera funciona."""
    import argparse
    import contextlib

    import asha_bridge

    async def run():
        aid, bridge, received, _ = await setup(tmp_path)
        if bonded:
            link = link_module.AshaLink(bridge, -30)
            await link.connect((await link_module.scan(bridge, 2.5))[0].address)
            await link.close()
        drops = 2

        def on_connection(connection):
            nonlocal drops
            if drops:
                drops -= 1
                asyncio.get_running_loop().call_soon(lambda: asyncio.ensure_future(connection.disconnect()))

        aid.on("connection", on_connection)

        @contextlib.asynccontextmanager
        async def fake_open(_name):
            yield bridge

        monkeypatch.setattr(asha_bridge, "open_device", fake_open)
        args = argparse.Namespace(command=command, radio="x", audifono=None, volumen=-30, seconds=1)
        task = asyncio.create_task(asha_bridge.stream_forever(args, audio.ToneSource(), asyncio.Queue()))
        if command == "puente":
            while len(received) < 30:
                await asyncio.sleep(0.1)
                assert not task.done()
            task.cancel()  # Ctrl+C sí debe pararlo
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            await task
        assert drops == 0 and len(received) >= 30

    asyncio.run(asyncio.wait_for(run(), 60))
    assert capsys.readouterr().out.count("se ha cortado la conexión") == 2


def test_reconnects_after_a_drop_while_opening_the_channel(tmp_path):
    """Visto en el PC real: Bumble no olvida la petición a medias y ya no dejaba abrir ningún canal más."""

    async def run():
        aid, bridge, received, _ = await setup(tmp_path)
        manager = aid.l2cap_channel_manager
        answer = manager.on_l2cap_le_credit_based_connection_request

        def drop(connection, _cid, _request):
            manager.on_l2cap_le_credit_based_connection_request = answer
            asyncio.ensure_future(connection.disconnect())

        manager.on_l2cap_le_credit_based_connection_request = drop
        address = (await link_module.scan(bridge, 2.5))[0].address
        with pytest.raises(link_module.LinkLost):
            await link_module.AshaLink(bridge, -30).connect(address)
        link = link_module.AshaLink(bridge, -30)
        await link.connect((await link_module.scan(bridge, 2.5))[0].address)
        await link.stream(audio.ToneSource(), 1)
        await link.close()
        assert len(received) >= 45

    asyncio.run(asyncio.wait_for(run(), 40))


def test_keeps_our_radio_timing(tmp_path):
    """El audífono pide otro ritmo al poco de conectar, como el de verdad: se rechaza y sigue sonando."""

    async def run():
        aid, bridge, received, _ = await setup(tmp_path)
        link_module.keep_our_radio_timing(bridge)
        commands = []
        original = bridge.host.send_async_command
        bridge.host.send_async_command = lambda command, *a, **k: commands.append(command.name) or original(command, *a, **k)
        link = link_module.AshaLink(bridge, -30)
        await link.connect((await link_module.scan(bridge, 2.5))[0].address)
        task = asyncio.create_task(link.stream(audio.ToneSource(), 2))
        await asyncio.sleep(0.5)
        commands.clear()
        connection = list(aid.connections.values())[0]
        result = await asyncio.wait_for(
            aid.l2cap_channel_manager.update_connection_parameters(connection, 16, 24, 5, 600), 2)
        assert result == link_module.l2cap.L2CAP_CONNECTION_PARAMETERS_REJECTED_RESULT
        await task
        assert "HCI_LE_CONNECTION_UPDATE_COMMAND" not in commands
        assert len(received) >= 95
        await link.close()

    asyncio.run(asyncio.wait_for(run(), 40))


def test_notices_when_the_radio_disappears(monkeypatch):
    import asha_bridge

    present = iter([False, True, True, False])
    monkeypatch.setattr(asha_bridge, "radio_present", lambda: next(present))
    sleep = asyncio.sleep
    monkeypatch.setattr(asha_bridge.asyncio, "sleep", lambda _s: sleep(0))
    asyncio.run(asyncio.wait_for(asha_bridge.radio_lost("hci-socket:0"), 2))
    assert next(present, "agotado") == "agotado"  # no se confunde con que aún no haya aparecido


def test_gives_up_on_a_link_that_accepts_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(link_module, "STUCK_SECONDS", 0.5)

    async def run():
        _, bridge, _, _ = await setup(tmp_path)
        link = link_module.AshaLink(bridge, -30)
        await link.connect((await link_module.scan(bridge, 2.5))[0].address)
        task = asyncio.create_task(link.stream(audio.ToneSource()))
        await asyncio.sleep(1)
        assert not task.done()
        link._channel.credits = -1000
        with pytest.raises(link_module.LinkLost, match="sin admitir"):
            await asyncio.wait_for(task, 2)
        await link.close()
        assert link.disconnected.is_set()

    asyncio.run(run())


def test_notices_when_the_radio_stops_answering(tmp_path, monkeypatch):
    import asha_bridge

    monkeypatch.setattr(asha_bridge, "PING_SECONDS", 0.1)

    async def run():
        _, bridge, _, _ = await setup(tmp_path)
        opened = asyncio.get_running_loop().create_future()
        task = asyncio.create_task(asha_bridge.radio_dead(opened))
        await asyncio.sleep(0.5)
        opened.set_result(bridge)
        await asyncio.sleep(1)
        assert not task.done()  # mientras contesta, no molesta
        bridge.host.hci_sink = None  # fantasma: nadie recibe las órdenes
        await asyncio.wait_for(task, 2)

    asyncio.run(run())
