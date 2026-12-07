# Local meeting assistant — private audio capture, transcription and local LLM analysis

A desktop-friendly, local-first meeting recorder with incremental transcription and configurable LLM analysis. Audio and transcripts stay on the machine; LLM requests go only to a local Ollama endpoint.

> **Status:** early project with Linux PulseAudio/PipeWire-Pulse capture and macOS AVFoundation support. Review `SECURITY.md` and `docs/ARCHITECTURE.md` before running or packaging it. Device routing and performance must be validated on your hardware.

## Features

- Start/stop local capture (microphone, system audio, or both).
- Incremental transcription with a cached Faster-Whisper model; the user can transcribe live, defer all transcription until capture stops, or disable transcription for recording-only sessions.
- One shared meeting-context field for all live-analysis cards; each card keeps its own prompt. Context edits are applied to the next live analysis, including newly added cards. Saved per-card notes are merged without duplicates or silent truncation; over-limit merged text must be reviewed before submission.
- Independent switches for live and final analysis with a local Ollama model; Gemma 4 E4B is the local setup's default, but any installed model may be selected. The legacy/default setup keeps all features enabled.
- Live and final analysis use the full transcript until a conservative estimated context budget is crossed (checked against Ollama prompt metrics when available); then older text is added to a persisted cumulative summary and the newest, not-yet-summarized transcript remains verbatim after it. The original transcript is always retained in full.
- After stopping, the full transcription is saved first (when enabled); final LLM analysis can then produce a meeting summary, structured/sorted task table, and optional custom analysis cards.
- Final summary/task prompts and custom final-analysis cards are editable in the dashboard; the combined TXT export puts summary, tasks and custom findings before the full transcript.
- Dark dashboard, transcript/analysis downloads, copy/open/playback, and local audio-file import.
- Local-only HTTP service bound to loopback; bounded sequential work and private-per-user output permissions.
- Backend resource protection with separate requested/effective AI cadence, cancellable workers, recording-only fallback and pending-work recovery. See `docs/resource-safety-operation.md` for thresholds and limitations.
- Audio progress monitoring, retained original chunks, periodic synchronization and explicit recovery of interrupted PCM WAV files. See `docs/audio-preservation-scope.md`.
- Optional Swift/AppKit menu-bar resource monitor on macOS; build and headless tests are documented in `native-monitor/README.md`.
- Optional offline speaker labels: `speakers.py` rewrites a finished transcript as "Pessoa 1", "Pessoa 2"… by clustering local voice embeddings. See [speaker labels](docs/SPEAKER_LABELS.md).

## Requirements

- Python 3.10+ and FFmpeg. Live capture uses PulseAudio/PipeWire-Pulse on Linux or AVFoundation on macOS. macOS system audio requires a separately installed and routed loopback device such as BlackHole; microphone permission and actual capture must be verified.
- Faster-Whisper and a local cached Whisper model when transcription is enabled; Ollama with an installed local model when live or final LLM analysis is enabled.
- NVIDIA CUDA is optional; CPU transcription is supported when the installed CTranslate2 build supports it.

The project never downloads model weights at runtime. The launcher sets Hugging Face offline mode.

## Run

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
# Install FFmpeg and configure Ollama/model separately for your system.
MEETING_PYTHON="$PWD/.venv/bin/python" ./start.sh
```

Open `http://127.0.0.1:18766/`. By default, recordings are written to a directory under the current user's home folder. Set `MEETING_RECORDINGS_DIR` to choose another local directory. `MEETING_AUDIO_SOURCE` is optional and only used to reuse compatible audio-device/CUDA helpers from an existing local recorder. No source recorder is required for basic fallback device selection or CPU model loading.

The launcher can use an existing recorder virtual environment when available; otherwise it uses `python3`. Set `MEETING_PYTHON` to choose explicitly. A private user config file may be placed at `${XDG_CONFIG_HOME:-$HOME/.config}/local-meeting-assistant/env`; this is useful for machine-specific data locations and must remain outside Git. All paths can be overridden with environment variables; do not commit local config files or machine-specific paths.

## Recuperar processamento após cancelamento do LLM

Se a proteção indicar `llm_server_release_unverified`, clique em **Verificar servidor** (disponível mesmo com Whisper bloqueado). O backend consulta somente `GET /api/ps` em `127.0.0.1`, na mesma porta da requisição interrompida (11434 ou 11435), com prazo de 2 segundos e resposta limitada a 64 KiB. Somente HTTP 200 e um objeto JSON estrito `{"models":[]}` permitem limpar essa falha; erros, modelos presentes e contexto alterado mantêm o bloqueio. A verificação é pontual: não impede novos trabalhos de outros clientes no servidor compartilhado.

A ação não mata processos, não descarrega modelos e não envia `keep_alive:0`; tampouco retoma trabalho automaticamente. Pausa manual, outras falhas, pressão de recursos e cooldown continuam valendo. Desative **Somente gravar**, se necessário, aguarde a proteção permitir e use **Retomar processamento pendente**. Áudio, chunks e checkpoints permanecem inalterados pela verificação. A API correspondente é `POST /api/reconcile-server` com corpo `{}`, sob as mesmas verificações de origem das demais ações locais; não aceita porta/host fornecidos pelo cliente.

## Tests

```bash
python -m unittest discover -s tests -v
python -m py_compile *.py tests/*.py
bash -n start.sh
```

Dashboard behavior tests execute the shipped JavaScript with Node.js (available on PATH); no npm packages are required for these tests.

Tests use synthetic or temporary audio and mocked model outputs; they do not need a real meeting or an Ollama model. Install FFmpeg to run the audio-processing tests.

Context summaries are semantic compression, not a lossless transcript. The original transcript remains the source of truth; automated prompts/tests reduce but cannot eliminate omission risk. See `docs/ARCHITECTURE.md` for the compaction budget and behavior.

## Anotações manuais e organização do dashboard

- O primeiro bloco traz texto livre e checklist: adicione, edite, marque ou remova itens. **Essas anotações não são enviadas ao modelo** nem misturadas ao contexto compartilhado das análises.
- Antes da gravação, o rascunho fica salvo neste navegador. Ao iniciar a reunião ou importar um áudio com sucesso, ele é associado àquela sessão e salvo no `session.json` local. Edições posteriores são salvas automaticamente. Anotações da reunião anterior não são copiadas para a seguinte: use **Novo rascunho** para preparar a próxima.
- Mova os blocos pela alça **Mover** e redimensione pelo canto inferior direito. Isso inclui os blocos principais e as caixas individuais de análises ao vivo/finais dentro dos seus respectivos grupos. Pela alça, use ↑/↓ para mover; pelo canto, use setas para largura/altura e Home para altura automática.
- O layout fica salvo neste navegador, separado das notas. **Restaurar layout padrão** não apaga anotações, contexto nem prompts. Em telas estreitas os blocos ficam empilhados e com altura automática.
- Se outra aba editar a mesma reunião, a interface exige escolher explicitamente uma versão, sem sobrescrever a edição silenciosamente. Falhas de salvamento aparecem no bloco; mantenha a página aberta se o armazenamento do navegador também estiver indisponível.

Os testes de navegador opcionais usam Chrome e Playwright já instalados, sem baixar dependências. Para a integração de UI → HTTP → arquivo → restauração em diretório temporário:

```bash
MEETING_PLAYWRIGHT_MODULE=/caminho/para/playwright python3 -m unittest discover -s tests -p test_browser_roundtrip.py -v
```

O runner `tests/dashboard-workspace.cjs` também testa drag/resize, teclado, layout persistente, polling e viewport estreita; exige `MEETING_TEST_URL` apontando ao servidor de teste e intercepta as APIs com dados sintéticos. Não execute testes de escrita sobre gravações reais. Decisões de escopo: `docs/manual-workspace.md`.

## Privacy and scope

- No cloud LLM, audio upload service, analytics, telemetry, or external relay is used by the app.
- User audio, transcript, analysis JSON, and runtime evidence must never be committed. `.gitignore` excludes the local evidence and meeting-data paths.
- HTTP logs do not include request bodies, prompts, or transcript contents.
- The app is intentionally separate from any existing recorder; `MEETING_AUDIO_SOURCE` is read-only helper reuse.

See `docs/ARCHITECTURE.md`, `CONTRIBUTING.md`, and `SECURITY.md`. An open-source license has not been chosen yet; do not redistribute until the project owner selects one.
