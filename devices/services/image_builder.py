"""Reconstrucción de boot.img con ramdisk parcheada.

No requiere mkbootimg: conserva cabecera, kernel y todas las secciones
posteriores a la ramdisk (second/dtbo/dtb) byte a byte; solo sustituye
la región de la ramdisk, actualiza ramdisk_size y recalcula el campo id
(SHA-1 al estilo mkbootimg de AOSP).

Solo imágenes v0-v2 (con direcciones de carga). Las v3+/GKI se rechazan.
"""
import hashlib
import struct
from dataclasses import dataclass

from .bootimg import BOOT_MAGIC_SIZE, parse_bootimg
from .ramdisk import (ADB_PROPS, add_file, compress_ramdisk,
                      decompress_ramdisk, extract_newc, create_newc,
                      patch_initrc, patch_props)


def _align(n: int, page: int) -> int:
    return (n + page - 1) // page * page


# Offsets dentro de la cabecera v0-v2 (tras el magic de 8 bytes).
_OFF_RAMDISK_SIZE = BOOT_MAGIC_SIZE + 2 * 4          # campo 3
_OFF_ID = BOOT_MAGIC_SIZE + 9 * 4 + 4 + 16 + 512    # tras id (sha1)


@dataclass
class BuildResult:
    output_path: str
    kernel_size: int
    ramdisk_size_new: int
    ramdisk_format: str
    props_patched: list
    extra_files: list
    header_version: int


def _mkbootimg_id(parts: list) -> bytes:
    """id = SHA-1 sobre cada parte seguida de su tamaño LE32 (AOSP mkbootimg)."""
    sha = hashlib.sha1()
    for data in parts:
        sha.update(data)
        sha.update(struct.pack('<I', len(data)))
    return sha.digest()


def split_bootimg(data: bytes, info) -> dict:
    """Divide la imagen en header_page, kernel, ramdisk y tail (resto)."""
    page = info.page_size
    kernel_off = page
    kernel_end = kernel_off + _align(info.kernel_size, page)
    ramdisk_off = kernel_end
    ramdisk_end = ramdisk_off + _align(info.ramdisk_size, page)
    return {
        'header_page': data[:page],
        'kernel': data[kernel_off:kernel_off + info.kernel_size],
        'ramdisk': data[ramdisk_off:ramdisk_off + info.ramdisk_size],
        'tail': data[ramdisk_end:],   # second/dtbo/dtb/etc, sin tocar
    }


def build_adb_bootimg(src_path, dst_path, extra_files: dict = None,
                      props: dict = None) -> BuildResult:
    """Lee src_path, parchea la ramdisk para adb-root y escribe dst_path."""
    data = open(src_path, 'rb').read()
    info = parse_bootimg(data)
    if not info.has_addresses:
        raise ValueError(
            f'boot.img header v{info.header_version} (GKI): repack de ramdisk '
            'no soportado todavía')

    parts = split_bootimg(data, info)
    cpio_raw, fmt = decompress_ramdisk(parts['ramdisk'])
    entries = extract_newc(cpio_raw)

    patched = patch_props(entries, props or ADB_PROPS)
    if patch_initrc(entries):
        patched.append('init.rc (SAR)')
    extras = []
    for name, blob in (extra_files or {}).items():
        add_file(entries, name, blob)
        extras.append(name)

    new_ramdisk = compress_ramdisk(create_newc(entries), fmt)

    header = bytearray(parts['header_page'])
    struct.pack_into('<I', header, _OFF_RAMDISK_SIZE, len(new_ramdisk))
    # id = sha1(kernel|ramdisk|second|dtb...) con tamaños intercalados.
    # El tail agrupa el resto de secciones (se hashea completo).
    image_id = _mkbootimg_id([parts['kernel'], new_ramdisk, parts['tail']])
    header[_OFF_ID:_OFF_ID + len(image_id)] = image_id

    out = (bytes(header) + parts['kernel']
           + b'\x00' * (_align(info.kernel_size, info.page_size)
                        - info.kernel_size)
           + new_ramdisk
           + b'\x00' * (_align(len(new_ramdisk), info.page_size)
                        - len(new_ramdisk))
           + parts['tail'])
    with open(dst_path, 'wb') as fh:
        fh.write(out)

    return BuildResult(
        output_path=str(dst_path),
        kernel_size=info.kernel_size,
        ramdisk_size_new=len(new_ramdisk),
        ramdisk_format=fmt,
        props_patched=patched,
        extra_files=extras,
        header_version=info.header_version,
    )


_PRODUCT_KEYS = ('device', 'manufacturer', 'brand', 'model', 'name')

_ANDROID_API = {'10': 29, '11': 30, '12': 31, '12.1': 32, '13': 33,
                '14': 34, '15': 35, '16': 36}


def _api_from_fingerprint(fingerprint: str) -> int:
    """Estima el API level a partir de 'brand/product/device:VERSION/...'."""
    try:
        version = fingerprint.split(':')[1].split('/')[0]
        return _ANDROID_API.get(version.split('.')[0], 0)
    except (IndexError, AttributeError):
        return 0


def _collect_props(entries: list) -> dict:
    """Junta todas las props 'key=value' de los *.prop de la ramdisk
    (incluye prop.default / default.prop, que no llevan la extensión)."""
    props = {}
    for entry in entries:
        basename = entry.name.rsplit('/', 1)[-1]
        if not (entry.name.endswith('.prop')
                or basename in ('prop.default', 'default.prop')):
            continue
        for line in entry.data.decode(errors='replace').splitlines():
            line = line.strip()
            if line and not line.startswith('#') and '=' in line:
                key, _, value = line.partition('=')
                props.setdefault(key.strip(), value.strip())
    return props


def read_ramdisk_props(src_path) -> dict:
    """Lee las props de los *.prop de la ramdisk de un boot.img."""
    data = open(src_path, 'rb').read()
    info = parse_bootimg(data)
    parts = split_bootimg(data, info)
    cpio_raw, _ = decompress_ramdisk(parts['ramdisk'])
    return _collect_props(extract_newc(cpio_raw))


def is_system_as_root(src_path) -> bool:
    """True si el dispositivo es system-as-root (system.img se monta como
    raíz): en ese caso el prop.default e init.rc de la ramdisk NO se
    aplican en el arranque final, así que el parcheo de props no da
    adb-root — la vía es una imagen de recovery externa o Magisk."""
    try:
        props = read_ramdisk_props(src_path)
    except Exception:
        return False
    return (props.get('ro.build.system_root_image') == 'true' or
            props.get('ro.build.ab_update') == 'true')


def _synth_propdefault(entries: list) -> bytes:
    """Sintetiza un prop.default para twrpdtgen a partir de las props que
    ya existen en la ramdisk (p. ej. system/etc/ramdisk/build.prop)."""
    props = _collect_props(entries)

    synth = {}
    for key in _PRODUCT_KEYS:
        root = f'ro.product.{key}'
        if root not in props:
            for prop, value in props.items():
                if (prop.startswith('ro.product.')
                        and prop.endswith(f'.{key}')):
                    synth[root] = value
                    break
    if 'ro.product.board' not in props:
        board = synth.get('ro.product.device') or props.get('ro.build.product')
        if board:
            synth['ro.product.board'] = board

    fingerprint = None
    if 'ro.system.build.fingerprint' not in props:
        fingerprint = next(
            (v for k, v in props.items() if k.endswith('build.fingerprint')),
            None)
        if fingerprint:
            synth['ro.system.build.fingerprint'] = fingerprint
        elif not any(k.endswith('build.description') for k in props):
            device = synth.get('ro.product.device', 'unknown')
            synth['ro.system.build.description'] = \
                f'{device}-user build (synthesized from boot.img)'

    if 'ro.product.first_api_level' not in props:
        api = _api_from_fingerprint(
            fingerprint or next(
                (v for k, v in props.items()
                 if k.endswith('build.fingerprint')), ''))
        if api:
            synth['ro.product.first_api_level'] = str(api)

    if not any(k.endswith('version.security_patch') for k in props):
        patch = ''
        utc = next((v for k, v in props.items()
                    if k.endswith('build.date.utc')), None)
        if utc and utc.isdigit():
            from datetime import datetime, timezone
            patch = datetime.fromtimestamp(
                int(utc), tz=timezone.utc).strftime('%Y-%m-05')
        synth['ro.build.version.security_patch'] = patch or '1970-01-05'

    if not any(k.endswith('product.cpu.abilist') for k in props):
        init = next((e for e in entries if e.name in ('init', 'sbin/init')),
                    None)
        is64 = init is not None and len(init.data) > 4 and init.data[4] == 2
        synth['ro.system.product.cpu.abilist'] = (
            'arm64-v8a,armeabi-v7a,armeabi' if is64
            else 'armeabi-v7a,armeabi')

    return ''.join(f'{k}={v}\n' for k, v in synth.items()).encode()


def build_dtgen_bootimg(src_path, dst_path) -> BuildResult:
    """Copia de boot.img con un prop.default extra en la raíz de la ramdisk
    (ruta que twrpdtgen busca) sintetizado desde las props existentes.
    No modifica ningún archivo original de la ramdisk."""
    data = open(src_path, 'rb').read()
    info = parse_bootimg(data)
    if not info.has_addresses:
        raise ValueError(
            f'boot.img header v{info.header_version} (GKI): repack de ramdisk '
            'no soportado todavía')

    parts = split_bootimg(data, info)
    cpio_raw, fmt = decompress_ramdisk(parts['ramdisk'])
    entries = extract_newc(cpio_raw)

    propdefault = _synth_propdefault(entries)
    extras = []
    if propdefault:
        existing = next((e for e in entries if e.name == 'prop.default'),
                        None)
        if existing is not None:
            # No reemplazar: se anexan las props sintetizadas a las reales.
            existing.data = existing.data.rstrip(b'\n') + b'\n' + propdefault
        else:
            add_file(entries, 'prop.default', propdefault, mode=0o100644)
        extras.append('prop.default')

    has_fstab = any(e.name.endswith('recovery.fstab') for e in entries)
    fstab = next((e for e in entries
                  if e.name.startswith('fstab') and '/' not in e.name), None)
    if not has_fstab and fstab is not None:
        add_file(entries, 'system/etc/recovery.fstab', fstab.data,
                 mode=0o100644)
        extras.append('system/etc/recovery.fstab')

    new_ramdisk = compress_ramdisk(create_newc(entries), fmt)

    header = bytearray(parts['header_page'])
    struct.pack_into('<I', header, _OFF_RAMDISK_SIZE, len(new_ramdisk))
    image_id = _mkbootimg_id([parts['kernel'], new_ramdisk, parts['tail']])
    header[_OFF_ID:_OFF_ID + len(image_id)] = image_id

    out = (bytes(header) + parts['kernel']
           + b'\x00' * (_align(info.kernel_size, info.page_size)
                        - info.kernel_size)
           + new_ramdisk
           + b'\x00' * (_align(len(new_ramdisk), info.page_size)
                        - len(new_ramdisk))
           + parts['tail'])
    with open(dst_path, 'wb') as fh:
        fh.write(out)

    return BuildResult(
        output_path=str(dst_path),
        kernel_size=info.kernel_size,
        ramdisk_size_new=len(new_ramdisk),
        ramdisk_format=fmt,
        props_patched=[],
        extra_files=extras,
        header_version=info.header_version,
    )
