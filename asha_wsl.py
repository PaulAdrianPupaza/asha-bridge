"""Puente ASHA con la tarjeta Bluetooth interna: Windows captura el sonido y Ubuntu (WSL) maneja la radio.

Mientras funciona, Windows se queda sin Bluetooth. Al salir se le devuelve la tarjeta; si algo
se corta a medias, `python asha_wsl.py devolver` la recupera.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import hashlib
import os
import pathlib
import queue
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable

from asha_config import save_choice
from asha_radio import BridgeError, Radio, choose, find_radios, usb_id

if sys.platform == "win32":
    import winreg

DISTRO = "asha-bridge"  # propia: no se toca el Linux que ya tenga el usuario
IMAGE = "Ubuntu-26.04"
USBIPD_VERSION = "5.3.0"
VENV = "/opt/asha-bridge-venv"
HERE = pathlib.Path(__file__).resolve().parent
os.environ["WSL_UTF8"] = "1"  # sin esto, wsl.exe escribe sus mensajes en UTF-16


class NotPrepared(BridgeError):
    """Falta instalar algo: se arregla con `preparar`."""


def say(text: str) -> None:
    """Cuenta lo que pasa. La aplicación de escritorio lo sustituye por su registro."""
    print(text, flush=True)


def _no_window() -> int:
    """Sin consola propia (la aplicación de escritorio), cada orden abriría una ventana negra."""
    if os.name != "nt" or ctypes.windll.kernel32.GetConsoleWindow():
        return 0
    return subprocess.CREATE_NO_WINDOW


def run(command: list[str], **options) -> subprocess.CompletedProcess:
    options.setdefault("check", False)
    if "input" not in options:
        options.setdefault("stdin", subprocess.DEVNULL)  # que wsl.exe no se quede con las teclas
    return subprocess.run(command, creationflags=_no_window(), **options)


def popen(command: list[str], **options) -> subprocess.Popen:
    # En su propio grupo, Ctrl+C no mata a wsl.exe: se cierra la tubería y Ubuntu para con orden.
    flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | _no_window()
    return subprocess.Popen(command, creationflags=flags, **options)


def is_admin() -> bool:
    return bool(ctypes.windll.shell32.IsUserAnAdmin())


def admin_arguments(arguments: list[str]) -> str:
    # Una ventana elevada empieza en System32 aunque se pida otra carpeta: se cambia a mano para
    # que en ella sirvan también las órdenes del README.
    command = subprocess.list2cmdline([sys.executable, str(HERE / "asha_wsl.py"), *arguments])
    return f'/k "cd /d "{HERE}" && {command}"'


def relaunch_as_admin() -> None:
    """Repite el mismo comando en una ventana de administrador (Windows pide permiso)."""
    result = ctypes.windll.shell32.ShellExecuteW(None, "runas", "cmd.exe", admin_arguments(sys.argv[1:]), None, 1)
    if result <= 32:
        raise BridgeError("se ha cancelado el permiso de administrador")
    print("Sigue en la ventana de administrador que se ha abierto.")


def usbipd_path() -> str:
    path = shutil.which("usbipd") or r"C:\Program Files\usbipd-win\usbipd.exe"
    if not pathlib.Path(path).exists():
        raise NotPrepared("Falta usbipd-win. Ejecuta primero: python asha_wsl.py preparar")
    return path


def usbipd(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    result = run([usbipd_path(), *args], capture_output=True, text=True, errors="replace")
    if check and result.returncode:
        raise BridgeError(f"usbipd {args[0]}: {(result.stderr or result.stdout).strip()}")
    return result


def wsl_command(*command: str) -> list[str]:
    # Con `--` en vez de `--exec`, otro shell interpretaría antes los $ y las comillas.
    return ["wsl.exe", "-d", DISTRO, "-u", "root", "--cd", str(HERE), "--exec", *command]


def distro_version() -> int | None:
    """Versión de WSL de la distribución propia, o None si no está instalada."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Lxss") as root:
            for index in range(winreg.QueryInfoKey(root)[0]):
                with winreg.OpenKey(root, winreg.EnumKey(root, index)) as key:
                    if winreg.QueryValueEx(key, "DistributionName")[0] == DISTRO:
                        return winreg.QueryValueEx(key, "Version")[0]
    except OSError:
        pass
    return None


def ready_mark() -> str:
    """Cambia cuando cambia lo que hay que instalar: así una versión nueva pide preparar otra vez."""
    parts = [(HERE / name).read_bytes().replace(b"\r\n", b"\n") for name in ("preparar.sh", "requirements.txt")]
    return hashlib.sha256(b"\0".join(parts)).hexdigest()[:16]


def radios() -> list[Radio]:
    return find_radios(usbipd("state").stdout)


def borrowed_radios() -> list[Radio]:
    return [radio for radio in radios() if radio.borrowed]


# Servicios de Windows que mantienen abiertos los perfiles Bluetooth; el primero es el de manos libres.
SERVICES = "'BTAGService','BthAvctpSvc','BluetoothUserService_*','bthserv'"
STOP_SERVICES = f"Get-Service -Name {SERVICES} -ErrorAction SilentlyContinue | Stop-Service -Force -ErrorAction SilentlyContinue"
START_SERVICES = f"Get-Service -Name {SERVICES} -ErrorAction SilentlyContinue | Start-Service -ErrorAction SilentlyContinue"
# Parte de Intel Smart Sound dedicada al audio Bluetooth. No es la de los altavoces ni el micrófono.
OFFLOAD = "Get-PnpDevice -PresentOnly | Where-Object InstanceId -Like 'INTELAUDIO\\CTLR_DEV_*&LINKTYPE_03*'"
# Con esta tarjeta hacen falta las dos cosas: parar solo los servicios nunca basta, y cada intento de
# ceder la tarjeta que Windows rechaza cuesta unos 10 s.
RELEASE = (
    f"{STOP_SERVICES}; try {{ {OFFLOAD} | Disable-PnpDevice -Confirm:$false -ErrorAction Stop }} "
    f"catch {{ [Console]::Error.WriteLine($_) }}; {STOP_SERVICES}"
)
ENABLE_OFFLOAD = (
    OFFLOAD + " | Where-Object Problem -EQ 'CM_PROB_DISABLED' | Enable-PnpDevice -Confirm:$false -ErrorAction Stop"
)
RESTORE = f"try {{ {ENABLE_OFFLOAD} }} catch {{ [Console]::Error.WriteLine($_) }}; {START_SERVICES}"
WHO_BLOCKS = r"""
$e = Get-WinEvent -FilterHashtable @{LogName='Application'; StartTime=(Get-Date).AddMinutes(-2)} -ErrorAction SilentlyContinue |
  Where-Object { $_.ProviderName -match 'usbipd' -and $_.Message -match '(PNP_Veto\w+),\s*(\S+)' } | Select-Object -First 1
if ($e -and $e.Message -match '(PNP_Veto\w+),\s*(\S+)') {
  $kind, $id = $Matches[1], $Matches[2]
  $name = (Get-PnpDevice -InstanceId $id -ErrorAction SilentlyContinue).FriendlyName
  "$kind en $name ($id)"
}
"""


def powershell(script: str) -> subprocess.CompletedProcess:
    script = "$ProgressPreference='SilentlyContinue'; [Console]::OutputEncoding=[Text.Encoding]::UTF8; " + script
    return run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )


def restore_windows_bluetooth() -> None:
    """Deshace lo que se paró para liberar la tarjeta. No hace nada si ya está todo en marcha."""
    result = powershell(RESTORE)
    if result.stderr.strip():
        say(f"Aviso: no se ha podido reactivar el audio Bluetooth de Intel: {result.stderr.strip()}")


def return_radio() -> None:
    """Devuelve la tarjeta a Windows. Se puede llamar siempre, aunque no esté prestada."""
    for radio in borrowed_radios():
        if radio.bus:
            usbipd("detach", "--busid", radio.bus, check=False)
    # Tras soltarla desaparece un instante del bus: se libera por GUID, que no cambia, y se insiste.
    for _ in range(20):
        bound = [radio.guid for radio in borrowed_radios() if radio.guid]
        if not bound:
            restore_windows_bluetooth()
            say("Bluetooth devuelto a Windows.")
            return
        for guid in bound:
            usbipd("unbind", "--guid", guid, check=False)
        time.sleep(0.5)
    restore_windows_bluetooth()
    raise BridgeError("no se ha podido devolver la tarjeta; ejecuta: python asha_wsl.py devolver")


# Si el PC se duerme, Windows recupera la tarjeta pero a veces Ubuntu sigue viendo la de antes, que ya no
# responde. Hay que quitarla para que la siguiente no aparezca con otro nombre (hci1).
CLEAR_GHOSTS = r"""
radio=$1
vhci=/sys/devices/platform/vhci_hcd.0
awk 'NR > 1 && $3 != "004" { print $2 + 0, $NF }' $vhci/status | while read port device; do
  id="$(cat /sys/bus/usb/devices/$device/idVendor):$(cat /sys/bus/usb/devices/$device/idProduct)"
  if [ "$id" = "$radio" ]; then echo "$port" > $vhci/detach; fi
done
"""


def clear_ghosts(radio: Radio) -> None:
    run(wsl_command("sh", "-s", radio.usb_id), input=CLEAR_GHOSTS.encode("ascii"), capture_output=True)


PROBLEMS = {
    "sin-preparar": NotPrepared("Falta preparar Ubuntu. Ejecuta primero: python asha_wsl.py preparar"),
    "sin-modulos": BridgeError("El núcleo de WSL no puede cargar los controladores Bluetooth. Prueba con: wsl --update"),
    "sin-mediatek": BridgeError("El núcleo de WSL no admite tarjetas Bluetooth MediaTek."),
}


@contextlib.contextmanager
def running_distro(radio: Radio):
    """Enciende Ubuntu, comprueba que está preparado y lo mantiene encendido: sin ningún proceso
    abierto, WSL lo apaga y usbipd no lo encuentra."""
    if distro_version() is None:
        raise PROBLEMS["sin-preparar"]
    label = f"{radio.maker} {radio.name}".lower()
    brand = "intel" if radio.usb_id.startswith("8087:") else "mediatek" if "mediatek" in label else "otra"
    process = popen(wsl_command("sh", "arrancar.sh", ready_mark(), brand), stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        answer = process.stdout.readline().strip().decode("utf-8", "replace")
        if answer != "listo":
            raise PROBLEMS.get(answer) or BridgeError(f"La distribución {DISTRO} no arranca: {answer}")
        clear_ghosts(radio)
        yield
    finally:
        process.stdin.close()
        try:
            process.wait(5)
        except subprocess.TimeoutExpired:
            process.kill()


def attach(bus: str) -> str | None:
    """Pasa la tarjeta a WSL. Devuelve el motivo si no se puede."""
    result = usbipd("attach", "--wsl", DISTRO, "--busid", bus, check=False)
    return (result.stderr or result.stdout).strip() or "error desconocido" if result.returncode else None


def attach_with_release(bus: str) -> None:
    """Pasa la tarjeta parando antes lo que la tiene ocupada.

    No se usa `usbipd bind --force`: cambia el driver, exige reiniciar Windows para tener efecto y
    otra vez para volver atrás.
    """
    say("Liberando la tarjeta en Windows...")
    released = powershell(RELEASE)
    if released.stderr.strip():
        say(f"No se ha podido desactivar el audio Bluetooth de Intel: {released.stderr.strip()}")
    for _ in range(4):
        if not (problem := attach(bus)):
            return
        say("Windows no la suelta todavía; otro intento...")
        powershell(STOP_SERVICES)  # puede haberlos vuelto a arrancar entre medias
    blocker = powershell(WHO_BLOCKS).stdout.strip()
    raise BridgeError(f"Windows no suelta la tarjeta. Bloquea: {blocker or 'desconocido'}\n{problem}")


def attach_again(radio: Radio, meanwhile) -> None:
    """Vuelve a pasar la tarjeta tras un reposo. Es rápido porque Windows aún la tiene liberada."""
    usbipd("detach", "--busid", radio.bus, check=False)
    clear_ghosts(radio)
    meanwhile()
    for _ in range(5):
        if not (problem := attach(radio.bus)):
            return
        powershell(STOP_SERVICES)  # al despertar, Windows puede tardar en verla o haberla vuelto a ocupar
        time.sleep(0.5)
    raise BridgeError(f"la tarjeta no vuelve: {problem}")


def in_use() -> bool:
    """¿Tiene la tarjeta un puente, abierto o mal cerrado?"""
    return bool(borrowed_radios())


def end_previous_session() -> None:
    """Cierra un puente anterior que siga abierto en otra ventana o que se cerrara con la X."""
    if not in_use():
        return
    say("Hay un puente anterior con la tarjeta; se cierra primero...")
    # Ctrl+C a la parte de Ubuntu. El corchete evita que pkill se encuentre a sí mismo.
    run(wsl_command("pkill", "-INT", "-f", "[a]sha_bridge.py .*hci-socket"))
    for _ in range(24):  # si su ventana sigue viva, devuelve la tarjeta ella misma
        if not in_use():
            time.sleep(3)  # y reactiva los servicios de Windows: hay que dejarla acabar
            return
        time.sleep(0.5)
    return_radio()
    time.sleep(3)


@contextlib.contextmanager
def borrowed_radio(meanwhile=None):
    """Presta la tarjeta a Ubuntu mientras dure el bloque. Entrega una función para volver a pasarla.

    `meanwhile` se llama justo antes de pedírsela a Windows, que es lo que más tarda: ahí se puede ir
    arrancando el puente, que espera él solo a que aparezca la tarjeta.
    """
    end_previous_session()
    radio = choose(radios())
    with running_distro(radio):
        say(f"Pasando el Bluetooth ({radio.name}, {radio.usb_id}) a Ubuntu. Windows se queda sin Bluetooth...")
        try:
            if meanwhile:
                meanwhile()
            usbipd("bind", "--busid", radio.bus)
            attach_with_release(radio.bus)
            yield lambda: attach_again(radio, meanwhile or (lambda: None))
        finally:
            return_radio()


def show_kernel_log() -> None:
    script = "dmesg | grep -iE 'bluetooth|btusb|btintel|vhci|usb 1' | tail -25"
    say(run(wsl_command("sh", "-c", script), capture_output=True, text=True, errors="replace").stdout.strip())


class BridgeProcess:
    """El puente en Ubuntu, con la tubería por la que recibe el audio de Windows y las órdenes."""

    def __init__(self, command: list[str], on_line=None) -> None:
        self._messages: queue.SimpleQueue[bytes | None] = queue.SimpleQueue()
        self._source = None
        capture = {"stdout": subprocess.PIPE, "stderr": subprocess.STDOUT} if on_line else {}
        self._process = popen(command, stdin=subprocess.PIPE, **capture)
        threading.Thread(target=self._write, daemon=True).start()
        self._reader = threading.Thread(target=self._read, args=(on_line,), daemon=True) if on_line else None
        if self._reader:
            self._reader.start()

    def capture(self, output: str | None, make_source=None) -> str:
        """Empieza a enviar lo que suena por la salida `output`. Devuelve su nombre completo."""
        from asha_audio import KIND_AUDIO, LoopbackSource, pack_message

        self._source = (make_source or LoopbackSource)(
            output, lambda pcm: self._messages.put(pack_message(KIND_AUDIO, pcm.tobytes()))
        )
        return self._source.name

    def _write(self) -> None:
        with contextlib.suppress(OSError, ValueError):
            while (message := self._messages.get()) is not None:
                self._process.stdin.write(message)
                self._process.stdin.flush()
        with contextlib.suppress(OSError):
            self._process.stdin.close()

    def _read(self, on_line) -> None:
        for line in self._process.stdout:
            on_line(line.decode("utf-8", "replace").rstrip())

    def send_key(self, text: str) -> None:
        from asha_audio import KIND_KEY, pack_message

        self._messages.put(pack_message(KIND_KEY, text.encode("ascii", "replace")))

    def running(self) -> bool:
        return self._process.poll() is None

    def stop(self) -> int:
        """Para la captura, cierra la tubería y espera a que Ubuntu se despida del audífono."""
        if self._source:
            self._source.close()
            self._source = None
        self._messages.put(None)
        try:
            self._process.wait(15)
        except subprocess.TimeoutExpired:
            self._process.kill()
        if self._reader:
            self._reader.join(2)
        return self._process.returncode or 0


def bridge_command(volume: float, *extra: str) -> list[str]:
    return wsl_command(
        f"{VENV}/bin/python", "-u", "asha_bridge.py", "puente", "--radio", "hci-socket:0",
        f"--volumen={volume}", "--tuberia", *extra,
    )


def run_bridge(command: list[str], output: str | None, make_source=None) -> int:
    """Puente por consola: se maneja con el teclado y se para con Ctrl+C."""
    bridge = BridgeProcess(command)

    def read_keys() -> None:
        for line in sys.stdin:
            bridge.send_key(line.strip())

    try:
        print(f"Capturando: {bridge.capture(output, make_source)}\nCon Intro: + o - volumen, t pitido de prueba. Ctrl+C para salir.")
        threading.Thread(target=read_keys, daemon=True).start()
        while bridge.running():
            time.sleep(0.2)
    except KeyboardInterrupt:
        print("Parando...")
    finally:
        code = bridge.stop()
    return code


def select_radio(text: str) -> None:
    wanted = usb_id(text)
    found = radios()
    if wanted not in {radio.usb_id for radio in found}:
        listed = "\n".join(f"  {radio.usb_id}  {radio.name}" for radio in found) or "  ninguna"
        raise BridgeError(f"no hay ninguna tarjeta Bluetooth {wanted}. Disponibles:\n{listed}")
    save_choice("radio", wanted)


def follow(command: list[str], cancelled: Callable[[], bool], script: bytes = b"") -> int:
    """Ejecuta una orden larga contando lo que escribe. Devuelve su código."""
    process = popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        process.stdin.write(script)
        process.stdin.close()
        for raw in process.stdout:
            if cancelled():
                raise BridgeError("Preparación cancelada. Se puede repetir cuando quieras.")
            line = raw.decode("utf-8", "replace").strip().rsplit("\r", 1)[-1].strip()
            if any(letter.isalpha() for letter in line):  # las barras de progreso no aportan nada al registro
                say(line)
        return process.wait()
    finally:
        if process.poll() is None:
            process.kill()


def prepare(step: Callable[[str], None] | None = None, cancelled: Callable[[], bool] = lambda: False) -> None:
    """Instala lo que falte en Windows y en WSL. Se puede repetir: lo que ya está no se toca."""
    step = step or say
    try:
        usbipd_path()
    except NotPrepared:
        step("Instalando usbipd-win...")
        code = follow([
            "winget", "install", "--exact", "--id", "dorssel.usbipd-win", "--version", USBIPD_VERSION, "--source", "winget",
            "--accept-package-agreements", "--accept-source-agreements", "--disable-interactivity",
        ], cancelled)
        if code:
            raise BridgeError(f"No se ha podido instalar usbipd-win (código {code}). Descárgalo de github.com/dorssel/usbipd-win") from None
    if run(["wsl.exe", "--version"], capture_output=True).returncode:
        step("Instalando WSL...")
        if follow(["wsl.exe", "--install", "--no-distribution"], cancelled):
            raise BridgeError("No se ha podido instalar WSL. Prueba con: wsl --install --no-distribution")
        raise BridgeError("WSL está instalado. Reinicia Windows y vuelve a preparar.")
    if distro_version() is None:
        step("Descargando Ubuntu (unos 400 MB)...")
        if follow(["wsl.exe", "--install", IMAGE, "--name", DISTRO, "--no-launch"], cancelled) or distro_version() is None:
            raise BridgeError("No se ha podido instalar Ubuntu. Prueba con: wsl --update")
    if distro_version() == 1:
        step("Pasando Ubuntu a WSL 2...")
        if follow(["wsl.exe", "--set-version", DISTRO, "2"], cancelled):
            raise BridgeError(f"No se ha podido pasar a WSL 2. Prueba con: wsl --set-version {DISTRO} 2")
    step("Preparando Ubuntu (unos 200 MB más)...")
    # Por la entrada estándar y sin retornos de carro, para que Windows no altere el guion.
    script = (HERE / "preparar.sh").read_bytes().replace(b"\r\n", b"\n")
    if follow(wsl_command("bash", "-s", ready_mark()), cancelled, script):
        raise BridgeError("La preparación de Ubuntu ha fallado. El motivo está en las últimas líneas del registro.")
    run(["wsl.exe", "--terminate", DISTRO], capture_output=True)  # para que arranque ya sin systemd


def is_prepared() -> bool:
    """De paso deja Ubuntu encendido, que es lo que más tarda al conectar."""
    try:
        usbipd_path()
    except NotPrepared:
        return False
    if distro_version() is None:
        return False
    mark = run(wsl_command("cat", "/opt/asha-bridge-ready"), capture_output=True).stdout
    return mark.decode("ascii", "replace").strip() == ready_mark()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("preparar", "comprobar", "buscar", "tono", "puente", "olvidar", "devolver"))
    parser.add_argument("--salida", help="parte del nombre de la salida de audio (solo 'puente')")
    parser.add_argument("--volumen", type=float, default=-30, help="dB, por defecto -30")
    parser.add_argument("--tarjeta", help="tarjeta Bluetooth, p. ej. 8087:0026; se recuerda para la próxima vez")
    args = parser.parse_args()
    if os.name != "nt":
        parser.error("este programa se ejecuta en Windows, no en Ubuntu")
    bridge = [f"{VENV}/bin/python", "-u", "asha_bridge.py"]
    try:
        if args.command == "olvidar":
            return subprocess.run(wsl_command(*bridge, "olvidar"), check=False).returncode
        if not is_admin():
            relaunch_as_admin()
            return 0
        if args.tarjeta:
            select_radio(args.tarjeta)
        if args.command == "preparar":
            prepare()
            print(f"Todo listo con la tarjeta {choose(radios()).name}. Siguiente paso: python asha_wsl.py buscar")
            return 0
        if args.command == "devolver":
            return_radio()
            return 0
        with borrowed_radio():
            if args.command == "puente":
                code = run_bridge(bridge_command(args.volumen), args.salida)
            else:
                command = wsl_command(*bridge, args.command, "--radio", "hci-socket:0")
                if args.command == "tono":
                    command.append(f"--volumen={args.volumen}")
                code = subprocess.run(command, stdin=subprocess.DEVNULL, check=False).returncode
            if code:
                show_kernel_log()
            return code
    except KeyboardInterrupt:
        print("Parado.")
        return 1
    except (BridgeError, RuntimeError, OSError, subprocess.CalledProcessError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    exit_code = main()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(exit_code)  # el hilo del teclado puede seguir esperando una línea: no hay que esperarlo
