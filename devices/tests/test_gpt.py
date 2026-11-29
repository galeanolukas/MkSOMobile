from pathlib import Path

from django.test import SimpleTestCase

from devices.services.gpt import parse_gpt_output

FIXTURES = Path(__file__).parent / 'fixtures'


class GptParserTests(SimpleTestCase):
    def test_table_format(self):
        text = (FIXTURES / 'printgpt_table.txt').read_text()
        parts = parse_gpt_output(text)
        names = [p['name'] for p in parts]
        self.assertIn('preloader', names)
        self.assertIn('boot', names)
        self.assertIn('super', names)
        self.assertEqual(len(parts), 6)
        boot = next(p for p in parts if p['name'] == 'boot')
        self.assertEqual(boot['start'], 0x480000)
        self.assertEqual(boot['size'], 0x4000000)

    def test_mtkclient_real_format(self):
        """Formato real de `mtk printgpt` (mtkclient 2.x): Offset/Length."""
        text = (FIXTURES / 'printgpt_mtkclient.txt').read_text()
        parts = parse_gpt_output(text)
        self.assertEqual(len(parts), 6)
        boot = next(p for p in parts if p['name'] == 'boot')
        self.assertEqual(boot['start'], 0x29A00000)
        self.assertEqual(boot['size'], 0x4000000)
        self.assertEqual(boot['end'], 0x29A00000 + 0x4000000 - 1)

    def test_key_value_format(self):
        text = (FIXTURES / 'printgpt_kv.txt').read_text()
        parts = parse_gpt_output(text)
        self.assertEqual(len(parts), 3)
        pre = parts[0]
        self.assertEqual(pre['name'], 'preloader')
        self.assertEqual(pre['start'], 0)
        self.assertGreater(pre['size'], 0)

    def test_empty_and_noise(self):
        self.assertEqual(parse_gpt_output(''), [])
        self.assertEqual(parse_gpt_output('GPT Table:\n\nno data'), [])
