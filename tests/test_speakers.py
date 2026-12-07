"""Tests for local speaker labelling (Pessoa 1, Pessoa 2, ...).

Pure clustering/formatting logic is tested with synthetic embeddings; the
optional real-model test only runs when the local ONNX model is present.
"""
import json
import pathlib
import sys
import tempfile
import unittest

try:
    import numpy as np
except ImportError:  # optional feature dependency
    raise unittest.SkipTest('numpy not installed (pip install -r requirements-speakers.txt)')

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import speakers  # noqa: E402


def unit(v):
    v = np.asarray(v, dtype=np.float32)
    return v / np.linalg.norm(v)


def seg(start, end, text='x'):
    return {'start': start, 'end': end, 'text': text}


class ClusterTests(unittest.TestCase):
    def test_two_distinct_voices_become_two_people_numbered_by_first_appearance(self):
        a, b = unit([1, 0, 0]), unit([0, 1, 0])
        segments = [seg(0, 3), seg(3, 6), seg(6, 9), seg(9, 12)]
        emb = {0: b, 1: a, 2: b, 3: a}
        labels = speakers.label_segments(segments, emb, threshold=0.5, min_speech_s=0)
        self.assertEqual(labels, [1, 2, 1, 2])

    def test_same_voice_with_small_variation_stays_one_person(self):
        rng = np.random.default_rng(0)
        base = unit([1, 1, 0, 0])
        segments = [seg(i * 3, i * 3 + 3) for i in range(6)]
        emb = {i: unit(base + rng.normal(0, 0.05, 4)) for i in range(6)}
        self.assertEqual(set(speakers.label_segments(segments, emb, threshold=0.5, min_speech_s=0)), {1})

    def test_short_unembedded_segment_inherits_neighbouring_speaker(self):
        a, b = unit([1, 0]), unit([0, 1])
        segments = [seg(0, 3), seg(3, 3.4, 'Sim.'), seg(4, 7), seg(7, 10)]
        emb = {0: a, 2: a, 3: b}
        self.assertEqual(speakers.label_segments(segments, emb, threshold=0.5, min_speech_s=0), [1, 1, 1, 2])

    def test_tiny_clusters_below_min_speech_merge_into_nearest_person(self):
        a, b = unit([1, 0, 0]), unit([0, 1, 0])
        noise = unit([0.9, 0.1, 0.5])  # closer to a, own cluster at strict threshold
        segments = [seg(0, 20), seg(20, 40), seg(40, 41.5), seg(42, 62)]
        emb = {0: a, 1: b, 2: noise, 3: a}
        labels = speakers.label_segments(segments, emb, threshold=0.2, min_speech_s=5)
        self.assertEqual(labels, [1, 2, 1, 1])

    def test_no_embeddings_yields_single_unknown_free_labelling(self):
        segments = [seg(0, 0.5), seg(1, 1.5)]
        self.assertEqual(speakers.label_segments(segments, {}, threshold=0.5), [1, 1])

    def test_empty_input(self):
        self.assertEqual(speakers.label_segments([], {}), [])

    def test_numpy_average_linkage_matches_reference_partition(self):
        # Three well-separated groups plus noise; reference partition is known.
        rng = np.random.default_rng(1)
        centres = [unit(rng.normal(size=16)) for _ in range(3)]
        vecs, truth = [], []
        for k, c in enumerate(centres):
            for _ in range(15):
                vecs.append(unit(c + rng.normal(0, 0.08, 16))); truth.append(k)
        labels = speakers._cluster(np.stack(vecs), 0.5)
        groups = {}
        for t, l in zip(truth, labels):
            groups.setdefault(t, set()).add(int(l))
        self.assertTrue(all(len(g) == 1 for g in groups.values()))
        self.assertEqual(len(set(labels.tolist())), 3)


class FormatTests(unittest.TestCase):
    def test_groups_consecutive_lines_by_person_with_start_time(self):
        segments = [seg(0, 2, ' Bom dia.'), seg(2, 4, ' Tudo bem?'), seg(65, 70, ' Tudo.'), seg(3600, 3602, ' Fim.')]
        text = speakers.format_transcript(segments, [1, 1, 2, 1], title='Reunião')
        self.assertIn('Reunião', text)
        self.assertIn('[00:00:00] Pessoa 1: Bom dia. Tudo bem?', text)
        self.assertIn('[00:01:05] Pessoa 2: Tudo.', text)
        self.assertIn('[01:00:00] Pessoa 1: Fim.', text)
        self.assertLess(text.index('Pessoa 2'), text.index('[01:00:00]'))

    def test_summary_counts_talk_time_per_person(self):
        summary = speakers.talk_summary([seg(0, 30), seg(30, 40), seg(40, 100)], [1, 2, 1])
        self.assertEqual(summary, [('Pessoa 1', 90.0), ('Pessoa 2', 10.0)])


class EndToEndFileTests(unittest.TestCase):
    def test_write_speaker_transcript_uses_injected_embedder_and_is_atomic(self):
        a, b = unit([1, 0]), unit([0, 1])
        segments = [seg(0, 3, ' Olá.'), seg(3, 6, ' Oi.'), seg(6, 9, ' Tchau.')]
        with tempfile.TemporaryDirectory() as tmp:
            jsonl = pathlib.Path(tmp) / 's.jsonl'
            jsonl.write_text(''.join(json.dumps(s) + '\n' for s in segments))
            out = pathlib.Path(tmp) / 'out.txt'
            result = speakers.write_speaker_transcript(
                audio='unused.m4a', segments_jsonl=jsonl, output=out, title='T', min_speech_s=0,
                embedder=lambda audio, segs: {0: a, 1: b, 2: a})
            self.assertEqual(result['people'], 2)
            body = out.read_text()
            self.assertIn('Pessoa 1: Olá.', body)
            self.assertIn('Pessoa 2: Oi.', body)
            self.assertFalse(list(pathlib.Path(tmp).glob('*.tmp')))


def _real_model_available():
    import importlib.util
    return speakers.DEFAULT_MODEL.is_file() and importlib.util.find_spec('sherpa_onnx') is not None


@unittest.skipUnless(_real_model_available(), 'local speaker model or sherpa-onnx not installed')
class RealModelTests(unittest.TestCase):
    def test_model_separates_two_synthetic_macos_voices(self):
        import shutil
        import subprocess
        say = shutil.which('say')
        if not say:
            self.skipTest('macOS say unavailable')
        with tempfile.TemporaryDirectory() as tmp:
            parts, segments, t = [], [], 0.0
            lines = [('Luciana', 'Bom dia, vamos começar a reunião de planejamento agora mesmo.'),
                     ('Joana', 'Perfeito, eu trouxe os números do último trimestre para mostrar.'),
                     ('Luciana', 'Ótimo, então apresente primeiro os resultados de vendas.'),
                     ('Joana', 'As vendas cresceram bastante, principalmente na região sul.')]
            for i, (voice, line) in enumerate(lines):
                aiff = pathlib.Path(tmp) / f'{i}.aiff'
                subprocess.run([say, '-v', voice, '-o', str(aiff), line], check=True, timeout=60)
                pcm = speakers.load_pcm(aiff)
                d = len(pcm) / speakers.SAMPLE_RATE
                parts.append(pcm); segments.append(seg(t, t + d, line)); t += d
            wav = pathlib.Path(tmp) / 'all.wav'
            import wave
            with wave.open(str(wav), 'wb') as w:
                w.setnchannels(1); w.setsampwidth(2); w.setframerate(speakers.SAMPLE_RATE)
                w.writeframes((np.concatenate(parts) * 32767).astype('<i2').tobytes())
            emb = speakers.embed_segments(wav, segments)
            v = np.stack([emb[i] for i in range(4)])
            same = min(float(v[0] @ v[2]), float(v[1] @ v[3]))
            cross = max(float(v[0] @ v[1]), float(v[0] @ v[3]), float(v[2] @ v[1]), float(v[2] @ v[3]))
            # Real embeddings must rank the same synthetic voice above the other voice.
            self.assertGreater(same - cross, 0.15)
            # Same-engine TTS voices are far closer than real people, so this
            # fixture uses a strict threshold; production 0.75 is calibrated on real meetings.
            labels = speakers.label_segments(segments, emb, threshold=0.3, min_speech_s=0)
            self.assertEqual(labels, [1, 2, 1, 2])


if __name__ == '__main__':
    unittest.main()
