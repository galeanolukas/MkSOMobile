"""Flujo de descubrimiento guiado en tres pasos (solo lectura):

  1. lsusb           → verificar la conexión física (VID/PID conocidos)
  2. adb + fastboot  → determinar el modo de conexión
  3. extracción      → info del dispositivo y del SoC (por modo)

Cada función devuelve un dict JSON-serializable con 'ok' y el resultado.
No escribe nada en el dispositivo.
"""
from django.conf import settings

from ..utils import (ANDROID_USB_VIDS, detect_soc_platform,
                     parse_adb_devices, parse_fastboot_devices,
                     parse_getprop, parse_getvar, parse_lsusb)
from .runner import command_exists, run_command

MODE_ADB = 'adb'
MODE_ADB_UNAUTHORIZED = 'adb_unauthorized'
MODE_FASTBOOT = 'fastboot'
MODE_BROM = 'brom'
MODE_UNKNOWN = 'unknown'

ADB_PROP_KEYS = (
    'ro.product.model', 'ro.product.device', 'ro.product.manufacturer',
    'ro.board.platform', 'ro.hardware', 'ro.mediatek.platform',
    'ro.build.version.release', 'ro.build.fingerprint', 'ro.serialno',
)

FASTBOOT_KEYS = ('product', 'platform', 'current-slot', 'serialno',
                 'unlocked', 'hw-revision')


def step1_lsusb() -> dict:
    """Ejecuta `lsusb` y filtra VID/PID de fabricantes Android."""
    res = run_command(['lsusb'], timeout=settings.CMD_TIMEOUT_SHORT)
    if res.not_found:
        return {'ok': False, 'error': 'lsusb no está instalado',
                'devices': []}
    if not res.ok:
        return {'ok': False,
                'error': f'lsusb falló (rc={res.returncode}): '
                         f'{res.stderr.strip()[:200]}',
                'devices': []}
    devices = parse_lsusb(res.stdout)
    return {
        'ok': True,
        'found': bool(devices),
        'devices': devices,
        'message': (f'{len(devices)} dispositivo(s) Android detectado(s)'
                    if devices else
                    'No se detecta dispositivo Android por USB'),
    }


def step2_mode(usb_devices: list) -> dict:
    """Determina el modo: adb, adb_unauthorized, fastboot, brom o
    unknown. usb_devices es la salida de step1 (para la pista MediaTek).
    """
    out = {'ok': True, 'mode': MODE_UNKNOWN, 'adb': [], 'fastboot': [],
           'message': '', 'instructions': ''}

    adb_res = run_command([settings.ADB_BIN, 'devices'],
                          timeout=settings.CMD_TIMEOUT_SHORT)
    fb_res = run_command([settings.FASTBOOT_BIN, 'devices'],
                         timeout=settings.CMD_TIMEOUT_SHORT)

    adb_list = parse_adb_devices(adb_res.stdout) if adb_res.ok else []
    fb_list = parse_fastboot_devices(fb_res.stdout) if fb_res.ok else []
    out['adb'] = adb_list
    out['fastboot'] = fb_list
    if adb_res.not_found:
        out['message'] += 'adb no está instalado. '
    if fb_res.not_found:
        out['message'] += 'fastboot no está instalado. '

    active = [d for d in adb_list if d['status'] == 'device']
    unauth = [d for d in adb_list if d['status'] == 'unauthorized']
    fb = [d for d in fb_list if d['status'].startswith('fastboot')]

    if active:
        out['mode'] = MODE_ADB
        out['message'] = (f"ADB activo: {', '.join(d['serial'] for d in active)}")
    elif unauth:
        out['mode'] = MODE_ADB_UNAUTHORIZED
        out['message'] = ('ADB detectado pero no autorizado: acepta la '
                          'depuración USB en el teléfono')
    elif fb:
        out['mode'] = MODE_FASTBOOT
        out['message'] = (f"Fastboot activo: "
                          f"{', '.join(d['serial'] for d in fb)}")
    else:
        has_mtk = any(d['vid'] == '0e8d' for d in usb_devices)
        if has_mtk:
            out['mode'] = MODE_BROM
            out['message'] = 'Dispositivo MediaTek detectado sin adb/fastboot'
            out['instructions'] = (
                'Para BROM/Preloader: apaga el móvil, mantén Vol+ y Vol- '
                'pulsados y conecta el USB (suelta al detectar).')
        else:
            out['mode'] = MODE_UNKNOWN
            out['message'] = 'Sin respuesta por adb ni fastboot'
            out['instructions'] = (
                'Modos de entrada: fastboot = Vol- + Power · '
                'BROM (MediaTek) = apagado + Vol+/Vol- + USB · '
                'adb = depuración USB activada en ajustes.')
    return out


def step3_info(mode: str, serial: str = '') -> dict:
    """Extrae la información del dispositivo y del SoC según el modo.

    Reutiliza los comandos ya usados en detection/collector (getprop,
    getvar, mtk printgpt) — todo lectura.
    """
    if mode == MODE_ADB:
        props = {}
        for key in ADB_PROP_KEYS:
            res = run_command(
                [settings.ADB_BIN] + (['-s', serial] if serial else []) +
                ['shell', 'getprop', key],
                timeout=settings.CMD_TIMEOUT_SHORT)
            if res.ok:
                props[key] = res.stdout.strip()
        if not props:
            return {'ok': False, 'error': 'adb shell getprop sin respuesta',
                    'props': {}}
        return {
            'ok': True, 'mode': mode, 'props': props,
            'soc_platform': detect_soc_platform(props),
            'message': f'{len(props)} propiedades leídas por adb',
        }

    if mode == MODE_FASTBOOT:
        res = run_command(
            [settings.FASTBOOT_BIN] + (['-s', serial] if serial else []) +
            ['getvar', 'all'],
            timeout=settings.CMD_TIMEOUT_LONG)
        props = parse_getvar(res.output) if res.ok else {}
        if not props:
            return {'ok': False,
                    'error': (res.stderr or res.stdout or 'getvar vacío')
                             [:300],
                    'props': {}}
        keep = {k: v for k, v in props.items() if k in FASTBOOT_KEYS}
        return {
            'ok': True, 'mode': mode, 'props': keep,
            'soc_platform': detect_soc_platform(props),
            'message': f'{len(props)} variables getvar leídas por fastboot',
        }

    if mode == MODE_BROM:
        mtk = settings.MTK_BIN
        if not command_exists(mtk):
            return {'ok': False,
                    'error': 'mtkclient no está instalado (tools/mtk)'}
        res = run_command([mtk, 'printgpt'],
                          timeout=settings.CMD_TIMEOUT_LONG)
        text = res.output
        from .gpt import parse_gpt_output
        partitions = parse_gpt_output(text)
        chip = _extract_mtk_chip(text)
        return {
            'ok': res.ok or bool(partitions),
            'mode': mode,
            'props': {'chip': chip} if chip else {},
            'partitions_found': len(partitions),
            'soc_platform': 'mediatek' if partitions or chip else 'unknown',
            'message': (f'Chip: {chip} — {len(partitions)} particiones'
                        if chip else f'{len(partitions)} particiones'),
        }

    return {'ok': False, 'error': f"modo '{mode}' sin extracción definida",
            'props': {}}


def _extract_mtk_chip(text: str) -> str:
    """Extrae el nombre del chip MediaTek de la salida de mtkclient."""
    import re
    for pattern in (r'HW_CODE.*?(0x[0-9a-fA-F]+|MT\d+)',
                    r'(MT\d{4,5}[A-Za-z]*)',
                    r'Chip:\s*(\S+)'):
        m = re.search(pattern, text)
        if m:
            return m.group(1)
    return ''
