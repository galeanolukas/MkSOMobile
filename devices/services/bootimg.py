"""Análisis de boot.img (cabecera Android v0-v4) y generación de offsets
de flasheo estilo postmarketOS (deviceinfo_flash_offset_*).

No depende de pmbootstrap ni unpack_bootimg: la cabecera se parsea en Python.
La referencia del formato es mkbootimg/bootimg.h de AOSP.
"""
import struct
from dataclasses import dataclass, field

BOOT_MAGIC = b'ANDROID!'
BOOT_MAGIC_SIZE = 8
BOOT_NAME_SIZE = 16
BOOT_ARGS_SIZE = 512
BOOT_EXTRA_ARGS_SIZE = 1024
VENDOR_BOOT_ARGS_SIZE = 1024
VENDOR_BOOT_EXTRA_ARGS_SIZE = 2048

# Offset estándar del kernel respecto a la base en cabeceras v0-v2.
DEFAULT_KERNEL_OFFSET = 0x00008000
DEFAULT_RAMDISK_OFFSET = 0x01000000
DEFAULT_SECOND_OFFSET = 0x00F00000
DEFAULT_TAGS_OFFSET = 0x00000100


@dataclass
class BootImageInfo:
    header_version: int = 0
    os_version: int = 0
    page_size: int = 4096
    base: int = 0
    kernel_size: int = 0
    kernel_addr: int = 0
    ramdisk_size: int = 0
    ramdisk_addr: int = 0
    second_size: int = 0
    second_addr: int = 0
    tags_addr: int = 0
    name: str = ''
    cmdline: str = ''
    extra_cmdline: str = ''
    has_addresses: bool = True
    _warnings: list = field(default_factory=list)


def _read_cstring(raw: bytes) -> str:
    return raw.split(b'\x00', 1)[0].decode('ascii', errors='replace').strip()


def parse_bootimg(data: bytes) -> BootImageInfo:
    """Parsea la cabecera de un boot.img/vendor_boot.img."""
    if len(data) < BOOT_MAGIC_SIZE + 13 * 4:
        raise ValueError('Archivo demasiado pequeño para ser un boot image')
    if data[:BOOT_MAGIC_SIZE] != BOOT_MAGIC:
        raise ValueError(f'Magic inválido: {data[:8]!r} (esperado {BOOT_MAGIC!r})')

    info = BootImageInfo()
    # Campos comunes tras el magic: kernel_size, kernel_addr, ramdisk_size,
    # ramdisk_addr, second_size, second_addr, tags_addr, page_size, header_version
    fields = struct.unpack_from('<9I', data, BOOT_MAGIC_SIZE)
    (info.kernel_size, info.kernel_addr, info.ramdisk_size, info.ramdisk_addr,
     info.second_size, info.second_addr, info.tags_addr, info.page_size,
     version_or_os) = fields

    if info.page_size == 0 or info.page_size > 0x10000 or (info.page_size & (info.page_size - 1)):
        # En v3+ el campo page_size no existe; lo que leímos son otros campos.
        info.header_version = _detect_v3plus(data)
    else:
        info.header_version = version_or_os & 0xFF if version_or_os < 256 else 0

    if info.header_version >= 3:
        return _parse_v3plus(data, info)
    return _parse_v0_v2(data, info)


def _detect_v3plus(data: bytes) -> int:
    # En v3+: kernel_size, ramdisk_size, os_version, header_size,
    # reserved[4], header_version (uint32 nº 9 tras el magic).
    if len(data) < BOOT_MAGIC_SIZE + 4 * 9:
        return 0
    header_version = struct.unpack_from('<I', data, BOOT_MAGIC_SIZE + 4 * 8)[0]
    return header_version if header_version in (3, 4, 5, 6) else 3


def _parse_v0_v2(data: bytes, info: BootImageInfo) -> BootImageInfo:
    off = BOOT_MAGIC_SIZE + 9 * 4
    info.os_version = struct.unpack_from('<I', data, off)[0]
    off += 4
    info.name = _read_cstring(data[off:off + BOOT_NAME_SIZE])
    off += BOOT_NAME_SIZE
    info.cmdline = _read_cstring(data[off:off + BOOT_ARGS_SIZE])
    off += BOOT_ARGS_SIZE
    # id (sha1): 8 uint32
    off += 8 * 4
    info.extra_cmdline = _read_cstring(data[off:off + BOOT_EXTRA_ARGS_SIZE])

    if info.header_version == 0:
        # En v0, "header_version" era en realidad os_version; recomponer.
        info.os_version = info.os_version or 0

    info.base = info.kernel_addr - DEFAULT_KERNEL_OFFSET if info.kernel_addr else 0
    return info


def _parse_v3plus(data: bytes, info: BootImageInfo) -> BootImageInfo:
    # v3+: sin direcciones de carga (GKI); kernel + ramdisk genérico.
    off = BOOT_MAGIC_SIZE
    (info.kernel_size, info.ramdisk_size, info.os_version,
     _header_size, _r1, _r2, _r3, _r4, info.header_version) = \
        struct.unpack_from('<9I', data, off)
    off += 9 * 4
    # En v3+ la cmdline ocupa un único campo de 1536 bytes.
    info.cmdline = _read_cstring(data[off:off + BOOT_ARGS_SIZE + BOOT_EXTRA_ARGS_SIZE])
    info.extra_cmdline = ''
    info.has_addresses = False
    info.page_size = 4096
    info._warnings.append(
        'boot.img header v%s (GKI): sin direcciones de carga; '
        'los offsets de flasheo no aplican o usan valores genéricos' % info.header_version
    )
    return info


def compute_flash_offsets(info: BootImageInfo) -> dict:
    """Genera las claves deviceinfo_flash_offset_* estilo postmarketOS."""
    offsets = {}
    if not info.has_addresses or not info.base:
        return offsets
    base = info.base
    offsets['deviceinfo_flash_offset_base'] = hex(base)
    if info.kernel_addr:
        offsets['deviceinfo_flash_offset_kernel'] = hex(info.kernel_addr - base)
    if info.ramdisk_addr:
        offsets['deviceinfo_flash_offset_ramdisk'] = hex(info.ramdisk_addr - base)
    if info.second_addr:
        offsets['deviceinfo_flash_offset_second'] = hex(info.second_addr - base)
    if info.tags_addr:
        offsets['deviceinfo_flash_offset_tags'] = hex(info.tags_addr - base)
    offsets['deviceinfo_flash_offset_page'] = hex(info.page_size)
    return offsets


def analyze_bootimg(path) -> dict:
    """Analiza un boot.img y devuelve el dict para offsets.json."""
    with open(path, 'rb') as fh:
        info = parse_bootimg(fh.read())
    result = {
        'header_version': info.header_version,
        'os_version': hex(info.os_version),
        'page_size': info.page_size,
        'name': info.name,
        'cmdline': info.cmdline,
        'extra_cmdline': info.extra_cmdline,
        'kernel_size': info.kernel_size,
        'ramdisk_size': info.ramdisk_size,
        'second_size': info.second_size,
        'has_load_addresses': info.has_addresses,
        'offsets': compute_flash_offsets(info),
        'deviceinfo': {},
        'warnings': list(info._warnings),
    }
    deviceinfo = dict(result['offsets'])
    if info.cmdline:
        deviceinfo['deviceinfo_kernel_cmdline'] = info.cmdline
    result['deviceinfo'] = deviceinfo
    return result
