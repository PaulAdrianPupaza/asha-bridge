"""Enlace ASHA (Audio Streaming for Hearing Aids) sobre la pila Bluetooth Bumble.

Especificación: https://source.android.com/docs/core/connect/bluetooth/asha
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import struct
import time

from bumble import hci, l2cap, utils
from bumble.core import AdvertisingData
from bumble.device import Connection, Device, Peer
from bumble.gatt import GATT_ASHA_SERVICE
from bumble.pairing import PairingConfig, PairingDelegate
from bumble.profiles.asha import AshaServiceProxy

import numpy as np

from asha_audio import FRAME_BYTES, G722Encoder, ToneSource

log = logging.getLogger("asha")

SDU_BYTES = FRAME_BYTES + 1  # número de secuencia + G.722
FRAME_SECONDS = 0.020
MAX_BEHIND = 8  # el audífono guarda como mucho 8 tramas
MUTES_BEHIND = 5  # desde 100 ms de retraso se le da por mudo; visto con 120 ms, y sin atascos el retraso es 0
STUCK_SECONDS = 4.0  # sin poder enviar nada: el enlace está muerto aunque nadie haya avisado
RESTART_EVERY = 2.0  # segundos entre reinicios del sonido, por si la radio va mal un rato
OP_START, OP_STOP = 1, 2
CODEC_G722_16K = 1
AUDIO_MEDIA = 3
SILENCE_PEAK = 10  # unos -70 dBFS
SILENCE_FRAMES = 150  # 3 s seguidos
MIN_DB, MAX_DB = -47.0, -6.0  # el 0 de ASHA equivale a 100 dB SPL: no se permite llegar


class AshaError(Exception):
    pass


class BondRejected(AshaError):
    """El audífono no reconoce el emparejamiento guardado en el PC."""


class LinkLost(AshaError):
    """El audífono ha cortado la conexión, o no ha llegado a establecerse."""


def describe(error: BaseException) -> str:
    """Texto de un error; muchos (los de tiempo agotado, por ejemplo) no traen ninguno."""
    return str(error) or type(error).__name__


def volume_byte(db: float) -> int:
    """Atenuación en dB -> valor ASHA (-128..0 equivale a -48..0 dB), con tope de seguridad."""
    db = max(MIN_DB, min(MAX_DB, db))
    return round(db * 128 / 48)


@dataclasses.dataclass
class Properties:
    version: int
    capabilities: int
    hisync_id: bytes
    features: int
    render_delay_ms: int
    codecs: int

    @classmethod
    def parse(cls, data: bytes) -> Properties:
        if len(data) < 17:
            raise AshaError(f"ReadOnlyProperties demasiado corto ({len(data)} bytes)")
        version, caps, hisync, features, delay, _, codecs = struct.unpack("<BB8sBH2sH", data[:17])
        return cls(version, caps, hisync, features, delay, codecs)

    @property
    def side(self) -> str:
        return "derecho" if self.capabilities & 1 else "izquierdo"

    def check(self) -> None:
        if self.version != 1:
            raise AshaError(f"versión de ASHA no admitida: {self.version}")
        if not self.features & 1:
            raise AshaError("el audífono no admite audio por LE CoC")
        if not self.codecs & (1 << CODEC_G722_16K):
            raise AshaError("el audífono no admite G.722 a 16 kHz")


@dataclasses.dataclass
class Found:
    address: hci.Address
    name: str
    rssi: int
    side: str
    bonded: bool = False


def keep_our_radio_timing(device: Device) -> None:
    """Rechaza los cambios de ritmo que pide el audífono.

    ASHA necesita una trama por intervalo, a 20 ms. Al poco de conectar, el audífono propone otros
    parámetros pensados para ahorrar batería; Bumble los acepta siempre y el sonido se atasca.
    """

    def on_l2cap_request(connection, cid, request) -> None:
        log.info(
            "El audífono pide otro ritmo (%.2f-%.2f ms, latencia %d, margen %d ms); se mantiene el nuestro.",
            request.interval_min * 1.25, request.interval_max * 1.25, request.latency, request.timeout * 10,
        )
        device.l2cap_channel_manager.send_control_frame(
            connection, cid,
            l2cap.L2CAP_Connection_Parameter_Update_Response(
                identifier=request.identifier, result=l2cap.L2CAP_CONNECTION_PARAMETERS_REJECTED_RESULT
            ),
        )

    def on_link_layer_request(event) -> None:
        log.info("El audífono pide otro ritmo (%.2f-%.2f ms); se mantiene el nuestro.",
                 event.interval_min * 1.25, event.interval_max * 1.25)
        utils.AsyncRunner.spawn(
            device.host.send_sync_command(
                hci.HCI_LE_Remote_Connection_Parameter_Request_Negative_Reply_Command(
                    connection_handle=event.connection_handle,
                    reason=hci.HCI_UNACCEPTABLE_CONNECTION_PARAMETERS_ERROR,
                )
            )
        )

    device.l2cap_channel_manager.on_l2cap_connection_parameter_update_request = on_l2cap_request
    device.host.on_hci_le_remote_connection_parameter_request_event = on_link_layer_request


def allow_bonding(device: Device) -> None:
    device.pairing_config_factory = lambda _connection: PairingConfig(
        sc=True, mitm=False, bonding=True,
        # Sin esto Bumble da como identidad la dirección pública de la tarjeta, pero se conecta con
        # la nuestra: el audífono no nos reconocería al volver.
        identity_address_type=PairingConfig.AddressType.RANDOM,
        delegate=PairingDelegate(PairingDelegate.IoCapability.NO_OUTPUT_NO_INPUT),
    )


@dataclasses.dataclass
class ScanStats:
    """Todo lo que oye la radio, sea o no un audífono: distingue «no oye» de «no está»."""

    reports: int = 0
    devices: set[str] = dataclasses.field(default_factory=set)


async def scan(
    device: Device,
    seconds: float,
    address: str | None = None,
    *,
    active: bool = True,
    legacy: bool = False,
    coded: bool = False,
    stats: ScanStats | None = None,
    stop_early: bool = False,
) -> list[Found]:
    """Busca audífonos que anuncien ASHA o que ya estén emparejados. Primero, los emparejados.

    Con `address`, para en cuanto aparece ese. Con `stop_early`, para al ver uno emparejado, o 3 s
    después de ver el primero nuevo.

    Por defecto escucha solo en 1M, donde se anuncia ASHA: añadir Coded PHY le quita tiempo.
    """
    found: dict[str, Found] = {}
    done = asyncio.Event()
    bonds = {name for name, _ in await device.keystore.get_all()} if device.keystore else set()

    def is_bonded(peer: hci.Address) -> bool:
        if str(peer) in bonds:
            return True
        if not peer.is_resolvable or device.address_resolver is None:
            return False
        identity = device.address_resolver.resolve(peer)
        return identity is not None and str(identity) in bonds

    def on_advertisement(adv) -> None:
        key = str(adv.address)
        payloads = adv.data.get_all(AdvertisingData.Type.SERVICE_DATA_16_BIT_UUID)
        uuids = adv.data.get_all(AdvertisingData.Type.COMPLETE_LIST_OF_16_BIT_SERVICE_CLASS_UUIDS)
        uuids += adv.data.get_all(AdvertisingData.Type.INCOMPLETE_LIST_OF_16_BIT_SERVICE_CLASS_UUIDS)
        service_data = next((d for uuid, d in payloads if uuid == GATT_ASHA_SERVICE), None)
        is_asha = service_data is not None or any(GATT_ASHA_SERVICE in group for group in uuids)
        bonded = is_bonded(adv.address)
        if not (is_asha or (bonded and adv.is_connectable)) or (address and key.split("/")[0].upper() != address.split("/")[0].upper()):
            return
        side = "?"
        if service_data and len(service_data) >= 2:
            side = "derecho" if service_data[1] & 1 else "izquierdo"
        name = adv.data.get(AdvertisingData.Type.COMPLETE_LOCAL_NAME)
        previous = found.get(key)
        found[key] = Found(adv.address, name or (previous.name if previous else ""), adv.rssi, side, bonded)
        if address or (stop_early and bonded):
            done.set()
        elif stop_early and len(found) == 1 and previous is None:
            asyncio.get_running_loop().call_later(3, done.set)

    def on_report(report) -> None:
        if stats is not None:
            stats.reports += 1
            stats.devices.add(str(report.address))

    phys = [hci.HCI_LE_1M_PHY, hci.HCI_LE_CODED_PHY] if coded else [hci.HCI_LE_1M_PHY]
    device.on("advertisement", on_advertisement)
    device.host.on("advertising_report", on_report)
    try:
        await device.start_scanning(legacy=legacy, active=active, filter_duplicates=False, scanning_phys=phys)
        try:
            await asyncio.wait_for(done.wait(), seconds)
        except asyncio.TimeoutError:
            pass
        await device.stop_scanning(legacy=legacy)
    finally:
        device.host.remove_listener("advertising_report", on_report)
        device.remove_listener("advertisement", on_advertisement)
    return sorted(found.values(), key=lambda f: (not f.bonded, -f.rssi))


class AshaLink:
    """Conexión con un audífono: emparejar, abrir el canal y enviar audio."""

    def __init__(self, device: Device, volume_db: float) -> None:
        self.device = device
        self.volume_db = volume_db
        self.connection: Connection | None = None
        self.disconnected = asyncio.Event()
        self.disconnect_reason: int | None = None
        self.sent = 0
        self.skipped = 0
        self.sounding: bool | None = None  # None: aún no se sabe
        self.on_sounding = lambda sounding, peak_db: None
        self.on_pairing = lambda: log.info("Emparejando...")
        self.on_restart = lambda text: log.info("%s", text)
        self._restart_pending: str | None = None  # motivo
        self._quiet_frames = 0
        self._tone = ToneSource()
        self._tone_frames = 0
        self._channel: l2cap.LeCreditBasedChannel | None = None
        self._service: AshaServiceProxy | None = None
        self._status: asyncio.Queue[int] = asyncio.Queue()
        self._started = False

    async def connect(self, address: hci.Address) -> Properties:
        self.connection = await self.device.connect(address, timeout=20)
        self.connection.on("disconnection", self._on_disconnection)
        self.connection.on("connection_parameters_update", self._log_timing)
        with self._report_link_loss():
            return await self._set_up()

    def _on_disconnection(self, reason: int) -> None:
        self.disconnect_reason = reason
        self.disconnected.set()

    @contextlib.contextmanager
    def _report_link_loss(self):
        """Si se corta el enlace a media operación, Bumble la cancela, y un CancelledError cerraría el
        programa como si se hubiera pedido parar. Aquí se distingue un caso del otro."""
        try:
            yield
        except (asyncio.CancelledError, Exception) as error:
            task = asyncio.current_task()
            stopping = isinstance(error, asyncio.CancelledError) and task is not None and task.cancelling()
            if stopping or not self.disconnected.is_set():
                raise
            reason = self.disconnect_reason
            name = hci.HCI_Constant.error_name(reason) if reason is not None else "motivo desconocido"
            raise LinkLost(f"se ha cortado la conexión con el audífono: {name}") from error

    async def _set_up(self) -> Properties:
        await self._secure()

        peer = Peer(self.connection)
        await peer.request_mtu(247)
        services = await peer.discover_service(GATT_ASHA_SERVICE)
        if not services:
            raise AshaError("el dispositivo no ofrece el servicio ASHA")
        await services[0].discover_characteristics()
        self._service = AshaServiceProxy(services[0])

        properties = Properties.parse(
            await self._service.read_only_properties_characteristic.read_value()
        )
        properties.check()
        psm = struct.unpack("<H", (await self._service.psm_characteristic.read_value())[:2])[0]
        await self._service.audio_status_point_characteristic.subscribe(self._on_status)

        await self._tune_radio()
        # Bumble no olvida la petición que quedó a medias en un corte, y la nueva chocaría con ella.
        self.device.l2cap_channel_manager.le_coc_requests.clear()
        self._channel = await self.connection.create_l2cap_channel(
            l2cap.LeCreditBasedChannelSpec(psm=psm, mtu=SDU_BYTES + 6, mps=SDU_BYTES + 6, max_credits=8)
        )
        if self._channel.peer_mtu < SDU_BYTES or self._channel.peer_mps < SDU_BYTES + 2:
            raise AshaError(f"MTU/MPS insuficiente: {self._channel.peer_mtu}/{self._channel.peer_mps}")
        return properties

    async def _secure(self) -> None:
        connection = self.connection
        assert connection is not None
        keys = await self.device.keystore.get(str(connection.peer_address)) if self.device.keystore else None
        if keys:
            try:
                await asyncio.wait_for(connection.encrypt(), 10)
                return
            except (hci.HCI_Error, asyncio.TimeoutError) as error:
                raise BondRejected(
                    f"el audífono ha rechazado el emparejamiento guardado ({describe(error)}); usa "
                    "'olvidar', reinicia el audífono y vuelve a intentarlo"
                ) from error
        self.on_pairing()
        await asyncio.wait_for(connection.pair(), 30)

    async def _tune_radio(self) -> None:
        connection = self.connection
        assert connection is not None
        # 2M y tramas largas ahorran tiempo de radio; si el adaptador no puede, se sigue sin ellos.
        for label, action in (
            ("2M PHY", lambda: connection.set_phy([hci.Phy.LE_2M], [hci.Phy.LE_2M])),
            ("Data Length Extension", lambda: connection.set_data_length(251, 2120)),
        ):
            try:
                await asyncio.wait_for(action(), 5)
            except Exception as error:  # pylint: disable=broad-except
                log.warning("%s no disponible: %s", label, describe(error))
        await asyncio.wait_for(
            connection.update_parameters(20, 20, 10, 2000, min_ce_length=7.5, max_ce_length=7.5), 10
        )

    def _log_timing(self) -> None:
        parameters = self.connection.parameters
        log.info("Ritmo de la radio: %.2f ms, latencia %d, margen %d ms.", parameters.connection_interval,
                 parameters.peripheral_latency, parameters.supervision_timeout)

    def _on_status(self, value: bytes) -> None:
        self._status.put_nowait(struct.unpack("b", value[:1])[0])

    async def _command(self, payload: bytes) -> None:
        assert self._service is not None
        while not self._status.empty():
            self._status.get_nowait()
        await self._service.audio_control_point_characteristic.write_value(payload, with_response=True)
        status = await asyncio.wait_for(self._status.get(), 5)
        if status != 0:
            raise AshaError(f"el audífono respondió con error {status}")

    async def set_volume(self, db: float) -> None:
        self.volume_db = max(MIN_DB, min(MAX_DB, db))
        if self._service is not None:
            await self._service.volume_characteristic.write_value(
                struct.pack("b", volume_byte(self.volume_db)), with_response=False
            )

    def play_test_tone(self, seconds: float = 3) -> None:
        """Sustituye un momento el sonido por un pitido, por el mismo camino y al mismo volumen.

        Si se pide suele ser porque no se oye nada, así que además reinicia el sonido.
        """
        self._tone_frames = round(seconds / FRAME_SECONDS)
        self._restart_pending = "Reinicio el sonido del audífono."

    def _next_frame(self, source) -> np.ndarray:
        pcm = source.pull()
        peak = int(np.abs(pcm.astype(np.int32)).max())
        self._quiet_frames = 0 if peak > SILENCE_PEAK else self._quiet_frames + 1
        if peak > SILENCE_PEAK and not self.sounding:
            self.sounding = True
            self.on_sounding(True, 20 * float(np.log10(peak / 32768)))
        elif self._quiet_frames == SILENCE_FRAMES and self.sounding is not False:
            self.sounding = False
            self.on_sounding(False, None)
        if self._tone_frames > 0:
            self._tone_frames -= 1
            return self._tone.pull()
        return pcm

    def _can_send(self) -> bool:
        # Bumble junta escrituras pendientes en un mismo SDU y rompería las tramas ASHA:
        # solo se escribe cuando la anterior ya ha salido y quedan créditos.
        channel = self._channel
        return bool(channel and channel.credits > 0 and not channel.out_queue and channel.out_sdu is None)

    async def _start_audio(self) -> None:
        await self._command(
            struct.pack("<BBBbB", OP_START, CODEC_G722_16K, AUDIO_MEDIA, volume_byte(self.volume_db), 0)
        )
        self._started = True

    async def stream(self, source, seconds: float | None = None) -> None:
        """Envía 20 ms de audio cada 20 ms hasta que se desconecta o pasa `seconds`.

        Tras un atasco de la radio, el audífono puede quedarse mudo: sigue conectado y confirma cada
        trama, pero no la reproduce. Se despierta parando y empezando el sonido, sin desconectar.
        """
        assert self._channel is not None
        with self._report_link_loss():
            await self._start_audio()
        source.clear()
        encoder = G722Encoder()
        sequence = due_base = worst = 0  # worst: mayor retraso, en tramas, desde el último reinicio
        began = start = last_sent = time.perf_counter()
        while not self.disconnected.is_set():
            now = time.perf_counter()
            if seconds is not None and now - began >= seconds:
                break
            due = int((now - start) / FRAME_SECONDS) + 1 - due_base - sequence
            worst = max(worst, due - 1)
            if due > MAX_BEHIND:  # radio atascada: se abandona el retraso en vez de acumularlo
                self.skipped += due - MAX_BEHIND
                due_base += due - MAX_BEHIND
                due = MAX_BEHIND
            if due > MUTES_BEHIND:
                self._restart_pending = self._restart_pending or "La radio se ha atascado; reinicio el sonido del audífono."
            if self._restart_pending and self._can_send() and now - start >= RESTART_EVERY:
                reason, self._restart_pending = self._restart_pending, None
                with self._report_link_loss():
                    await self._command(bytes([OP_STOP]))
                    await self._start_audio()
                source.clear()
                encoder = G722Encoder()
                self.on_restart(f"{reason} Mayor retraso: {worst * 20} ms; tramas perdidas en total: {self.skipped}.")
                sequence = due_base = worst = 0
                start = last_sent = time.perf_counter()
                continue
            while due > 0 and self._can_send():
                self._channel.write(bytes([sequence & 0xFF]) + encoder.encode(self._next_frame(source)))
                sequence += 1
                self.sent += 1
                due -= 1
                last_sent = now
            if now - last_sent > STUCK_SECONDS:
                self._started = False  # no hay por dónde mandar el Stop
                raise LinkLost(f"el audífono lleva {STUCK_SECONDS:.0f} s sin admitir sonido")
            await asyncio.sleep(0.005)

    async def close(self) -> None:
        if self.connection is None or self.disconnected.is_set():
            return
        try:
            if self._started:
                await asyncio.wait_for(self._command(bytes([OP_STOP])), 3)
        except Exception as error:  # pylint: disable=broad-except
            log.debug("Stop sin confirmar: %r", error)
        try:
            await asyncio.wait_for(self.connection.disconnect(), 5)
        except Exception as error:  # pylint: disable=broad-except
            log.debug("desconexión: %r", error)
