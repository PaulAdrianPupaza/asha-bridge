"""Una sesión con el audífono, sin interfaz: lo que hay detrás de los botones de la aplicación."""

from __future__ import annotations

import ctypes
import json
import os
import pathlib
import subprocess
import threading
import time
from collections.abc import Callable

import asha_wsl
from asha_config import load_choice

EXIT_RADIO_GONE = 3  # código con el que acaba el puente si Ubuntu pierde la tarjeta
MAX_RESUMES = 5
STEADY_SECONDS = 60  # a partir de aquí se considera que la conexión iba bien
AWAKE_SECONDS = 30 * 60  # sin sonido más de este rato, se deja que el PC se suspenda


def keep_awake(awake: bool) -> None:
    """Evita que el PC se suspenda solo (la pantalla sí se apaga). Vale para el hilo que lo llama."""
    if os.name == "nt":
        continuous, system_required = 0x80000000, 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(continuous | (system_required if awake else 0))


class Settings:
    """Ajustes que se conservan entre usos."""

    def __init__(self, path: pathlib.Path) -> None:
        self._path = path
        self.volume_db = -30.0
        self.switch_output = True
        self.restore_output: dict[str, str] | None = None  # salidas que hay que recuperar
        self.radio_borrowed = False  # True si la última sesión no llegó a terminar bien
        try:
            stored = json.loads(path.read_text("utf-8"))
            self.volume_db = min(-6.0, max(-47.0, float(stored["volume_db"])))
            self.switch_output = bool(stored["switch_output"])
            self.restore_output = stored["restore_output"]
            self.radio_borrowed = bool(stored.get("radio_borrowed", True))
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def save(self) -> None:
        keys = ("volume_db", "switch_output", "restore_output", "radio_borrowed")
        self._path.write_text(json.dumps({key: getattr(self, key) for key in keys}), "utf-8")


def is_virtual(name: str) -> bool:
    """Un altavoz que no suena en ningún sitio. Los de cancelación de ruido no: acaban en uno de verdad."""
    return any(word in name.lower() for word in ("virtual", "cable")) and "noise" not in name.lower()


def output_to_capture(names: dict[str, str], defaults: dict[str, str]) -> str | None:
    """De qué salida se recoge el sonido: la elegida, un altavoz virtual o la que ya use Windows."""
    chosen = load_choice("output")
    by_choice = next((device for device, name in names.items() if name == chosen), None)
    virtual = next((device for device, name in names.items() if is_virtual(name)), None)
    return by_choice or virtual or defaults.get("1") or next(iter(names), None)


def outputs_to_restore(defaults: dict[str, str], names: dict[str, str]) -> dict[str, str]:
    """Salidas a las que volver al desconectar.

    Si el altavoz virtual ya estaba elegido a mano, volver a él dejaría el PC sin sonido: se usa otra
    salida que el usuario ya tenga elegida y, si no hay, la primera que sea de verdad.
    """
    real = [device for device, name in names.items() if "virtual" not in name.lower() and "noise" not in name.lower()]
    chosen = next((device for device in defaults.values() if device in real), real[0] if real else None)
    restored = {role: device if device in real else chosen for role, device in defaults.items()}
    return {role: device for role, device in restored.items() if device}


class Session:
    """Conecta y desconecta en segundo plano. Cuenta lo que pasa llamando a `notify(suceso)`."""

    def __init__(self, settings: Settings, notify: Callable[[dict], None], output=None, make_source=None) -> None:
        self._settings = settings
        self._notify = notify
        self._output = output
        self._make_source = make_source
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._bridge: asha_wsl.BridgeProcess | None = None
        self._was_connected = False
        self._radio_gone = False
        self._last_sound = 0.0  # inf mientras está sonando algo
        self._captured: str | None = None  # identificador de la salida que se recoge

    @property
    def busy(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        self._launch(self._connect)

    def recover(self) -> None:
        """Al abrir la aplicación: arregla lo que dejara a medias un cierre brusco."""
        self._launch(self._recover)

    def warm_up(self) -> None:
        """Mientras el usuario mira la ventana, enciende Ubuntu y mira qué tarjetas hay y si falta instalar algo."""
        threading.Thread(target=self._look_around, daemon=True).start()

    def prepare(self) -> None:
        self._launch(self._prepare)

    def give_back(self) -> None:
        self._launch(self._give_back)

    def forget(self) -> None:
        self._launch(self._forget)

    def stop(self) -> None:
        self._stop.set()

    def set_volume(self, db: float) -> None:
        if self._bridge:
            self._bridge.send_key(f"v{db:.1f}")

    def beep(self) -> None:
        if self._bridge:
            self._bridge.send_key("t")

    def _launch(self, task: Callable[[], None]) -> None:
        if self.busy:
            return
        self._stop.clear()

        def body() -> None:
            try:
                task()
            except subprocess.CalledProcessError as error:
                self._notify({"event": "error", "text": f"Ha fallado una orden de Ubuntu (código {error.returncode})."})
            except asha_wsl.NotPrepared as error:
                self._notify({"event": "unprepared", "text": str(error)})
            except Exception as error:  # pylint: disable=broad-except
                self._notify({"event": "error", "text": str(error) or type(error).__name__})
            finally:
                self._notify({"event": "idle", "text": ""})

        self._thread = threading.Thread(target=body, daemon=True)
        self._thread.start()

    def _connect(self) -> None:
        self._notify({"event": "starting", "text": "Preparando..."})
        resumes = 0
        try:
            while True:
                began = time.monotonic()
                try:
                    code = self._run_bridge()
                except asha_wsl.BridgeError:
                    if not 0 < resumes < MAX_RESUMES or self._stop.is_set():
                        raise
                    code = EXIT_RADIO_GONE  # recién salido del reposo, Windows aún no ve la tarjeta
                if self._stop.is_set() or not code:
                    return
                if code != EXIT_RADIO_GONE or resumes >= MAX_RESUMES:
                    raise asha_wsl.BridgeError("El puente se ha parado solo. Vuelve a conectar.")
                resumes = 1 if time.monotonic() - began > STEADY_SECONDS else resumes + 1
                self._notify({"event": "resuming", "text": "Recuperando la conexión..."})
                if self._stop.wait(2):
                    return
        finally:
            self._restore_output()

    def _run_bridge(self) -> int:
        """Una vuelta completa: pedir la tarjeta, puente en marcha y devolverla. Devuelve su código."""

        def launch() -> None:
            self._was_connected = self._radio_gone = False
            command = asha_wsl.bridge_command(self._settings.volume_db, "--eventos")
            self._bridge = asha_wsl.BridgeProcess(command, self._on_line)

        self._mark_borrowed(True)
        code = 0
        try:
            with asha_wsl.borrowed_radio(launch) as attach_again:
                while True:
                    began = time.monotonic()
                    code = self._attend_bridge()
                    # Tras un reposo basta con volver a pasar la tarjeta. Si eso no dura, se empieza de cero.
                    if code != EXIT_RADIO_GONE or self._stop.is_set() or time.monotonic() - began < STEADY_SECONDS:
                        break
                    self._notify({"event": "resuming", "text": "Recuperando la conexión..."})
                    try:
                        attach_again()
                    except asha_wsl.BridgeError as error:
                        self._notify({"event": "log", "text": str(error)})
                        break
                if code not in (0, EXIT_RADIO_GONE) and not self._stop.is_set():
                    asha_wsl.show_kernel_log()
        finally:
            self._stop_bridge()
        self._mark_borrowed(False)
        return code

    def _attend_bridge(self) -> int:
        """Envía sonido hasta que el puente acaba o se pide parar. Devuelve el código del puente."""
        try:
            if not self._stop.is_set():
                name = self._bridge.capture(self._choose_output(), self._make_source)
                self._notify({"event": "log", "text": f"Capturando: {name}"})
            while self._bridge.running() and not self._stop.wait(0.2):
                keep_awake(self._was_connected and time.monotonic() - self._last_sound < AWAKE_SECONDS)
        finally:
            keep_awake(False)
            code = self._stop_bridge()  # se despide del audífono antes de devolver la tarjeta
        # Tras un reposo, wsl.exe puede acabar con otro código: manda lo que haya contado el puente.
        return EXIT_RADIO_GONE if self._radio_gone or (code and self._was_connected) else code

    def _stop_bridge(self) -> int:
        bridge, self._bridge = self._bridge, None
        return bridge.stop() if bridge else 0

    def _mark_borrowed(self, borrowed: bool) -> None:
        self._settings.radio_borrowed = borrowed
        self._settings.save()

    def _on_line(self, line: str) -> None:
        try:
            event = json.loads(line)
            event["event"]
        except (ValueError, TypeError, KeyError):
            self._notify({"event": "log", "text": line})
            return
        if event["event"] == "connected":
            self._was_connected, self._last_sound = True, time.monotonic()
            self._use_captured_output()
        elif event["event"] == "sounding":
            self._last_sound = float("inf") if event["sounding"] else time.monotonic()
        elif event["event"] == "searching":  # se ha cortado: ya no suena, aunque no llegue a decirlo
            self._last_sound = min(self._last_sound, time.monotonic())
        elif event["event"] == "radio_gone":
            self._radio_gone = True
        self._notify(event)

    def _choose_output(self) -> str | None:
        """Nombre de la salida que hay que recoger; None es la predeterminada de Windows."""
        if not self._output:
            return None
        names = self._output.outputs()
        self._captured = output_to_capture(names, self._output.get_defaults())
        return names.get(self._captured)

    def _use_captured_output(self) -> None:
        if not (self._captured and self._settings.switch_output) or self._settings.restore_output:
            return
        try:
            names = self._output.outputs()
            defaults = self._output.get_defaults()
            # Se apunta antes de cambiar nada: si el PC se apaga, al volver se puede deshacer.
            self._settings.restore_output = outputs_to_restore(defaults, names)
            self._settings.save()
            self._output.set_defaults(dict.fromkeys(defaults, self._captured))
        except Exception as error:  # pylint: disable=broad-except
            self._notify({"event": "log", "text": f"No se ha podido cambiar la salida de sonido: {error!r}"})

    def _restore_output(self) -> None:
        if not (self._output and self._settings.restore_output):
            return
        try:
            self._output.set_defaults(self._settings.restore_output)
            self._settings.restore_output = None
            self._settings.save()
        except Exception as error:  # pylint: disable=broad-except
            self._notify({"event": "log", "text": f"No se ha podido restaurar la salida de sonido: {error!r}"})

    def _look_around(self) -> None:
        try:
            if not asha_wsl.is_prepared():
                self._notify({"event": "unprepared", "text": "Falta preparar el equipo."})
                return
            found = {radio.usb_id: radio.name for radio in asha_wsl.radios() if radio.bus}
            self._notify({"event": "radios", "text": "", "radios": found})
        except (asha_wsl.BridgeError, OSError) as error:  # al conectar se volverá a ver, ya con su aviso
            self._notify({"event": "log", "text": str(error)})

    def _prepare(self) -> None:
        step = lambda text: self._notify({"event": "preparing", "text": text})
        asha_wsl.prepare(step, self._stop.is_set)
        self._notify({"event": "prepared", "text": "Equipo preparado."})
        self._look_around()

    def _recover(self) -> None:
        if asha_wsl.in_use():
            self._notify({"event": "in_use", "text": "Hay otro puente abierto."})
            return
        self._restore_output()
        if self._settings.radio_borrowed:
            asha_wsl.restore_windows_bluetooth()
            self._mark_borrowed(False)

    def _give_back(self) -> None:
        self._notify({"event": "stopping", "text": ""})
        asha_wsl.return_radio()
        self._mark_borrowed(False)
        self._restore_output()
        self._notify({"event": "given_back", "text": ""})

    def _forget(self) -> None:
        command = asha_wsl.wsl_command(f"{asha_wsl.VENV}/bin/python", "asha_bridge.py", "olvidar")
        asha_wsl.run(command, check=True, capture_output=True)
        self._notify({"event": "forgotten", "text": ""})
