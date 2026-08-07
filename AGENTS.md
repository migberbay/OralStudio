# Maintainer and debugging guide

This is a Windows-first local/LAN application. Do not treat it as an internet deployment: the intended workflow is `install.cmd`, then `start-dev.cmd`, with trusted household devices accessing the Vite HTTPS address.

## Project map

- `src/main.js` and `src/style.css`: Vite frontend, recording UI, SSE progress, document comparison, settings, and associations.
- `backend/main.py`: FastAPI API, filesystem sync, SQLite schema, DOCX parsing, transcription, model selection, and text alignment.
- `Content/`: user documents. It is intentionally empty in the repository.
- `Recordings/`: generated audio. It is intentionally empty in the repository.
- `data/oral_studio.db`: generated SQLite state. Never require it to be committed.
- `data/models/`: downloaded Faster-Whisper models. Never commit them.

## Local startup and diagnosis

1. Run `install.cmd` once for dependencies.
2. Run `start-dev.cmd` to launch both services.
3. Frontend: `https://localhost:5173`.
4. Backend health check: `http://127.0.0.1:8000/api/health`.

`start-dev.ps1` must prefer `.venv\Scripts\python.exe`; do not regress it to an arbitrary global Python. The frontend proxy sends API traffic to FastAPI. Vite is HTTPS for LAN microphone access, while the local backend remains HTTP behind that proxy.

If the microphone is unavailable from another device, use the HTTPS Vite URL—not a plain `http://` URL—and accept the local certificate warning once. Confirm both devices are on the same LAN and that the Windows firewall permits port 5173.

## Whisper model selection

At startup, `backend/main.py` uses `nvidia-smi` to detect the largest NVIDIA GPU VRAM capacity and selects a Faster-Whisper model automatically. Never hardcode a GPU model name as the normal default. The selection balances accuracy with VRAM headroom:

- >= 7500 MB: `large-v3`
- >= 5500 MB: `medium`
- >= 3500 MB: `small`
- > 0 MB: `base`
- no detected NVIDIA GPU: `small`, CPU INT8

CUDA compute capability is checked as well: capability 7.0 or newer uses CUDA FP16; older supported GPUs use CUDA `int8_float32` because CTranslate2 rejects inefficient FP16 on pre-Tensor-Core hardware. If a CUDA model still cannot load, the backend retries CUDA INT8 and then a small CPU INT8 model.

`ORAL_STUDIO_WHISPER_MODEL`, `ORAL_STUDIO_WHISPER_DEVICE`, and `ORAL_STUDIO_WHISPER_COMPUTE` are troubleshooting overrides only. Preserve automatic behavior for normal users. GPU transcription is serialised with `_transcription_lock` to prevent concurrent recordings competing for VRAM.

On Windows, `configure_cuda_runtime()` must register CUDA DLL directories from the active virtual environment (`sys.prefix\Lib\site-packages`) as well as user/system site-packages. If CUDA inference fails after model loading, transcription retries with the small CPU INT8 profile and exposes that stage through SSE instead of losing the recording.

## DOCX section parsing

`parse_docx_sections()` reads `word/document.xml` directly. A section begins when `textbox_title()` finds text in `w:txbxContent` with a run size of at least `w:sz=28` (14 pt). The parser then assigns following normal body paragraphs to that section, until the next title. Text-box content is excluded from normal paragraph extraction.

To support another document format, change `textbox_title()` rather than rewriting section grouping. Examples:

- Heading styles: inspect `w:pPr/w:pStyle` and return the paragraph text for approved style IDs.
- Bold headings: inspect `w:rPr/w:b` and require a suitable paragraph-level rule.
- Different text-box typography: change the size threshold or use a font-name check.
- Table-based source material: extend `parse_docx_sections()` to visit table cells in reading order.

Keep returned titles plain text and preserve the existing `section-{n}` identifiers unless a data migration is also made.

## Data integrity rules

- Use the app to rename documents/folders. This preserves stable SQLite file and folder IDs.
- A manual rename in Explorer appears as deletion plus creation and can lose recording/section associations.
- One section has one current recording; uploading a replacement removes the previous audio.
- When a newly uploaded recording completes, orphaned audio and database rows are removed automatically.
- Do not delete `data/oral_studio.db` unless intentionally resetting the project; it contains associations and settings.

## Verification after changes

Run the checks appropriate to the changed area:

```powershell
.\.venv\Scripts\python.exe -m py_compile backend/main.py
node --check src/main.js
$env:Path = 'C:\Program Files\nodejs;' + $env:Path; & 'C:\Program Files\nodejs\npm.cmd' run build
```

For database concerns, use SQLite `PRAGMA integrity_check;` and `PRAGMA foreign_key_check;`. Do not delete user recordings or reset the database merely to make a test pass.
