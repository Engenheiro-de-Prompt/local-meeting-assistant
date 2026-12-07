# Speaker labels ("Pessoa 1", "Pessoa 2", ...)

`speakers.py` adds an optional, fully offline step that tells apart the voices in a
finished transcript and rewrites it as a per-person transcript:

```
[00:00:00] Pessoa 1: Eu quero mais conversa privada naquele grupo...
[00:00:20] Pessoa 2: Sim.
[00:00:21] Pessoa 1: Que mais tem aí?
```

Numbers only mean "a different voice inside this recording". Names are never
recognised and the same person gets independent numbers in different meetings.

## How it works

1. Decode the audio with FFmpeg to mono 16 kHz PCM in memory (no temporary files).
2. For every Whisper segment of at least 1 s, compute one speaker embedding with a
   local ONNX speaker-verification model through `sherpa-onnx` on the CPU.
3. Cluster the unit-norm embeddings with average-linkage agglomerative clustering on
   cosine distance (`DEFAULT_THRESHOLD = 0.75`), implemented with numpy only.
4. Clusters with less than `DEFAULT_MIN_SPEECH_S = 20` seconds of total speech are
   merged into the closest larger voice; segments shorter than 1 s inherit the label of
   the neighbouring segment.
5. People are numbered by first appearance and consecutive segments of the same person
   are joined into one line with its start time. A header lists approximate talk time per
   person and states the limitations.

The input transcript and audio are only read; the output is written atomically with
`0600` permissions.

## Installation

```bash
python -m pip install -r requirements-speakers.txt
```

Download a speaker-embedding model once (≈28 MB) and keep it outside Git. The default is
the multilingual CAM++ model published by the sherpa-onnx project:

```bash
mkdir -p ~/.local/share/speaker-models
curl -L -o ~/.local/share/speaker-models/3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx \
  https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx
shasum -a 256 ~/.local/share/speaker-models/3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx
# 53cab20ba8f2eb2f6e2d89ecc18e88ef3222169b61b4419cbc13666744a4574b
```

Set `MEETING_SPEAKER_MODEL` to use another file and `MEETING_FFMPEG` to choose the FFmpeg
binary. The project never downloads models at runtime.

## Usage

```bash
python speakers.py meeting.m4a meeting_segments.jsonl meeting_por_pessoa.txt \
  --title "Reunião — 07/12" [--threshold 0.75] [--min-speech 20]
```

The segments file is JSON Lines with at least `start`, `end` and `text` per line (the
format produced by Faster-Whisper based pipelines). The command prints a JSON summary with
the number of people and talk time.

## Validation and design notes

- On two real Portuguese meeting recordings (29 and 24 minutes, single laptop
  microphone, Intel i9 CPU) labelling took about 1 minute per meeting and produced 3 and 2
  people respectively; turn-taking in the 2-person meeting matched the conversation on
  manual review. Recordings and transcripts are private and are not part of the repository.
- Four different embedding models (CAM++ multilingual, ERes2Net, ResNet34, TitaNet)
  agreed closely on the same meeting (adjusted Rand index 0.83–0.89).
- A full pyannote-segmentation diarization pipeline was evaluated first and rejected for
  this use: on the 29-minute meeting it took ~13 minutes and split the audio into 57
  "speakers". Per-segment embeddings plus clustering was ~12× faster and far more stable.
- The numpy clustering produces exactly the same partition as SciPy's
  `linkage(..., 'average', metric='cosine')` on real meeting embeddings, avoiding a SciPy
  dependency.

## Limitations

- Voices that sound alike can be merged; one person heard through different
  microphones or rooms can be split. Participants who speak very little (or a quiet remote
  participant) may be merged into the dominant voice.
- Overlapping speech is attributed to the dominant voice of each Whisper segment;
  speaker changes inside one segment are not split.
- The threshold is calibrated for real voices. Synthetic voices from the same TTS engine
  are much closer to each other (the real-model test uses 0.3 for that reason).

## Tests

`tests/test_speakers.py` covers clustering, short-segment inheritance, small-cluster
merging, formatting, atomic output and a reference partition. When `sherpa-onnx` and the
model file are present, an additional test generates two different macOS `say` voices and
checks that real embeddings separate them; otherwise it is skipped.
