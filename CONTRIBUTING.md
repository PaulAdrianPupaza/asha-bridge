# Para colaborar en asha-bridge

Lleva el sonido de Windows a un audífono Bluetooth con ASHA (el protocolo de Android), sin móvil ni adaptador:
Windows captura el audio, presta su tarjeta Bluetooth a una distribución propia de WSL2 con usbipd-win, y Ubuntu maneja la
radio con Bumble. Hace falta porque Windows no da acceso a los canales L2CAP CoC de LE que usa ASHA.

## Mapa

| Archivo | Dónde corre | Qué hace |
|---|---|---|
| `asha_app.py` | Windows | Ventana (customtkinter), pide administrador, una sola instancia |
| `asha_session.py` | Windows | Ajustes, conectar/parar, evitar la suspensión, recuperar tras un reposo |
| `asha_wsl.py` | Windows | Consola; prepara el equipo; presta y devuelve la tarjeta; lanza el puente en Ubuntu |
| `asha_radio.py` | Windows | Qué tarjetas Bluetooth hay (usbipd + registro) y cuál se usa |
| `asha_config.py` | ambos | Carpeta de datos y elecciones del usuario (`choices.json`) |
| `preparar.sh` | Ubuntu | Instala firmware y Python en la distribución `asha-bridge`; se puede repetir |
| `arrancar.sh` | Ubuntu | Carga los controladores y enseña el firmware al núcleo antes de recibir la tarjeta |
| `asha_output.py` | Windows | Cambia la salida de sonido predeterminada (IPolicyConfig, sin documentar) |
| `asha_audio.py` | ambos | Captura WASAPI, mezcla a 16 kHz mono, G.722, mensajes por la tubería |
| `asha_bridge.py` | Ubuntu (o Windows con adaptador USB) | Consola del puente; eventos JSON con `--eventos` |
| `asha_link.py` | ídem | Buscar, emparejar, conectar y enviar tramas ASHA |

La captura viaja por la entrada estándar de `wsl.exe`; los eventos vuelven por la salida, uno por línea en JSON.

## Pruebas

```powershell
.venv\Scripts\python -m pytest      # 1 min, en paralelo: hay esperas reales y un audífono simulado
```

En Linux las de la ventana necesitan `xvfb-run` y tk. No lanzarlas con el audífono en uso: la carga puede cortar la
conexión. `pytest.ini` usa `--capture=sys` porque con la captura normal Tk falla en Windows al abrir varias ventanas.

## Lo aprendido con hardware real (no deshacer sin volver a probarlo en un audífono)

- **Emparejar con dirección propia de tipo RANDOM.** Si Bumble reparte la pública como identidad, el audífono
  rechaza la siguiente conexión (PIN_OR_KEY_MISSING).
- **Rechazar los cambios de ritmo que pide el audífono** (20-30 ms). ASHA necesita 20 ms exactos; al aceptarlos
  la conexión se cortaba. El rechazo está en uso, pero no se ha aislado su efecto.
- **Tras un atasco de la radio el audífono puede quedarse mudo**: sigue conectado y confirma cada trama, pero no
  suena. Stop + Start por el punto de control lo despierta sin desconectar. Basta un atasco de 120 ms, aunque no se
  pierda ninguna trama: por eso se reinicia desde 100 ms (`MUTES_BEHIND`).
- **Buscar solo en PHY 1M.** Con 1M + Coded no aparecía nada en la AX201.
- **Para que Windows suelte la tarjeta Intel** hay que parar los servicios Bluetooth y desactivar además el
  dispositivo Intel Smart Sound para audio Bluetooth. No se usa `usbipd bind --force`: exige reiniciar.
- **Al suspenderse el PC**, Windows recupera la tarjeta y Ubuntu puede seguir viendo una fantasma que no responde.
  Hay que soltarla en `vhci_hcd` antes de volver a pasarla, o la nueva aparece como `hci1`.
- **No fiarse del código de salida de `wsl.exe`** tras un reposo: manda el evento `radio_gone`.
- **No enseñar el firmware al núcleo con tarjetas Intel.** Si `btintel` encuentra el archivo, intenta cargarlo, se corta
  el USB a los 10 ms y la tarjeta desaparece ("FW download error recovery failed"). Sin él usa la que deja Windows.
- **Para las demás marcas**, el núcleo de WSL no ve `/lib/firmware` de ninguna distribución ni lee `.zst`: `arrancar.sh`
  lo monta en `/mnt/wsl` y se lo indica en `firmware_class/parameters/path` (microsoft/WSL#41048). Sin probar con radio.
- **Bumble no olvida una petición de canal a medias** si se corta el enlace: hay que vaciar `le_coc_requests` antes de
  abrir otro, o no vuelve a conectar nunca ("too many concurrent connection requests").
- **Órdenes a WSL con `--exec`, no con `--`**: con `--` otro shell interpreta antes los `$` y las comillas.

## Reglas

- Siempre se devuelve la tarjeta y la salida de sonido al terminar, también si algo falla.
- El volumen empieza en -30 dB y no pasa de -6 dB. No subir ese tope: va directo al oído.
- No registrar ni publicar claves (`keys.json`, `identity.json`), direcciones Bluetooth ni HiSyncId reales.
