"""Offline regression tests. Fixtures use invented text and synthetic noise."""
import importlib.util
import json
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import unittest
import wave
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import check_sync
import review_ttml
import ttml_tools as tt


def write_wav(path, samples, rate=16000):
    with wave.open(str(path), 'wb') as handle:
        handle.setparams((1, 2, rate, 0, 'NONE', 'not compressed'))
        handle.writeframes(samples)
    return path


class ReviewTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.path = self.folder/'local.ttml'
        self.data = json.loads((ROOT/'examples/reviewed.json').read_text(encoding='utf-8'))
        self.bg = self.data['lines'][1]['background']

    def test_background_numbering_and_punctuation(self):
        self.bg['translation'] = '哦，'
        tt.export(self.data, self.path)
        result = review_ttml.review(self.path)
        self.assertTrue(result['structure']['ok'])
        self.assertEqual(result['rows'], 3)
        candidate, = result['candidates']
        self.assertEqual((candidate['key'], candidate['row'], candidate['background']), ('L2', 3, 1))
        self.assertEqual(candidate['code'], 'translation_punctuation')
        self.assertFalse(result['audioChecked'])

    def test_glitches_and_repeated_lines_share_context(self):
        self.data['lines'][0]['units'][0]['text'] = 'Mi-mi-mi-mirror'
        self.data['lines'][0]['translation'] = '镜镜镜'
        self.bg['units'][0]['text'] = 'Mi-mi-mi-mirror'
        self.bg['translation'] = '镜镜镜镜'
        tt.export(self.data, self.path)
        clue, = review_ttml.review(self.path)['candidates']
        self.assertEqual(clue['sourcePulses'], 4)
        self.assertEqual(clue['sameTextRows'], [1, 3])
        self.assertEqual(review_ttml.repeats('Step here, step here'), 2)
        self.assertEqual(review_ttml.repeats('Hold-old-old…'), 3)
        self.assertEqual(review_ttml.repeats('One-way road'), 0)

    def test_compare_detects_censor_flag_and_backing_bounds(self):
        self.bg['units'][0]['obscene'] = True
        tt.export(self.data, self.path)
        before, _ = tt.inspect(self.path)
        self.assertTrue(before['lines'][1]['backgrounds'][0]['units'][0]['obscene'])
        root = ET.fromstring(self.path.read_bytes())
        bg = next(n for n in root.iter() if tt.attr(n, 'role') == 'x-bg' and n.get('begin'))
        bg[0].attrib.pop('{' + tt.AM + '}obscene')
        self.path.write_bytes(tt.serialize(root))
        after, _ = tt.inspect(self.path)
        self.assertNotEqual(before, after)
        bg.attrib.pop('begin')
        bg.attrib.pop('end')
        self.path.write_bytes(tt.serialize(root))
        self.assertNotEqual(after, tt.inspect(self.path)[0])
        self.assertEqual(review_ttml.review(self.path)['counts']['background_bounds'], 1)

    def test_reject_non_boolean_explicit_flag(self):
        self.bg['units'][0]['obscene'] = 'false'
        with self.assertRaises(ValueError):
            tt.export(self.data, self.path)
        self.assertFalse(self.path.exists())

    def test_undeclared_voice_and_unqualified_flag_are_detected(self):
        tt.export(self.data, self.path)
        root = ET.fromstring(self.path.read_bytes())
        bg = next(n for n in root.iter() if tt.attr(n, 'role') == 'x-bg' and n.get('begin'))
        bg.set('{' + tt.TM + '}agent', 'missing')
        bg[0].set('obscene', 'true')
        self.path.write_bytes(tt.serialize(root))
        _, report = tt.inspect(self.path)
        self.assertTrue(any('background agent' in e for e in report['errors']))
        self.assertTrue(any('namespace' in e for e in report['errors']))

    def test_check_and_export_cannot_clobber_input(self):
        tt.export(self.data, self.path)
        original = self.path.read_bytes()
        command = [sys.executable, '-B', str(ROOT/'scripts/ttml_tools.py')]
        for args in [['check', self.path, '--report', self.path], ['export', self.path, self.path]]:
            result = subprocess.run(command+args+['--force'], capture_output=True)
            self.assertIn(b'must not overwrite', result.stderr)
            self.assertEqual(original, self.path.read_bytes())

    def test_separate_agent_cannot_silently_turn_into_backing(self):
        self.bg['agent'] = 'v2'
        with self.assertRaisesRegex(ValueError, 'background agent'):
            tt.export(self.data, self.path)
        self.assertFalse(self.path.exists())

    def test_duplicate_inline_translation(self):
        tt.export(self.data, self.path)
        root = ET.fromstring(self.path.read_bytes())
        line = root.find('.//{' + tt.TT + '}p')
        for _ in range(2):
            ET.SubElement(line, '{' + tt.TT + '}span',
                          {'{' + tt.TM + '}role': 'x-translation', '{' + tt.XL + '}lang': 'fr'}).text = 'X'
        self.path.write_bytes(tt.serialize(root))
        self.assertFalse(tt.inspect(self.path)[1]['ok'])

    def test_vocal_release_is_not_an_edit(self):
        tt.export(self.data, self.path)
        before = self.path.read_bytes()
        noise = random.Random(2).randbytes(3200)
        audio = bytearray(12*32000)
        audio[64000:67200] = noise
        wav = write_wav(self.folder/'voice.wav', audio)
        r = review_ttml.review(self.path, wav)
        self.assertEqual(r['counts']['tail_consonant'], 1)
        self.assertEqual(r['counts']['overlapping_voice'], 1)
        self.assertEqual(r['candidates'][0]['endMs'], 2000)
        self.assertEqual(before, self.path.read_bytes())
        with self.assertRaises(ValueError):
            review_ttml.review(self.path, write_wav(wav, audio, 8000))

    def test_cli_report_is_complete_and_safe(self):
        self.bg['translation'] = '哦。'
        tt.export(self.data, self.path)
        before = self.path.read_bytes()
        report = self.folder/'report.json'
        cmd = [sys.executable, '-B', str(ROOT/'scripts/review_ttml.py'), str(self.path),
               '--limit', '0', '--report']
        run = subprocess.run(cmd+[str(report)], check=True, capture_output=True)
        self.assertEqual(json.loads(run.stdout)['candidates'], [])
        self.assertEqual(len(json.loads(report.read_bytes())['candidates']), 1)
        self.assertNotEqual(subprocess.run(cmd+[str(self.path), '--force'], capture_output=True).returncode, 0)
        self.assertEqual(self.path.read_bytes(), before)


@unittest.skipUnless(importlib.util.find_spec('numpy'), 'Optional NumPy not available')
class SyncTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.noise = random.Random(90).randbytes(20*32000)
        self.reference = write_wav(self.folder/'reference.wav', self.noise)

    def compare(self, data):
        return check_sync.compare(self.reference, write_wav(self.folder/'candidate.wav', data))

    def test_same_audio_and_silent_or_repetitive_input(self):
        self.assertEqual(self.compare(self.noise)['verdict'], 'samples_aligned')
        self.assertIn('incomplete_evidence', self.compare(bytes(len(self.noise)))['reasons'])
        repeated = random.Random(27).randbytes(6400)*100
        write_wav(self.reference, repeated)
        self.assertTrue(all(w['status'] == 'ambiguous' for w in self.compare(repeated)['windows']))

    def test_offset_sign_and_drift_at_constant_duration(self):
        shift = 3200
        later = self.compare(bytes(shift)+self.noise[:-shift])
        self.assertIn('offset', later['reasons'])
        self.assertEqual(later['windows'][3]['offsetMs'], 100)
        earlier = self.compare(self.noise[shift:]+bytes(shift))
        self.assertEqual(earlier['windows'][3]['offsetMs'], -100)
        half = len(self.noise)//2
        moved = self.compare(self.noise[:half]+bytes(shift)+self.noise[half:-shift])
        self.assertIn('drift', moved['reasons'])
        self.assertNotIn('duration', moved['reasons'])

    def test_different_middle_and_truncation(self):
        data = self.noise
        alt = data[:8*32000]+random.Random(44).randbytes(4*32000)+data[12*32000:]
        self.assertIn('incomplete_evidence', self.compare(alt)['reasons'])
        self.assertIn('duration', self.compare(data[:10*32000])['reasons'])

    def test_dense_windows_find_a_local_edit_between_samples(self):
        noise = random.Random(37).randbytes(60*32000)
        write_wav(self.reference, noise)
        alt = noise[:23*32000]+noise[22*32000:25*32000]+noise[26*32000:]
        path = write_wav(self.folder/'local-edit.wav', alt)
        quick = check_sync.compare(self.reference, path)
        dense = check_sync.compare(self.reference, path, dense=True)
        self.assertEqual(quick['verdict'], 'samples_aligned')
        self.assertEqual(dense['verdict'], 'review')
        self.assertEqual(len(dense['windows']), 20)
