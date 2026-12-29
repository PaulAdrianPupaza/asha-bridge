# asha-bridge

Lleva el sonido de Windows a un audífono Bluetooth con ASHA, sin móvil ni adaptador. [English](README.md)

ASHA es el protocolo de audífonos de Android. Windows no lo tiene ni da acceso a los canales de Bluetooth LE que
necesita. Este programa presta la tarjeta Bluetooth del PC a un Ubuntu pequeño y aparte (WSL 2), que maneja el audífono.

```
Windows -> captura WASAPI -> mono 16 kHz -> G.722 -> Ubuntu (WSL 2) -> ASHA -> audífono
```

> **Experimental.** No es un producto sanitario ni tiene relación con ningún fabricante de audífonos. Úsalo bajo tu
> responsabilidad y haz la primera prueba con el audífono **fuera de la oreja**.

## Para quién es

Quieres oír el PC con Windows en tu audífono, y además:

- el audífono es compatible con **ASHA**, el protocolo con el que recibe sonido de los móviles Android, y
- Windows no puede conectarse a él. Windows 11 admite audífonos con **LE Audio**, pero
  [no los que usan ASHA](https://support.microsoft.com/accessibility/windows/using-hearing-devices-with-your-windows-11-pc).

Se oye todo lo que suene en el PC: vídeos, música, llamadas, lectores de pantalla. En las llamadas hablas por el
micrófono del PC.

Si tu audífono y tu PC tienen LE Audio, usa directamente Windows: no necesitas este programa.

## Equipos

| | Estado |
|---|---|
| Intel AX201 interna, USB `8087:0026` | Probada por el autor con un audífono ASHA |
| Otras tarjetas USB Intel, Realtek, Broadcom o Qualcomm | Sin probar. Se instala su firmware de Linux |
| Tarjetas MediaTek | No funcionan: el núcleo de WSL no trae su soporte |
| Tarjetas conectadas por PCIe | No funcionan: a WSL solo se le pueden prestar dispositivos USB |

## Instalación

Hacen falta Windows 11, unos 3 GB libres y [Python 3.12 o 3.13](https://www.python.org/downloads/windows/).

1. Descarga este repositorio y abre PowerShell en su carpeta.
2. Crea el entorno y un acceso directo en el escritorio:

   ```powershell
   powershell -ExecutionPolicy Bypass -File instalar.ps1
   ```

3. Abre **asha-bridge**, acepta el permiso de administrador y pulsa **Preparar**. Instala usbipd-win, si falta, y un
   Ubuntu aparte llamado `asha-bridge`. Si ya usas WSL, tu Linux no se toca.

Conviene tener un altavoz virtual, como [VB-CABLE](https://vb-audio.com/Cable/). Sin él, el sonido saldrá también
por los altavoces normales. Se elige en la ventana, en «Sonido que se envía».

## La aplicación

Apaga el Bluetooth del móvil, reinicia el audífono y pulsa **Conectar**; la primera vez también se empareja. Cambia
sola la salida de sonido de Windows y, al desconectar o cerrar la ventana, la deja como estaba y devuelve el
Bluetooth. El registro está en `%LOCALAPPDATA%\asha-bridge\app.log`. Desconecta antes de apagar el PC; si se apaga
conectado, abre la aplicación al volver y lo arregla.

## Cómo funciona

1. **Captura.** Windows reproduce en un altavoz virtual. El programa graba esa salida, la mezcla a 16 kHz mono y la
   manda a Ubuntu por una tubería.
2. **Presta la tarjeta.** [usbipd-win](https://github.com/dorssel/usbipd-win) pasa la tarjeta Bluetooth del PC, que
   suele ser un dispositivo USB interno, de Windows a WSL 2.
3. **La maneja desde Linux.** [Bumble](https://github.com/google/bumble), un Bluetooth escrito en Python, se empareja
   con el audífono y abre el canal LE que Windows no ofrece a los programas.
4. **Envía.** El sonido se comprime con G.722 y sale un paquete cada 20 ms, como pide ASHA.
5. **Se recupera.** Si se corta, reconecta. Si la radio se atasca, reinicia el sonido sin desconectar.

## Otros usos

El programa solo habla con dispositivos ASHA. No aporta nada a unos auriculares Bluetooth normales, que Windows ya
admite. Algunas partes pueden servir a otros proyectos:

- **Desarrollar con Bluetooth sin comprar un adaptador.** `asha_wsl.py` presta la tarjeta interna a Linux y la devuelve,
  también tras un cierre brusco o un reposo. Desde ahí, Bumble llega a lo que Windows oculta, como HCI o los canales
  L2CAP de LE.
- **Un emisor ASHA de base.** `asha_link.py` funciona en Linux y no depende de Windows.
- **Llevar el sonido del PC a un proceso de Linux.** `asha_audio.py` captura cualquier salida de Windows en PCM.

Son ideas, no funciones probadas.

## Modos por consola

Hay dos modos:

- **WSL** (`asha_wsl.py`): sin comprar nada. Presta la tarjeta Bluetooth del PC a Ubuntu.
- **Adaptador USB** (`asha_bridge.py`): usa un adaptador aparte y Windows conserva su Bluetooth.

Windows ve una salida de audio normal. El programa recoge lo que suena por ella y lo envía al
audífono con ASHA, el protocolo de Android.
No usa LE Audio: tarjetas como la Intel AX201 no tienen los canales isócronos (CIS) que necesita.

## Estado

- Modo WSL probado con una Intel AX201 y un audífono ASHA: encontrar, emparejar, tono y puente.
- Con un audífono ASHA **simulado**: reconexión, formato de tramas, G.722, volumen y cortes.
- **Sin probar** con un adaptador USB real.
- Un solo audífono, en mono. Sin micrófono (ASHA no lo tiene). Habrá algo de retardo.

## Seguridad

- El volumen arranca en -30 dB y no pasa de -6 dB. Haz la primera prueba con el audífono
  **fuera de la oreja**.
- Es experimental. No escribe firmware ni ajustes en el audífono, pero sí se empareja con él.

## Modo WSL (sin adaptador)

Windows captura el sonido y Ubuntu maneja la tarjeta. **Mientras funciona, Windows no tiene
Bluetooth**: se desconectan mandos, ratones y auriculares. El Wi-Fi no cambia.

```powershell
.venv\Scripts\python asha_wsl.py preparar   # una sola vez
.venv\Scripts\python asha_wsl.py buscar
.venv\Scripts\python asha_wsl.py tono
.venv\Scripts\python asha_wsl.py puente --salida "Virtual Speakers"
```

Cada orden pide permiso de administrador y sigue en otra ventana. `preparar` hace lo mismo que el
botón de la ventana y se puede repetir. Si el PC tiene varias tarjetas Bluetooth, añade
`--tarjeta 8087:0026` con el identificador de la que quieras; se recuerda para la próxima vez.

Para que Windows suelte la tarjeta se paran sus servicios Bluetooth y se desactiva la parte
Bluetooth de Intel Smart Sound (no la de los altavoces). Al salir se vuelve a activar todo.

Para salir usa **Ctrl+C**, no la X: así se devuelve la tarjeta. Si te quedas sin Bluetooth:

```powershell
.venv\Scripts\python asha_wsl.py devolver
```

Para desinstalarlo:

```powershell
wsl --unregister asha-bridge             # borra ese Ubuntu y las claves de emparejamiento
winget uninstall dorssel.usbipd-win      # solo si no lo usa otro programa
```

Después borra esta carpeta, el acceso directo y `%LOCALAPPDATA%\asha-bridge`.

## Modo adaptador USB: qué necesitas

- Un adaptador USB Bluetooth 5 con chip Realtek **RTL8761BU**, p. ej. TP-Link UB500 con
  identificador `2357:0604`. Hay revisiones con otro chip: míralo antes de cambiar el driver.
- Python 3.12 o 3.13.
- Un altavoz virtual, como VB-CABLE o "Virtual Speakers for AudioRelay".

## Instalación

```powershell
py -3.13 -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python asha_bridge.py firmware
```

Asigna WinUSB al adaptador con [Zadig](https://zadig.akeo.ie):

1. Options > List All Devices y elige el adaptador nuevo. Comprueba el USB ID (`2357 0604`).
2. **No elijas la tarjeta interna** (las Intel empiezan por `8087`): dejarías a Windows sin Bluetooth.
3. Selecciona WinUSB y pulsa Replace Driver.

Para deshacerlo: Administrador de dispositivos > el adaptador > Desinstalar dispositivo, marcando
la eliminación del controlador, y vuelve a enchufarlo.

## Uso

Apaga el Bluetooth del móvil y reinicia el audífono antes de buscar o emparejar.

```powershell
.venv\Scripts\python asha_bridge.py comprobar --radio usb:2357:0604
.venv\Scripts\python asha_bridge.py buscar --radio usb:2357:0604
.venv\Scripts\python asha_bridge.py tono --radio usb:2357:0604
.venv\Scripts\python asha_bridge.py salidas
.venv\Scripts\python asha_bridge.py puente --radio usb:2357:0604 --salida "Virtual Speakers"
```

Con el puente en marcha, elige "Virtual Speakers" como salida de sonido en Windows. `+` y `-` con
Intro cambian el volumen y `t` envía un pitido de prueba; Ctrl+C lo para. El programa avisa de si
le llega sonido de Windows, y no deja subir el volumen mientras no llegue. Si el audífono rechaza la conexión, ejecuta `olvidar`,
reinícialo y empareja otra vez.

Si la radio se atasca, el audífono puede quedarse mudo aunque siga conectado. El programa lo detecta y
reinicia el sonido sin desconectar; el pitido de prueba también lo reinicia. Queda anotado en
`%LOCALAPPDATA%\asha-bridge\app.log` (el del uso anterior es `app.anterior.log`).

Mientras hay conexión, la aplicación evita que el PC se suspenda solo (la pantalla sí se apaga), salvo
que lleve 30 minutos sin sonar nada. Si aun así se suspende, por ejemplo al cerrar la tapa, reconecta al
despertar.

## Pruebas

```powershell
.venv\Scripts\pip install -r requirements-dev.txt
.venv\Scripts\python -m pytest
```

Usan un audífono simulado y no tocan la tarjeta. En [CONTRIBUTING.md](CONTRIBUTING.md) están el mapa de archivos y lo
aprendido con hardware real.

## Licencia

[MIT](LICENSE)
