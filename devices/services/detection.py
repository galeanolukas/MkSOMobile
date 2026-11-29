"""Detección de dispositivos conectados por USB (ADB / Fastboot / BROM)."""
import re
from dataclasses import dataclass, field
from pathlib import Path

from django.conf import settings

from .runner import run_command

STATE_ADB = 'adb'
STATE_FASTBOOT = 'fastboot'
STATE_BROM = 'brom'

PLATFORM_MEDIATEK = 'mediatek'
PLATFORM_QUALCOMM = 'qualcomm'
PLATFORM_UNKNOWN = 'unknown'

_MTK_HINTS = ('mt6', 'mt8', 'heliog', 'dimensity', 'mediatek', 'mt67', 'mt68')
_QCOM_HINTS = ('qcom', 'qualcomm', 'sd', 'sm', 'msm', 'sdm', 'apq', 'lahaina', 'taro')


@dataclass
class DetectedDevice:
    serial: str
    state: str
    platform: str = PLATFORM_UNKNOWN
    model: str = ''
    codename: str = ''
    extra: dict = field(default_factory=dict)
    notes: list = field(default_factory=list)


def guess_platform(*hints: str) -> str:
    """Deduce la plataforma a partir de strings (product, platform, model...)."""
    blob = ' '.join(h for h in hints if h).lower()
    if not blob:
        return PLATFORM_UNKNOWN
    for hint in _MTK_HINTS:
        if hint in blob:
            return PLATFORM_MEDIATEK
    for hint in _QCOM_HINTS:
        if hint in blob:
            return PLATFORM_QUALCOMM
    return PLATFORM_UNKNOWN


def _adb_prop(serial: str, prop: str, timeout: int = None) -> str:
    res = run_command(
        [settings.ADB_BIN, '-s', serial, 'shell', 'getprop', prop],
        timeout=timeout or settings.CMD_TIMEOUT_SHORT,
    )
    return res.stdout.strip() if res.ok else ''


def _fastboot_getvar(serial: str, var: str, timeout: int = None) -> str:
    res = run_command(
        [settings.FASTBOOT_BIN, '-s', serial, 'getvar', var],
        timeout=timeout or settings.CMD_TIMEOUT_SHORT,
    )
    # fastboot imprime "product: merlinx" en stderr
    m = re.search(rf'{re.escape(var)}\s*:\s*(.+)', res.output)
    return m.group(1).strip() if m else ''


def detect_adb_devices() -> list:
    res = run_command(
        [settings.ADB_BIN, 'devices'], timeout=settings.CMD_TIMEOUT_SHORT
    )
    devices = []
    if res.not_found:
        return devices
    for line in res.stdout.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == 'device':
            serial = parts[0]
            model = _adb_prop(serial, 'ro.product.model')
            product = _adb_prop(serial, 'ro.product.device')
            platform_prop = _adb_prop(serial, 'ro.board.platform')
            fingerprint = _adb_prop(serial, 'ro.build.fingerprint')
            android = _adb_prop(serial, 'ro.build.version.release')
            platform = guess_platform(platform_prop, product, model)
            devices.append(DetectedDevice(
                serial=serial,
                state=STATE_ADB,
                platform=platform,
                model=model,
                codename=product,
                extra={
                    'board_platform': platform_prop,
                    'fingerprint': fingerprint,
                    'android_version': android,
                },
            ))
    return devices


def detect_fastboot_devices() -> list:
    res = run_command(
        [settings.FASTBOOT_BIN, 'devices'], timeout=settings.CMD_TIMEOUT_SHORT
    )
    devices = []
    if res.not_found:
        return devices
    for line in res.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1].startswith('fastboot'):
            serial = parts[0]
            product = _fastboot_getvar(serial, 'product')
            platform_var = _fastboot_getvar(serial, 'platform')
            hw = _fastboot_getvar(serial, 'hw-revision')
            unlocked = _fastboot_getvar(serial, 'unlocked')
            slot = _fastboot_getvar(serial, 'current-slot')
            platform = guess_platform(platform_var, product)
            devices.append(DetectedDevice(
                serial=serial,
                state=STATE_FASTBOOT,
                platform=platform,
                model=product,
                codename=product,
                extra={
                    'fastboot_platform': platform_var,
                    'hw_revision': hw,
                    'unlocked': unlocked,
                    'current_slot': slot,
                },
            ))
    return devices


# VID de MediaTek y PIDs habituales de BROM / Preloader / DA.
_MTK_VID = '0e8d'
_MTK_PIDS = {
    '0003': 'BROM',
    '2000': 'Preloader', '2001': 'Preloader', '2002': 'Preloader',
    '201c': 'Preloader', '20ff': 'Preloader',
    '6000': 'DA', '6001': 'DA',
}


def _sysfs_attr(path: Path, attr: str) -> str:
    try:
        return (path / attr).read_text().strip()
    except OSError:
        return ''


def detect_brom_devices() -> list:
    """Detecta dispositivos MediaTek en BROM/Preloader mirando el bus USB.

    No usa mtkclient: `mtk <cmd>` se bloquea esperando al dispositivo, así
    que aquí solo se inspecciona sysfs (/sys/bus/usb/devices).
    """
    devices = []
    sysdir = Path('/sys/bus/usb/devices')
    if not sysdir.exists():
        return devices
    for dev in sorted(sysdir.iterdir()):
        if _sysfs_attr(dev, 'idVendor') != _MTK_VID:
            continue
        pid = _sysfs_attr(dev, 'idProduct').lower()
        if pid not in _MTK_PIDS:
            continue
        serial = _sysfs_attr(dev, 'serial') or f'{_MTK_VID}:{pid}@{dev.name}'
        product = _sysfs_attr(dev, 'product')
        devices.append(DetectedDevice(
            serial=serial,
            state=STATE_BROM,
            platform=PLATFORM_MEDIATEK,
            model=product,
            extra={
                'usb_vid': _MTK_VID,
                'usb_pid': pid,
                'usb_mode': _MTK_PIDS[pid],
                'usb_path': dev.name,
            },
        ))
    return devices


def mtk_brom_present() -> bool:
    """True si hay algún dispositivo MediaTek en BROM/Preloader en el bus USB."""
    return bool(detect_brom_devices())


def scan_devices() -> list:
    """Escanea todas las fuentes y devuelve la lista de DetectedDevice.

    Un mismo serial puede aparecer en un único modo; se prioriza
    BROM > fastboot > adb si hubiera colisión.
    """
    found = {}
    for detector in (detect_brom_devices, detect_fastboot_devices, detect_adb_devices):
        try:
            for dev in detector():
                found.setdefault(dev.serial, dev)
        except Exception:
            continue
    return list(found.values())
