"""
sessions.py — the two per-file Claude Agent SDK sessions (Shape D), plus the
upfront course-naming session.

ROUTE session   — system = agent_routing_prompt.md ONLY. Decides skip vs
                  translate (+mode/course/type) for ONE file from its path and
                  extraction signals. All routing judgment stays with the model;
                  the decision comes back as structured output. Skip-only files
                  never load a single skill token.

TRANSLATE session — system = the translation skills ONLY (translate-shared.md +
                  the one mode skill — exactly the legacy engine's composition,
                  loaded just-in-time). Writes the finished markdown straight to
                  the vault with the Write tool, so no single-response output
                  cap can truncate a long lecture. On refusal it writes nothing
                  and reports REFUSED: <reason> (the standing contract).

Both session types share a stable system-prompt prefix within their type, so
with several files in flight the prompt cache stays warm for each.
"""

import io
from datetime import datetime, timezone
from pathlib import Path

import pypdf
from claude_agent_sdk import (
    ClaudeAgentOptions,
    ResultMessage,
    create_sdk_mcp_server,
    query,
    tool,
)

from core.paths import ROUTING_PROMPT_PATH
from core.pdf_images import DPI, render_image_base64, render_pdf_pages_base64
from core.vault import (
    TYPE_TO_FOLDER,
    image_system_prompt,
    locate_figures_system_prompt,
    text_system_prompt,
)

# ── Structured-output schemas ─────────────────────────────────────────────────

ROUTE_DECISION_SCHEMA = {
    "type": "json_schema",
    "schema": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["skip", "translate"]},
            "skip_reason": {
                "type": ["string", "null"],
                "description": "Required when action=skip: the rule that fired.",
            },
            "permanent": {
                "type": "boolean",
                "description": (
                    "With action=skip: true for a deliberate skip of the file "
                    "itself (the user's own solutions; a source both modes "
                    "refused) — recorded in the manifest so it never comes "
                    "back while its bytes are unchanged. false for the "
                    "skip-floor (cannot classify from path/name) — run-log "
                    "only, the file is offered again next run. Always false "
                    "with action=translate."
                ),
            },
            "mode": {"type": ["string", "null"], "enum": ["text", "image", None]},
            "course_english": {"type": ["string", "null"]},
            "file_type": {
                "type": ["string", "null"],
                "enum": [*TYPE_TO_FOLDER.keys(), "other", None],
            },
            "custom_subfolder": {
                "type": ["string", "null"],
                "description": "Only with file_type=other: verbatim subfolder name.",
            },
            "unofficial_solution": {
                "type": "boolean",
                "description": (
                    "With action=translate: true for an UNOFFICIAL exam "
                    "solution (a פתר-solution under an exam folder that is "
                    "handwritten or otherwise not clearly official — "
                    "typically a past student's upload). The translation is "
                    "then flagged and annotated for review. false otherwise, "
                    "and always false with action=skip."
                ),
            },
            "reasoning": {"type": "string"},
        },
        "required": [
            "action", "skip_reason", "permanent", "mode", "course_english",
            "file_type", "custom_subfolder", "unofficial_solution", "reasoning",
        ],
        "additionalProperties": False,
    },
}

COURSE_NAMING_SCHEMA = {
    "type": "json_schema",
    "schema": {
        "type": "object",
        "properties": {
            "mappings": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "hebrew": {"type": "string"},
                        "english": {"type": "string"},
                    },
                    "required": ["hebrew", "english"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["mappings"],
        "additionalProperties": False,
    },
}


# ── Internals ─────────────────────────────────────────────────────────────────

async def _run(options: ClaudeAgentOptions, prompt) -> ResultMessage:
    """Drive one session to completion and return its ResultMessage."""
    result = None
    async for message in query(prompt=prompt, options=options):
        if isinstance(message, ResultMessage):
            result = message
    if result is None:
        raise RuntimeError("session ended without a ResultMessage")
    return result


def _signals_server(ctx):
    """In-process MCP server exposing fetch_signal_detail for THIS file only —
    the offloaded per-page detail the route session may pull for a genuinely
    ambiguous mode decision (most files never need it)."""

    @tool(
        "fetch_signal_detail",
        "Return the full per-page extraction signals and the unrecognized-text "
        "sample for the file under decision. Call only when the scalar signals "
        "are genuinely ambiguous for the text-vs-image choice.",
        {},
    )
    async def fetch_signal_detail(args):
        import json
        return {"content": [{
            "type": "text",
            "text": json.dumps(ctx.signals_full, ensure_ascii=False),
        }]}

    return create_sdk_mcp_server(name="signals", tools=[fetch_signal_detail])


# ── ROUTE session ─────────────────────────────────────────────────────────────

_TEXT_PREVIEW_CHARS = 1500

_SOURCE_FORMAT_LINE = {
    "pdf": "pdf",
    "image": "image (a single photographed/scanned page, not a PDF) — only "
             "mode=image is possible",
    "text": "text (a plain-text/CSV file, not a PDF) — only mode=text is "
            "possible; its opening content is shown below",
}


def _route_prompt(ctx, courses_block: str, extra_context: str | None) -> str:
    parts = [
        "You are routing ONE file from the deterministic pre-pass worklist. "
        "Everything up to the routing decision has already happened in code: "
        "the file is downloaded, deduped against the manifest, and its "
        "extraction signals are computed (below). In THIS session you only "
        "DECIDE, per your routing rules: skip vs translate, and when "
        "translating, the mode (text/image), English course name, and file "
        "type. Do NOT translate and do NOT try to call read_file, "
        "translate_*, save_to_vault, update_mapping, or skip_file — those do "
        "not exist here; translation and recording happen elsewhere based on "
        "your structured decision.",
        f"## File\npath: {ctx.path}\nfilename: {ctx.name}\nfile_id: {ctx.file_id}\n"
        f"source_format: {_SOURCE_FORMAT_LINE[ctx.source_kind]}",
        f"## Extraction signals\n"
        f"page_count: {ctx.signals['page_count']}\n"
        f"file_size_kb: {ctx.signals['file_size_kb']}\n"
        f"recognizability: {ctx.signals['recognizability']}\n"
        f"tokens_per_page: {ctx.signals['tokens_per_page']}\n"
        f"bytes_per_token: {ctx.signals['bytes_per_token']}\n"
        f"math_token_fraction: {ctx.signals['math_token_fraction']}\n"
        f"max_garbage_run_DIAGNOSTIC: {ctx.signals['max_garbage_run_DIAGNOSTIC']}\n"
        "(fetch_signal_detail returns the per-page breakdown if the scalars "
        "are genuinely ambiguous.)",
        f"## Approved course mappings (from courses.json)\n{courses_block}",
    ]
    if ctx.source_kind == "text":
        preview = (ctx.source_text or "")[:_TEXT_PREVIEW_CHARS]
        parts.insert(2, f"## Content preview (first {_TEXT_PREVIEW_CHARS} chars)\n{preview}")
    if extra_context:
        parts.append(f"## Additional context from a previous attempt\n{extra_context}")
    parts.append(
        "Decide now and return the structured decision. skip_reason and "
        "permanent only matter for skips — permanent=true is a deliberate "
        "skip of the file itself (recorded; never re-offered while its bytes "
        "are unchanged), permanent=false is the skip-floor (run-log only; "
        "offered again next run, so a rename/move by the user gets it "
        "picked up); mode/course_english/file_type only for translations "
        "(custom_subfolder only with file_type=other); unofficial_solution "
        "only for translated exam solutions that aren't clearly official."
    )
    return "\n\n".join(parts)


async def route_file(ctx, courses_block: str, model: str,
                     extra_context: str | None = None) -> tuple[dict, ResultMessage]:
    """Run the ROUTE session for one prepared file. Returns (decision, result)."""
    options = ClaudeAgentOptions(
        system_prompt=ROUTING_PROMPT_PATH.read_text(encoding="utf-8"),
        model=model,
        tools=[],                       # no built-in tools in a route session
        mcp_servers={"signals": _signals_server(ctx)},
        strict_mcp_config=True,
        allowed_tools=["mcp__signals__fetch_signal_detail"],
        permission_mode="dontAsk",      # deny anything not pre-approved
        max_turns=6,
        output_format=ROUTE_DECISION_SCHEMA,
    )
    result = await _run(options, _route_prompt(ctx, courses_block, extra_context))
    decision = result.structured_output
    if not isinstance(decision, dict) or "action" not in decision:
        raise RuntimeError(f"route session returned no usable decision: {result.result!r}")
    return decision, result


# ── TRANSLATE session ─────────────────────────────────────────────────────────

def extract_pdf_text(pdf_bytes: bytes) -> str:
    """pypdf extraction with the legacy 50-char floor. Raises RuntimeError on
    an unusable yield (caller feeds that back to a route session, which then
    decides image-retry vs skip — same recovery as the legacy path)."""
    reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
    extracted = "\n\n".join(page.extract_text() or "" for page in reader.pages).strip()
    if len(extracted) < 50:
        raise RuntimeError(
            f"Text extraction returned only {len(extracted)} chars — "
            "run in image mode instead"
        )
    return extracted


UNOFFICIAL_SOLUTION_INSTRUCTION = (
    "## This source is an UNOFFICIAL solution\n"
    "It was written and uploaded by a past student (no official solution was "
    "published). Such solutions are usually good but not necessarily correct "
    "or optimal, so the reader must review it with care:\n"
    "1. Add `solution_source: unofficial-student` to the YAML frontmatter.\n"
    "2. Directly under the H1, insert exactly this callout:\n"
    "   > [!warning] Unofficial student solution\n"
    "   > Written by a past student, not the course staff. Usually good, but "
    "not guaranteed correct or optimal — check each step.\n"
    "3. Translate the student's work FAITHFULLY — never silently fix it.\n"
    "4. Wherever a step looks wrong (math, sign, units, a skipped "
    "justification, a misread question) or a clearly simpler / more standard "
    "method exists, add right after that step a callout\n"
    "   > [!note] Review: <what looks off, or the better approach, briefly>\n"
    "   Only where warranted — do not annotate correct steps.\n"
    "5. List every Review callout (one line each) in Translator Notes."
)


def _write_instruction(target: Path) -> str:
    return (
        "Write the COMPLETE translated markdown document to this exact "
        f"absolute path using the Write tool:\n{target}\n"
        "Do not output the translation as chat text. If the document is very "
        "long, write it in sequential parts: Write the opening portion first, "
        "then append each continuation with the Edit tool (old_string = the "
        "file's current final line, new_string = that line followed by the "
        "continuation).\n"
        "If per the system prompt you must REFUSE, do NOT write or edit any "
        "file — reply with a final message whose FIRST line is exactly "
        "'REFUSED: <reason>'. Otherwise, after the file is fully written, "
        "reply with the single word SAVED."
    )


# The Claude Code CLI silently drops the OLDEST image blocks of a request once
# their base64 passes a byte cap (24 MiB on first-party auth, 75 MiB
# otherwise; a server-side flag can move it) or their count passes 100. The
# model never learns which pages it lost; an 89-page lecture summary at ~420 KB
# per page came out as pages 54–89 only (Documentation/HISTORY.md, 2026-10-27;
# scripts/probe_image_cap.py reproduces it). Long image-mode files are
# therefore translated in parts, each kept well under both caps.
IMAGE_PART_MAX_B64_BYTES = 16 * 2**20
# Also bounds one part's output, so each session writes ~a lecture's worth.
IMAGE_PART_MAX_PAGES = 40

# Continuation parts see the end of the translation so far, to carry on the
# heading numbering and finish a section the previous part left open.
_PART_TAIL_LINES = 40

_GLOSSARY_HEADING = "## Glossary"
_NOTES_HEADING = "## Translator Notes"


def plan_image_parts(page_sizes: list[int],
                     max_bytes: int = IMAGE_PART_MAX_B64_BYTES,
                     max_pages: int = IMAGE_PART_MAX_PAGES) -> list[tuple[int, int]]:
    """Split pages (base64 lengths, in order) into contiguous 0-based,
    end-exclusive ranges whose byte total and page count stay within the
    limits. A single page over max_bytes still gets a part of its own."""
    parts, start, total = [], 0, 0
    for i, size in enumerate(page_sizes):
        if i > start and (total + size > max_bytes or i - start >= max_pages):
            parts.append((start, i))
            start, total = i, 0
        total += size
    if page_sizes:
        parts.append((start, len(page_sizes)))
    return parts


def _image_blocks(pages: list[tuple[str, str]]) -> list[dict]:
    """Image blocks for [(media_type, base64)] pages."""
    return [{
        "type": "image",
        "source": {"type": "base64", "media_type": media_type, "data": page_b64},
    } for media_type, page_b64 in pages]


def _image_preamble(today_date: str, course_english: str, name: str) -> str:
    return (
        f"Today's date is {today_date}. "
        "Translate the following Hebrew lecture per the system prompt.\n\n"
        f"Source mode: vision (page images at {DPI} DPI). "
        "Describe figures, diagrams, and handwritten content directly "
        "from what you see.\n\n"
        f"Course: {course_english}\n"
        f"Source file: {name}\n\n"
    )


def _part_instruction(k: int, n_parts: int, first: int, last: int,
                      page_count: int, so_far: str | None) -> str:
    """What part k (1-based) of a multi-part image translation must write."""
    lines = [
        f"## This session translates PART {k} of {n_parts}",
        f"The source has {page_count} pages, translated in {n_parts} parts by "
        f"separate sessions and joined afterwards. The images attached here "
        f"are pages {first}–{last} only, in order (image 1 = page {first}). "
        "Translate all of them, completely, and nothing else.",
    ]
    if k == 1:
        lines.append(
            "Begin with the YAML frontmatter and the H1, as for a whole "
            "document. Base the frontmatter on what these pages show.")
    else:
        lines.append(
            "Do NOT write YAML frontmatter or an H1: your text is appended "
            "directly after the previous part. Continue its heading levels and "
            "numbering. If it stops mid-section, continue that section without "
            "repeating its heading.")
    lines.append(
        f"End this part with exactly two closing sections, `{_GLOSSARY_HEADING}` "
        f"(table rows for terms on these pages) and `{_NOTES_HEADING}` "
        "(notes about these pages). They are merged across parts afterwards.")
    if so_far is not None:
        lines.append(f"Heading outline and final lines of the translation so far "
                     f"(for continuity only; do not repeat them):\n\n{so_far}")
    return "\n\n".join(lines)


def _split_closing(part_md: str) -> tuple[str, str, str]:
    """Split one part's markdown into (body, glossary, notes) at its closing
    sections. A part that left one out gets an empty string for it."""
    lines = part_md.rstrip("\n").split("\n")
    g = max((i for i, l in enumerate(lines) if l.strip() == _GLOSSARY_HEADING), default=None)
    n = max((i for i, l in enumerate(lines) if l.strip() == _NOTES_HEADING), default=None)
    cut = min(i for i in (g, n, len(lines)) if i is not None)
    body = "\n".join(lines[:cut]).rstrip()
    glossary = "\n".join(lines[g + 1:n if n is not None and n > g else len(lines)]).strip() \
        if g is not None else ""
    notes = "\n".join(lines[n + 1:g if g is not None and g > n else len(lines)]).strip() \
        if n is not None else ""
    return body, glossary, notes


def _so_far(body: str) -> str:
    lines = body.split("\n")
    outline = [l for l in lines if l.startswith("#")]
    return ("Outline:\n" + "\n".join(outline) + "\n\nFinal lines:\n"
            + "\n".join(lines[-_PART_TAIL_LINES:]))


def _merge_glossaries(glossaries: list[str]) -> str:
    """One table from the parts' tables: the first header, then every row
    whose first cell (the term) has not appeared yet."""
    header, rows, seen = [], [], set()
    for g in glossaries:
        table = [l for l in g.split("\n") if l.strip().startswith("|")]
        if len(table) < 2:
            continue
        if not header:
            header = table[:2]
        for row in table[2:]:
            key = row.strip().strip("|").split("|")[0].strip()
            if key and key not in seen:
                seen.add(key)
                rows.append(row)
    return "\n".join(header + rows)


def _assemble_parts(parts: list[str], ranges: list[tuple[int, int]]) -> str:
    """Join the parts' bodies and merge their closing sections into one
    Glossary and one Translator Notes with a subsection per page range."""
    split = [_split_closing(p) for p in parts]
    out = [b for b, _, _ in split]
    out.append(f"{_GLOSSARY_HEADING}\n\n{_merge_glossaries([g for _, g, _ in split])}")
    notes = [
        f"- Translated in {len(parts)} parts (pages "
        + ", ".join(f"{a + 1}–{b}" for a, b in ranges)
        + "), one session per part, so that every page image reached the model."
    ]
    for (a, b), (_, _, n) in zip(ranges, split):
        if n:
            notes.append(f"\n### Pages {a + 1}–{b}\n\n{n}")
    out.append(f"{_NOTES_HEADING}\n\n" + "\n".join(notes))
    return "\n\n".join(out) + "\n"


async def _translate_session(system: str, content: list[dict], cwd: Path,
                             model: str) -> tuple[str | None, ResultMessage]:
    """One translate session. Returns (refusal reason or None, result)."""
    async def _prompt_stream():
        yield {"type": "user", "message": {"role": "user", "content": content}}

    options = ClaudeAgentOptions(
        system_prompt=system,
        model=model,
        tools=["Write", "Edit"],
        allowed_tools=["Write", "Edit"],
        permission_mode="acceptEdits",
        cwd=str(cwd),
        max_turns=20,
    )
    result = await _run(options, _prompt_stream())
    final_text = (result.result or "").strip()
    if final_text.startswith("REFUSED:"):
        return final_text[len("REFUSED:"):].strip(), result
    return None, result


async def _translate_image_parts(pages: list[tuple[str, str]], ranges, preamble: str,
                                 target: Path, model: str
                                 ) -> tuple[str, list[ResultMessage]]:
    """Translate a long image-mode file part by part, in order, then write
    the joined document to target. Any refused part refuses the file, and
    nothing is written."""
    system = image_system_prompt()
    part_paths = [target.with_name(f"{target.stem}.part{k}.md")
                  for k in range(1, len(ranges) + 1)]
    for p in part_paths:
        p.unlink(missing_ok=True)
    results, parts = [], []
    try:
        for k, ((a, b), part_path) in enumerate(zip(ranges, part_paths), 1):
            so_far = (_so_far("\n\n".join(_split_closing(p)[0] for p in parts))
                      if parts else None)
            text = (preamble
                    + _part_instruction(k, len(ranges), a + 1, b, len(pages), so_far)
                    + "\n\n" + _write_instruction(part_path))
            refused, result = await _translate_session(
                system, [{"type": "text", "text": text}, *_image_blocks(pages[a:b])],
                target.parent, model)
            results.append(result)
            if refused is not None:
                return f"refused: pages {a + 1}–{b}: {refused}", results
            if not part_path.exists() or part_path.stat().st_size == 0:
                raise RuntimeError(
                    f"part {k} (pages {a + 1}–{b}) reported SAVED but "
                    f"{part_path} is missing/empty")
            parts.append(part_path.read_text(encoding="utf-8"))
        target.write_text(_assemble_parts(parts, ranges), encoding="utf-8")
        return "saved", results
    finally:
        for p in part_paths:
            p.unlink(missing_ok=True)


async def translate_file(ctx, mode: str, course_english: str, target: Path,
                         model: str, unofficial_solution: bool = False
                         ) -> tuple[str, list[ResultMessage]]:
    """Run the TRANSLATE session(s). Returns (status, results) where status is
    "saved" | "refused: <reason>" | "text_extraction_failed: <reason>" and
    results holds one ResultMessage per session run (several for a long
    image-mode file, translated in parts; none when text extraction failed).
    The .md is written by the session itself (or joined from its parts); the
    caller verifies and records.
    unofficial_solution adds the student-solution warning + review notes.
    """
    today_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    review = f"{UNOFFICIAL_SOLUTION_INSTRUCTION}\n\n" if unofficial_solution else ""

    # The CLI refuses to start in a cwd that doesn't exist, and a NEW course's
    # vault folder only comes into being when its first file is written — so
    # create it up front or the first file of every new course fails forever.
    target.parent.mkdir(parents=True, exist_ok=True)

    if mode == "text":
        if ctx.source_kind == "text":
            extracted = (ctx.source_text or "").strip()
            if not extracted:
                return "text_extraction_failed: text source is empty", []
            fmt_note = ("Source format: a plain-text/CSV file, not a lecture. "
                        "Keep its structure — render tabular data as a "
                        "markdown table.\n\n")
        else:
            try:
                extracted = extract_pdf_text(ctx.pdf_bytes)
            except RuntimeError as e:
                return f"text_extraction_failed: {e}", []
            fmt_note = ""
        system = text_system_prompt()
        content = [{
            "type": "text",
            "text": (
                f"Today's date is {today_date}. "
                "Translate the following Hebrew lecture per the system prompt.\n\n"
                f"{fmt_note}"
                f"Course: {course_english}\n"
                f"Source file: {ctx.name}\n\n"
                f"{extracted}\n\n"
                f"{review}"
                f"{_write_instruction(target)}"
            ),
        }]
    else:
        if ctx.source_kind == "image":
            pages = render_image_base64(ctx.pdf_bytes)
        else:
            pages = [("image/png", b64) for b64 in render_pdf_pages_base64(ctx.pdf_bytes)]
        preamble = _image_preamble(today_date, course_english, ctx.name) + review
        ranges = plan_image_parts([len(b64) for _, b64 in pages])
        if len(ranges) > 1:
            return await _translate_image_parts(pages, ranges, preamble, target, model)
        system = image_system_prompt()
        content = [{"type": "text", "text": preamble + _write_instruction(target)},
                   *_image_blocks(pages)]

    refused, result = await _translate_session(system, content, target.parent, model)
    if refused is not None:
        return f"refused: {refused}", [result]
    return "saved", [result]


# ── LOCATE-FIGURES session (the figure pass, core/figures.py) ─────────────────

_FIGURE_ENTRY = {
    "type": "object",
    "properties": {
        "index": {"type": ["integer", "null"],
                  "description": "Placeholder number; null for a figure no placeholder covers."},
        "page": {"type": "integer", "description": "1-based page number from its 'Page N' label."},
        "bbox": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4,
                 "description": "[x0, y0, x1, y1] in thousandths of page width/height, origin top-left."},
        "kind": {"type": "string", "enum": [
            "circuit", "plot", "geometry", "block_diagram", "table_image",
            "photo", "handwritten_sketch", "decorative"]},
        "caption_en": {"type": ["string", "null"]},
        "labels": {"type": "array", "items": {
            "type": "object",
            "properties": {"he": {"type": "string"}, "en": {"type": "string"}},
            "required": ["he", "en"],
        }},
        "data": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["index", "page", "bbox", "kind", "caption_en", "labels", "data"],
}

LOCATE_FIGURES_SCHEMA = {
    "type": "json_schema",
    "schema": {
        "type": "object",
        "properties": {
            "figures": {"type": "array", "items": _FIGURE_ENTRY},
            "not_found": {"type": "array", "items": {"type": "integer"}},
        },
        "required": ["figures", "not_found"],
    },
}

# Pages per locate session. Long lectures are split into chunks, each shown
# the full placeholder list; a placeholder is claimed by the first chunk that
# finds its figure.
LOCATE_PAGES_PER_CALL = 40

# Alt texts can run to 1600+ characters; the start is enough to match on.
_ALT_PREVIEW_CHARS = 400


def _placeholder_list(placeholders) -> str:
    lines = []
    for p in placeholders:
        alt = " ".join(p.alt.split())
        if len(alt) > _ALT_PREVIEW_CHARS:
            alt = alt[:_ALT_PREVIEW_CHARS] + "…"
        heading = f' (under heading "{p.heading}")' if p.heading else ""
        lines.append(f"[{p.index}]{heading} {alt}")
    return "\n".join(lines)


async def locate_figures(placeholders, source_bytes: bytes, source_kind: str,
                         source_name: str, model: str):
    """Run the LOCATE-FIGURES session(s) for one file. Returns
    ({"figures": [...], "not_found": [...]}, [ResultMessage, ...]) — one result
    per page chunk, for the caller's ledger."""
    if source_kind == "image":
        pages = render_image_base64(source_bytes)
    else:
        pages = [("image/png", b64) for b64 in render_pdf_pages_base64(source_bytes)]

    listing = _placeholder_list(placeholders)
    claimed, extra, results = {}, [], []
    for start in range(0, len(pages), LOCATE_PAGES_PER_CALL):
        chunk = pages[start:start + LOCATE_PAGES_PER_CALL]
        shown = f"pages {start + 1}–{start + len(chunk)} of {len(pages)}"
        content = [{"type": "text", "text": (
            f"Source file: {source_name}\n"
            f"You are shown {shown}.\n\n"
            f"Figure placeholders in the translation:\n{listing}"
        )}]
        for i, (media_type, b64) in enumerate(chunk, start=start + 1):
            content.append({"type": "text", "text": f"Page {i}"})
            content.append({"type": "image", "source": {
                "type": "base64", "media_type": media_type, "data": b64}})

        async def _prompt_stream(content=content):
            yield {"type": "user", "message": {"role": "user", "content": content}}

        options = ClaudeAgentOptions(
            system_prompt=locate_figures_system_prompt(),
            model=model,
            tools=[],
            permission_mode="dontAsk",
            max_turns=3,
            output_format=LOCATE_FIGURES_SCHEMA,
        )
        result = await _run(options, _prompt_stream())
        results.append(result)
        out = result.structured_output
        if not isinstance(out, dict) or "figures" not in out:
            raise RuntimeError(f"locate session returned no usable output: {result.result!r}")
        for fig in out["figures"]:
            idx = fig.get("index")
            if idx is None:
                extra.append(fig)
            elif idx not in claimed:
                claimed[idx] = fig

    figures = sorted(claimed.values(), key=lambda f: f["index"]) + extra
    not_found = [p.index for p in placeholders if p.index not in claimed]
    return {"figures": figures, "not_found": not_found}, results


# ── Course-naming session (upfront, before the fan-out) ───────────────────────

async def resolve_course_names(unmapped: list[str], courses_block: str,
                               model: str) -> tuple[dict[str, str], ResultMessage]:
    """ONE session that names every unmapped course folder before the
    concurrent fan-out, so parallel route sessions can never invent divergent
    names for the same new course. Returns ({hebrew: english}, result)."""
    folder_list = "\n".join(f"- {h}" for h in unmapped)
    prompt = (
        "These Google Drive course folders have no approved English mapping in "
        "courses.json. Apply your course auto-naming rules and name each one. "
        "Return ONLY the structured mappings — do not translate anything and do "
        "not call any tools.\n\n"
        f"## Unmapped course folders\n{folder_list}\n\n"
        f"## Existing approved mappings (style reference)\n{courses_block}"
    )
    options = ClaudeAgentOptions(
        system_prompt=ROUTING_PROMPT_PATH.read_text(encoding="utf-8"),
        model=model,
        tools=[],
        permission_mode="dontAsk",
        max_turns=3,
        output_format=COURSE_NAMING_SCHEMA,
    )
    result = await _run(options, prompt)
    out = result.structured_output or {}
    mappings = {m["hebrew"]: m["english"] for m in out.get("mappings", [])}
    return mappings, result
