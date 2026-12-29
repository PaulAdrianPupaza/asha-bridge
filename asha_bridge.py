"""Puente ASHA: envía el sonido de Windows a un audífono usando un adaptador Bluetooth USB propio."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import logging
import os
import pathlib
import secrets
import sys
import threading
import urllib.request

from bumble import hci
from bumble.core import BaseBumbleError
from bumble.device import Device, DeviceConfiguration
from bumble.drivers.rtk import rtk_firmware_dir
from bumble.transport import open_transport

from asha_audio import LoopbackSource, PipeSource, ToneSource, list_outputs
from asha_config import state_dir
from asha_link import MAX_DB, MIN_DB, AshaError, AshaLink, BondRejected, LinkLost, ScanStats, allow_bonding, describe, keep_our_radio_timing, scan

log = logging.getLogger("asha")
INTEL_VID = "8087"
MAX_QUICK_RETRIES = 8
PING_SECONDS = 3
EXIT_RADIO_GONE = 3  # lo entiende la aplicación de escritorio
FIRMWARE_URLS = (
    "https://git.kernel.org/pub/scm/linux/kernel/git/firmware/linux-firmware.git/plain/rtl_bt/",
    "https://gitlab.com/kernel-firmware/linux-firmware/-/raw/main/rtl_bt/",
)
FIRMWARE_FILES = {  # nombre -> SHA-256
    "rtl8761bu_fw.bin": "1d7a9597349ad89344fa16c1913d3e39e9a12e966e417ca16871bc79bbe59edb",
    "rtl8761bu_config.bin": "6c28a3f07c6a30ed208c4b64862a23f02b7d93543ea980edd24df16bab45095f",
}


_events_as_json = False


def emit(event: str, text: str, **data) -> None:
    """Cuenta lo que pasa: una frase en la consola, o una línea JSON para la aplicación de escritorio."""
    print(json.dumps({"event": event, "text": text, **data}) if _events_as_json else text, flush=True)


def load_config(folder: pathlib.Path) -> DeviceConfiguration:
    """Identidad estable del puente: si cambiara, el audífono no lo reconocería."""
    path = folder / "identity.json"
    if path.exists():
        identity = json.loads(path.read_text("utf-8"))
    else:
        raw = bytearray(secrets.token_bytes(6))
        raw[0] |= 0xC0  # dirección aleatoria estática
        identity = {"address": ":".join(f"{b:02X}" for b in raw), "irk": secrets.token_hex(16)}
        path.write_text(json.dumps(identity), "utf-8")
    config = DeviceConfiguration(name="PC", address=hci.Address(identity["address"]))
    config.irk = bytes.fromhex(identity["irk"])
    config.keystore = f"JsonKeyStore:{folder / 'keys.json'}"
    return config


async def open_radio(transport_name: str):
    """Abre el adaptador. En Linux espera a que aparezca: el puente se lanza mientras Windows lo suelta."""
    deadline = asyncio.get_running_loop().time() + (60 if transport_name.startswith("hci-socket") else 0)
    while True:
        try:
            return await open_transport(transport_name)
        except OSError as error:
            if asyncio.get_running_loop().time() >= deadline:
                raise AshaError(f"no se puede abrir el adaptador Bluetooth: {error}") from error
            await asyncio.sleep(0.1)


@contextlib.asynccontextmanager
async def open_device(transport_name: str):
    if INTEL_VID in transport_name.upper():
        raise AshaError("No uses la tarjeta Intel interna: dejarías a Windows sin Bluetooth.")
    async with await open_radio(transport_name) as transport:
        device = Device.from_config_with_hci(load_config(state_dir()), transport.source, transport.sink)
        allow_bonding(device)
        keep_our_radio_timing(device)
        await asyncio.wait_for(device.power_on(), 15)
        try:
            yield device
        finally:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(device.power_off(), 3)


async def cmd_check(args) -> None:
    async with open_device(args.radio) as device:
        host = device.host
        needed = {
            "LE 2M PHY": hci.LeFeatureMask.LE_2M_PHY,
            "Data Length Extension": hci.LeFeatureMask.LE_DATA_PACKET_LENGTH_EXTENSION,
        }
        print("Adaptador listo.")
        for label, feature in needed.items():
            print(f"  {label}: {'sí' if host.supports_le_features(feature) else 'NO'}")


def print_found(found) -> None:
    for item in found:
        print(f"  AUDÍFONO {item.address}  {item.name or '(sin nombre)'}  lado {item.side}  {item.rssi} dBm")


async def cmd_scan(args) -> None:
    stats = ScanStats()
    async with open_device(args.radio) as device:
        print(f"Buscando {args.seconds:.0f} s. Apaga el Bluetooth del móvil y reinicia el audífono...", flush=True)
        found = await scan(device, args.seconds, stats=stats)
    print(f"Oídos {stats.reports} anuncios de {len(stats.devices)} dispositivos Bluetooth.")
    print_found(found)
    if not found:
        await diagnose_scan(args.radio)


async def diagnose_scan(radio: str) -> None:
    """Prueba cada forma de escanear, reiniciando la radio entre una y otra."""
    print("No aparece. Probando otras formas de escanear (unos 45 s)...", flush=True)
    described = False
    for label, options in (
        ("1M pasivo", {"active": False}),
        ("1M y Coded", {"coded": True}),
        ("clásico activo", {"legacy": True}),
        ("clásico pasivo", {"legacy": True, "active": False}),
    ):
        stats = ScanStats()
        await asyncio.sleep(1.5)  # la radio tarda un instante en cerrarse del todo
        try:
            async with open_device(radio) as device:
                if not described:
                    described = True
                    print(f"  Controlador: {device.host.local_version}")
                    print(f"  Funciones LE: {device.host.local_le_features!r}", flush=True)
                found = await scan(device, 10, stats=stats, **options)
        except (AshaError, BaseBumbleError, OSError, asyncio.TimeoutError) as error:
            print(f"  {label}: error {describe(error)}", flush=True)
            continue
        print(f"  {label}: {stats.reports} anuncios, {len(stats.devices)} dispositivos, {len(found)} audífonos", flush=True)
        print_found(found)


def watch_keyboard(loop, queue: asyncio.Queue) -> None:
    def reader() -> None:
        for line in sys.stdin:
            loop.call_soon_threadsafe(queue.put_nowait, line.strip())

    threading.Thread(target=reader, daemon=True).start()


async def change_volume(link: AshaLink, db: float) -> None:
    if db > link.volume_db and not link.sounding:
        # Subir a ciegas haría que el primer sonido entrara de golpe a todo volumen.
        emit("volume_refused", "No llega sonido de Windows, así que no subo el volumen. Reproduce algo primero.",
             db=link.volume_db)
        return
    await link.set_volume(db)
    emit("volume", f"Volumen: {link.volume_db:.0f} dB (entre {MIN_DB:.0f} y {MAX_DB:.0f})", db=link.volume_db)


async def handle_keyboard(link: AshaLink, queue: asyncio.Queue) -> None:
    """Órdenes del usuario: + y - (3 dB), v<dB> (volumen exacto) y t (pitido de prueba)."""
    while True:
        text = await queue.get()
        if text == "t":
            emit("beep", "Pitido de prueba de 3 s...")
            link.play_test_tone()
        elif text in ("+", "-"):
            await change_volume(link, link.volume_db + (3 if text == "+" else -3))
        elif text.startswith("v"):
            with contextlib.suppress(ValueError):
                await change_volume(link, float(text[1:]))


def report_sounding(sounding: bool, peak_db: float | None) -> None:
    if sounding:
        emit("sounding", f"Llega sonido de Windows (pico {peak_db:.0f} dB).", sounding=True)
    else:
        emit("sounding", "Silencio: Windows no está enviando ningún sonido.", sounding=False)


async def stream_forever(args, source, keyboard: asyncio.Queue, on_open=lambda device: None) -> None:
    seconds = args.seconds if args.command == "tono" else None
    volume = args.volumen
    lost = 0  # cortes seguidos antes de llegar a enviar nada
    async with open_device(args.radio) as device:
        on_open(device)
        while True:
            emit("searching", "Buscando el audífono (Bluetooth del móvil apagado)...")
            found = await scan(device, 60 if args.audifono else 15, args.audifono, stop_early=True)
            if not found:
                if args.command == "tono":
                    raise AshaError("No aparece. Reinicia el audífono y vuelve a probar.")
                continue
            link = AshaLink(device, volume)
            link.on_pairing = lambda: emit("pairing", "Emparejando...")
            if args.command == "puente":
                link.on_sounding = report_sounding
                link.on_restart = lambda text: emit("restarted", text)
            keys = None
            try:
                properties = await link.connect(found[0].address)
                name = found[0].name or str(found[0].address)
                emit("connected", f"Conectado a {name}, lado {properties.side}.", name=name, side=properties.side)
                keys = asyncio.create_task(handle_keyboard(link, keyboard))
                await link.stream(source, seconds)
                lost = 0
            except (AshaError, BaseBumbleError, asyncio.TimeoutError) as error:
                lost = lost + 1 if isinstance(error, LinkLost) and not link.sent else 0
                if args.command == "tono" and not 0 < lost <= MAX_QUICK_RETRIES:
                    raise
                event = "rejected" if isinstance(error, BondRejected) else "failed"
                emit(event, f"Fallo: {describe(error)}")
            finally:
                if keys:
                    keys.cancel()
                volume = link.volume_db
                await link.close()
                if link.sent:
                    emit("stats", f"Tramas enviadas: {link.sent}, saltadas: {link.skipped}",
                         sent=link.sent, skipped=link.skipped)
            if 0 < lost <= MAX_QUICK_RETRIES:  # es pasajero: se vuelve a probar en el acto
                await asyncio.sleep(0.3)
                continue
            lost = 0
            if seconds is not None:
                return
            if link.disconnect_reason is not None and link.sent:
                emit("lost", f"Desconectado: {hci.HCI_Constant.error_name(link.disconnect_reason)}")
                continue  # estaba sonando: se recupera cuanto antes
            emit("retrying", "Reintento en 3 s...")
            await asyncio.sleep(3)


def radio_present() -> bool:
    return os.path.exists("/sys/class/bluetooth/hci0")


async def radio_lost(transport_name: str) -> None:
    """Termina cuando desaparece la tarjeta; pasa al entrar el PC en reposo, y Bumble no se entera."""
    seen = False
    while True:
        if radio_present():
            seen = True
        elif seen and transport_name.startswith("hci-socket"):
            return
        await asyncio.sleep(1)


async def radio_dead(opened: asyncio.Future) -> None:
    """Termina cuando la tarjeta deja de responder aunque siga a la vista.

    Al dormirse el PC se corta la conexión con Windows por la que pasa la tarjeta, y a veces Ubuntu no
    se entera: se queda con una tarjeta fantasma, y Bumble, esperando sin límite.
    """
    device = await opened
    failures = 0
    while failures < 2:  # al despertar puede vencer un plazo sin que pase nada malo
        await asyncio.sleep(PING_SECONDS)
        try:
            await asyncio.wait_for(device.host.send_sync_command(hci.HCI_Read_BD_ADDR_Command()), PING_SECONDS)
            failures = 0
        except asyncio.TimeoutError:
            failures += 1
        except (BaseBumbleError, OSError):
            failures = 0  # ha contestado, aunque sea con un error; si no está, lo ve radio_lost


async def cmd_stream(args) -> None:
    loop = asyncio.get_running_loop()
    keyboard: asyncio.Queue = asyncio.Queue()
    ended = asyncio.Event()
    if args.command == "tono":
        source = ToneSource()
    elif args.tuberia:
        source = PipeSource(
            # Sin búfer: al salir, un hilo parado leyendo sys.stdin.buffer hace abortar a Python.
            open(sys.stdin.fileno(), "rb", buffering=0, closefd=False),
            lambda key: loop.call_soon_threadsafe(keyboard.put_nowait, key),
            lambda: loop.call_soon_threadsafe(ended.set),
        )
    else:
        source = LoopbackSource(args.salida)
        print(f"Capturando: {source.name}\nCon Intro: + o - volumen, t pitido de prueba. Ctrl+C para salir.")
        watch_keyboard(loop, keyboard)
    opened = loop.create_future()
    streaming = asyncio.create_task(stream_forever(args, source, keyboard, opened.set_result))
    end = asyncio.create_task(ended.wait())
    gone = asyncio.create_task(radio_lost(args.radio))
    dead = asyncio.create_task(radio_dead(opened))
    try:
        await asyncio.wait((streaming, end, gone, dead), return_when=asyncio.FIRST_COMPLETED)
        if gone.done() or dead.done():
            what = "ha perdido la tarjeta Bluetooth" if gone.done() else "no recibe respuesta de la tarjeta Bluetooth"
            emit("radio_gone", f"Ubuntu {what} (¿el PC ha entrado en reposo?).")
            sys.stdout.flush()
            os._exit(EXIT_RADIO_GONE)  # sin radio no hay de quién despedirse
        if not streaming.done():
            streaming.cancel()  # Windows ha cerrado la tubería: parar y desconectar con orden
            with contextlib.suppress(asyncio.CancelledError):
                await streaming
        else:
            await streaming
    finally:
        end.cancel()
        gone.cancel()
        dead.cancel()
        if not streaming.done():
            streaming.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await streaming
        source.close()


def cmd_forget() -> None:
    (state_dir() / "keys.json").unlink(missing_ok=True)
    print("Emparejamiento borrado en el PC. Reinicia el audífono antes de volver a emparejar.")


def download_firmware(name: str, sha256: str) -> bytes:
    problems = []
    for base in FIRMWARE_URLS:
        # kernel.org responde 403 al User-Agent por defecto de urllib.
        request = urllib.request.Request(base + name, headers={"User-Agent": "asha-bridge/1.0"})
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                data = response.read()
        except OSError as error:
            problems.append(f"{base}: {error}")
            continue
        if hashlib.sha256(data).hexdigest() == sha256:
            return data
        problems.append(f"{base}: el archivo no coincide con el esperado")
    raise RuntimeError(f"No se pudo descargar {name}:\n  " + "\n  ".join(problems))


def cmd_firmware() -> None:
    """Baja del repositorio oficial de Linux el firmware de los adaptadores Realtek RTL8761BU."""
    folder = rtk_firmware_dir()
    for name, sha256 in FIRMWARE_FILES.items():
        data = download_firmware(name, sha256)
        (folder / name).write_bytes(data)
        print(f"{name}: {len(data)} bytes")
    print(f"Guardado en {folder}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--debug", action="store_true")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("salidas", help="lista las salidas de audio de Windows")
    commands.add_parser("firmware", help="descarga el firmware para adaptadores RTL8761BU")
    commands.add_parser("olvidar", help="borra el emparejamiento guardado")
    for name, text in (
        ("comprobar", "comprueba el adaptador USB, sin tocar el audífono"),
        ("buscar", "busca audífonos ASHA, sin conectarse"),
        ("tono", "envía un tono de prueba suave"),
        ("puente", "envía el sonido de Windows"),
    ):
        command = commands.add_parser(name, help=text)
        command.add_argument("--radio", required=True, help="adaptador, p. ej. usb:2357:0604")
        if name in ("buscar", "tono"):
            command.add_argument("--seconds", type=float, default=30 if name == "buscar" else 5)
        if name in ("tono", "puente"):
            command.add_argument("--audifono", help="dirección, si hay más de uno cerca")
            command.add_argument("--volumen", type=float, default=-30, help="dB, por defecto -30")
        if name == "puente":
            command.add_argument("--salida", help="parte del nombre de la salida (ver 'salidas')")
            command.add_argument("--tuberia", action="store_true", help=argparse.SUPPRESS)
            command.add_argument("--eventos", action="store_true", help=argparse.SUPPRESS)
    return parser


def main() -> int:
    global _events_as_json
    args = build_parser().parse_args()
    _events_as_json = getattr(args, "eventos", False)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    log.setLevel(logging.DEBUG if args.debug else logging.INFO)
    try:
        if args.command == "salidas":
            print("\n".join(list_outputs()))
        elif args.command == "olvidar":
            cmd_forget()
        elif args.command == "firmware":
            cmd_firmware()
        else:
            handler = {"comprobar": cmd_check, "buscar": cmd_scan}.get(args.command, cmd_stream)
            asyncio.run(handler(args))
    except KeyboardInterrupt:
        print("Parado.")
    except (AshaError, RuntimeError, OSError, BaseBumbleError, asyncio.TimeoutError) as error:
        if _events_as_json:
            emit("error", describe(error))
        else:
            print(f"Error: {describe(error)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    exit_code = main()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(exit_code)  # el hilo del teclado puede seguir esperando una línea: no hay que esperarlo
