"""
prepare.py — per-file deterministic preparation for the SDK path.

The code half of what legacy read_file_logic did when the model called
read_file: md5 freshness gate → download → content hash → hash dedup →
extraction signals. In Shape D Python runs it BEFORE any session is spawned, so
the route session receives ready-made signals and file bytes never enter any
model context they don't belong in.
"""

import io
from dataclasses import dataclass, field

from PIL import Image

from core import dedup, drive, manifest, office
from core.pdf_mode_detector import _analyze_text, detect_pdf_mode

_SCALAR_SIGNAL_KEYS = (
    "recognizability",
    "tokens_per_page",
    "bytes_per_token",
    "math_token_fraction",
    "max_garbage_run_DIAGNOSTIC",
    "page_count",
    "file_size_kb",
)


@dataclass
class FileContext:
    """Everything the per-file pipeline needs, held privately by that pipeline
    (no global cache: the context dies with the file's task)."""
    file_id: str
    name: str
    parent_path: list[str]
    pdf_bytes: bytes
    source_hash: str            # canonical "sha256:..." (manifest format)
    drive_md5: str | None       # None for native Google Docs
    signals: dict               # scalar signals (the route session's evidence)
    signals_full: dict = field(repr=False, default_factory=dict)  # per_page + unrecognized_sample
    modified_time: str | None = None  # Drive modifiedTime — freshness signal when md5 is None
    # What pdf_bytes actually holds: "pdf" | "image" (one photographed page,
    # e.g. a JPG) | "text" (CSV/TXT…, decoded into source_text). Image and text
    # sources each have exactly one possible mode.
    source_kind: str = "pdf"
    source_text: str | None = None

    @property
    def path(self) -> str:
        return "/".join(self.parent_path + [self.name])


def sniff_source_kind(data: bytes) -> str:
    """Classify downloaded bytes by content, not by name or Drive mimeType
    (native Google files export to PDF, so the bytes are the ground truth).
    "office" files are converted to PDF before routing. Any other binary is
    "unsupported": it used to fall through to the PDF path, which failed on
    every run and was retried forever as a transient error."""
    if b"%PDF-" in data[:1024]:
        return "pdf"
    if office.is_office(data):
        return "office"
    try:
        Image.open(io.BytesIO(data)).verify()
        return "image"
    except Exception:
        pass
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return "unsupported"
    return "text" if "\x00" not in text else "unsupported"


def _single_page_signals(size_bytes: int, text: str) -> dict:
    """Detector-shaped signals for a one-page non-PDF source. An image has no
    text layer (zero yield, like a scanned PDF); a text file is all yield."""
    a = _analyze_text(text)
    tokens = a["total_tokens"]
    return {
        "recognizability": a["recognizability"],
        "tokens_per_page": float(tokens),
        "bytes_per_token": round(size_bytes / max(tokens, 1), 2),
        "math_token_fraction": a["math_token_fraction"],
        "unrecognized_sample": a["unrecognized_sample"],
        "per_page": [{"page": 1, "tokens": tokens,
                      "recognizability": a["recognizability"],
                      "math_fraction": a["math_token_fraction"]}],
        "max_garbage_run_DIAGNOSTIC": a["max_garbage_run_DIAGNOSTIC"],
        "page_count": 1,
        "file_size_kb": size_bytes // 1024,
    }


def _refresh_modified_time(entries, file_id, modified_time):
    """Update an existing entry's source_modified_time in place (atomic save).
    No-op when there is no entry for this id (cross-ID dedup hit) or nothing
    changed."""
    entry = manifest.find_by_id(entries, file_id)
    if (entry is not None and modified_time
            and entry.get("source_modified_time") != modified_time):
        entry["source_modified_time"] = modified_time
        manifest.save_log(entries)


def prepare_file(item: dict) -> dict:
    """Run the deterministic pre-session pipeline for one worklist item.

    Returns one of:
      {"status": "ready", "ctx": FileContext}
      {"status": "already_done", ...}   (md5 gate or hash dedup — verbatim verdict)
      {"status": "unsupported", "reason": ...}  (format can't be translated)
      {"status": "error", "reason": ...}
    Never raises: download/parse/detector failures come back as error dicts so
    the orchestrator can mark the file transient and move on.
    """
    file_id = item["file_id"]

    # 0. md5 freshness gate — cheap metadata call, no byte download. (The
    #    pre-pass already md5-diffed, but the gate stays as defense in depth and
    #    covers native Google Docs edge cases exactly as the legacy path did.)
    #    modifiedTime rides along in the same call: it is the freshness signal
    #    recorded for native Google files, which have no md5.
    try:
        meta = drive.file_meta(file_id)
    except Exception as e:
        return {"status": "error", "reason": f"metadata fetch failed: {e}"}
    drive_md5 = meta.get("md5Checksum")
    modified_time = meta.get("modifiedTime")
    entries = manifest.load_log()
    verdict = dedup.md5_gate(entries, file_id, drive_md5)
    if verdict is not None:
        return verdict

    # 1. download the raw bytes (integrity-checked vs Drive size)
    try:
        pdf_bytes = drive.download_bytes(file_id)
    except Exception as e:
        return {"status": "error", "reason": f"download failed: {e}"}

    # 2. content hash — identity for dedup AND the manifest's source_content_hash.
    source_hash = manifest.sha256_of(pdf_bytes)

    # 3. dedup against the manifest (by id gated on hash, cross-ID fallback).
    verdict = dedup.hash_dedup(entries, file_id, source_hash,
                               drive_name=item["name"])
    if verdict.get("status") == "already_done":
        if drive_md5 is None:
            # Native Google file dismissed by content hash: refresh the stored
            # modifiedTime so the NEXT pre-pass drops it without a download —
            # without this, a Doc reappears on every run forever (no md5 gate).
            _refresh_modified_time(entries, file_id, modified_time)
        return verdict

    # 4. source kind. Office files become PDF here, AFTER the hash: dedup and
    #    the manifest keep the identity of the bytes on Drive, not of a
    #    conversion that may differ between LibreOffice versions.
    source_kind = sniff_source_kind(pdf_bytes)
    if source_kind == "unsupported":
        return {"status": "unsupported",
                "reason": "not a PDF, image, text or Office file",
                "source_hash": source_hash, "drive_md5": drive_md5}
    if source_kind == "office":
        try:
            pdf_bytes = office.to_pdf(pdf_bytes, item["name"])
        except office.ConversionError as e:
            return {"status": "unsupported", "reason": str(e),
                    "source_hash": source_hash, "drive_md5": drive_md5}
        except Exception as e:  # LibreOffice missing or hung: retry next run
            return {"status": "error", "reason": f"office conversion failed: {e!r}"}
        source_kind = "pdf"

    # 5. extraction signals — the route session's text-vs-image evidence.
    source_text = (pdf_bytes.decode("utf-8-sig") if source_kind == "text"
                   else None)
    try:
        if source_kind == "pdf":
            raw_signals = detect_pdf_mode(pdf_bytes)
        else:
            raw_signals = _single_page_signals(len(pdf_bytes), source_text or "")
    except Exception as e:
        return {"status": "error", "reason": f"detector failed: {e}"}

    ctx = FileContext(
        file_id=file_id,
        name=item["name"],
        parent_path=list(item["parent_path"]),
        pdf_bytes=pdf_bytes,
        source_hash=source_hash,
        drive_md5=drive_md5,
        modified_time=modified_time,
        signals={k: raw_signals[k] for k in _SCALAR_SIGNAL_KEYS},
        signals_full={
            "per_page":            raw_signals["per_page"],
            "unrecognized_sample": raw_signals["unrecognized_sample"],
        },
        source_kind=source_kind,
        source_text=source_text,
    )
    return {"status": "ready", "ctx": ctx}
