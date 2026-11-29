#!/usr/bin/env bash
# setup.sh - Prepara el entorno de MTK Device Kit (Ubuntu 22.04+, Python 3.10+)
set -euo pipefail

cd "$(dirname "$0")"

echo "==> Creando entorno virtual (.venv)"
python3 -m venv .venv
source .venv/bin/activate

echo "==> Instalando dependencias Python"
pip install --upgrade pip
pip install -r requirements.txt

# mtkclient (opcional, necesario para dispositivos MediaTek en modo BROM).
if command -v mtk &>/dev/null; then
    echo "==> mtkclient ya está disponible en PATH"
elif [ -n "${MTKCLIENT_DIR:-}" ] && [ -d "${MTKCLIENT_DIR}" ]; then
    echo "==> Instalando mtkclient desde ${MTKCLIENT_DIR}"
    pip install -e "${MTKCLIENT_DIR}"
elif [ -d ./mtkclient ]; then
    echo "==> Instalando mtkclient desde ./mtkclient"
    pip install -e ./mtkclient
else
    echo "==> mtkclient no encontrado. Para soporte MediaTek:"
    echo "      git clone https://github.com/bkerler/mtkclient.git"
    echo "      MTKCLIENT_DIR=./mtkclient ./setup.sh"
fi

echo "==> Comprobando herramientas del sistema"
for bin in adb fastboot; do
    if ! command -v "$bin" &>/dev/null; then
        echo "    AVISO: '$bin' no está instalado (sudo apt install android-tools-adb android-tools-fastboot)"
    else
        echo "    $bin: $(command -v $bin)"
    fi
done

echo "==> Creando directorio de trabajo"
mkdir -p workdir/packages

echo "==> Migraciones de base de datos"
python manage.py migrate

# Avisos para uso con hardware real
if [ -d ./mtkclient ]; then
    if ! ls /etc/udev/rules.d/ | grep -q "mtk"; then
        echo ""
        echo "NOTA (BROM/Preloader): instala las reglas udev de mtkclient:"
        echo "  sudo cp mtkclient/Setup/Linux/*.rules /etc/udev/rules.d/"
        echo "  sudo udevadm control --reload-rules && sudo udevadm trigger"
    fi
    if systemctl is-active --quiet ModemManager 2>/dev/null; then
        echo "NOTA: ModemManager está activo y puede interferir con BROM:"
        echo "  sudo systemctl stop ModemManager"
    fi
fi

echo ""
echo "Listo. Para arrancar:"
echo "  source .venv/bin/activate"
echo "  python manage.py runserver"
