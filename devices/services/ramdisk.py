"""Ramdisk (cpio newc + compresión) sin herramientas externas.

Soporta gzip y sin compresión. lz4/xz/zst se detectan y se rechazan con un
mensaje claro (se pueden añadir backends más adelante).
"""
import gzip
from dataclasses import dataclass, field

_NEWC_MAGIC = b'070701'
_TRAILER = 'TRAILER!!!'

GZIP_MAGIC = b'\x1f\x8b'
LZ4_MAGIC = b'\x04\x22\x4d\x18'
XZ_MAGIC = b'\xfd7zXZ'
ZSTD_MAGIC = b'\x28\xb5\x2f\xfd'


@dataclass
class CpioEntry:
    name: str
    mode: int
    uid: int = 0
    gid: int = 0
    nlink: int = 1
    mtime: int = 0
    data: bytes = b''
    ino: int = 0
    devmajor: int = 0
    devminor: int = 0
    rdevmajor: int = 0
    rdevminor: int = 0

    @property
    def is_dir(self) -> bool:
        return (self.mode & 0o170000) == 0o040000


def detect_compression(data: bytes) -> str:
    if data[:2] == GZIP_MAGIC:
        return 'gzip'
    if data[:4] == LZ4_MAGIC:
        return 'lz4'
    if data[:6] == XZ_MAGIC:
        return 'xz'
    if data[:4] == ZSTD_MAGIC:
        return 'zstd'
    if data[:6] == _NEWC_MAGIC:
        return 'none'
    return 'unknown'


def decompress_ramdisk(data: bytes) -> tuple:
    """Devuelve (datos_cpio, formato). Rechaza formatos no soportados."""
    fmt = detect_compression(data)
    if fmt == 'gzip':
        return gzip.decompress(data), fmt
    if fmt == 'none':
        return data, fmt
    raise ValueError(f'Ramdisk en formato {fmt} no soportado aún '
                     '(implementado: gzip, sin compresión)')


def compress_ramdisk(cpio_data: bytes, fmt: str) -> bytes:
    if fmt == 'gzip':
        return gzip.compress(cpio_data, compresslevel=9)
    if fmt == 'none':
        return cpio_data
    raise ValueError(f'No se puede re-empaquetar en formato {fmt}')


def _pad4(n: int) -> int:
    return (4 - n % 4) % 4


def extract_newc(data: bytes) -> list:
    """Parsea un archivo cpio formato 'newc' a una lista de CpioEntry."""
    entries = []
    pos = 0
    ino_counter = 1
    while pos + 110 <= len(data):
        if data[pos:pos + 6] != _NEWC_MAGIC:
            break
        fields = {}
        names = ('ino', 'mode', 'uid', 'gid', 'nlink', 'mtime', 'filesize',
                 'devmajor', 'devminor', 'rdevmajor', 'rdevminor',
                 'namesize', 'check')
        for i, field_name in enumerate(names):
            fields[field_name] = int(data[pos + 6 + i * 8:
                                        pos + 6 + (i + 1) * 8], 16)
        pos += 110
        name_raw = data[pos:pos + fields['namesize']]
        name = name_raw.rstrip(b'\x00').decode('utf-8', errors='replace')
        pos += fields['namesize'] + _pad4(110 + fields['namesize'])
        filesize = fields['filesize']
        filedata = data[pos:pos + filesize]
        pos += filesize + _pad4(filesize)
        if name == _TRAILER:
            break
        entries.append(CpioEntry(
            name=name,
            mode=fields['mode'],
            uid=fields['uid'],
            gid=fields['gid'],
            nlink=fields['nlink'],
            mtime=fields['mtime'],
            data=filedata,
            ino=fields['ino'] or ino_counter,
            devmajor=fields['devmajor'],
            devminor=fields['devminor'],
            rdevmajor=fields['rdevmajor'],
            rdevminor=fields['rdevminor'],
        ))
        ino_counter += 1
    return entries


def create_newc(entries: list) -> bytes:
    """Serializa CpioEntry a un archivo cpio 'newc' (con TRAILER y padding)."""
    out = bytearray()
    ino = 1
    all_entries = list(entries) + [CpioEntry(name=_TRAILER, mode=0,
                                           nlink=1, data=b'')]
    for entry in all_entries:
        name_bytes = entry.name.encode() + b'\x00'
        namesize = len(name_bytes)
        header = _NEWC_MAGIC
        for value in (ino, entry.mode, entry.uid, entry.gid,
                      entry.nlink or 1, entry.mtime, len(entry.data),
                      entry.devmajor, entry.devminor,
                      entry.rdevmajor, entry.rdevminor,
                      namesize, 0):
            header += f'{value:08x}'.encode()
        out += header
        out += name_bytes
        out += b'\x00' * _pad4(110 + namesize)
        out += entry.data
        out += b'\x00' * _pad4(len(entry.data))
        ino += 1
    # Padding final a bloques de 512
    out += b'\x00' * ((512 - len(out) % 512) % 512)
    return bytes(out)


# Propiedades que habilitan adb con root en el ramdisk parcheado.
ADB_PROPS = {
    'ro.secure': '0',
    'ro.debuggable': '1',
    'ro.adb.secure': '0',
    'persist.sys.usb.config': 'adb',
    'service.adb.root': '1',
}

_PROP_FILES = {'default.prop', 'prop.default'}


def patch_props(entries: list, props: dict = None) -> list:
    """Modifica/añade propiedades en los *.prop de la ramdisk."""
    props = props or ADB_PROPS
    touched = set()
    for entry in entries:
        base = entry.name.split('/')[-1]
        if base not in _PROP_FILES:
            continue
        lines = entry.data.decode('utf-8', errors='replace').splitlines()
        out_lines = []
        seen = set()
        for line in lines:
            stripped = line.strip()
            if '=' in stripped and not stripped.startswith('#'):
                key = stripped.split('=', 1)[0].strip()
                if key in props:
                    out_lines.append(f'{key}={props[key]}')
                    seen.add(key)
                    touched.add(key)
                    continue
            out_lines.append(line)
        for key, value in props.items():
            if key not in seen:
                out_lines.append(f'{key}={value}')
                touched.add(key)
        entry.data = ('\n'.join(out_lines) + '\n').encode()
    return sorted(touched)


# Bloque init.rc para adb-root en dispositivos system-as-root (A/B):
# ahí el prop.default de la ramdisk NO se carga (las props vienen del
# sistema), pero init.rc sí se parsea en first-stage. Los setprop en
# early-init ganan a los defaults del sistema porque ro.* es set-once.
INITRC_ADB_MARKER = '# mtkdk adb-root'
INITRC_ADB_BLOCK = (
    '\n' + INITRC_ADB_MARKER + '\n'
    'on early-init\n'
    '    setprop ro.secure 0\n'
    '    setprop ro.adb.secure 0\n'
    '    setprop ro.debuggable 1\n'
    '    setprop persist.sys.usb.config adb\n'
    '\n'
    'on boot\n'
    '    setprop service.adb.root 1\n'
)


def patch_initrc(entries: list) -> bool:
    """Añade el bloque adb-root a init.rc de la ramdisk (necesario en
    dispositivos system-as-root, donde prop.default no se aplica)."""
    for entry in entries:
        if entry.name != 'init.rc':
            continue
        text = entry.data.decode('utf-8', errors='replace')
        if INITRC_ADB_MARKER not in text:
            entry.data = (text + INITRC_ADB_BLOCK).encode()
        return True
    return False


def add_file(entries: list, name: str, data: bytes, mode: int = 0o100755):
    """Añade (o reemplaza) un archivo en la ramdisk."""
    for entry in entries:
        if entry.name == name:
            entry.data = data
            entry.mode = mode
            return
    entries.append(CpioEntry(name=name, mode=mode, data=data))
