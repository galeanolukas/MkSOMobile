"""Generación de un paquete device-<codename> estilo postmarketOS.

A partir del análisis de boot.img (offsets, cmdline, pagesize), las
props del dispositivo y la GPT recopilada, emite pmos/device-<codename>/
con deviceinfo + APKBUILD + NOTAS.md: el esqueleto que pmbootstrap
necesita para portar un SO (postmarketOS) al dispositivo.
"""
import json
from datetime import datetime, timezone
from pathlib import Path

_ABIS = (('arm64-v8a', 'aarch64'), ('armeabi', 'armhf'),
         ('x86_64', 'x86_64'), ('x86', 'x86'))


def _arch_from_props(props: dict) -> str:
    abilist = next(
        (v for k, v in props.items() if k.endswith('cpu.abilist')), '')
    for abi, arch in _ABIS:
        if abi in abilist:
            return arch
    return 'aarch64'


def _year_from_props(props: dict) -> str:
    utc = next((v for k, v in props.items()
                if k.endswith('build.date.utc')), '')
    if utc.isdigit():
        return str(datetime.fromtimestamp(int(utc), tz=timezone.utc).year)
    return ''


def _screen_size(workdir: Path) -> tuple:
    """(width, height) desde probes.json (modos del framebuffer fb0)."""
    import re
    probes = workdir / 'probes.json'
    try:
        data = json.loads(probes.read_text())
        modes = data['probes']['display']['output']
        m = re.search(r'(\d{3,4})x(\d{3,4})', modes)
        if m:
            return m.group(1), m.group(2)
    except Exception:
        pass
    return '', ''


def _boot_part_sector(partitions: list) -> str:
    """Sector de inicio de la partición boot (si la GPT está en bytes)."""
    for part in partitions:
        if part.get('name') == 'boot':
            start = part.get('start')
            if isinstance(start, str) and start.startswith('0x'):
                start = int(start, 16)
            if isinstance(start, int):
                return hex(start // 512) if start % 512 == 0 else ''
    return ''


def write_pmos_package(workdir: Path, device, ctx) -> Path:
    """Escribe pmos/device-<codename>/ dentro del workdir del paquete."""
    codename = device.codename or device.model or 'unknown'
    analysis = ctx.get('offsets') or {}
    props = {}
    try:
        from .image_builder import read_ramdisk_props
        props = read_ramdisk_props(ctx['boot_image']) \
            if ctx.get('boot_image') else {}
    except Exception:
        pass

    name = ' '.join(filter(None, [props.get('ro.product.brand',
                                            device.model or ''),
                                  f'({codename})'])).strip() or codename
    manufacturer = props.get('ro.product.manufacturer', '')
    arch = _arch_from_props(props)
    year = _year_from_props(props)
    is_ab = bool(device.extra.get('current_slot'))
    boot_sector = _boot_part_sector(ctx.get('partitions') or [])

    deviceinfo = {
        'deviceinfo_format_version': '0',
        'deviceinfo_name': name,
        'deviceinfo_manufacturer': manufacturer,
        'deviceinfo_codename': codename,
        'deviceinfo_year': year,
        'deviceinfo_arch': arch,
        'deviceinfo_keyboard': 'false',
        'deviceinfo_external_storage': 'true',
        'deviceinfo_flash_method': 'fastboot',
        'deviceinfo_kernel_cmdline':
            ' '.join(filter(None, [analysis.get('cmdline', ''),
                                   analysis.get('extra_cmdline', '')])),
        'deviceinfo_generate_bootimg': 'true',
        'deviceinfo_bootimg_header_version':
            str(analysis.get('header_version', '0')),
        'deviceinfo_flash_pagesize': str(analysis.get('page_size', '')),
        'deviceinfo_uboot_boardname': '',
        'deviceinfo_dev_touchscreen': '',
    }
    for key, value in (analysis.get('offsets') or {}).items():
        deviceinfo[key] = str(value)
    if boot_sector:
        deviceinfo['deviceinfo_boot_part_start'] = boot_sector
    if is_ab:
        deviceinfo['deviceinfo_is_ab'] = 'true'
    width, height = _screen_size(workdir)
    if width:
        deviceinfo['deviceinfo_screen_width'] = width
        deviceinfo['deviceinfo_screen_height'] = height

    pkg_dir = workdir / 'pmos' / f'device-{codename}'
    pkg_dir.mkdir(parents=True, exist_ok=True)
    lines = [f'{k}="{v}"' for k, v in deviceinfo.items() if v != '']
    (pkg_dir / 'deviceinfo').write_text('\n'.join(lines) + '\n')

    (pkg_dir / 'APKBUILD').write_text(
        f'# Reference: <https://postmarketos.org/devicepkg>\n'
        f'maintainer=""\n'
        f'pkgname=device-{codename}\n'
        f'pkgdesc="{name}"\n'
        f'pkgver=0.1\n'
        f'pkgrel=0\n'
        f'url="https://postmarketos.org"\n'
        f'license="MIT"\n'
        f'arch="{arch}"\n'
        f'options="!check !archcheck"\n'
        f'depends="postmarketos-base mkbootimg"\n'
        f'makedepends="devicepkg-dev"\n'
        f'source="deviceinfo"\n\n'
        f'build() {{\n'
        f'\tdevicepkg_build $startdir $pkgname\n'
        f'}}\n\n'
        f'package() {{\n'
        f'\tdevicepkg_package $startdir $pkgname\n'
        f'}}\n')

    notes = [
        f'# device-{codename} — notas del port',
        '',
        f'- Flash: `{"fastboot (A/B, slot activo)" if is_ab else "fastboot"}`',
        '- BROM/mtkclient disponible si es MediaTek (solo lectura por ahora)',
        '- boot_adb.img y recovery_adb.img están en este paquete para',
        '  pruebas antes de flashear nada definitivo',
        '- probes.md (si existe) describe hardware verificado en vivo:',
        '  framebuffer, input, particiones, binarios disponibles',
        '- device_tree/ contiene el esqueleto TWRP generado por twrpdtgen',
        '',
        '## Pendiente típico para un port funcional',
        '- Panel/pantalla: driver de display (DSI/panel en kernel)',
        '- Touch: driver + firmware en el initfs del port',
        '- Almacenamiento: verificar punto de montaje de userdata',
        '- Modem/audio: generalmente blobs propietarios, fuera de alcance',
    ]
    (pkg_dir / 'NOTES.md').write_text('\n'.join(notes) + '\n')
    return pkg_dir
