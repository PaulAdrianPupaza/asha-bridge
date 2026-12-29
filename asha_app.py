"""Aplicación de escritorio del puente: conectar el audífono y manejarlo sin consola."""

from __future__ import annotations

import ctypes
import os
import pathlib
import queue
import subprocess
import sys
import time
import tkinter
from tkinter import messagebox

import customtkinter as ctk

import asha_wsl
from asha_config import load_choice, save_choice, state_dir
from asha_session import Session, Settings, is_virtual, output_to_capture

TITLE = "Audífono"
HERE = pathlib.Path(__file__).resolve().parent
MIN_DB, MAX_DB = -47.0, -6.0

# (claro, oscuro)
BACKGROUND = ("#F3F5F7", "#15191F")
CARD = ("#FFFFFF", "#1F252D")
TEXT = ("#17202A", "#EEF2F6")
MUTED = ("#5B6875", "#9AA7B4")
ACCENT = ("#0B6E75", "#2FA6AE")
ACCENT_HOVER = ("#095A60", "#46B9C0")
ON_ACCENT = ("#FFFFFF", "#0C1418")
SOFT = ("#E6EBEF", "#2B333D")
SOFT_HOVER = ("#D8DFE5", "#36404B")
GRAY, AMBER, GREEN, RED = ("#9AA5B0", "#66727E"), ("#C77700", "#F0A93B"), ("#1E8E4E", "#4CC27E"), ("#C0392B", "#F0766A")

# suceso -> (color, título, explicación)
STATES = {
    "off": (GRAY, "Desconectado", "Apaga el Bluetooth del móvil y pulsa Conectar."),
    "in_use": (AMBER, "Hay otro puente abierto", "Al pulsar Conectar se cerrará y se usará este."),
    "starting": (AMBER, "Preparando…", "Tarda unos segundos."),
    "searching": (AMBER, "Buscando el audífono…", "Si tarda, reinícialo y comprueba que el Bluetooth del móvil está apagado."),
    "pairing": (AMBER, "Emparejando…", "Solo hace falta la primera vez."),
    "failed": (AMBER, "Reintentando…", "Se ha cortado la conexión."),
    "lost": (AMBER, "Reconectando…", "El audífono se ha desconectado."),
    "resuming": (AMBER, "Recuperando la conexión…", "El PC ha perdido la tarjeta Bluetooth, normalmente por el reposo."),
    "rejected": (RED, "El audífono no reconoce este PC", "Desconecta y pulsa «Volver a emparejar»."),
    "stopping": (AMBER, "Desconectando…", "Devolviendo el Bluetooth a Windows."),
    "unprepared": (AMBER, "Falta preparar el equipo", "Solo la primera vez. Hace falta Internet y unos 3 GB libres."),
    "preparing": (AMBER, "Preparando el equipo…", ""),
    "error": (RED, "No se ha podido conectar", ""),
}

IDLE = ("off", "in_use", "unprepared", "error")
INSTALLS = (
    "Se va a instalar:\n\n"
    "•  usbipd-win, si no lo tienes: presta la tarjeta Bluetooth a Linux.\n"
    "•  Un Ubuntu aparte llamado «asha-bridge», solo para este programa.\n\n"
    "Se descargan unos 600 MB y tarda varios minutos. Si ya usas WSL, tu Linux no se toca.\n\n¿Continuar?"
)


def percent(db: float) -> int:
    return round((db - MIN_DB) / (MAX_DB - MIN_DB) * 100)


def summary(error: str) -> str:
    """Un error largo en dos líneas; el texto completo queda en el registro."""
    first = error.splitlines()[0].split(" (")[0] if error else ""
    if len(first) > 100:
        first = first[:99].rstrip() + "…"
    return f"{first}\nDetalles en «Ver registro»."


class App(ctk.CTk):
    def __init__(self, output=None, session_factory=Session) -> None:
        super().__init__(fg_color=BACKGROUND)
        self.title(TITLE)
        self.geometry("380x610")
        self.resizable(False, False)
        self._events: queue.SimpleQueue[dict] = queue.SimpleQueue()
        self._log_path = state_dir() / "app.log"
        if self._log_path.exists():  # se guarda el del uso anterior, por si hubo que cerrar para arreglarlo
            self._log_path.replace(self._log_path.with_name("app.anterior.log"))
        self._log_path.write_text("", "utf-8")
        self._settings = Settings(state_dir() / "app.json")
        self._output = output
        self._session = session_factory(self._settings, self._events.put, output)
        asha_wsl.say = lambda text: self._events.put({"event": "log", "text": text})
        self._state = "off"
        self._connected = False
        self._closing = False
        self._side = ""
        self._volume_job: str | None = None
        self._build()
        self._show("off")
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.after(50, self._poll)
        self._session.recover()
        self._session.warm_up()

    # --- construcción -------------------------------------------------------------------------

    def _build(self) -> None:
        font = lambda size, weight="normal": ctk.CTkFont(size=size, weight=weight)
        soft = {"fg_color": SOFT, "hover_color": SOFT_HOVER, "text_color": TEXT, "corner_radius": 8}

        status = ctk.CTkFrame(self, fg_color=CARD, corner_radius=14)
        status.pack(fill="x", padx=18, pady=(18, 0))
        self._dot = ctk.CTkFrame(status, width=14, height=14, corner_radius=7)
        self._dot.pack(anchor="w", padx=20, pady=(20, 0))
        self._headline = ctk.CTkLabel(status, font=font(21, "bold"), text_color=TEXT, anchor="w", justify="left", wraplength=300)
        self._headline.pack(fill="x", padx=20, pady=(8, 0))
        self._detail = ctk.CTkLabel(status, font=font(13), text_color=MUTED, anchor="nw", justify="left", wraplength=300, height=54)
        self._detail.pack(fill="x", padx=20, pady=(2, 10))
        self._main_button = ctk.CTkButton(
            status, height=46, corner_radius=10, font=font(16, "bold"), fg_color=ACCENT, hover_color=ACCENT_HOVER,
            text_color=ON_ACCENT, text_color_disabled=MUTED, command=self._toggle,
        )
        self._main_button.pack(fill="x", padx=20, pady=(0, 20))

        sound = ctk.CTkFrame(self, fg_color=CARD, corner_radius=14)
        sound.pack(fill="x", padx=18, pady=(12, 0))
        row = ctk.CTkFrame(sound, fg_color="transparent")
        row.pack(fill="x", padx=20, pady=(16, 0))
        ctk.CTkLabel(row, text="Volumen", font=font(14, "bold"), text_color=TEXT).pack(side="left")
        self._volume_text = ctk.CTkLabel(row, font=font(14), text_color=MUTED)
        self._volume_text.pack(side="right")
        self._slider = ctk.CTkSlider(
            sound, from_=MIN_DB, to=MAX_DB, number_of_steps=41, height=20, command=self._volume_moved,
            fg_color=SOFT, progress_color=ACCENT, button_color=ACCENT, button_hover_color=ACCENT_HOVER,
        )
        self._slider.pack(fill="x", padx=16, pady=(8, 0))
        self._sound_text = ctk.CTkLabel(sound, text="", font=font(12), text_color=MUTED, anchor="w", justify="left", wraplength=300, height=34)
        self._sound_text.pack(fill="x", padx=20, pady=(4, 0))
        self._beep = ctk.CTkButton(sound, text="Pitido de prueba", height=34, font=font(13), command=self._session.beep, **soft)
        self._beep.pack(fill="x", padx=20, pady=(4, 14))
        self._switch = ctk.CTkSwitch(
            sound, text="Llevar el sonido del PC al audífono al conectar", font=font(12), text_color=TEXT,
            progress_color=ACCENT, fg_color=SOFT, command=self._switch_changed,
        )
        self._switch.pack(anchor="w", padx=20, pady=(0, 10))
        if self._settings.switch_output:
            self._switch.select()
        menu = {
            "height": 32, "corner_radius": 8, "font": font(12), "dropdown_font": font(12), "fg_color": SOFT, "text_color": TEXT,
            "button_color": SOFT, "button_hover_color": SOFT_HOVER, "dynamic_resizing": False,
        }
        ctk.CTkLabel(sound, text="Sonido que se envía", font=font(12), text_color=MUTED, height=18).pack(anchor="w", padx=20)
        self._output_menu = ctk.CTkOptionMenu(sound, command=self._output_chosen, **menu)
        self._output_menu.pack(fill="x", padx=20, pady=(2, 16))
        self._fill_outputs()

        tools = ctk.CTkFrame(self, fg_color="transparent")
        tools.pack(fill="x", padx=18, pady=(12, 0))
        tools.columnconfigure((0, 1), weight=1, uniform="tools")
        self._radio_menu = ctk.CTkOptionMenu(tools, command=self._radio_chosen, **menu)  # solo se ve si hay varias
        self._radios: dict[str, str] = {}
        self._forget = ctk.CTkButton(tools, text="Volver a emparejar", height=34, font=font(12), command=self._ask_forget, **soft)
        self._forget.grid(row=0, column=0, sticky="ew", padx=(0, 5))
        self._recover = ctk.CTkButton(tools, text="Recuperar Bluetooth", height=34, font=font(12), command=self._session.give_back, **soft)
        self._recover.grid(row=0, column=1, sticky="ew", padx=(5, 0))
        ctk.CTkButton(
            self, text="Ver registro", height=24, width=90, font=font(12), fg_color="transparent",
            hover_color=SOFT, text_color=MUTED, command=self._open_log,
        ).pack(pady=(8, 0))
        self._set_volume_shown(self._settings.volume_db)

    # --- estado -------------------------------------------------------------------------------

    def _show(self, state: str, detail: str | None = None) -> None:
        self._state = state
        if state == "connected":
            color, headline, text = GREEN, "Conectado", f"Oído {self._side}. Windows no tiene Bluetooth mientras tanto."
        else:
            color, headline, text = STATES[state]
        self._dot.configure(fg_color=color)
        self._headline.configure(text=headline)
        self._detail.configure(text=detail if detail is not None else text)
        self._refresh_controls()

    def _refresh_controls(self) -> None:
        idle = self._state in IDLE
        waiting = self._state in ("stopping", "preparing") or (idle and self._session.busy)
        text = {"unprepared": "Preparar", "preparing": "Preparando…", "stopping": "Desconectando…"}.get(
            self._state, "Conectar" if idle else "Desconectar"
        )
        self._main_button.configure(
            text=text, state="disabled" if waiting else "normal",
            fg_color=ACCENT if idle and not waiting else SOFT,
            hover_color=ACCENT_HOVER if idle else SOFT_HOVER,
            text_color=ON_ACCENT if idle else TEXT,
        )
        free = "normal" if idle and not waiting else "disabled"
        self._forget.configure(state=free)
        self._recover.configure(state=free)
        self._output_menu.configure(state=free if self._outputs else "disabled")
        self._radio_menu.configure(state=free)
        self._beep.configure(state="normal" if self._connected else "disabled")

    def _poll(self) -> None:
        while not self._events.empty():
            self._handle(self._events.get())
        self.after(80, self._poll)

    def _handle(self, event: dict) -> None:
        kind, text = event["event"], event.get("text", "")
        if text:
            with self._log_path.open("a", encoding="utf-8") as log:
                log.write(f"{time.strftime('%H:%M:%S')} {text}\n")
        if kind in ("failed", "lost", "resuming", "rejected", "searching", "stopping", "error", "idle"):
            self._connected = False
        if kind == "connected":
            self._connected, self._side = True, event["side"]
            self._sound_text.configure(text="Reproduce algo en el PC.")
            self._show("connected")
        elif kind == "sounding":
            self._sound_text.configure(
                text="Llega sonido del PC." if event["sounding"] else "En silencio: el PC no está reproduciendo nada."
            )
        elif kind in ("volume", "volume_refused"):
            self._settings.volume_db = event["db"]
            if self._volume_job is None:
                self._set_volume_shown(event["db"])
            if kind == "volume_refused":
                self._sound_text.configure(text="Reproduce algo antes de subir, para que no entre de golpe muy alto.")
        elif kind == "error":
            self._show("unprepared" if self._state == "preparing" else "error", summary(text))
        elif kind == "idle":
            self._sound_text.configure(text="")
            self.after(150, self._finished)
        elif kind == "unprepared":
            if self._state in ("off", "starting"):
                self._show("unprepared")
        elif kind == "preparing":
            self._show("preparing", text)
        elif kind == "prepared":
            self._show("off")
        elif kind == "radios":
            self._fill_radios(event["radios"])
        elif kind == "forgotten":
            messagebox.showinfo(TITLE, "Emparejamiento borrado.\n\nReinicia el audífono y pulsa Conectar.", parent=self)
        elif kind == "given_back":
            messagebox.showinfo(TITLE, "Windows vuelve a tener el Bluetooth y su salida de sonido.", parent=self)
        elif kind in STATES and self._state != "stopping":
            # Un rechazo se queda a la vista aunque el puente siga reintentando.
            if not (self._state == "rejected" and kind in ("searching", "failed")):
                self._show(kind)

    def _finished(self) -> None:
        """La sesión ha terminado del todo."""
        if self._session.busy:
            return
        self._settings.save()
        if self._closing:
            self.destroy()
        elif self._state in IDLE and self._state != "off":
            self._refresh_controls()
        else:
            self._show("off")

    # --- acciones -----------------------------------------------------------------------------

    def _toggle(self) -> None:
        if self._state == "unprepared":
            if messagebox.askokcancel(TITLE, INSTALLS, parent=self):
                self._session.prepare()
                self._show("preparing")
        elif self._state in IDLE:
            self._session.start()
            self._show("starting")
        else:
            self._session.stop()
            self._show("stopping")

    def _set_volume_shown(self, db: float) -> None:
        self._slider.set(db)
        self._volume_text.configure(text=f"{percent(db)} %")

    def _volume_moved(self, db: float) -> None:
        self._volume_text.configure(text=f"{percent(db)} %")
        if self._volume_job:
            self.after_cancel(self._volume_job)
        self._volume_job = self.after(150, self._send_volume)

    def _send_volume(self) -> None:
        self._volume_job = None
        db = float(self._slider.get())
        if self._connected:
            self._session.set_volume(db)  # el puente contesta con el volumen que queda de verdad
        else:
            self._settings.volume_db = db
            self._settings.save()

    def _switch_changed(self) -> None:
        self._settings.switch_output = bool(self._switch.get())
        self._settings.save()

    def _fill_outputs(self) -> None:
        names = self._output.outputs() if self._output else {}
        self._outputs = sorted(set(names.values()))
        chosen = output_to_capture(names, self._output.get_defaults()) if names else None
        self._output_menu.configure(values=self._outputs)
        self._output_menu.set(names.get(chosen, "Salida predeterminada de Windows"))

    def _output_chosen(self, name: str) -> None:
        save_choice("output", name)
        self._sound_text.configure(text="" if is_virtual(name) else "Sonará también por esa salida, no solo en el audífono.")

    def _fill_radios(self, found: dict[str, str]) -> None:
        self._radios = {f"{name} ({usb_id})": usb_id for usb_id, name in found.items()}
        if len(self._radios) < 2:
            self._radio_menu.grid_forget()
            return
        chosen = next((text for text, usb_id in self._radios.items() if usb_id == load_choice("radio")), None)
        self._radio_menu.configure(values=list(self._radios))
        self._radio_menu.set(chosen or "Elige la tarjeta Bluetooth")
        self._radio_menu.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        self.geometry("380x650")

    def _radio_chosen(self, text: str) -> None:
        save_choice("radio", self._radios[text])

    def _ask_forget(self) -> None:
        if messagebox.askokcancel(
            TITLE, "Se borrará el emparejamiento guardado en el PC y habrá que emparejar otra vez.\n\n¿Continuar?", parent=self
        ):
            self._session.forget()
            self._refresh_controls()

    def _open_log(self) -> None:
        os.startfile(self._log_path)  # pylint: disable=no-member

    def _close(self) -> None:
        """Cerrar con la X también devuelve el Bluetooth antes de salir."""
        if not self._session.busy:
            self._settings.save()
            self.destroy()
            return
        self._closing = True
        self._session.stop()
        self._show("stopping", "La ventana se cerrará sola al terminar.")


def bring_to_front() -> None:
    user32 = ctypes.windll.user32
    if window := user32.FindWindowW(None, TITLE):
        user32.ShowWindow(window, 9)
        user32.SetForegroundWindow(window)


def main() -> None:
    if not asha_wsl.is_admin():
        # Hace falta para prestar la tarjeta Bluetooth: Windows pide permiso cada vez que se abre.
        arguments = subprocess.list2cmdline([str(HERE / "asha_app.py")])
        result = ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, arguments, str(HERE), 1)
        if result <= 32:
            root = tkinter.Tk()
            root.withdraw()
            messagebox.showwarning(TITLE, "Sin permiso de administrador no se puede usar el Bluetooth para el audífono.")
        return
    mutex = ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\asha-bridge-app")
    if ctypes.windll.kernel32.GetLastError() == 183:  # ya está abierta
        bring_to_front()
        return
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("asha-bridge.app")
    import asha_output

    app = App(asha_output)
    app.iconbitmap(str(HERE / "audifono.ico"))
    app.mainloop()
    ctypes.windll.kernel32.CloseHandle(mutex)


if __name__ == "__main__":
    main()
