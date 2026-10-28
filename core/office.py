# office.py — Office documents (xlsx/docx/pptx, legacy xls/doc/ppt, OpenDocument)
# converted to PDF with headless LibreOffice, so they rejoin the normal pipeline
# (pdf_mode_detector → text/image translate → figures) exactly like a binary PDF.
# Converting to PDF rather than extracting text keeps layout, diagrams and slide
# images, which is what image mode and the figure pass exist for.
import io
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path

# The Homebrew cask links soffice into /opt/homebrew/bin (run_agent.sh puts that
# on PATH for launchd); the app-bundle path covers a manual install.
_SOFFICE_FALLBACK = "/Applications/LibreOffice.app/Contents/MacOS/soffice"
_OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"  # legacy .doc/.xls/.ppt container
_OOXML_DIRS = ("word/", "xl/", "ppt/")
_TIMEOUT_S = 180


class ConversionError(Exception):
    """LibreOffice ran but produced no PDF — the file itself can't be converted."""


def is_office(data: bytes) -> bool:
    """True for OOXML (a zip with word/, xl/ or ppt/), OpenDocument (a zip whose
    mimetype names opendocument) and legacy OLE Office files. Other zips are not
    documents and stay unsupported."""
    if data.startswith(_OLE_MAGIC):
        return True
    if not data.startswith(b"PK\x03\x04"):
        return False
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            names = z.namelist()
            if any(n.startswith(_OOXML_DIRS) for n in names):
                return True
            if "mimetype" in names:
                return b"opendocument" in z.read("mimetype")
    except zipfile.BadZipFile:
        return False
    return False


def soffice_path() -> str | None:
    found = shutil.which("soffice")
    if found:
        return found
    return _SOFFICE_FALLBACK if Path(_SOFFICE_FALLBACK).exists() else None


def to_pdf(data: bytes, name: str) -> bytes:
    """Convert one Office file to PDF bytes.

    Raises FileNotFoundError when LibreOffice is not installed (an environment
    problem: transient, the file retries next run), ConversionError when it ran
    but produced no PDF (the file is the problem), subprocess.TimeoutExpired on
    a hang. Each call gets its own LibreOffice profile dir: concurrent
    conversions sharing the default profile block on its lock."""
    soffice = soffice_path()
    if soffice is None:
        raise FileNotFoundError("LibreOffice (soffice) not found — brew install --cask libreoffice")
    with tempfile.TemporaryDirectory(prefix="targum_office_") as tmp:
        tmp = Path(tmp)
        # Keep the extension: LibreOffice picks its import filter from it.
        # The name is only a temp-file name, so a plain ASCII stem avoids any
        # quoting or encoding trouble with Hebrew filenames.
        src = tmp / ("source" + Path(name).suffix.lower())
        src.write_bytes(data)
        out_dir = tmp / "out"
        proc = subprocess.run(
            [soffice, f"-env:UserInstallation={(tmp / 'profile').as_uri()}",
             "--headless", "--norestore", "--convert-to", "pdf",
             "--outdir", str(out_dir), str(src)],
            capture_output=True, text=True, timeout=_TIMEOUT_S,
        )
        pdf = out_dir / "source.pdf"
        if not pdf.exists():
            raise ConversionError(
                f"LibreOffice produced no PDF (exit {proc.returncode}): "
                f"{(proc.stderr or proc.stdout).strip()[:300]}")
        return pdf.read_bytes()
