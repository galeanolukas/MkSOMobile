"""Funciones puras para el flujo de descubrimiento guiado.

Todos los parsers operan sobre texto (salida de lsusb/adb/fastboot/
getprop) para que sean testeables sin hardware.
"""
import re

SOC_MEDIATEK = 'mediatek'
SOC_QUALCOMM = 'qualcomm'
SOC_SAMSUNG = 'samsung'
SOC_UNISOC = 'unisoc'
SOC_UNKNOWN = 'unknown'

_MEDIATEK_RE = re.compile(r'mt\d|mediatek|helio|dimensity', re.I)
_QUALCOMM_RE = re.compile(r'qcom|qualcomm|msm|sdm|sm\d|apq|kona|lito|bengal', re.I)
_SAMSUNG_RE = re.compile(r'exynos|universal', re.I)
_UNISOC_RE = re.compile(r'unisoc|spreadtrum|ums\d|sc\d', re.I)


def detect_soc_platform(props: dict) -> str:
    """Deduce el fabricante del SoC a partir de propiedades/getvar.

    Recibe un dict con claves como ro.board.platform, ro.hardware,
    ro.mediatek.platform, product, platform... Devuelve 'mediatek',
    'qualcomm', 'samsung', 'unisoc' o 'unknown'.
    """
    blob = ' '.join(str(v) for v in props.values() if v).lower()
    if not blob:
        return SOC_UNKNOWN
    # MediaTek tiene una prop inequívoca; la comprobamos primero.
    if props.get('ro.mediatek.platform') or _MEDIATEK_RE.search(blob):
        return SOC_MEDIATEK
    if _QUALCOMM_RE.search(blob):
        return SOC_QUALCOMM
    if _SAMSUNG_RE.search(blob):
        return SOC_SAMSUNG
    if _UNISOC_RE.search(blob):
        return SOC_UNISOC
    return SOC_UNKNOWN


# VID/PID conocidos de fabricantes Android para el paso 1 (lsusb).
# vid -> (fabricante, nota de modo si aplica)
ANDROID_USB_VIDS = {
    '18d1': ('Google / fastboot-adb', 'adb/fastboot'),
    '2717': ('Xiaomi', 'adb/fastboot'),
    '0e8d': ('MediaTek', 'BROM/Preloader/DA'),
    '05c6': ('Qualcomm', 'EDL/DIAG — revisar fastboot'),
    '22d9': ('OPPO', 'adb/fastboot'),
    '2a70': ('OnePlus', 'adb/fastboot'),
    '1782': ('Spreadtrum/Unisoc', 'EDL/DIAG'),
    '04e8': ('Samsung', 'Download/ODIN mode'),
    '291a': ('Motorola/Lenovo', 'adb/fastboot'),
    '2e5c': ('Huawei', 'adb/fastboot'),
    '12d1': ('Huawei', 'adb/fastboot'),
    '2b4c': ('Realme', 'adb/fastboot'),
    '0bb4': ('HTC', 'adb/fastboot'),
    '19d2': ('ZTE', 'adb/fastboot'),
    '05e0': ('Sony', 'adb/fastboot'),
    '0fce': ('Sony', 'adb/fastboot'),
    '0f1c': ('Meizu', 'adb/fastboot'),
}

_LSUSB_RE = re.compile(
    r'Bus (\d+) Device (\d+): ID ([0-9a-fA-F]{4}):([0-9a-fA-F]{4}) (.+)')


def parse_lsusb(text: str) -> list:
    """Parsea la salida de `lsusb` y devuelve los dispositivos con VID de
    fabricantes Android conocidos.

    Cada item: {bus, device, vid, pid, name, vendor_hint}.
    """
    found = []
    for line in text.splitlines():
        m = _LSUSB_RE.search(line)
        if not m:
            continue
        bus, dev, vid, pid, name = m.groups()
        vid = vid.lower()
        if vid not in ANDROID_USB_VIDS:
            continue
        vendor, hint = ANDROID_USB_VIDS[vid]
        found.append({
            'bus': bus,
            'device': dev,
            'vid': vid,
            'pid': pid.lower(),
            'name': name.strip(),
            'vendor_hint': vendor,
            'mode_hint': hint,
        })
    return found


def parse_adb_devices(text: str) -> list:
    """Parsea `adb devices`. Cada item: {serial, status}
    status: device | unauthorized | offline | recovery | sideload"""
    out = []
    lines = text.splitlines()
    for line in lines[1:] if lines and 'List of devices' in lines[0] else lines:
        parts = line.split()
        if len(parts) >= 2 and parts[0] != '*':
            out.append({'serial': parts[0], 'status': parts[1]})
    return out


def parse_fastboot_devices(text: str) -> list:
    """Parsea `fastboot devices`. Cada item: {serial, status}."""
    out = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            out.append({'serial': parts[0], 'status': parts[1]})
    return out


def parse_getprop(text: str) -> dict:
    """Parsea la salida de `adb shell getprop` (formato [clave]: [valor])."""
    props = {}
    for m in re.finditer(r'\[([^\]]+)\]:\s*\[([^\]]*)\]', text):
        props[m.group(1)] = m.group(2)
    return props


def parse_getvar(text: str) -> dict:
    """Parsea `fastboot getvar all` (formato 'clave: valor', va a stderr)."""
    props = {}
    for line in text.splitlines():
        line = line.strip()
        m = re.match(r'\(bootloader\)\s*(.+)', line)
        if m:
            line = m.group(1).strip()
        if ': ' in line:
            key, value = line.split(': ', 1)
            if re.fullmatch(r'[A-Za-z0-9_\-]+', key):
                props[key] = value.strip()
    return props
