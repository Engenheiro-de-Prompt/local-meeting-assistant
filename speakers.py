"""Local speaker labelling for transcripts: "Pessoa 1", "Pessoa 2", ...

Offline only. One voice embedding per transcript segment (CAM++ ONNX model via
sherpa-onnx, CPU), average-linkage cosine clustering, then people are numbered
by first appearance. Labels are anonymous: the same number means "same voice"
inside one meeting only, never an identified person.

Limitations: voices that sound alike can be merged, a person heard through
different microphones/rooms can be split, and overlapping speech is attributed
to the dominant voice of each Whisper segment.
"""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
from typing import Callable, Mapping, Sequence

import numpy as np

SAMPLE_RATE = 16000
DEFAULT_MODEL = pathlib.Path(os.environ.get(
    'MEETING_SPEAKER_MODEL',
    pathlib.Path.home() / '.local/share/speaker-models/3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx'))
DEFAULT_THRESHOLD = 0.75     # cosine distance; calibrated on real Portuguese meeting recordings
DEFAULT_MIN_SPEECH_S = 20.0  # people with less total speech are merged into the closest voice
MIN_EMBED_S = 1.0            # shorter segments inherit a neighbour's label
FFMPEG_CANDIDATES = (os.environ.get('MEETING_FFMPEG', ''), '/opt/homebrew/bin/ffmpeg', '/usr/local/bin/ffmpeg', 'ffmpeg')


def _ffmpeg() -> str:
    import shutil
    for c in FFMPEG_CANDIDATES:
        if c and (pathlib.Path(c).is_file() or shutil.which(c)):
            return c
    raise RuntimeError('ffmpeg não encontrado para decodificar o áudio.')


def load_pcm(path, timeout: int = 900) -> np.ndarray:
    """Decode any audio file to mono 16 kHz float32 in memory."""
    raw = subprocess.run([_ffmpeg(), '-v', 'error', '-nostdin', '-i', str(path), '-ac', '1', '-ar', str(SAMPLE_RATE),
                          '-f', 's16le', '-'], capture_output=True, check=True, timeout=timeout).stdout
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0


def embed_segments(audio, segments: Sequence[Mapping], model: pathlib.Path = DEFAULT_MODEL,
                   threads: int = 2) -> dict[int, np.ndarray]:
    """Return {segment_index: unit-norm embedding} for segments >= MIN_EMBED_S."""
    import sherpa_onnx
    if not pathlib.Path(model).is_file():
        raise RuntimeError(f'Modelo local de vozes ausente: {model}')
    extractor = sherpa_onnx.SpeakerEmbeddingExtractor(
        sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(model), num_threads=threads))
    samples = load_pcm(audio)
    result: dict[int, np.ndarray] = {}
    for i, s in enumerate(segments):
        a = max(0, int(float(s['start']) * SAMPLE_RATE))
        b = min(len(samples), int(float(s['end']) * SAMPLE_RATE))
        if b - a < MIN_EMBED_S * SAMPLE_RATE:
            continue
        stream = extractor.create_stream()
        stream.accept_waveform(SAMPLE_RATE, samples[a:b])
        stream.input_finished()
        if not extractor.is_ready(stream):
            continue
        v = np.asarray(extractor.compute(stream), dtype=np.float32)
        n = float(np.linalg.norm(v))
        if n > 0 and np.isfinite(n):
            result[i] = v / n
    return result


def _cluster(vectors: np.ndarray, threshold: float) -> np.ndarray:
    """Average-linkage agglomerative clustering on cosine distance (numpy only).

    Maintains a cluster-to-cluster mean-similarity matrix updated with the
    Lance-Williams rule, so a few hundred segments cluster in well under a second.
    """
    n = len(vectors)
    if n == 1:
        return np.zeros(1, dtype=int)
    sim = (vectors @ vectors.T).astype(np.float64)
    np.fill_diagonal(sim, -np.inf)
    size = np.ones(n)
    alive = np.ones(n, dtype=bool)
    owner = np.arange(n)
    while alive.sum() > 1:
        masked = np.where(alive[:, None] & alive[None, :], sim, -np.inf)
        a, b = np.unravel_index(int(np.argmax(masked)), masked.shape)
        if 1.0 - masked[a, b] > threshold:
            break
        merged = (size[a] * sim[a] + size[b] * sim[b]) / (size[a] + size[b])
        sim[a, :] = merged; sim[:, a] = merged; sim[a, a] = -np.inf
        size[a] += size[b]; alive[b] = False; sim[b, :] = -np.inf; sim[:, b] = -np.inf
        owner[owner == b] = a
    _, labels = np.unique(owner, return_inverse=True)
    return labels


def label_segments(segments: Sequence[Mapping], embeddings: Mapping[int, np.ndarray],
                   threshold: float = DEFAULT_THRESHOLD, min_speech_s: float = DEFAULT_MIN_SPEECH_S) -> list[int]:
    """Assign a person number (1..N, by first appearance) to every segment."""
    if not segments:
        return []
    idx = sorted(i for i in embeddings if 0 <= i < len(segments))
    if not idx:
        return [1] * len(segments)
    vectors = np.stack([embeddings[i] for i in idx])
    raw = _cluster(vectors, threshold)
    dur = np.array([float(segments[i]['end']) - float(segments[i]['start']) for i in idx])
    # Merge clusters with too little speech into the nearest substantial one.
    clusters = sorted(set(raw.tolist()))
    talk = {c: float(dur[raw == c].sum()) for c in clusters}
    keep = [c for c in clusters if talk[c] >= min_speech_s] or [max(clusters, key=lambda c: talk[c])]
    centroids = {c: vectors[raw == c].mean(0) for c in clusters}
    for c in centroids:
        centroids[c] /= (np.linalg.norm(centroids[c]) or 1)
    mapping = {c: (c if c in keep else max(keep, key=lambda k: float(centroids[c] @ centroids[k]))) for c in clusters}
    by_index = {i: mapping[int(r)] for i, r in zip(idx, raw)}
    # Fill unembedded (short) segments from the previous labelled one, else the next.
    filled: list = [by_index.get(i) for i in range(len(segments))]
    last = None
    for i, v in enumerate(filled):
        if v is None:
            filled[i] = last
        else:
            last = v
    nxt = None
    for i in range(len(filled) - 1, -1, -1):
        if filled[i] is None:
            filled[i] = nxt
        else:
            nxt = filled[i]
    order: dict = {}
    for v in filled:
        if v not in order:
            order[v] = len(order) + 1
    return [order[v] for v in filled]


def _stamp(seconds: float) -> str:
    s = int(seconds)
    return f'{s // 3600:02d}:{s // 60 % 60:02d}:{s % 60:02d}'


def talk_summary(segments: Sequence[Mapping], labels: Sequence[int]) -> list[tuple[str, float]]:
    totals: dict[int, float] = {}
    for s, p in zip(segments, labels):
        totals[p] = totals.get(p, 0.0) + float(s['end']) - float(s['start'])
    return [(f'Pessoa {p}', round(t, 1)) for p, t in sorted(totals.items())]


def format_transcript(segments: Sequence[Mapping], labels: Sequence[int], title: str = '') -> str:
    lines = []
    if title:
        lines += [title, '']
    summary = talk_summary(segments, labels)
    lines.append('Vozes identificadas automaticamente (localmente): ' + ', '.join(
        f'{name} ≈ {int(t // 60)} min {int(t % 60):02d} s' for name, t in summary))
    lines.append('Os números indicam vozes diferentes nesta gravação; nomes não são reconhecidos e pode haver trocas.')
    lines.append('')
    current, start, texts = None, 0.0, []
    for s, p in zip(segments, labels):
        text = str(s.get('text', '')).strip()
        if not text:
            continue
        if p != current:
            if texts:
                lines.append(f'[{_stamp(start)}] Pessoa {current}: ' + ' '.join(texts))
            current, start, texts = p, float(s['start']), []
        texts.append(text)
    if texts:
        lines.append(f'[{_stamp(start)}] Pessoa {current}: ' + ' '.join(texts))
    return '\n'.join(lines) + '\n'


def _atomic_write(path: pathlib.Path, text: str) -> None:
    tmp = path.with_name(path.name + '.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def write_speaker_transcript(audio, segments_jsonl, output, title: str = '',
                             embedder: Callable | None = None, threshold: float = DEFAULT_THRESHOLD,
                             min_speech_s: float = DEFAULT_MIN_SPEECH_S) -> dict:
    """Read Whisper segments JSONL, label voices and write a 'Pessoa N' transcript."""
    segments = [json.loads(line) for line in pathlib.Path(segments_jsonl).read_text(encoding='utf-8').splitlines() if line.strip()]
    embeddings = (embedder or embed_segments)(audio, segments)
    labels = label_segments(segments, embeddings, threshold=threshold, min_speech_s=min_speech_s)
    output = pathlib.Path(output)
    _atomic_write(output, format_transcript(segments, labels, title=title))
    return {'output': str(output), 'people': len(set(labels)), 'segments': len(segments),
            'embedded_segments': len(embeddings), 'talk': talk_summary(segments, labels)}


def main(argv=None) -> int:
    import argparse
    p = argparse.ArgumentParser(description='Rotula vozes (Pessoa 1, Pessoa 2...) numa transcrição local.')
    p.add_argument('audio'); p.add_argument('segments_jsonl'); p.add_argument('output')
    p.add_argument('--title', default=''); p.add_argument('--threshold', type=float, default=DEFAULT_THRESHOLD)
    p.add_argument('--min-speech', type=float, default=DEFAULT_MIN_SPEECH_S)
    a = p.parse_args(argv)
    print(json.dumps(write_speaker_transcript(a.audio, a.segments_jsonl, a.output, a.title, threshold=a.threshold,
                                              min_speech_s=a.min_speech), ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
