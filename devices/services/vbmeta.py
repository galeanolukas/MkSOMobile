"""Lectura y parcheo de imágenes vbmeta (AVB 2.0) en Python puro.

El parcheo consiste en activar los flags:
    HASHTREE_DISABLED (0x1)     -> dm-verity desactivado
    VERIFICATION_DISABLED (0x2) -> verificación de firmas desactivada
equivalente a `avbtool --disable-verity --disable-verification`.

Layout AVB vbmeta (big-endian, cabecera de 256 bytes):
    magic(4) ver_maj(4) ver_min(4) auth_sz(8) aux_sz(8) algo(4)
    hash_off(8) hash_sz(8) sig_off(8) sig_sz(8) pk_off(8) pk_sz(8)
    pkm_off(8) pkm_sz(8) desc_off(8) desc_sz(8) rollback(8)
    flags(4) rollback_loc(4) release(47) reserved(80)
"""
import struct

AVB_MAGIC = b'AVB0'
FLAGS_OFFSET = 120
HEADER_SIZE = 256

FLAG_HASHTREE_DISABLED = 0x1
FLAG_VERIFICATION_DISABLED = 0x2
PATCHED_FLAGS = FLAG_HASHTREE_DISABLED | FLAG_VERIFICATION_DISABLED


def parse_vbmeta(data: bytes) -> dict:
    """Devuelve metadatos de la cabecera vbmeta o lanza ValueError."""
    if len(data) < HEADER_SIZE:
        raise ValueError('Archivo demasiado pequeño para ser vbmeta')
    if data[:4] != AVB_MAGIC:
        raise ValueError(f'Magic inválido: {data[:4]!r} (esperado {AVB_MAGIC!r})')
    release = data[124:171].split(b'\x00', 1)[0].decode(
        'utf-8', errors='replace').strip()
    return {
        'libavb_version': struct.unpack_from('>II', data, 4),
        'algorithm_type': struct.unpack_from('>I', data, 28)[0],
        'rollback_index': struct.unpack_from('>Q', data, 112)[0],
        'flags': struct.unpack_from('>I', data, FLAGS_OFFSET)[0],
        'release_string': release,
        'patched': (struct.unpack_from('>I', data, FLAGS_OFFSET)[0]
                    & PATCHED_FLAGS) == PATCHED_FLAGS,
    }


def patch_vbmeta(data: bytes) -> bytes:
    """Devuelve una copia de la imagen con los flags de desactivación."""
    parse_vbmeta(data)  # valida magic
    patched = bytearray(data)
    flags = struct.unpack_from('>I', patched, FLAGS_OFFSET)[0]
    struct.pack_into('>I', patched, FLAGS_OFFSET, flags | PATCHED_FLAGS)
    return bytes(patched)


def patch_vbmeta_file(src_path, dst_path) -> dict:
    """Genera dst_path = src_path con flags parcheados. Devuelve info."""
    data = open(src_path, 'rb').read()
    info = parse_vbmeta(data)
    with open(dst_path, 'wb') as fh:
        fh.write(patch_vbmeta(data))
    info['output'] = str(dst_path)
    return info
