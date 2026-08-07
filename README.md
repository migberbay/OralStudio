# Oral Studio

Oral Studio is a local/LAN practice tool for comparing a spoken reading of a DOCX section with its original text. It stores documents, recordings, transcriptions, comparison settings, and phrase associations locally on the host computer.

## Install on Windows

This project includes a first-time installer for a machine with no Python or Node.js installed.

1. Download or clone this repository.
2. Make sure the computer has internet access and a current [NVIDIA driver](https://www.nvidia.com/en-us/drivers/) if you want GPU transcription.
3. Run `install.cmd` by double-clicking it or from Command Prompt.
4. Allow Windows Package Manager (`winget`) to install Python and Node.js if asked.

The installer checks `nvidia-smi` before installing. If NVIDIA CUDA is unavailable, it prints the official [NVIDIA driver download page](https://www.nvidia.com/en-us/drivers/) and continues with a CPU-compatible installation. It creates a local `.venv`, installs Python and frontend dependencies, and builds the frontend to verify the setup. It requires Windows 10/11 with `winget`; if it is missing, install **App Installer** from the Microsoft Store and run the installer again.

## Start the app

Run:

```cmd
start-dev.cmd
```

This opens separate terminals for the Vite frontend and FastAPI backend. On the host computer, open `https://localhost:5173`. From another trusted device on the same network, open `https://HOST-LAN-IP:5173`.

The first LAN visit shows a browser certificate warning because the app uses a local self-signed HTTPS certificate. Continue only when you recognise the host computer and network.

## First transcription

The speech model is downloaded automatically when the first recording is processed. Model selection is automatic from the largest detected NVIDIA GPU's VRAM:

| Available VRAM | Model |
| --- | --- |
| 7.5 GB or more | `large-v3` |
| 5.5–7.5 GB | `medium` |
| 3.5–5.5 GB | `small` |
| Below 3.5 GB | `base` |
| No compatible GPU | `small` on CPU |

Downloaded models live in `data/models/` and are intentionally ignored by Git.

GPUs with CUDA compute capability below 7.0 use CUDA INT8 instead of FP16, even when they have enough VRAM for a larger model. This supports cards such as the GTX 10-series, which do not provide efficient FP16/Tensor-Core inference.

## Documents and sections

Put working documents under `Content/`, either through the app or directly on disk. DOCX section parsing is designed for the source template used by this project:

- A section heading is text inside a Word text box.
- The text box must include a run sized at 14 pt or larger (Word XML size `w:sz >= 28`; 30 is also accepted).
- All normal paragraphs after that heading belong to the section until the next detected heading.

The heading is shown as the section title, and the complete section is the target for one recording. The parser ignores text-box content when collecting normal body paragraphs, preventing headings from being read twice.

### Using a different title structure

If your DOCX files use a different convention—Word heading styles, bold paragraphs, a different text-box size, or tables—adapt `textbox_title()` in `backend/main.py`. That function is the intentional title-detection boundary. Keep `parse_docx_sections()` responsible for grouping body paragraphs; replace only the rule that returns a title from a paragraph. See [AGENTS.md](AGENTS.md) for debugging guidance.

## Reset local work

Stop both servers, then empty `Content/` and `Recordings/` while keeping the folders themselves. Delete `data/oral_studio.db` to reset all local metadata, associations, settings, and recording links. Keep `data/models/` if you do not want to download the speech model again.

## Privacy and GitHub

The `.gitignore` excludes local recordings, documents, the SQLite database, downloaded models, virtual environments, and frontend dependencies. Add example files deliberately if you want them in the repository.
