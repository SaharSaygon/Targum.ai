"""Office sources (xlsx/docx/pptx…) converted to PDF, and the unsupported bucket.

Run: .venv/bin/python -m tests.test_office_sources

No sessions, no network. The conversion tests run real LibreOffice and are
skipped when it isn't installed.
"""

import asyncio
import io
import json
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

from core import office
from sdk import agent_sdk, sessions
from sdk.prepare import sniff_source_kind
from tests.test_sdk_port import TempManifest


def _zip(files: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, body in files.items():
            z.writestr(name, body)
    return buf.getvalue()


def _office_file(ext: str, src_name: str, body: str) -> bytes:
    """A real Office file made by LibreOffice from a CSV/TXT source."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        src = tmp / src_name
        src.write_text(body, encoding="utf-8")
        subprocess.run(
            [office.soffice_path(), f"-env:UserInstallation={(tmp / 'p').as_uri()}",
             "--headless", "--convert-to", ext, "--outdir", str(tmp), str(src)],
            capture_output=True, timeout=180, check=True)
        return (tmp / (src.stem + "." + ext)).read_bytes()


class SniffTests(unittest.TestCase):
    def test_ooxml_zip_is_office(self):
        self.assertEqual(sniff_source_kind(_zip({"xl/workbook.xml": "<x/>"})), "office")
        self.assertEqual(sniff_source_kind(_zip({"word/document.xml": "<x/>"})), "office")

    def test_opendocument_is_office(self):
        data = _zip({"mimetype": "application/vnd.oasis.opendocument.text"})
        self.assertEqual(sniff_source_kind(data), "office")

    def test_legacy_ole_is_office(self):
        self.assertEqual(sniff_source_kind(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 64),
                         "office")

    def test_plain_zip_is_unsupported(self):
        self.assertEqual(sniff_source_kind(_zip({"a.txt": "hi"})), "unsupported")


@unittest.skipUnless(office.soffice_path(), "LibreOffice not installed")
class ConversionTests(unittest.TestCase):
    def test_xlsx_with_hebrew_to_pdf(self):
        xlsx = _office_file("xlsx", "schedule.csv", "ניסוי,תאריך\nניסוי 1,1.11\n")
        self.assertEqual(sniff_source_kind(xlsx), "office")
        pdf = office.to_pdf(xlsx, 'לו"ז מעבדות.xlsx')
        self.assertTrue(pdf.startswith(b"%PDF-"))

    def test_docx_to_pdf(self):
        docx = _office_file("docx", "note.txt", "הוראות בטיחות\n")
        self.assertTrue(office.to_pdf(docx, "הוראות.docx").startswith(b"%PDF-"))

    def test_garbage_raises_conversion_error(self):
        with self.assertRaises(office.ConversionError):
            office.to_pdf(_zip({"xl/broken": "x"}), "broken.xlsx")


class UnsupportedBucket(unittest.TestCase):
    def test_unsupported_is_recorded_and_spends_no_session(self):
        summary = agent_sdk._empty_summary()
        routed = []

        async def fake_route(*a, **k):
            routed.append(a)

        saved = (agent_sdk.prepare_file, sessions.route_file, agent_sdk.LOG)
        agent_sdk.prepare_file = lambda item: {"status": "unsupported", "reason": "zip",
                                              "source_hash": "sha256:x", "drive_md5": "m1"}
        sessions.route_file = fake_route
        agent_sdk.LOG = lambda msg: None
        try:
            with TempManifest() as log_path:
                asyncio.run(agent_sdk._process_file_once(
                    {"file_id": "f1", "name": "a.zip", "parent_path": ["c"]},
                    "c/a.zip", summary))
                entries = json.loads(log_path.read_text())
        finally:
            agent_sdk.prepare_file, sessions.route_file, agent_sdk.LOG = saved
        [e] = entries
        self.assertEqual((e["drive_file_id"], e["model"], e["source_md5"]),
                         ("f1", "unsupported", "m1"))
        self.assertIsNone(e["md_path"])
        self.assertEqual(routed, [])
        self.assertEqual(summary["unsupported"], [("a.zip", "zip")])
        self.assertEqual(summary["errors"], [])


if __name__ == "__main__":
    unittest.main()
