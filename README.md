# asha-bridge

Stream Windows audio to an ASHA Bluetooth hearing aid, with no phone and no extra adapter.

[Léeme en español](README.es.md)

ASHA is the hearing aid protocol used by Android. Windows does not implement it, and it does not give programs
access to the Bluetooth LE channels ASHA needs. This program lends your PC's Bluetooth radio to a small, separate
Ubuntu running in WSL 2, and drives the hearing aid from there.

```
Windows audio -> WASAPI capture -> 16 kHz mono -> G.722 -> Ubuntu (WSL 2) -> ASHA -> hearing aid
```

> **Experimental.** This is not a medical device. It is not affiliated with, or endorsed by, any hearing aid
> manufacturer. Use it at your own risk, and do the first test with the hearing aid **out of your ear**.

## Who it is for

You want to hear your Windows PC in your hearing aid, and:

- the hearing aid supports **ASHA**, the protocol it uses to stream from Android phones, and
- Windows cannot connect to it directly. Windows 11 supports hearing aids that use **LE Audio**, but
  [not ASHA ones](https://support.microsoft.com/accessibility/windows/using-hearing-devices-with-your-windows-11-pc).

It plays whatever the PC plays: videos, music, calls, screen readers. In calls, you speak through the PC's microphone.

If your hearing aid and your PC both support LE Audio, use Windows itself. You do not need this program.

## What to expect

- **Windows has no Bluetooth while it is connected.** Mice, controllers and headphones using it will disconnect.
  Wi-Fi keeps working. Everything is given back when you disconnect.
- One hearing aid, in mono. Pairs are not supported.
- No microphone: ASHA does not carry one.
- The volume starts at -30 dB and never goes above -6 dB.
- The interface and the log are in Spanish.

## Hardware

| | Status |
|---|---|
| Intel AX201, internal, USB `8087:0026` | Tested by the author with one ASHA hearing aid |
| Other Intel, Realtek, Broadcom or Qualcomm USB radios | Untested. Their Linux firmware is installed |
| MediaTek radios | Do not work: the WSL kernel is built without support for them |
| Radios connected by PCIe | Do not work: only USB devices can be lent to WSL |

If you try another radio or hearing aid, please open an issue and say how it went. Remove Bluetooth addresses from
any log you post.

## Install

You need Windows 11, about 3 GB of free disk space, and [Python 3.12 or 3.13](https://www.python.org/downloads/windows/).

1. Download this repository and open PowerShell in its folder.
2. Create the environment and a desktop shortcut:

   ```powershell
   powershell -ExecutionPolicy Bypass -File instalar.ps1
   ```

3. Open the **asha-bridge** shortcut, accept the administrator prompt and press **Preparar** (set up). This installs
   [usbipd-win](https://github.com/dorssel/usbipd-win) if it is missing, and a separate Ubuntu named `asha-bridge`.
   Any Linux you already use in WSL is left alone.

A virtual speaker is recommended, for example [VB-CABLE](https://vb-audio.com/Cable/). Without one, the sound also
comes out of your normal speakers.

## Use

1. Turn off Bluetooth on your phone, then restart the hearing aid.
2. Press **Conectar** (connect). The first time, it also pairs.
3. Play something and adjust the volume.

Press **Desconectar** (disconnect) or close the window to give the radio back to Windows. If Windows is ever left
without Bluetooth, open the program and press **Recuperar Bluetooth**.

## How it works

1. **Capture.** Windows plays to a virtual speaker. The program records that output, mixes it to 16 kHz mono and sends
   it to Ubuntu through a pipe.
2. **Lend the radio.** [usbipd-win](https://github.com/dorssel/usbipd-win) passes the PC's Bluetooth radio, which is
   usually an internal USB device, from Windows to WSL 2.
3. **Drive it from Linux.** [Bumble](https://github.com/google/bumble), a Bluetooth stack written in Python, pairs with
   the hearing aid and opens the LE channel that Windows does not offer to programs.
4. **Stream.** The sound is compressed with G.722 and one packet is sent every 20 ms, as ASHA requires.
5. **Recover.** If the link drops, it reconnects. If the radio stalls, it restarts the sound without disconnecting.

## Other uses

The program itself only talks to ASHA devices. It does nothing for ordinary Bluetooth headphones, which Windows
already supports. Some parts may help other projects:

- **Bluetooth development without a USB dongle.** `asha_wsl.py` lends the internal radio to Linux and gives it back
  safely, also after a crash or sleep. From there, Bumble can reach things Windows hides, such as raw HCI and LE L2CAP
  channels.
- **An ASHA sender to build on.** `asha_link.py` runs on Linux and does not depend on Windows.
- **PC audio to a Linux process.** `asha_audio.py` captures any Windows output and streams it as PCM.

These uses are ideas, not tested features.

## How it gives the radio back

To make Windows release the radio, the program stops the Windows Bluetooth services. On PCs with Intel Smart Sound
it also disables the part of it that handles Bluetooth audio, not the one for your speakers. Both are restored on
exit, also after an error.

## Uninstall

```powershell
wsl --unregister asha-bridge             # deletes that Ubuntu and the pairing keys
winget uninstall dorssel.usbipd-win      # only if nothing else uses it
```

Then delete this folder, the shortcut and `%LOCALAPPDATA%\asha-bridge`.

## Tests

See [CONTRIBUTING.md](CONTRIBUTING.md) (in Spanish) for the file map and what was learned with real hardware.

```powershell
.venv\Scripts\pip install -r requirements-dev.txt
.venv\Scripts\python -m pytest
```

They run against a simulated hearing aid and never touch your radio.

## License

[MIT](LICENSE)
