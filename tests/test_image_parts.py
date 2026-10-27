"""Regression tests for long image-mode translations (the 2026-10-27 missing-
pages bug): the Claude Code CLI silently drops the oldest image blocks once a
request's base64 passes its byte cap, so an 89-page lecture summary came out as
pages 54–89 only. Long files are now translated in parts.

Run: .venv/bin/python -m tests.test_image_parts

No sessions are spawned: _run is replaced by a fake that plays the model.
"""

import asyncio
import re
import tempfile
import unittest
from pathlib import Path

from sdk import sessions
from tests.test_sdk_port import _ctx

# Base64 KB per page of the affected file (סיכום הרצאות מודלים חישוביים,
# 89 pages), read from its CLI transcript.
COMP_MODELS_SUMMARY_KB = [
    423, 270, 403, 392, 406, 546, 457, 461, 510, 433, 487, 362, 467, 403, 378,
    324, 445, 391, 455, 479, 505, 306, 464, 455, 294, 286, 208, 290, 412, 391,
    298, 474, 475, 433, 438, 521, 402, 396, 405, 381, 481, 360, 409, 442, 496,
    378, 371, 375, 398, 537, 457, 389, 470, 391, 294, 417, 453, 414, 386, 361,
    462, 422, 374, 333, 399, 407, 392, 438, 439, 414, 423, 499, 458, 425, 446,
    519, 413, 409, 582, 602, 504, 456, 522, 530, 437, 494, 545, 387, 224,
]
SIZES = [kb * 1000 for kb in COMP_MODELS_SUMMARY_KB]

# The CLI's limits (claude_agent_sdk 0.2.163, CLI 2.1.286): count cap 100,
# 20 kept below it; byte cap 32 MiB − 8 MiB on first-party auth, stripped
# down to 10 MiB under it.
CLI_MAX_IMAGES, CLI_COUNT_SLACK = 100, 20
CLI_BYTE_CAP, CLI_BYTE_SLACK = 24 * 2**20, 10 * 2**20


def cli_kept_pages(sizes: list[int]) -> list[int]:
    """Port of the CLI's media stripping: which (0-based) images of one
    request reach the model. Oldest first out, no notice to the model."""
    dropped, window, total = set(), [], 0
    for i, size in enumerate(sizes):
        window.append(i)
        total += size
        if len(window) > CLI_MAX_IMAGES:
            cut = len(window) - (CLI_MAX_IMAGES - CLI_COUNT_SLACK)
            for j in window[:cut]:
                dropped.add(j)
                total -= sizes[j]
            del window[:cut]
        if total > CLI_BYTE_CAP:
            while window and total > CLI_BYTE_CAP - CLI_BYTE_SLACK:
                j = window.pop(0)
                dropped.add(j)
                total -= sizes[j]
    return [i for i in range(len(sizes)) if i not in dropped]


class CliStripModelTests(unittest.TestCase):
    def test_model_matches_the_observed_loss(self):
        """Sent as one message, the 89 pages lose 1–53: what the model saw."""
        kept = cli_kept_pages(SIZES)
        self.assertEqual((kept[0] + 1, kept[-1] + 1, len(kept)), (54, 89, 36))


class PlanImagePartsTests(unittest.TestCase):
    def test_every_part_reaches_the_model_whole(self):
        ranges = sessions.plan_image_parts(SIZES)
        self.assertGreater(len(ranges), 1)
        self.assertEqual(ranges[0][0], 0)
        self.assertEqual(ranges[-1][1], len(SIZES))
        for (_, b), (a2, _) in zip(ranges, ranges[1:]):
            self.assertEqual(b, a2, "parts must be contiguous")
        for a, b in ranges:
            part = SIZES[a:b]
            self.assertLessEqual(sum(part), sessions.IMAGE_PART_MAX_B64_BYTES)
            self.assertLessEqual(len(part), sessions.IMAGE_PART_MAX_PAGES)
            self.assertEqual(len(cli_kept_pages(part)), len(part))

    def test_budget_stays_clear_of_the_cli_caps(self):
        # Stripping starts only above the cap; 8 MiB of headroom under it.
        self.assertLessEqual(sessions.IMAGE_PART_MAX_B64_BYTES, CLI_BYTE_CAP - 8 * 2**20)
        self.assertLess(sessions.IMAGE_PART_MAX_PAGES, CLI_MAX_IMAGES)

    def test_page_count_limit(self):
        self.assertEqual(sessions.plan_image_parts([1] * 95, max_pages=40),
                         [(0, 40), (40, 80), (80, 95)])

    def test_short_file_is_one_part(self):
        self.assertEqual(sessions.plan_image_parts(SIZES[:20]), [(0, 20)])

    def test_oversized_page_gets_its_own_part(self):
        self.assertEqual(sessions.plan_image_parts([5, 50, 5], max_bytes=10),
                         [(0, 1), (1, 2), (2, 3)])

    def test_empty(self):
        self.assertEqual(sessions.plan_image_parts([]), [])


def _fake_page(n: int) -> str:
    """A 'page image' whose base64 data names its page, ~SIZES[n-1] long."""
    tag = f"PAGE{n:03d}"
    return tag + "x" * (SIZES[n - 1] - len(tag))


class FakeModel:
    """Plays the translate session behind the CLI: writes a section per page
    that survives the CLI's media stripping to the path named in the prompt,
    plus the closing sections."""

    def __init__(self, refuse_part=None):
        self.prompts = []
        self.refuse_part = refuse_part

    async def __call__(self, options, prompt):
        msg = None
        async for m in prompt:
            msg = m["message"]["content"]
        text = msg[0]["text"]
        self.prompts.append(text)
        images = msg[1:]
        kept = cli_kept_pages([len(b["source"]["data"]) for b in images])
        pages = [int(images[i]["source"]["data"][4:7]) for i in kept]
        part = re.search(r"PART (\d+) of", text)
        k = int(part.group(1)) if part else 1
        if k == self.refuse_part:
            return type("R", (), {"result": "REFUSED: illegible scan",
                                  "usage": {}, "total_cost_usd": 0.0})()
        path = Path(re.search(r"absolute path using the Write tool:\n(.+)\n", text).group(1))
        head = "---\ntitle: T\n---\n\n# T\n\n" if k == 1 else ""
        body = "\n\n".join(f"## Page {p}\n\nText of page {p}." for p in pages)
        path.write_text(
            f"{head}{body}\n\n## Glossary\n\n| Hebrew | English |\n|---|---|\n"
            f"| שפה | language |\n| חלק{k} | part {k} |\n\n"
            f"## Translator Notes\n\n- Source mode: vision (part {k}).\n",
            encoding="utf-8")
        return type("R", (), {"result": "SAVED", "usage": {"output_tokens": 10},
                              "total_cost_usd": 1.0})()


class TranslateLongImageFileTests(unittest.TestCase):
    def _translate(self, model, n_pages=89):
        orig_run, orig_render = sessions._run, sessions.render_pdf_pages_base64
        sessions._run = model
        sessions.render_pdf_pages_base64 = lambda _b: [
            _fake_page(n) for n in range(1, n_pages + 1)]
        try:
            with tempfile.TemporaryDirectory() as d:
                target = Path(d) / "Computational Models" / "Lectures" / "s_EN.md"
                status, results = asyncio.run(sessions.translate_file(
                    _ctx(), "image", "Computational Models", target, "m"))
                md = target.read_text(encoding="utf-8") if target.exists() else None
                leftovers = sorted(p.name for p in target.parent.iterdir()
                                   if p != target)
                return status, results, md, leftovers
        finally:
            sessions._run, sessions.render_pdf_pages_base64 = orig_run, orig_render

    def test_all_89_pages_are_translated(self):
        model = FakeModel()
        status, results, md, leftovers = self._translate(model)
        self.assertEqual(status, "saved")
        n_parts = len(sessions.plan_image_parts(SIZES))
        self.assertEqual(len(results), n_parts)
        self.assertEqual(leftovers, [], "part files must be cleaned up")

        pages = [int(p) for p in re.findall(r"^## Page (\d+)$", md, re.M)]
        self.assertEqual(pages, list(range(1, 90)))
        self.assertEqual(md.count("title: T"), 1)
        self.assertEqual(md.count("\n# T\n"), 1)
        self.assertEqual(md.count("## Glossary"), 1)
        self.assertEqual(md.count("## Translator Notes"), 1)
        self.assertLess(md.index("## Page 89"), md.index("## Glossary"))
        self.assertEqual(md.count("| שפה | language |"), 1, "glossary rows dedup")
        for k in range(1, n_parts + 1):
            self.assertIn(f"| חלק{k} | part {k} |", md)
            self.assertIn(f"Source mode: vision (part {k}).", md)
        self.assertIn(f"Translated in {n_parts} parts", md)

        # Each session is told its page range; later ones get the context.
        self.assertIn("pages 1–", model.prompts[0])
        self.assertNotIn("translation so far", model.prompts[0])
        self.assertIn("## Page", model.prompts[1].split("translation so far")[1])
        self.assertIn("Do NOT write YAML frontmatter", model.prompts[1])

    def test_a_refused_part_refuses_the_file_and_writes_nothing(self):
        status, results, md, leftovers = self._translate(FakeModel(refuse_part=2))
        self.assertTrue(status.startswith("refused: pages "), status)
        self.assertIn("illegible scan", status)
        self.assertEqual(len(results), 2)
        self.assertIsNone(md)
        self.assertEqual(leftovers, [])

    def test_short_file_is_one_session_unchanged(self):
        model = FakeModel()
        status, results, md, _ = self._translate(model, n_pages=12)
        self.assertEqual(status, "saved")
        self.assertEqual(len(results), 1)
        self.assertNotIn("PART", model.prompts[0])
        self.assertEqual([int(p) for p in re.findall(r"^## Page (\d+)$", md, re.M)],
                         list(range(1, 13)))


if __name__ == "__main__":
    unittest.main()
