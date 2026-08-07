from __future__ import annotations

import shutil
import sqlite3
import re
import os
import json
import unicodedata
import site
import queue
import threading
import subprocess
import sys
from difflib import SequenceMatcher
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from text_to_num import Token, find_numbers


PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONTENT_DIR = PROJECT_ROOT / "Content"
RECORDINGS_DIR = PROJECT_ROOT / "Recordings"
DATA_DIR = PROJECT_ROOT / "data"
DATABASE_PATH = DATA_DIR / "oral_studio.db"
MODEL_DIR = DATA_DIR / "models"
CONTENT_DIR.mkdir(exist_ok=True)
RECORDINGS_DIR.mkdir(exist_ok=True)
DATA_DIR.mkdir(exist_ok=True)
MODEL_DIR.mkdir(exist_ok=True)

ALLOWED_AUDIO_TYPES = {
    "audio/webm": ".webm",
    "audio/ogg": ".ogg",
    "audio/mp4": ".m4a",
    "audio/mpeg": ".mp3",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
}
ALLOWED_AUDIO_EXTENSIONS = set(ALLOWED_AUDIO_TYPES.values())
ALLOWED_DOCUMENT_EXTENSIONS = {".doc", ".docx", ".pdf", ".txt", ".md", ".rtf", ".csv", ".json", ".ppt", ".pptx", ".xls", ".xlsx"}
WORD_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
WORD = f"{{{WORD_NS}}}"
NS = {"w": WORD_NS}
def nvidia_smi_executable() -> str | None:
    nvidia_smi = shutil.which("nvidia-smi")
    if not nvidia_smi:
        common_path = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "NVIDIA Corporation/NVSMI/nvidia-smi.exe"
        nvidia_smi = str(common_path) if common_path.exists() else None
    return nvidia_smi


def detect_gpu_vram_mb() -> int:
    """Return the largest NVIDIA GPU's VRAM, or zero when CUDA is unavailable."""
    nvidia_smi = nvidia_smi_executable()
    if not nvidia_smi:
        return 0
    try:
        result = subprocess.run(
            [nvidia_smi, "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=3, check=True,
        )
        values = [int(value.strip()) for value in result.stdout.splitlines() if value.strip().isdigit()]
        return max(values, default=0)
    except (OSError, subprocess.SubprocessError, ValueError):
        return 0


def detect_gpu_compute_capability() -> float:
    """Return the strongest CUDA compute capability reported by NVIDIA, if any."""
    nvidia_smi = nvidia_smi_executable()
    if not nvidia_smi:
        return 0
    try:
        result = subprocess.run(
            [nvidia_smi, "--query-gpu=compute_cap", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=3, check=True,
        )
        values = [float(value.strip()) for value in result.stdout.splitlines() if value.strip()]
        return max(values, default=0)
    except (OSError, subprocess.SubprocessError, ValueError):
        return 0


def choose_whisper_profile(vram_mb: int, compute_capability: float) -> tuple[str, str, str]:
    """Choose a model from VRAM and FP16 capability, leaving headroom for the application."""
    # CTranslate2 deliberately rejects fast FP16 on pre-Tensor-Core GPUs.
    # CUDA INT8 works from compute capability 6.1 and avoids that failure.
    gpu_compute = "float16" if compute_capability >= 7.0 else "int8_float32"
    if vram_mb >= 7500:
        return "large-v3", "cuda", gpu_compute
    if vram_mb >= 5500:
        return "medium", "cuda", gpu_compute
    if vram_mb >= 3500:
        return "small", "cuda", gpu_compute
    if vram_mb > 0:
        return "base", "cuda", gpu_compute
    return "small", "cpu", "int8"


WHISPER_VRAM_MB = detect_gpu_vram_mb()
WHISPER_COMPUTE_CAPABILITY = detect_gpu_compute_capability()
_default_model, _default_device, _default_compute = choose_whisper_profile(WHISPER_VRAM_MB, WHISPER_COMPUTE_CAPABILITY)
# Environment variables remain an escape hatch for troubleshooting, but a
# fresh installation automatically selects the model from detected VRAM.
WHISPER_MODEL_NAME = os.getenv("ORAL_STUDIO_WHISPER_MODEL", _default_model)
WHISPER_DEVICE = os.getenv("ORAL_STUDIO_WHISPER_DEVICE", _default_device)
WHISPER_COMPUTE_TYPE = os.getenv("ORAL_STUDIO_WHISPER_COMPUTE", _default_compute)
WHISPER_SELECTION = "environment override" if any(os.getenv(name) for name in ("ORAL_STUDIO_WHISPER_MODEL", "ORAL_STUDIO_WHISPER_DEVICE", "ORAL_STUDIO_WHISPER_COMPUTE")) else "automatic VRAM/capability selection"
print(f"Whisper profile: {WHISPER_MODEL_NAME} / {WHISPER_DEVICE} / {WHISPER_COMPUTE_TYPE} (GPU VRAM: {WHISPER_VRAM_MB} MB, compute capability: {WHISPER_COMPUTE_CAPABILITY or 'unavailable'})")
_whisper_model = None
_cuda_dll_handles = []
_progress_subscribers: dict[str, list[queue.Queue[dict[str, object]]]] = {}
_progress_lock = threading.Lock()
_transcription_lock = threading.Lock()
DEFAULT_MATCH_SETTINGS = {
    "single_word_threshold": 0.78,
    "split_merge_threshold": 0.93,
    "phonetic_threshold": 0.65,
    "max_word_span": 3,
}


def configure_cuda_runtime() -> None:
    """Expose pip-installed CUDA DLLs to CTranslate2 on Windows."""
    if os.name != "nt":
        return
    package_roots = {Path(site.getusersitepackages()), Path(sys.prefix) / "Lib/site-packages"}
    try:
        package_roots.update(Path(directory) for directory in site.getsitepackages())
    except AttributeError:
        pass
    dll_directories = []
    for relative in ("nvidia/cublas/bin", "nvidia/cudnn/bin", "nvidia/cuda_nvrtc/bin", "nvidia/cuda_runtime/bin"):
        for package_root in package_roots:
            directory = package_root / relative
            if directory.exists() and str(directory) not in dll_directories:
                dll_directories.append(str(directory))
                _cuda_dll_handles.append(os.add_dll_directory(str(directory)))
    if dll_directories:
        os.environ["PATH"] = os.pathsep.join(dll_directories) + os.pathsep + os.environ.get("PATH", "")


configure_cuda_runtime()

app = FastAPI(title="Oral Studio Local API")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_methods=["*"],
    allow_headers=["*"],
)


class CreateContentItem(BaseModel):
    parent_id: str = ""
    name: str
    type: str


class RenameContentItem(BaseModel):
    item_id: str
    new_name: str


class DeleteContentItem(BaseModel):
    item_id: str


class CreateComparisonAlias(BaseModel):
    source_phrase: str
    spoken_phrase: str


class UpdateComparisonAlias(BaseModel):
    source_phrase: str
    spoken_phrase: str


class UpdateComparisonSettings(BaseModel):
    single_word_threshold: float
    split_merge_threshold: float
    phonetic_threshold: float
    max_word_span: int


def database_connection() -> sqlite3.Connection:
    connection = sqlite3.connect(DATABASE_PATH)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def comparison_settings(connection: sqlite3.Connection) -> dict[str, object]:
    row = connection.execute("SELECT * FROM comparison_settings WHERE id = 1").fetchone()
    if row is None:
        return DEFAULT_MATCH_SETTINGS.copy()
    return {
        "single_word_threshold": float(row["single_word_threshold"]),
        "split_merge_threshold": float(row["split_merge_threshold"]),
        "phonetic_threshold": float(row["phonetic_threshold"]),
        "max_word_span": int(row["max_word_span"]),
    }


def initialize_database() -> None:
    with database_connection() as connection:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS files (
                id INTEGER PRIMARY KEY,
                folder_id INTEGER NOT NULL REFERENCES folders(id) ON DELETE CASCADE,
                name TEXT NOT NULL,
                extension TEXT NOT NULL,
                modified_at TEXT NOT NULL,
                UNIQUE(folder_id, name)
            );
            CREATE TABLE IF NOT EXISTS folders (
                id INTEGER PRIMARY KEY,
                parent_id INTEGER REFERENCES folders(id) ON DELETE CASCADE,
                name TEXT NOT NULL,
                modified_at TEXT NOT NULL,
                UNIQUE(parent_id, name)
            );
            CREATE TABLE IF NOT EXISTS sections (
                id INTEGER PRIMARY KEY,
                file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
                section_key TEXT NOT NULL,
                title TEXT NOT NULL,
                section_text TEXT NOT NULL,
                UNIQUE(file_id, section_key)
            );
            CREATE TABLE IF NOT EXISTS recordings (
                id TEXT PRIMARY KEY,
                filename TEXT NOT NULL UNIQUE,
                file_id INTEGER REFERENCES files(id) ON DELETE SET NULL,
                section_id INTEGER REFERENCES sections(id) ON DELETE SET NULL,
                created_at TEXT NOT NULL,
                mime_type TEXT NOT NULL,
                transcript_raw TEXT,
                transcript_text TEXT,
                transcript_status TEXT NOT NULL DEFAULT 'pending',
                transcription_error TEXT,
                transcript_language TEXT,
                match_score REAL,
                match_alignment TEXT,
                transcription_progress INTEGER NOT NULL DEFAULT 0,
                transcription_stage TEXT
            );
            CREATE TABLE IF NOT EXISTS comparison_aliases (
                id INTEGER PRIMARY KEY,
                source_phrase TEXT NOT NULL,
                spoken_phrase TEXT NOT NULL,
                source_key TEXT NOT NULL,
                spoken_key TEXT NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(source_key, spoken_key)
            );
            CREATE TABLE IF NOT EXISTS comparison_settings (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                single_word_threshold REAL NOT NULL,
                split_merge_threshold REAL NOT NULL,
                phonetic_threshold REAL NOT NULL,
                max_word_span INTEGER NOT NULL,
                allow_se_verb_contractions INTEGER NOT NULL
            );
            """
        )
        connection.execute(
            """INSERT OR IGNORE INTO comparison_settings
               (id, single_word_threshold, split_merge_threshold, phonetic_threshold, max_word_span, allow_se_verb_contractions)
               VALUES (1, ?, ?, ?, ?, 0)""",
            (*DEFAULT_MATCH_SETTINGS.values(),),
        )
        file_columns = {row["name"] for row in connection.execute("PRAGMA table_info(files)")}
        if "folder_id" not in file_columns:
            # Version 1 stored absolute-in-workspace path strings. Convert it
            # once to stable parent/child references while preserving file IDs,
            # which keeps sections and recordings linked to their document.
            legacy_folders = connection.execute(
                "SELECT id, relative_path, name, parent_path, modified_at FROM folders ORDER BY length(relative_path), relative_path"
            ).fetchall()
            legacy_files = connection.execute(
                "SELECT id, relative_path, name, extension, modified_at FROM files"
            ).fetchall()
            connection.commit()
            connection.execute("PRAGMA foreign_keys = OFF")
            connection.executescript(
                """
                CREATE TABLE folders_new (
                    id INTEGER PRIMARY KEY,
                    parent_id INTEGER REFERENCES folders_new(id) ON DELETE CASCADE,
                    name TEXT NOT NULL,
                    modified_at TEXT NOT NULL,
                    UNIQUE(parent_id, name)
                );
                CREATE TABLE files_new (
                    id INTEGER PRIMARY KEY,
                    folder_id INTEGER NOT NULL REFERENCES folders_new(id) ON DELETE CASCADE,
                    name TEXT NOT NULL,
                    extension TEXT NOT NULL,
                    modified_at TEXT NOT NULL,
                    UNIQUE(folder_id, name)
                );
                """
            )
            folder_ids = {row["relative_path"]: row["id"] for row in legacy_folders}
            for folder in legacy_folders:
                parent_id = None if folder["relative_path"] == "" else folder_ids.get(folder["parent_path"])
                connection.execute(
                    "INSERT INTO folders_new (id, parent_id, name, modified_at) VALUES (?, ?, ?, ?)",
                    (folder["id"], parent_id, folder["name"], folder["modified_at"]),
                )
            for file in legacy_files:
                parent_path = file["relative_path"].rsplit("/", 1)[0] if "/" in file["relative_path"] else ""
                folder_id = folder_ids.get(parent_path)
                if folder_id is not None:
                    connection.execute(
                        "INSERT INTO files_new (id, folder_id, name, extension, modified_at) VALUES (?, ?, ?, ?, ?)",
                        (file["id"], folder_id, file["name"], file["extension"], file["modified_at"]),
                    )
            connection.execute("DROP TABLE files")
            connection.execute("DROP TABLE folders")
            connection.execute("ALTER TABLE folders_new RENAME TO folders")
            connection.execute("ALTER TABLE files_new RENAME TO files")
            connection.commit()
            connection.execute("PRAGMA foreign_keys = ON")
        recording_columns = {row["name"] for row in connection.execute("PRAGMA table_info(recordings)")}
        if "section_id" not in recording_columns:
            # Migrate the early paragraph-level schema without discarding any
            # saved audio. Existing links are promoted to their parent section.
            connection.commit()
            connection.execute("PRAGMA foreign_keys = OFF")
            has_paragraphs = connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'paragraphs'").fetchone()
            if has_paragraphs:
                connection.execute(
                    """
                    INSERT OR IGNORE INTO sections (file_id, section_key, title, section_text)
                    SELECT file_id, section_key, section_key, '' FROM paragraphs
                    """
                )
            connection.execute(
                """
                CREATE TABLE recordings_new (
                    id TEXT PRIMARY KEY,
                    filename TEXT NOT NULL UNIQUE,
                    file_id INTEGER REFERENCES files(id) ON DELETE SET NULL,
                    section_id INTEGER REFERENCES sections(id) ON DELETE SET NULL,
                    created_at TEXT NOT NULL,
                    mime_type TEXT NOT NULL,
                    transcript_raw TEXT,
                    transcript_text TEXT,
                    transcript_status TEXT NOT NULL DEFAULT 'pending',
                    transcription_error TEXT,
                    transcript_language TEXT
                )
                """
            )
            if has_paragraphs:
                connection.execute(
                    """
                    INSERT INTO recordings_new (id, filename, file_id, section_id, created_at, mime_type)
                    SELECT recordings.id, recordings.filename, recordings.file_id, sections.id, recordings.created_at, recordings.mime_type
                    FROM recordings
                    LEFT JOIN paragraphs ON paragraphs.id = recordings.paragraph_id
                    LEFT JOIN sections ON sections.file_id = paragraphs.file_id AND sections.section_key = paragraphs.section_key
                    """
                )
            else:
                connection.execute("INSERT INTO recordings_new (id, filename, file_id, created_at, mime_type) SELECT id, filename, file_id, created_at, mime_type FROM recordings")
            connection.execute("DROP TABLE recordings")
            if has_paragraphs:
                connection.execute("DROP TABLE paragraphs")
            connection.execute("ALTER TABLE recordings_new RENAME TO recordings")
            connection.commit()
            connection.execute("PRAGMA foreign_keys = ON")
        recording_columns = {row["name"] for row in connection.execute("PRAGMA table_info(recordings)")}
        for column, definition in {
            "transcript_raw": "TEXT",
            "transcript_text": "TEXT",
            "transcript_status": "TEXT NOT NULL DEFAULT 'pending'",
            "transcription_error": "TEXT",
            "transcript_language": "TEXT",
            "match_score": "REAL",
            "match_alignment": "TEXT",
            "transcription_progress": "INTEGER NOT NULL DEFAULT 0",
            "transcription_stage": "TEXT",
        }.items():
            if column not in recording_columns:
                connection.execute(f"ALTER TABLE recordings ADD COLUMN {column} {definition}")


initialize_database()


def content_path(item_id: str) -> Path:
    """Resolve a relative Content id without allowing path traversal."""
    relative = item_id.replace("\\", "/").strip("/")
    candidate = (CONTENT_DIR / relative).resolve()
    try:
        candidate.relative_to(CONTENT_DIR.resolve())
    except ValueError as error:
        raise HTTPException(status_code=400, detail="Invalid Content path.") from error
    return candidate


def valid_name(name: str) -> str:
    clean = name.strip()
    if not clean or clean in {".", ".."} or "/" in clean or "\\" in clean:
        raise HTTPException(status_code=400, detail="Names must be a single non-empty filename.")
    if any(character in clean for character in '<>:\"|?*'):
        raise HTTPException(status_code=400, detail="Name contains a character Windows cannot use.")
    return clean


def content_node(path: Path, file_ids: dict[str, int] | None = None) -> dict:
    relative_id = "" if path == CONTENT_DIR else path.relative_to(CONTENT_DIR).as_posix()
    node = {"id": relative_id, "name": path.name if path != CONTENT_DIR else "Content", "type": "folder" if path.is_dir() else "file"}
    if path.is_file() and file_ids is not None:
        node["database_id"] = file_ids.get(relative_id)
    if path.is_dir():
        children = [child for child in path.iterdir() if not child.is_symlink()]
        children.sort(key=lambda child: (not child.is_dir(), child.name.casefold()))
        node["open"] = True
        node["children"] = [content_node(child, file_ids) for child in children]
    return node


def relative_content_path(path: Path) -> str:
    return path.resolve().relative_to(CONTENT_DIR.resolve()).as_posix()


def upsert_content_file(connection: sqlite3.Connection, path: Path) -> int:
    modified_at = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat()
    folder_id = upsert_content_folder(connection, path.parent)
    connection.execute(
        """
        INSERT INTO files (folder_id, name, extension, modified_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(folder_id, name) DO UPDATE SET
            extension = excluded.extension, modified_at = excluded.modified_at
        """,
        (folder_id, path.name, path.suffix.lower(), modified_at),
    )
    row = connection.execute("SELECT id FROM files WHERE folder_id = ? AND name = ?", (folder_id, path.name)).fetchone()
    return int(row["id"])


def upsert_content_folder(connection: sqlite3.Connection, path: Path) -> int:
    modified_at = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat()
    if path == CONTENT_DIR:
        row = connection.execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = ?", (CONTENT_DIR.name,)).fetchone()
        if row:
            connection.execute("UPDATE folders SET modified_at = ? WHERE id = ?", (modified_at, row["id"]))
            return int(row["id"])
        connection.execute("INSERT INTO folders (parent_id, name, modified_at) VALUES (NULL, ?, ?)", (CONTENT_DIR.name, modified_at))
        return int(connection.execute("SELECT last_insert_rowid() AS id").fetchone()["id"])
    parent_id = upsert_content_folder(connection, path.parent)
    connection.execute(
        """INSERT INTO folders (parent_id, name, modified_at)
           VALUES (?, ?, ?)
           ON CONFLICT(parent_id, name) DO UPDATE SET modified_at = excluded.modified_at""",
        (parent_id, path.name, modified_at),
    )
    row = connection.execute("SELECT id FROM folders WHERE parent_id = ? AND name = ?", (parent_id, path.name)).fetchone()
    return int(row["id"])


def sync_content_files() -> None:
    with database_connection() as connection:
        directories = [CONTENT_DIR, *[item for item in CONTENT_DIR.rglob("*") if item.is_dir() and not item.is_symlink()]]
        files = [item for item in CONTENT_DIR.rglob("*") if item.is_file() and not item.is_symlink()]
        folder_ids = {upsert_content_folder(connection, path) for path in directories}
        file_ids = {upsert_content_file(connection, path) for path in files}
        root_id = upsert_content_folder(connection, CONTENT_DIR)
        for row in connection.execute("SELECT id FROM files").fetchall():
            if row["id"] not in file_ids:
                connection.execute("DELETE FROM files WHERE id = ?", (row["id"],))
        for row in connection.execute("SELECT id FROM folders").fetchall():
            if row["id"] != root_id and row["id"] not in folder_ids:
                connection.execute("DELETE FROM folders WHERE id = ?", (row["id"],))


def attach_section_ids(document: dict, path: Path) -> dict:
    with database_connection() as connection:
        file_id = upsert_content_file(connection, path)
        for section in document["sections"]:
            section_text = "\n".join("".join(run["text"] for run in block["runs"]) for block in section["blocks"])
            connection.execute(
                """
                INSERT INTO sections (file_id, section_key, title, section_text)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(file_id, section_key) DO UPDATE SET title = excluded.title, section_text = excluded.section_text
                """,
                (file_id, section["id"], section["title"], section_text),
            )
            row = connection.execute("SELECT id FROM sections WHERE file_id = ? AND section_key = ?", (file_id, section["id"])).fetchone()
            section["database_id"] = int(row["id"])
        document["file_id"] = file_id
    return document


def persisted_folder_id(connection: sqlite3.Connection, path: Path) -> int | None:
    if path == CONTENT_DIR:
        row = connection.execute("SELECT id FROM folders WHERE parent_id IS NULL AND name = ?", (CONTENT_DIR.name,)).fetchone()
        return int(row["id"]) if row else None
    parent_id = persisted_folder_id(connection, path.parent)
    if parent_id is None:
        return None
    row = connection.execute("SELECT id FROM folders WHERE parent_id = ? AND name = ?", (parent_id, path.name)).fetchone()
    return int(row["id"]) if row else None


def update_database_after_rename(source: Path, destination: Path, was_directory: bool) -> None:
    with database_connection() as connection:
        if was_directory:
            folder_id = persisted_folder_id(connection, source)
            if folder_id is not None:
                connection.execute("UPDATE folders SET name = ? WHERE id = ?", (destination.name, folder_id))
        else:
            folder_id = persisted_folder_id(connection, source.parent)
            if folder_id is not None:
                connection.execute("UPDATE files SET name = ? WHERE folder_id = ? AND name = ?", (destination.name, folder_id, source.name))


def remove_database_item(target: Path, was_directory: bool) -> None:
    with database_connection() as connection:
        if was_directory:
            folder_id = persisted_folder_id(connection, target)
            if folder_id is not None:
                connection.execute("DELETE FROM folders WHERE id = ?", (folder_id,))
        else:
            folder_id = persisted_folder_id(connection, target.parent)
            if folder_id is not None:
                connection.execute("DELETE FROM files WHERE folder_id = ? AND name = ?", (folder_id, target.name))


def run_text(run: ET.Element) -> str:
    pieces: list[str] = []
    for child in run:
        if child.tag == f"{WORD}t":
            pieces.append(child.text or "")
        elif child.tag in {f"{WORD}tab"}:
            pieces.append("\t")
        elif child.tag in {f"{WORD}br", f"{WORD}cr"}:
            pieces.append("\n")
    return "".join(pieces)


def parse_run(run: ET.Element) -> dict | None:
    text = run_text(run)
    if not text:
        return None
    properties = run.find("w:rPr", NS)
    style: dict[str, str | bool | float] = {}
    if properties is not None:
        if properties.find("w:b", NS) is not None:
            style["bold"] = True
        if properties.find("w:i", NS) is not None:
            style["italic"] = True
        underline = properties.find("w:u", NS)
        if underline is not None and underline.get(f"{WORD}val", "single") != "none":
            style["underline"] = True
        color = properties.find("w:color", NS)
        if color is not None and color.get(f"{WORD}val") not in {None, "auto"}:
            style["color"] = f"#{color.get(f'{WORD}val')}"
        highlight = properties.find("w:highlight", NS)
        if highlight is not None and highlight.get(f"{WORD}val") not in {None, "none"}:
            style["highlight"] = highlight.get(f"{WORD}val")
        fonts = properties.find("w:rFonts", NS)
        if fonts is not None:
            font = fonts.get(f"{WORD}ascii") or fonts.get(f"{WORD}hAnsi")
            if font:
                style["font"] = font
        size = properties.find("w:sz", NS)
        if size is not None:
            try:
                style["size_pt"] = int(size.get(f"{WORD}val", "22")) / 2
            except ValueError:
                pass
    return {"text": text, "style": style}


def paragraph_runs(paragraph: ET.Element) -> list[dict]:
    runs: list[dict] = []

    def visit(element: ET.Element) -> None:
        if element.tag == f"{WORD}txbxContent":
            return
        if element.tag == f"{WORD}r":
            parsed = parse_run(element)
            if parsed:
                runs.append(parsed)
            return
        for child in element:
            visit(child)

    for child in paragraph:
        visit(child)
    return runs


def parse_paragraph(paragraph: ET.Element) -> dict | None:
    runs = paragraph_runs(paragraph)
    if not runs or not "".join(run["text"] for run in runs).strip():
        return None
    properties = paragraph.find("w:pPr", NS)
    result: dict = {"type": "paragraph", "runs": runs}
    if properties is not None:
        alignment = properties.find("w:jc", NS)
        if alignment is not None:
            result["align"] = alignment.get(f"{WORD}val", "left")
        indent = properties.find("w:ind", NS)
        if indent is not None:
            try:
                result["indent_pt"] = round(int(indent.get(f"{WORD}left", "0")) / 20, 1)
            except ValueError:
                pass
        spacing = properties.find("w:spacing", NS)
        if spacing is not None:
            try:
                result["space_after_pt"] = round(int(spacing.get(f"{WORD}after", "0")) / 20, 1)
            except ValueError:
                pass
        result["is_list"] = properties.find("w:numPr", NS) is not None
    return result


def textbox_title(paragraph: ET.Element) -> str | None:
    candidates: list[str] = []
    for textbox in paragraph.findall(".//w:txbxContent", NS):
        text = " ".join("".join(textbox.itertext()).split())
        sizes = []
        for run in textbox.findall(".//w:r", NS):
            size = run.find("w:rPr/w:sz", NS)
            if size is not None:
                try:
                    sizes.append(int(size.get(f"{WORD}val", "0")))
                except ValueError:
                    pass
        # 28 half-points is 14 pt. A few source documents use 30 for a
        # document-level section title, so it is intentionally included.
        if text and sizes and max(sizes) >= 28:
            candidates.append(text)
    return next(iter(dict.fromkeys(candidates)), None)


def parse_docx_sections(path: Path) -> dict:
    try:
        with ZipFile(path) as archive:
            root = ET.fromstring(archive.read("word/document.xml"))
    except (BadZipFile, KeyError, ET.ParseError) as error:
        raise HTTPException(status_code=422, detail="The DOCX file could not be parsed.") from error

    body = root.find(".//w:body", NS)
    if body is None:
        raise HTTPException(status_code=422, detail="The DOCX file does not contain a document body.")
    sections: list[dict] = []
    current_section: dict | None = None

    def process_paragraph(paragraph: ET.Element) -> None:
        nonlocal current_section
        title = textbox_title(paragraph)
        if title:
            current_section = {"id": f"section-{len(sections) + 1}", "title": title, "blocks": []}
            sections.append(current_section)
            return
        block = parse_paragraph(paragraph)
        if current_section is not None and block:
            current_section["blocks"].append(block)

    for child in body:
        if child.tag == f"{WORD}p":
            process_paragraph(child)
        elif child.tag == f"{WORD}tbl":
            for paragraph in child.findall(".//w:p", NS):
                process_paragraph(paragraph)

    return {"id": path.resolve().relative_to(CONTENT_DIR.resolve()).as_posix(), "name": path.name, "title": path.stem, "sections": sections}


def cleaned_transcript(text: str) -> str:
    """Remove obvious spoken fillers without altering meaningful wording."""
    cleaned = re.sub(r"\b(?:eh+|ehm+|em+|mmm+|um+|hmm+)\b[\s,;]*", "", text, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+([,.;:!?])", r"\1", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    return cleaned.strip()


SHORT_GRAMMAR_WORDS = {"al", "el", "la", "del", "de", "en", "un", "una"}


class AlignmentNumberToken(Token):
    """Minimal text2num token adapter that retains token offsets."""

    def __init__(self, text: str):
        self._text = text

    def text(self) -> str:
        return self._text


def alignment_tokens(text: str) -> list[tuple[str, str]]:
    """Return display spans paired with normalized keys, including Spanish numbers."""
    raw_tokens: list[tuple[str, str]] = []
    for token in re.findall(r"[^\W_]+(?:['’][^\W_]+)?", text, flags=re.UNICODE):
        normalized = unicodedata.normalize("NFD", token.casefold())
        normalized = "".join(character for character in normalized if unicodedata.category(character) != "Mn")
        if normalized:
            raw_tokens.append((token, normalized))
    occurrences = find_numbers([AlignmentNumberToken(display) for display, _ in raw_tokens], "es")
    starts = {occurrence.start: occurrence for occurrence in occurrences}
    tokens: list[tuple[str, str]] = []
    index = 0
    while index < len(raw_tokens):
        occurrence = starts.get(index)
        if occurrence is not None:
            value = occurrence.value
            numeric = str(int(value)) if float(value).is_integer() else str(value)
            tokens.append((" ".join(display for display, _ in raw_tokens[index:occurrence.end]), f"number:{numeric}"))
            index = occurrence.end
            continue
        display, normalized = raw_tokens[index]
        tokens.append((display, f"number:{int(normalized)}" if normalized.isdigit() else normalized))
        index += 1
    return tokens


def align_transcript(source_text: str, spoken_text: str) -> tuple[float, list[dict[str, str]]]:
    """Align source and spoken words so an omission does not break later matches."""
    source = alignment_tokens(source_text)
    spoken = alignment_tokens(spoken_text)
    rows, columns = len(source), len(spoken)
    matrix = [[0] * (columns + 1) for _ in range(rows + 1)]
    for index in range(rows + 1):
        matrix[index][0] = index
    for index in range(columns + 1):
        matrix[0][index] = index
    for source_index in range(1, rows + 1):
        for spoken_index in range(1, columns + 1):
            substitution = 0 if source[source_index - 1][1] == spoken[spoken_index - 1][1] else 1
            matrix[source_index][spoken_index] = min(
                matrix[source_index - 1][spoken_index] + 1,
                matrix[source_index][spoken_index - 1] + 1,
                matrix[source_index - 1][spoken_index - 1] + substitution,
            )

    alignment: list[dict[str, str]] = []
    source_index, spoken_index = rows, columns
    while source_index or spoken_index:
        if source_index and spoken_index and source[source_index - 1][1] == spoken[spoken_index - 1][1] and matrix[source_index][spoken_index] == matrix[source_index - 1][spoken_index - 1]:
            alignment.append({"kind": "match", "text": spoken[spoken_index - 1][0]})
            source_index -= 1
            spoken_index -= 1
        elif source_index and (not spoken_index or matrix[source_index][spoken_index] == matrix[source_index - 1][spoken_index] + 1):
            alignment.append({"kind": "missing", "text": source[source_index - 1][0]})
            source_index -= 1
        elif spoken_index and (not source_index or matrix[source_index][spoken_index] == matrix[source_index][spoken_index - 1] + 1):
            alignment.append({"kind": "extra", "text": spoken[spoken_index - 1][0]})
            spoken_index -= 1
        else:
            # A substitution is represented as the expected word and the
            # spoken word, both highlighted as needing attention.
            alignment.append({"kind": "extra", "text": spoken[spoken_index - 1][0]})
            alignment.append({"kind": "missing", "text": source[source_index - 1][0]})
            source_index -= 1
            spoken_index -= 1
    alignment.reverse()
    denominator = max(rows, columns, 1)
    score = round(max(0, 100 * (1 - matrix[rows][columns] / denominator)), 1)
    return score, alignment


def alias_aware_tokens(text: str, aliases: list[sqlite3.Row], side: str) -> list[dict[str, str]]:
    """Collapse saved equivalent phrases into a shared comparison token."""
    base = [{"text": display, "key": key} for display, key in alignment_tokens(text)]
    patterns = []
    for alias in aliases:
        phrase = alias["source_key"] if side == "source" else alias["spoken_key"]
        keys = phrase.split()
        if keys:
            patterns.append((keys, f"alias:{alias['id']}"))
    patterns.sort(key=lambda item: len(item[0]), reverse=True)
    result: list[dict[str, str]] = []
    index = 0
    while index < len(base):
        match = next((item for item in patterns if [word["key"] for word in base[index:index + len(item[0])] ] == item[0]), None)
        if match:
            count, key = len(match[0]), match[1]
            result.append({"text": " ".join(word["text"] for word in base[index:index + count]), "key": key})
            index += count
        else:
            result.append(base[index])
            index += 1
    return result


def spanish_stem(key: str) -> str:
    """A deliberately small, conservative stemmer for common Spanish forms."""
    for ending in ("amientos", "imientos", "aciones", "adores", "adoras", "idades", "ación", "mente", "ados", "adas", "idos", "idas", "es", "os", "as", "o", "a"):
        if key.endswith(ending) and len(key) - len(ending) >= 5:
            return key[:-len(ending)]
    return key


def spanish_sound_skeleton(key: str) -> str:
    """Approximate consonant sound shape without claiming semantic equivalence."""
    simplified = key.replace("qu", "k").replace("gu", "g").replace("ll", "y")
    simplified = simplified.replace("v", "b").replace("z", "s").replace("c", "k")
    simplified = re.sub(r"[aeiouü]", "", simplified)
    return re.sub(r"(.)\1+", r"\1", simplified)


def merged_token(tokens: list[dict[str, str]]) -> dict[str, object]:
    """Render a matched word span as one selectable comparison item."""
    first = tokens[0]
    return {
        "text": " ".join(str(token["text"]) for token in tokens),
        "key": "".join(str(token["key"]) for token in tokens),
        "chunk": first.get("chunk"),
        "weight": sum(int(token.get("weight", 1)) for token in tokens),
        "parts": [part for token in tokens for part in token.get("parts", [str(token["key"])])],
    }


def probable_match(source_tokens: list[dict[str, str]], spoken_tokens: list[dict[str, str]], settings: dict[str, object]) -> tuple[float, str] | None:
    """Return a high-confidence non-exact Spanish word/phrase match.

    The guardrails intentionally favour false negatives: uncertain wording
    remains an error instead of receiving credit automatically.
    """
    source = merged_token(source_tokens)
    spoken = merged_token(spoken_tokens)
    source_key, spoken_key = str(source["key"]), str(spoken["key"])
    if source_key == spoken_key:
        return 1.0, "split or merged wording"
    if source_key.startswith("alias:") or spoken_key.startswith("alias:"):
        return None
    if source_key in SHORT_GRAMMAR_WORDS and spoken_key in SHORT_GRAMMAR_WORDS and SequenceMatcher(None, source_key, spoken_key).ratio() >= 0.5:
        return 0.65, "very similar short grammar word"
    if min(len(source_key), len(spoken_key)) < 4:
        return None
    # SequenceMatcher is intentionally reserved for plausible candidates.
    # Without this cheap shared-sound/spelling gate, long recordings would
    # compare every word window to every other word window.
    shorter, longer = sorted((source_key, spoken_key), key=len)
    if shorter not in longer:
        source_trigrams = {source_key[index:index + 3] for index in range(len(source_key) - 2)}
        spoken_trigrams = {spoken_key[index:index + 3] for index in range(len(spoken_key) - 2)}
        if not source_trigrams.intersection(spoken_trigrams) and sorted(spanish_sound_skeleton(source_key)) != sorted(spanish_sound_skeleton(spoken_key)):
            return None
    if len(source_tokens) == len(spoken_tokens) == 1 and spanish_stem(source_key) == spanish_stem(spoken_key):
        return 0.97, "same Spanish word form"
    similarity = SequenceMatcher(None, source_key, spoken_key).ratio()
    source_word_count = sum(int(token.get("weight", 1)) for token in source_tokens)
    spoken_word_count = sum(int(token.get("weight", 1)) for token in spoken_tokens)
    grouped = source_word_count > 1 or spoken_word_count > 1
    if grouped:
        # A whole phrase with one omitted article can look deceptively close
        # when concatenated. Only grant automatic credit for actual word
        # splitting/merging: one word against a short word span, at a stricter
        # threshold. Longer paraphrases belong in the user-confirmed library.
        if min(source_word_count, spoken_word_count) != 1:
            return None
        source_parts = [part for token in source_tokens for part in token.get("parts", [str(token["key"])])]
        spoken_parts = [part for token in spoken_tokens for part in token.get("parts", [str(token["key"])])]
        # Do not disguise an independently omitted/added word (for example,
        # "iniciará" → "iniciará a") as a split-word match.
        if any(
            source_part == spoken_part or spanish_stem(source_part) == spanish_stem(spoken_part)
            for source_part in source_parts for spoken_part in spoken_parts
        ):
            return None
        if similarity >= float(settings["split_merge_threshold"]):
            return similarity, "split or merged wording"
        return None
    if not grouped and similarity >= float(settings["single_word_threshold"]):
        return similarity, "very similar spelling or sound"
    if not grouped and min(len(source_key), len(spoken_key)) >= 5 and similarity >= 0.80 and spanish_sound_skeleton(source_key) == spanish_sound_skeleton(spoken_key):
        return similarity, "very similar Spanish sound"
    if not grouped and min(len(source_key), len(spoken_key)) >= 5 and similarity >= float(settings["phonetic_threshold"]) and sorted(spanish_sound_skeleton(source_key)) == sorted(spanish_sound_skeleton(spoken_key)):
        return similarity, "similar Spanish sound pattern"
    return None


def align_token_lists(source: list[dict[str, str]], spoken: list[dict[str, str]], settings: dict[str, object], allow_probable: bool = True) -> tuple[float, list[dict[str, object]]]:
    """Align exact and high-confidence fuzzy spans, including 1↔2/3 words."""
    rows, columns = len(source), len(spoken)
    infinity = float("inf")
    matrix = [[infinity] * (columns + 1) for _ in range(rows + 1)]
    previous: list[list[tuple[int, int, dict[str, object]] | None]] = [[None] * (columns + 1) for _ in range(rows + 1)]
    matrix[0][0] = 0

    def consider(next_source: int, next_spoken: int, cost: float, source_index: int, spoken_index: int, operation: dict[str, object]) -> None:
        candidate = matrix[source_index][spoken_index] + cost
        if candidate < matrix[next_source][next_spoken]:
            matrix[next_source][next_spoken] = candidate
            previous[next_source][next_spoken] = (source_index, spoken_index, operation)

    for source_index in range(rows + 1):
        for spoken_index in range(columns + 1):
            if matrix[source_index][spoken_index] == infinity:
                continue
            if source_index < rows:
                consider(source_index + 1, spoken_index, 1, source_index, spoken_index, {"kind": "missing", "source": source[source_index]})
            if spoken_index < columns:
                consider(source_index, spoken_index + 1, 1, source_index, spoken_index, {"kind": "extra", "spoken": spoken[spoken_index]})
            max_source_span = min(int(settings["max_word_span"]) if allow_probable else 1, rows - source_index)
            max_spoken_span = min(int(settings["max_word_span"]) if allow_probable else 1, columns - spoken_index)
            for source_count in range(1, max_source_span + 1):
                source_span = source[source_index:source_index + source_count]
                if len({token.get("chunk") for token in source_span}) > 1:
                    break
                for spoken_count in range(1, max_spoken_span + 1):
                    spoken_span = spoken[spoken_index:spoken_index + spoken_count]
                    if source_count == spoken_count == 1 and source_span[0]["key"] == spoken_span[0]["key"]:
                        consider(source_index + 1, spoken_index + 1, 0, source_index, spoken_index, {"kind": "match", "source": source_span[0], "spoken": spoken_span[0]})
                        continue
                    # Same-sized multi-word spans are already covered by the
                    # individual exact/fuzzy operations. Skipping an exactly
                    # equal grouped span prevents ordinary green text from
                    # being needlessly labelled as pink.
                    if source_count == spoken_count and source_count > 1:
                        if merged_token(source_span)["key"] == merged_token(spoken_span)["key"]:
                            continue
                    if not allow_probable:
                        continue
                    candidate = probable_match(source_span, spoken_span, settings)
                    if candidate is None:
                        continue
                    confidence, reason = candidate
                    consider(source_index + source_count, spoken_index + spoken_count, 0, source_index, spoken_index, {
                        "kind": "probable", "source": merged_token(source_span), "spoken": merged_token(spoken_span), "confidence": round(confidence * 100), "reason": reason,
                    })

    operations: list[dict[str, object]] = []
    source_index, spoken_index = rows, columns
    while source_index or spoken_index:
        step = previous[source_index][spoken_index]
        if step is None:
            break
        source_index, spoken_index, operation = step
        operations.append(operation)
    return matrix[rows][columns], list(reversed(operations))


def align_transcript_chunked(source_text: str, spoken_text: str, aliases: list[sqlite3.Row], settings: dict[str, object] | None = None) -> tuple[float, dict[str, object]]:
    """Use document paragraphs/sentences as independent feedback chunks."""
    settings = settings or DEFAULT_MATCH_SETTINGS
    raw_chunks: list[str] = []
    for paragraph in (item.strip() for item in source_text.splitlines() if item.strip()):
        current = ""
        for sentence in re.split(r"(?<=[.!?])\s+", paragraph):
            candidate = f"{current} {sentence}".strip()
            if current and len(alignment_tokens(candidate)) > 70:
                raw_chunks.append(current); current = sentence
            else:
                current = candidate
        if current: raw_chunks.append(current)
    raw_chunks = raw_chunks or [source_text]
    chunks = [alias_aware_tokens(chunk, aliases, "source") for chunk in raw_chunks]
    source = [{**word, "chunk": str(index)} for index, chunk in enumerate(chunks) for word in chunk]
    spoken = alias_aware_tokens(spoken_text, aliases, "spoken")
    # First make the inexpensive exact-word pass that assigns speech to the
    # right source paragraph. Fuzzy span matching happens only inside those
    # compact paragraph windows, keeping long recordings responsive.
    _, global_operations = align_token_lists(source, spoken, settings, allow_probable=False)
    grouped: list[list[dict[str, object]]] = [[] for _ in chunks]
    current_chunk = 0
    for operation in global_operations:
        source_word = operation.get("source")
        if isinstance(source_word, dict): current_chunk = int(source_word["chunk"])
        grouped[current_chunk].append(operation)
    output_chunks, total_distance, total_words = [], 0, 0
    for index, chunk in enumerate(chunks):
        local_source = [operation["source"] for operation in grouped[index] if isinstance(operation.get("source"), dict)]
        local_spoken = [operation["spoken"] for operation in grouped[index] if isinstance(operation.get("spoken"), dict)]
        distance, operations = align_token_lists(local_source, local_spoken, settings)
        words = []
        for operation in operations:
            kind = str(operation["kind"])
            source_token = operation.get("source")
            spoken_token = operation.get("spoken")
            alias_ids = sorted({
                int(alias_id)
                for token in (source_token, spoken_token)
                if isinstance(token, dict)
                for alias_id in re.findall(r"alias:(\d+)", str(token.get("key", "")))
            })
            words.append({
                "kind": kind,
                "source_text": source_token["text"] if isinstance(source_token, dict) else None,
                "spoken_text": spoken_token["text"] if isinstance(spoken_token, dict) else None,
                "alias_ids": alias_ids,
                "confidence": operation.get("confidence"),
                "reason": operation.get("reason"),
            })
        # Long runs with no source-side words are not merely a word mistake:
        # they are an added spoken passage. Keep them visible as their own
        # chunk instead of hiding them at the end of a document paragraph.
        paragraph_words: list[dict[str, str | None]] = []
        additions: list[list[dict[str, str | None]]] = []
        extra_run: list[dict[str, str | None]] = []
        for word in words:
            if word["kind"] == "extra":
                extra_run.append(word)
                continue
            if len(extra_run) >= 7:
                additions.append(extra_run)
            else:
                paragraph_words.extend(extra_run)
            extra_run = []
            paragraph_words.append(word)
        if len(extra_run) >= 7:
            additions.append(extra_run)
        else:
            paragraph_words.extend(extra_run)
        denominator = max(sum(int(token.get("weight", 1)) for token in local_source), sum(int(token.get("weight", 1)) for token in local_spoken), 1)
        total_distance += distance; total_words += denominator
        output_chunks.append({"label": f"Paragraph {index + 1}", "score": round(max(0, 100 * (1 - distance / denominator)), 1), "words": paragraph_words})
        for addition in additions:
            output_chunks.append({"label": "Additional spoken passage", "kind": "addition", "score": 0, "words": addition})
    return round(max(0, 100 * (1 - total_distance / max(total_words, 1))), 1), {"version": 13, "chunks": output_chunks}


def whisper_model():
    global _whisper_model, WHISPER_MODEL_NAME, WHISPER_DEVICE, WHISPER_COMPUTE_TYPE, WHISPER_SELECTION
    if _whisper_model is None:
        try:
            from faster_whisper import WhisperModel
        except ImportError as error:
            raise RuntimeError("Speech recognition is not installed. Run python -m pip install -r requirements.txt.") from error
        try:
            _whisper_model = WhisperModel(
                WHISPER_MODEL_NAME,
                device=WHISPER_DEVICE,
                compute_type=WHISPER_COMPUTE_TYPE,
                download_root=str(MODEL_DIR),
            )
        except (RuntimeError, OSError, ValueError) as first_error:
            # Protect against driver/backend combinations that report a GPU but
            # reject the selected compute type. Prefer CUDA INT8, then a small
            # CPU model, so a recording never fails solely at model loading.
            fallbacks = []
            if WHISPER_DEVICE == "cuda" and WHISPER_COMPUTE_TYPE != "int8_float32":
                fallbacks.append((WHISPER_MODEL_NAME, "cuda", "int8_float32", "CUDA INT8 fallback"))
            fallbacks.append(("small", "cpu", "int8", "CPU fallback after CUDA model load failed"))
            for model_name, device, compute_type, selection in fallbacks:
                try:
                    _whisper_model = WhisperModel(
                        model_name, device=device, compute_type=compute_type, download_root=str(MODEL_DIR),
                    )
                    WHISPER_MODEL_NAME, WHISPER_DEVICE, WHISPER_COMPUTE_TYPE = model_name, device, compute_type
                    WHISPER_SELECTION = selection
                    print(f"Whisper fallback selected: {model_name} / {device} / {compute_type}")
                    break
                except (RuntimeError, OSError, ValueError):
                    continue
            if _whisper_model is None:
                raise first_error
    return _whisper_model


def publish_progress(recording_id: str, payload: dict[str, object]) -> None:
    with _progress_lock:
        subscribers = list(_progress_subscribers.get(recording_id, []))
    for subscriber in subscribers:
        subscriber.put(payload)


def update_transcription_progress(recording_id: str, status: str, progress: int, stage: str, error: str | None = None, score: float | None = None) -> None:
    with database_connection() as connection:
        connection.execute(
            """UPDATE recordings SET transcript_status = ?, transcription_progress = ?, transcription_stage = ?,
               transcription_error = COALESCE(?, transcription_error) WHERE id = ?""",
            (status, max(0, min(progress, 100)), stage, error, recording_id),
        )
    publish_progress(recording_id, {"id": recording_id, "status": status, "progress": max(0, min(progress, 100)), "stage": stage, "error": error, "score": score})


def audio_duration_seconds(path: Path) -> float:
    try:
        import av
        with av.open(str(path)) as container:
            return float(container.duration or 0) / av.time_base
    except Exception:
        return 0


def transcribe_recording(recording_id: str) -> None:
    # Queue later recordings instead of competing for the selected model's
    # available VRAM while still allowing recording.
    with _transcription_lock:
        _transcribe_recording(recording_id)


def _transcribe_recording(recording_id: str) -> None:
    global _whisper_model, WHISPER_MODEL_NAME, WHISPER_DEVICE, WHISPER_COMPUTE_TYPE, WHISPER_SELECTION
    with database_connection() as connection:
        recording = connection.execute(
            """
            SELECT recordings.filename, sections.section_text
            FROM recordings LEFT JOIN sections ON sections.id = recordings.section_id
            WHERE recordings.id = ?
            """,
            (recording_id,),
        ).fetchone()
        if recording is None:
            return
        connection.execute("UPDATE recordings SET transcription_error = NULL WHERE id = ?", (recording_id,))
    try:
        audio_path = RECORDINGS_DIR / recording["filename"]
        update_transcription_progress(recording_id, "processing", 2, "Loading speech model")
        model = whisper_model()
        update_transcription_progress(recording_id, "processing", 5, "Transcribing audio")
        duration = audio_duration_seconds(audio_path)
        def collect_transcription(active_model):
            segments, transcription_info = active_model.transcribe(
                str(audio_path), language="es", beam_size=5, vad_filter=True, condition_on_previous_text=False
            )
            collected = []
            for segment in segments:
                if segment.text.strip():
                    collected.append(segment.text.strip())
                if duration:
                    progress = 5 + round(min(segment.end / duration, 1) * 85)
                    update_transcription_progress(recording_id, "processing", progress, "Transcribing audio")
            return collected, transcription_info

        try:
            transcript_segments, info = collect_transcription(model)
        except Exception as inference_error:
            error_text = str(inference_error).lower()
            cuda_failure = WHISPER_DEVICE == "cuda" and any(marker in error_text for marker in ("cublas", "cudnn", "cuda", "float16"))
            if not cuda_failure:
                raise
            update_transcription_progress(recording_id, "processing", 5, "CUDA unavailable; retrying on CPU")
            _whisper_model = None
            WHISPER_MODEL_NAME, WHISPER_DEVICE, WHISPER_COMPUTE_TYPE = "small", "cpu", "int8"
            WHISPER_SELECTION = "CPU fallback after CUDA inference failed"
            transcript_segments, info = collect_transcription(whisper_model())
        raw_text = " ".join(transcript_segments)
        transcript = cleaned_transcript(raw_text)
        update_transcription_progress(recording_id, "processing", 92, "Comparing with document")
        with database_connection() as connection:
            aliases = connection.execute("SELECT * FROM comparison_aliases ORDER BY id").fetchall()
            settings = comparison_settings(connection)
        score, alignment = align_transcript_chunked(recording["section_text"] or "", transcript, aliases, settings)
        with database_connection() as connection:
            connection.execute(
                """
                UPDATE recordings
                SET transcript_raw = ?, transcript_text = ?, transcript_status = 'complete', transcript_language = ?,
                    match_score = ?, match_alignment = ?, transcription_progress = 100, transcription_stage = 'Complete'
                WHERE id = ?
                """,
                (raw_text, transcript, getattr(info, "language", "es"), score, json.dumps(alignment, ensure_ascii=False), recording_id),
            )
        cleanup_unlinked_recordings()
        publish_progress(recording_id, {"id": recording_id, "status": "complete", "progress": 100, "stage": "Complete", "error": None, "score": score})
    except Exception as error:
        update_transcription_progress(recording_id, "failed", 100, "Transcription failed", str(error)[:500])


def reanalyze_recording(recording_id: str) -> None:
    with database_connection() as connection:
        recording = connection.execute(
            """SELECT recordings.transcript_text, sections.section_text FROM recordings
               LEFT JOIN sections ON sections.id = recordings.section_id WHERE recordings.id = ?""",
            (recording_id,),
        ).fetchone()
        if recording is None or not recording["transcript_text"]:
            raise HTTPException(status_code=409, detail="This recording has no completed transcript yet.")
        aliases = connection.execute("SELECT * FROM comparison_aliases ORDER BY id").fetchall()
        settings = comparison_settings(connection)
        score, alignment = align_transcript_chunked(recording["section_text"] or "", recording["transcript_text"], aliases, settings)
        connection.execute("UPDATE recordings SET match_score = ?, match_alignment = ? WHERE id = ?", (score, json.dumps(alignment, ensure_ascii=False), recording_id))
def recording_details(path: Path) -> dict[str, str | int]:
    stat = path.stat()
    created = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc)
    return {
        "id": path.name,
        "name": path.stem,
        "url": f"/recordings/{path.name}",
        "created_at": created.isoformat(),
        "size": stat.st_size,
    }


def cleanup_unlinked_recordings() -> None:
    """Remove audio and rows that no longer belong to a current document section.

    Content deletion intentionally leaves a recording row without its document
    reference until the next successfully completed recording.  This cleanup
    makes that removal automatic while avoiding deletion of any valid section
    recording.
    """
    with database_connection() as connection:
        rows = connection.execute(
            """
            SELECT recordings.id, recordings.filename
            FROM recordings
            LEFT JOIN files ON files.id = recordings.file_id
            LEFT JOIN sections ON sections.id = recordings.section_id
            WHERE recordings.file_id IS NULL OR recordings.section_id IS NULL
               OR files.id IS NULL OR sections.id IS NULL
            """
        ).fetchall()
        tracked_filenames = {
            row["filename"]
            for row in connection.execute("SELECT filename FROM recordings").fetchall()
        }
        connection.executemany("DELETE FROM recordings WHERE id = ?", [(row["id"],) for row in rows])

    for row in rows:
        filename = Path(row["filename"])
        if filename.name == str(row["filename"]):
            (RECORDINGS_DIR / filename.name).unlink(missing_ok=True)

    # Files outside the database cannot be displayed or linked to a section,
    # so they are orphaned as well.  Restrict deletion to recognised audio in
    # the recordings directory.
    for path in RECORDINGS_DIR.iterdir():
        if path.is_file() and path.suffix.lower() in ALLOWED_AUDIO_EXTENSIONS and path.name not in tracked_filenames:
            path.unlink(missing_ok=True)


def sync_recordings_directory(connection: sqlite3.Connection) -> None:
    for path in RECORDINGS_DIR.iterdir():
        if not path.is_file() or path.suffix.lower() not in ALLOWED_AUDIO_EXTENSIONS:
            continue
        created = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat()
        connection.execute(
            "INSERT OR IGNORE INTO recordings (id, filename, created_at, mime_type) VALUES (?, ?, ?, ?)",
            (path.name, path.name, created, "audio/webm"),
        )


def persisted_file_relative_path(file_id: int | None) -> str | None:
    if file_id is None:
        return None
    with database_connection() as connection:
        file_row = connection.execute("SELECT folder_id, name FROM files WHERE id = ?", (file_id,)).fetchone()
        if file_row is None:
            return None
        parts = [file_row["name"]]
        folder_id = file_row["folder_id"]
        while folder_id is not None:
            folder = connection.execute("SELECT parent_id, name FROM folders WHERE id = ?", (folder_id,)).fetchone()
            if folder is None:
                return None
            if folder["parent_id"] is not None:
                parts.append(folder["name"])
            folder_id = folder["parent_id"]
    return "/".join(reversed(parts))


def recording_payload(row: sqlite3.Row) -> dict[str, object]:
    path = RECORDINGS_DIR / row["filename"]
    duration_seconds = audio_duration_seconds(path) if path.exists() else 0
    display_name = Path(row["filename"]).stem
    if row["section_title"]:
        recording_date = str(row["created_at"])[:10]
        display_name = f"{row['section_title']} — {recording_date}"
    return {
        "id": row["id"],
        "name": display_name,
        "url": f"/recordings/{row['filename']}",
        "created_at": row["created_at"],
        "size": path.stat().st_size if path.exists() else 0,
        "duration_seconds": round(duration_seconds, 2),
        "file_id": row["file_id"],
        "section_id": row["section_id"],
        "document_name": row["document_name"],
        "document_path": persisted_file_relative_path(row["file_id"]),
        "section_title": row["section_title"],
        "transcript_raw": row["transcript_raw"],
        "transcript_text": row["transcript_text"],
        "transcript_status": row["transcript_status"],
        "transcription_error": row["transcription_error"],
        "transcript_language": row["transcript_language"],
        "match_score": row["match_score"],
        "match_alignment": json.loads(row["match_alignment"]) if row["match_alignment"] else None,
        "transcription_progress": row["transcription_progress"],
        "transcription_stage": row["transcription_stage"],
    }


def recording_progress_snapshot(recording_id: str) -> dict[str, object] | None:
    with database_connection() as connection:
        row = connection.execute(
            """SELECT id, transcript_status, transcription_progress, transcription_stage,
               transcription_error, match_score FROM recordings WHERE id = ?""",
            (recording_id,),
        ).fetchone()
    if row is None:
        return None
    status = row["transcript_status"]
    progress = row["transcription_progress"] or 0
    stage = row["transcription_stage"] or "Queued"
    if status == "complete":
        progress, stage = 100, "Complete"
    elif status == "failed":
        progress, stage = 100, "Transcription failed"
    return {
        "id": row["id"], "status": status, "progress": progress, "stage": stage,
        "error": row["transcription_error"], "score": row["match_score"],
    }


@app.get("/api/health")
def health_check() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/system/speech-profile")
def speech_profile() -> dict[str, object]:
    return {
        "model": WHISPER_MODEL_NAME,
        "device": WHISPER_DEVICE,
        "compute_type": WHISPER_COMPUTE_TYPE,
        "vram_mb": WHISPER_VRAM_MB,
        "compute_capability": WHISPER_COMPUTE_CAPABILITY,
        "gpu_detected": WHISPER_VRAM_MB > 0,
        "selection": WHISPER_SELECTION,
        "driver_download_url": "https://www.nvidia.com/en-us/drivers/",
    }


@app.get("/api/content/tree")
def get_content_tree() -> dict:
    sync_content_files()
    with database_connection() as connection:
        files = connection.execute("SELECT id FROM files").fetchall()
    file_ids = {path: int(row["id"]) for row in files if (path := persisted_file_relative_path(int(row["id"]))) is not None}
    return content_node(CONTENT_DIR, file_ids)


@app.get("/api/content/document")
def get_content_document(item_id: str) -> dict:
    document = content_path(item_id)
    if not document.exists() or not document.is_file():
        raise HTTPException(status_code=404, detail="Document not found.")
    if document.suffix.lower() != ".docx":
        raise HTTPException(status_code=415, detail="Section parsing is currently available for DOCX files only.")
    return attach_section_ids(parse_docx_sections(document), document)


@app.post("/api/content/items", status_code=201)
def create_content_item(payload: CreateContentItem) -> dict:
    parent = CONTENT_DIR if not payload.parent_id else content_path(payload.parent_id)
    if not parent.is_dir():
        raise HTTPException(status_code=404, detail="Parent folder not found.")
    name = valid_name(payload.name)
    if payload.type not in {"file", "folder"}:
        raise HTTPException(status_code=400, detail="Type must be file or folder.")
    destination = parent / name
    if destination.exists():
        raise HTTPException(status_code=409, detail="An item with that name already exists.")
    try:
        if payload.type == "folder":
            destination.mkdir()
        else:
            destination.touch()
    except OSError as error:
        raise HTTPException(status_code=400, detail=f"Could not create item: {error.strerror or error}") from error
    if destination.is_file():
        with database_connection() as connection:
            upsert_content_file(connection, destination)
    else:
        with database_connection() as connection:
            upsert_content_folder(connection, destination)
    return content_node(destination)


@app.patch("/api/content/items")
def rename_content_item(payload: RenameContentItem) -> dict:
    source = content_path(payload.item_id)
    if source == CONTENT_DIR or not source.exists():
        raise HTTPException(status_code=404, detail="Content item not found.")
    destination = source.parent / valid_name(payload.new_name)
    if destination.exists():
        raise HTTPException(status_code=409, detail="An item with that name already exists.")
    was_directory = source.is_dir()
    try:
        source.rename(destination)
    except OSError as error:
        raise HTTPException(status_code=400, detail=f"Could not rename item: {error.strerror or error}") from error
    update_database_after_rename(source, destination, was_directory)
    return content_node(destination)


@app.post("/api/content/files", status_code=201)
def upload_content_file(parent_id: str = Form(""), file: UploadFile = File(...)) -> dict:
    parent = CONTENT_DIR if not parent_id else content_path(parent_id)
    if not parent.is_dir():
        raise HTTPException(status_code=404, detail="Parent folder not found.")
    original_name = Path(file.filename or "").name
    name = valid_name(original_name)
    if Path(name).suffix.lower() not in ALLOWED_DOCUMENT_EXTENSIONS:
        raise HTTPException(status_code=415, detail="Unsupported document format.")
    destination = parent / name
    if destination.exists():
        raise HTTPException(status_code=409, detail="A document with that name already exists.")
    try:
        with destination.open("wb") as output:
            shutil.copyfileobj(file.file, output)
    except OSError as error:
        raise HTTPException(status_code=400, detail=f"Could not save document: {error.strerror or error}") from error
    with database_connection() as connection:
        upsert_content_file(connection, destination)
    return content_node(destination)


@app.delete("/api/content/items")
def delete_content_item(payload: DeleteContentItem) -> dict[str, str]:
    target = content_path(payload.item_id)
    if target == CONTENT_DIR or not target.exists():
        raise HTTPException(status_code=404, detail="Content item not found.")
    was_directory = target.is_dir()
    try:
        if was_directory:
            shutil.rmtree(target)
        else:
            target.unlink()
    except OSError as error:
        raise HTTPException(status_code=400, detail=f"Could not delete item: {error.strerror or error}") from error
    remove_database_item(target, was_directory)
    return {"deleted": payload.item_id}


@app.get("/api/recordings")
def list_recordings() -> list[dict[str, object]]:
    with database_connection() as connection:
        sync_recordings_directory(connection)
        legacy_ids = connection.execute(
            """SELECT id FROM recordings WHERE transcript_status = 'complete' AND transcript_text IS NOT NULL
               AND (match_alignment IS NULL OR match_alignment NOT LIKE '%\"version\": 13%')"""
        ).fetchall()
    # Upgrade existing completed recordings on their next read, so the new
    # paragraph comparison appears without requiring users to record again.
    for legacy in legacy_ids:
        reanalyze_recording(legacy["id"])
    with database_connection() as connection:
        rows = connection.execute(
            """
            SELECT recordings.*, files.name AS document_name, sections.title AS section_title
            FROM recordings
            LEFT JOIN files ON files.id = recordings.file_id
            LEFT JOIN sections ON sections.id = recordings.section_id
            ORDER BY recordings.created_at DESC
            """
        ).fetchall()
    return [recording_payload(row) for row in rows]


@app.get("/api/recordings/{recording_id}/progress")
def stream_recording_progress(recording_id: str) -> StreamingResponse:
    initial = recording_progress_snapshot(recording_id)
    if initial is None:
        raise HTTPException(status_code=404, detail="Recording not found.")

    def events():
        subscriber: queue.Queue[dict[str, object]] = queue.Queue()
        with _progress_lock:
            _progress_subscribers.setdefault(recording_id, []).append(subscriber)
        try:
            # Reading the persisted state first makes reconnecting safe even
            # if the background task emitted an update before SSE connected.
            snapshot = recording_progress_snapshot(recording_id)
            if snapshot:
                yield f"data: {json.dumps(snapshot)}\n\n"
                if snapshot["status"] in {"complete", "failed"}:
                    return
            while True:
                try:
                    update = subscriber.get(timeout=15)
                    yield f"data: {json.dumps(update)}\n\n"
                    if update["status"] in {"complete", "failed"}:
                        return
                except queue.Empty:
                    yield ": keepalive\n\n"
        finally:
            with _progress_lock:
                subscribers = _progress_subscribers.get(recording_id, [])
                if subscriber in subscribers:
                    subscribers.remove(subscriber)
                if not subscribers:
                    _progress_subscribers.pop(recording_id, None)

    return StreamingResponse(events(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/api/comparison-aliases", status_code=201)
def create_comparison_alias(payload: CreateComparisonAlias) -> dict[str, object]:
    source_phrase = " ".join(payload.source_phrase.split())
    spoken_phrase = " ".join(payload.spoken_phrase.split())
    source_key = " ".join(key for _, key in alignment_tokens(source_phrase))
    spoken_key = " ".join(key for _, key in alignment_tokens(spoken_phrase))
    if not source_key or not spoken_key:
        raise HTTPException(status_code=400, detail="Select words from both columns before saving an equivalence.")
    with database_connection() as connection:
        connection.execute(
            """INSERT INTO comparison_aliases (source_phrase, spoken_phrase, source_key, spoken_key, created_at)
               VALUES (?, ?, ?, ?, ?) ON CONFLICT(source_key, spoken_key) DO NOTHING""",
            (source_phrase, spoken_phrase, source_key, spoken_key, datetime.now(timezone.utc).isoformat()),
        )
        row = connection.execute(
            "SELECT id, source_phrase, spoken_phrase, created_at FROM comparison_aliases WHERE source_key = ? AND spoken_key = ?",
            (source_key, spoken_key),
        ).fetchone()
    return dict(row)


@app.get("/api/comparison-aliases")
def list_comparison_aliases() -> list[dict[str, object]]:
    with database_connection() as connection:
        rows = connection.execute(
            "SELECT id, source_phrase, spoken_phrase, created_at FROM comparison_aliases ORDER BY source_phrase COLLATE NOCASE, spoken_phrase COLLATE NOCASE"
        ).fetchall()
    return [dict(row) for row in rows]


@app.get("/api/comparison-settings")
def get_comparison_settings() -> dict[str, object]:
    with database_connection() as connection:
        return comparison_settings(connection)


@app.put("/api/comparison-settings")
def update_comparison_settings(payload: UpdateComparisonSettings) -> dict[str, object]:
    if not 0.6 <= payload.single_word_threshold <= 0.95:
        raise HTTPException(status_code=400, detail="Single-word tolerance must be between 60% and 95%.")
    if not 0.75 <= payload.split_merge_threshold <= 0.99:
        raise HTTPException(status_code=400, detail="Split-word tolerance must be between 75% and 99%.")
    if not 0.55 <= payload.phonetic_threshold <= 0.9:
        raise HTTPException(status_code=400, detail="Phonetic tolerance must be between 55% and 90%.")
    if payload.max_word_span not in {1, 2, 3}:
        raise HTTPException(status_code=400, detail="Maximum word span must be 1, 2, or 3.")
    with database_connection() as connection:
        connection.execute(
            """UPDATE comparison_settings SET single_word_threshold = ?, split_merge_threshold = ?,
               phonetic_threshold = ?, max_word_span = ? WHERE id = 1""",
            (payload.single_word_threshold, payload.split_merge_threshold, payload.phonetic_threshold,
             payload.max_word_span),
        )
        # Mark completed comparisons stale so the next recording refresh uses
        # the newly chosen tolerance instead of showing old scores.
        connection.execute("UPDATE recordings SET match_alignment = NULL WHERE transcript_status = 'complete'")
        return comparison_settings(connection)


@app.patch("/api/comparison-aliases/{alias_id}")
def update_comparison_alias(alias_id: int, payload: UpdateComparisonAlias) -> dict[str, object]:
    source_phrase = " ".join(payload.source_phrase.split())
    spoken_phrase = " ".join(payload.spoken_phrase.split())
    source_key = " ".join(key for _, key in alignment_tokens(source_phrase))
    spoken_key = " ".join(key for _, key in alignment_tokens(spoken_phrase))
    if not source_key or not spoken_key:
        raise HTTPException(status_code=400, detail="Both sides of an equivalence need text.")
    try:
        with database_connection() as connection:
            updated = connection.execute(
                """UPDATE comparison_aliases
                   SET source_phrase = ?, spoken_phrase = ?, source_key = ?, spoken_key = ?
                   WHERE id = ?""",
                (source_phrase, spoken_phrase, source_key, spoken_key, alias_id),
            )
            if not updated.rowcount:
                raise HTTPException(status_code=404, detail="This equivalence no longer exists.")
            row = connection.execute(
                "SELECT id, source_phrase, spoken_phrase, created_at FROM comparison_aliases WHERE id = ?", (alias_id,)
            ).fetchone()
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail="That equivalence is already in the dictionary.")
    return dict(row)


@app.delete("/api/comparison-aliases/{alias_id}")
def delete_comparison_alias(alias_id: int) -> dict[str, bool]:
    with database_connection() as connection:
        deleted = connection.execute("DELETE FROM comparison_aliases WHERE id = ?", (alias_id,))
    if not deleted.rowcount:
        raise HTTPException(status_code=404, detail="This equivalence no longer exists.")
    return {"ok": True}


@app.post("/api/recordings/{recording_id}/reanalyze")
def reanalyze_saved_recording(recording_id: str) -> dict[str, bool]:
    reanalyze_recording(recording_id)
    return {"ok": True}


@app.post("/api/recordings", status_code=201)
def save_recording(background_tasks: BackgroundTasks, section_id: int = Form(...), audio: UploadFile = File(...)) -> dict[str, object]:
    extension = ALLOWED_AUDIO_TYPES.get(audio.content_type or "")
    if not extension:
        raise HTTPException(status_code=415, detail="Unsupported audio format.")

    with database_connection() as connection:
        section = connection.execute("SELECT id, file_id FROM sections WHERE id = ?", (section_id,)).fetchone()
        if section is None:
            raise HTTPException(status_code=404, detail="Select a current document section before recording.")
        previous_recordings = connection.execute("SELECT id, filename FROM recordings WHERE section_id = ?", (section_id,)).fetchall()

    timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    destination = RECORDINGS_DIR / f"recording_{timestamp}_{uuid4().hex[:8]}{extension}"
    with destination.open("wb") as output:
        shutil.copyfileobj(audio.file, output)
    with database_connection() as connection:
        connection.execute("DELETE FROM recordings WHERE section_id = ?", (section_id,))
        created = datetime.now(timezone.utc).isoformat()
        connection.execute(
            """INSERT INTO recordings (id, filename, file_id, section_id, created_at, mime_type,
               transcript_status, transcription_progress, transcription_stage) VALUES (?, ?, ?, ?, ?, ?, 'queued', 0, 'Queued')""",
            (destination.name, destination.name, section["file_id"], section["id"], created, audio.content_type or "audio/webm"),
        )
        row = connection.execute(
            """
            SELECT recordings.*, files.name AS document_name, sections.title AS section_title
            FROM recordings
            LEFT JOIN files ON files.id = recordings.file_id
            LEFT JOIN sections ON sections.id = recordings.section_id
            WHERE recordings.id = ?
            """,
            (destination.name,),
        ).fetchone()
    for previous in previous_recordings:
        (RECORDINGS_DIR / previous["filename"]).unlink(missing_ok=True)
    background_tasks.add_task(transcribe_recording, destination.name)
    return recording_payload(row)


app.mount("/recordings", StaticFiles(directory=RECORDINGS_DIR), name="recordings")
