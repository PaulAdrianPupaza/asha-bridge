# Deja lista la distribución para recibir la tarjeta y la mantiene encendida hasta que se cierra la entrada.
# $1: marca de la preparación. $2: fabricante de la tarjeta (intel, mediatek u otra).
if [ "$(cat /opt/asha-bridge-ready 2>/dev/null)" != "$1" ]; then echo sin-preparar; exit; fi
if ! modprobe -a vhci-hcd btusb; then echo sin-modulos; exit; fi
if [ "$2" = mediatek ] && ! zcat /proc/config.gz | grep -q '^CONFIG_BT_HCIBTUSB_MTK=y'; then echo sin-mediatek; exit; fi

shared=/mnt/wsl/asha-bridge-firmware
path=/sys/module/firmware_class/parameters/path
hide_firmware() {
  [ "$(cat $path)" != $shared ] || echo > $path
  if mountpoint -q $shared; then umount $shared; fi
  [ ! -d $shared ] || rmdir $shared
}

# Puede quedar puesto de una sesión que acabara mal.
hide_firmware
# El núcleo de WSL es común a todas las distribuciones y no ve la carpeta de firmware de ninguna: se le
# enseña por /mnt/wsl, que sí ve (github.com/microsoft/WSL/issues/41048).
# Con Intel no: Windows la entrega ya lista y, si el controlador encuentra el archivo, intenta cargarlo otra
# vez, se corta el USB y la tarjeta desaparece. Visto en una AX201.
if [ "$2" != intel ]; then
  mkdir -p $shared
  mount --bind /lib/firmware $shared
  printf %s $shared > $path
fi
echo listo
cat
hide_firmware
