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
                      patch_props)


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
