# Prepara la distribución propia de WSL. Lo lanza `asha_wsl.py preparar` como root, por la entrada estándar.
# Se puede repetir: lo que ya está hecho no se rehace. $1 es la marca que se deja al terminar bien.
set -eE
trap 'echo "Ha fallado: $BASH_COMMAND" >&2' ERR
export DEBIAN_FRONTEND=noninteractive
venv=/opt/asha-bridge-venv
rm -f /opt/asha-bridge-ready

# Sin systemd arranca en 0,6 s en vez de 2,7 y no se actualiza sola a media sesión.
printf '[boot]\nsystemd=false\n' > /etc/wsl.conf

# Si una instalación anterior quedó a medias, apt se niega a seguir: se termina primero.
# </dev/null: este guion llega por la entrada estándar y nadie más debe leerla.
tries=0
until dpkg --force-confdef --force-confold --configure -a </dev/null; do
  tries=$((tries + 1)); [ $tries -lt 10 ] || { echo "dpkg sigue sin poder terminar."; exit 1; }
  echo "dpkg ocupado o con errores; reintento en 10 s..."; sleep 10
done
apt-get -q -o DPkg::Lock::Timeout=300 update </dev/null
# Firmware de todas las marcas que admite el núcleo de WSL: así se puede cambiar de tarjeta sin repetir esto.
apt-get -q -o DPkg::Lock::Timeout=300 install -y --no-install-recommends python3-venv zstd \
  linux-firmware-intel-wireless linux-firmware-realtek linux-firmware-broadcom-wireless \
  linux-firmware-qualcomm-wireless </dev/null
apt-get clean

# El núcleo de WSL no lee firmware .zst: se deja una copia sin comprimir del de Bluetooth.
cd /lib/firmware
find intel/ibt-* rtl_bt qca brcm -name '*.zst' | while read -r file; do
  out="${file%.zst}"
  [ ! -e "$out" ] || continue
  if [ -L "$file" ]; then
    target="$(readlink "$file")"
    ln -sfn "${target%.zst}" "$out"
  else
    zstd -dqc < "$file" > "$out.tmp"
    mv "$out.tmp" "$out"
  fi
done
cd - >/dev/null

[ -x $venv/bin/pip ] || python3 -m venv $venv
$venv/bin/pip install -q --disable-pip-version-check -r requirements.txt </dev/null
$venv/bin/python asha_bridge.py --help >/dev/null </dev/null
echo "$1" > /opt/asha-bridge-ready
echo "Ubuntu listo."
