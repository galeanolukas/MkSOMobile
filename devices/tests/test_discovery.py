"""Tests del flujo de descubrimiento: parsers de salidas y
detect_soc_platform. Sin hardware: todo sobre strings de fixture."""
from django.test import SimpleTestCase

from devices.utils import (ANDROID_USB_VIDS, detect_soc_platform,
                           parse_adb_devices, parse_fastboot_devices,
                           parse_getprop, parse_getvar, parse_lsusb)

LSUSB_SAMPLE = """\
Bus 003 Device 003: ID 0bda:8152 Realtek Semiconductor Corp. USB 10/100 LAN
Bus 001 Device 093: ID 18d1:d00d Google Inc. Xiaomi Mi/Redmi 2 (fastboot)
Bus 001 Device 002: ID 8087:0025 Intel Corp. Wireless-AC 9260 Bluetooth
Bus 001 Device 005: ID 0e8d:0003 MediaTek Inc. BROM
Bus 001 Device 006: ID 2717:ff40 Xiaomi Inc. Mi/Redmi series (ADB + X)
"""

ADB_DEVICES_SAMPLE = """\
List of devices attached
33a99cf20804\tdevice
emulator-5554\tunauthorized
* daemon not running; starting now at tcp:5037
"""

FASTBOOT_DEVICES_SAMPLE = "33a99cf20804\t fastboot\n"

GETVAR_SAMPLE = """\
(bootloader) product: merlin
(bootloader) platform: mt6768
(bootloader) serialno: ABCDEF12345
(bootloader) current-slot: a
(bootloader) unlocked: yes
Finished. Total time: 0.021s
"""

GETPROP_SAMPLE = """\
[ro.product.model]: [Redmi Note 9]
[ro.product.device]: [merlin]
[ro.board.platform]: [mt6768]
[ro.hardware]: [mt6768]
[ro.build.version.release]: [12]
[ro.serialno]: [202eea360409]
"""


class ParseLsusbTests(SimpleTestCase):
    def test_finds_android_vids(self):
        found = parse_lsusb(LSUSB_SAMPLE)
        vids = {d['vid'] for d in found}
        self.assertEqual(vids, {'18d1', '0e8d', '2717'})

    def test_mtk_device_has_brom_hint(self):
        mtk = next(d for d in parse_lsusb(LSUSB_SAMPLE)
                   if d['vid'] == '0e8d')
        self.assertIn('BROM', mtk['mode_hint'])

    def test_empty_on_no_android(self):
        self.assertEqual(parse_lsusb('Bus 001 Device 001: ID 1d6b:0002 '
                                     'Linux Foundation 2.0 root hub'), [])


class ParseAdbDevicesTests(SimpleTestCase):
    def test_parses_statuses(self):
        devs = parse_adb_devices(ADB_DEVICES_SAMPLE)
        self.assertEqual(devs, [
            {'serial': '33a99cf20804', 'status': 'device'},
            {'serial': 'emulator-5554', 'status': 'unauthorized'},
        ])


class ParseFastbootTests(SimpleTestCase):
    def test_devices(self):
        self.assertEqual(parse_fastboot_devices(FASTBOOT_DEVICES_SAMPLE),
                         [{'serial': '33a99cf20804', 'status': 'fastboot'}])

    def test_getvar(self):
        props = parse_getvar(GETVAR_SAMPLE)
        self.assertEqual(props['product'], 'merlin')
        self.assertEqual(props['platform'], 'mt6768')
        self.assertEqual(props['unlocked'], 'yes')
        self.assertNotIn('Finished', props)


class ParseGetpropTests(SimpleTestCase):
    def test_parses_bracket_format(self):
        props = parse_getprop(GETPROP_SAMPLE)
        self.assertEqual(props['ro.product.device'], 'merlin')
        self.assertEqual(props['ro.board.platform'], 'mt6768')


class DetectSocPlatformTests(SimpleTestCase):
    def test_mediatek_by_platform(self):
        props = parse_getprop(GETPROP_SAMPLE)
        self.assertEqual(detect_soc_platform(props), 'mediatek')

    def test_mediatek_dedicated_prop(self):
        self.assertEqual(
            detect_soc_platform({'ro.mediatek.platform': 'MT67'}),
            'mediatek')

    def test_qualcomm(self):
        self.assertEqual(
            detect_soc_platform({'ro.board.platform': 'msm8953'}),
            'qualcomm')
        self.assertEqual(
            detect_soc_platform({'platform': 'sdm660', 'product': 'whyred'}),
            'qualcomm')
        self.assertEqual(
            detect_soc_platform({'ro.hardware': 'qcom'}),
            'qualcomm')

    def test_samsung(self):
        self.assertEqual(
            detect_soc_platform({'ro.board.platform': 'exynos990'}),
            'samsung')

    def test_unisoc(self):
        self.assertEqual(
            detect_soc_platform({'ro.board.platform': 'ums512'}),
            'unisoc')
        self.assertEqual(
            detect_soc_platform({'ro.hardware': 'spreadtrum'}),
            'unisoc')

    def test_unknown(self):
        self.assertEqual(
            detect_soc_platform({'ro.product.model': 'algo'}),
            'unknown')
        self.assertEqual(detect_soc_platform({}), 'unknown')


class UsbVidTableTests(SimpleTestCase):
    def test_key_vendors_present(self):
        for vid in ('18d1', '2717', '0e8d', '05c6'):
            self.assertIn(vid, ANDROID_USB_VIDS)
