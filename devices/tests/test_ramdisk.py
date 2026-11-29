from django.test import SimpleTestCase

from devices.services.ramdisk import (
    ADB_PROPS, CpioEntry, add_file, compress_ramdisk, create_newc,
    decompress_ramdisk, detect_compression, extract_newc, patch_props,
)


def make_ramdisk_entries():
    return [
        CpioEntry(name='init', mode=0o100755,
                  data=b'#!/init\necho boot\n'),
        CpioEntry(name='default.prop', mode=0o100644,
                  data=b'ro.secure=1\nro.debuggable=0\nro.product=merlin\n'),
        CpioEntry(name='sbin', mode=0o40755, data=b''),
        CpioEntry(name='sbin/adbd', mode=0o100755, data=b'\x7fELF-fake-adbd'),
    ]


class RamdiskTests(SimpleTestCase):
    def test_newc_roundtrip(self):
        entries = make_ramdisk_entries()
        blob = create_newc(entries)
        parsed = extract_newc(blob)
        self.assertEqual(len(parsed), len(entries))
        for orig, new in zip(entries, parsed):
            self.assertEqual(orig.name, new.name)
            self.assertEqual(orig.mode, new.mode)
            self.assertEqual(orig.data, new.data)

    def test_gzip_detection(self):
        blob = compress_ramdisk(create_newc(make_ramdisk_entries()), 'gzip')
        self.assertEqual(detect_compression(blob), 'gzip')
        raw, fmt = decompress_ramdisk(blob)
        self.assertEqual(fmt, 'gzip')
        self.assertEqual(len(extract_newc(raw)), 4)

    def test_patch_props_enables_adb(self):
        entries = make_ramdisk_entries()
        touched = patch_props(entries)
        prop = next(e for e in entries if e.name == 'default.prop')
        text = prop.data.decode()
        self.assertIn('ro.secure=0', text)
        self.assertIn('ro.debuggable=1', text)
        self.assertIn('ro.adb.secure=0', text)
        self.assertIn('ro.product=merlin', text)  # no toca lo demás
        self.assertIn('ro.secure', touched)

    def test_add_file(self):
        entries = make_ramdisk_entries()
        add_file(entries, 'sbin/micropython', b'\x7fELF-mpy', 0o100755)
        names = [e.name for e in entries]
        self.assertIn('sbin/micropython', names)
        entry = next(e for e in entries if e.name == 'sbin/micropython')
        self.assertEqual(entry.mode & 0o777, 0o755)

    def test_reject_unknown_compression(self):
        with self.assertRaises(ValueError):
            decompress_ramdisk(b'\x04\x22\x4d\x18lz4data')
