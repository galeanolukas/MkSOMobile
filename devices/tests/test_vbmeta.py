import struct
import tempfile
from pathlib import Path

from django.test import SimpleTestCase

from devices.services.vbmeta import (
    FLAGS_OFFSET, parse_vbmeta, patch_vbmeta, patch_vbmeta_file,
)


def make_vbmeta(flags: int = 0) -> bytes:
    """Cabecera AVB vbmeta mínima válida de 256 bytes."""
    data = bytearray(256)
    data[:4] = b'AVB0'
    struct.pack_into('>I', data, 4, 1)   # libavb major
    struct.pack_into('>I', data, 8, 0)   # libavb minor
    struct.pack_into('>I', data, 28, 0)  # algorithm_type
    struct.pack_into('>Q', data, 112, 7)  # rollback_index
    struct.pack_into('>I', data, FLAGS_OFFSET, flags)
    data[124:124 + 11] = b'avbtool 1.2'
    return bytes(data)


class VbmetaTests(SimpleTestCase):
    def test_parse_unpatched(self):
        info = parse_vbmeta(make_vbmeta(flags=0))
        self.assertEqual(info['flags'], 0)
        self.assertFalse(info['patched'])
        self.assertEqual(info['rollback_index'], 7)
        self.assertEqual(info['release_string'], 'avbtool 1.2')

    def test_patch_sets_flags_3(self):
        patched = patch_vbmeta(make_vbmeta(flags=0))
        info = parse_vbmeta(patched)
        self.assertEqual(info['flags'], 0x3)
        self.assertTrue(info['patched'])
        # El resto de la imagen queda intacta
        self.assertEqual(patched[:FLAGS_OFFSET], make_vbmeta()[:FLAGS_OFFSET])

    def test_patch_preserves_other_flags(self):
        patched = patch_vbmeta(make_vbmeta(flags=0x10))
        self.assertEqual(parse_vbmeta(patched)['flags'], 0x13)

    def test_patch_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / 'vbmeta.img'
            dst = Path(tmp) / 'vbmeta_disabled.img'
            src.write_bytes(make_vbmeta())
            info = patch_vbmeta_file(src, dst)
            self.assertTrue(dst.exists())
            self.assertEqual(info['output'], str(dst))

    def test_reject_invalid(self):
        with self.assertRaises(ValueError):
            parse_vbmeta(b'XXXX' + b'\x00' * 200)
        with self.assertRaises(ValueError):
            patch_vbmeta(b'AVB')
