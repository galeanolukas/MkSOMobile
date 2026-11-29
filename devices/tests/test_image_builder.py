import gzip
import struct
import tempfile
from pathlib import Path

from django.test import SimpleTestCase

from devices.services.bootimg import BOOT_MAGIC, parse_bootimg
from devices.services.image_builder import build_adb_bootimg
from devices.services.ramdisk import (
    CpioEntry, create_newc, decompress_ramdisk, extract_newc,
)

PAGE = 2048


def _pad_to(data: bytes, page: int = PAGE) -> bytes:
    return data + b'\x00' * ((page - len(data) % page) % page)


def make_bootimg() -> bytes:
    """boot.img v1 completo: header + kernel + ramdisk gz + second."""
    kernel = b'KERNEL' * 400                      # 2400 B
    ramdisk_entries = [
        CpioEntry(name='init', mode=0o100755, data=b'#!/init\n'),
        CpioEntry(name='default.prop', mode=0o100644,
                  data=b'ro.secure=1\nro.debuggable=0\n'),
    ]
    ramdisk = gzip.compress(create_newc(ramdisk_entries))
    second = b'SEC' * 50                          # 150 B

    header = bytearray(BOOT_MAGIC)
    header += struct.pack(
        '<9I',
        len(kernel), 0x40008000,
        len(ramdisk), 0x41000000,
        len(second), 0x40F00000,
        0x40000100, PAGE, 1,
    )
    header += struct.pack('<I', 0x000B0C00)
    header += b'merlinx\x00' + b'\x00' * (16 - 8)
    header += b'console=tty0\x00' + b'\x00' * (512 - 13)
    header += b'\x00' * 32
    header += b'buildvariant=user\x00' + b'\x00' * (1024 - 18)
    header += b'\x00' * (PAGE - len(header))

    return (bytes(header) + _pad_to(kernel) + _pad_to(ramdisk)
            + _pad_to(second))


class ImageBuilderTests(SimpleTestCase):
    def test_repack_produces_valid_bootimg(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / 'boot.img'
            dst = Path(tmp) / 'boot_adb.img'
            src.write_bytes(make_bootimg())
            result = build_adb_bootimg(src, dst)
            out = dst.read_bytes()

        info = parse_bootimg(out)
        self.assertEqual(info.header_version, 1)
        self.assertGreater(info.ramdisk_size, 0)
        self.assertEqual(result.props_patched and 'ro.secure' in
                         result.props_patched or 'ro.secure' in
                         result.props_patched, True)

    def test_patched_ramdisk_has_adb_props(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / 'boot.img'
            dst = Path(tmp) / 'boot_adb.img'
            src.write_bytes(make_bootimg())
            build_adb_bootimg(src, dst)
            info = parse_bootimg(dst.read_bytes())

            data = dst.read_bytes()
            ramdisk_off = PAGE + ((info.kernel_size + PAGE - 1)
                                  // PAGE * PAGE)
            ramdisk = data[ramdisk_off:ramdisk_off + info.ramdisk_size]
            cpio_raw, fmt = decompress_ramdisk(ramdisk)
            entries = extract_newc(cpio_raw)
            prop = next(e for e in entries if e.name == 'default.prop')
            text = prop.data.decode()

        self.assertEqual(fmt, 'gzip')
        self.assertIn('ro.secure=0', text)
        self.assertIn('ro.adb.secure=0', text)
        self.assertIn('persist.sys.usb.config=adb', text)

    def test_tail_sections_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / 'boot.img'
            dst = Path(tmp) / 'boot_adb.img'
            original = make_bootimg()
            src.write_bytes(original)
            build_adb_bootimg(src, dst)
            out = dst.read_bytes()
        # El blob 'second' sigue estando al final de la imagen
        self.assertIn(b'SEC' * 50, out)
        self.assertIn(b'KERNEL' * 400, out)
