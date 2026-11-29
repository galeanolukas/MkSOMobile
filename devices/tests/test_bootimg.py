import struct
import tempfile
from pathlib import Path

from django.test import SimpleTestCase

from devices.services.bootimg import (
    BOOT_MAGIC, analyze_bootimg, compute_flash_offsets, parse_bootimg,
)


def _pad(raw: bytes, size: int) -> bytes:
    return raw + b'\x00' * (size - len(raw))


def build_bootimg_v1() -> bytes:
    buf = bytearray(BOOT_MAGIC)
    buf += struct.pack(
        '<9I',
        0x00A00000,      # kernel_size
        0x40008000,      # kernel_addr  -> offset 0x8000 sobre base 0x40000000
        0x01000000,      # ramdisk_size
        0x41000000,      # ramdisk_addr -> offset 0x01000000
        0x00000000,      # second_size
        0x40F00000,      # second_addr  -> offset 0x00F00000
        0x40000100,      # tags_addr    -> offset 0x100
        0x00000800,      # page_size 2048
        1,               # header_version
    )
    buf += struct.pack('<I', 0x000B0C00)  # os_version
    buf += _pad(b'merlinx\x00', 16)       # name
    buf += _pad(b'console=tty0 androidboot.hardware=mt6789\x00', 512)
    buf += b'\x00' * 32                   # id
    buf += _pad(b'buildvariant=user\x00', 1024)  # extra_cmdline
    return bytes(buf)


def build_bootimg_v4() -> bytes:
    buf = bytearray(BOOT_MAGIC)
    buf += struct.pack(
        '<9I',
        0x00A00000,      # kernel_size
        0x01000000,      # ramdisk_size
        0x000C0102,      # os_version
        0x00000618,      # header_size
        0, 0, 0, 0,      # reserved[4]
        4,               # header_version
    )
    buf += _pad(b'androidboot.selinux=permissive\x00', 1536)
    return bytes(buf)


class BootimgParserTests(SimpleTestCase):
    def test_v1_header_fields(self):
        info = parse_bootimg(build_bootimg_v1())
        self.assertEqual(info.header_version, 1)
        self.assertEqual(info.page_size, 2048)
        self.assertEqual(info.kernel_addr, 0x40008000)
        self.assertEqual(info.base, 0x40000000)
        self.assertEqual(info.name, 'merlinx')
        self.assertIn('mt6789', info.cmdline)
        self.assertEqual(info.extra_cmdline, 'buildvariant=user')
        self.assertTrue(info.has_addresses)

    def test_v1_flash_offsets(self):
        info = parse_bootimg(build_bootimg_v1())
        offsets = compute_flash_offsets(info)
        self.assertEqual(offsets['deviceinfo_flash_offset_base'], '0x40000000')
        self.assertEqual(offsets['deviceinfo_flash_offset_kernel'], '0x8000')
        self.assertEqual(offsets['deviceinfo_flash_offset_ramdisk'], '0x1000000')
        self.assertEqual(offsets['deviceinfo_flash_offset_second'], '0xf00000')
        self.assertEqual(offsets['deviceinfo_flash_offset_tags'], '0x100')
        self.assertEqual(offsets['deviceinfo_flash_offset_page'], '0x800')

    def test_v4_gki_no_addresses(self):
        info = parse_bootimg(build_bootimg_v4())
        self.assertEqual(info.header_version, 4)
        self.assertFalse(info.has_addresses)
        self.assertEqual(compute_flash_offsets(info), {})

    def test_analyze_bootimg_writes_deviceinfo(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'boot.img'
            path.write_bytes(build_bootimg_v1())
            result = analyze_bootimg(path)
        self.assertEqual(result['header_version'], 1)
        self.assertIn('deviceinfo_flash_offset_kernel', result['deviceinfo'])
        self.assertEqual(
            result['deviceinfo']['deviceinfo_kernel_cmdline'],
            'console=tty0 androidboot.hardware=mt6789',
        )

    def test_invalid_magic(self):
        with self.assertRaises(ValueError):
            parse_bootimg(b'NOTABOOT' + b'\x00' * 200)
