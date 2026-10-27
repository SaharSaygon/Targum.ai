"""
probe_image_cap.py — live check of how many page images one Agent SDK
session actually shows the model.

Sends N synthetic pages, each a large number on a white band above a strip of
random noise (the noise sets each PNG's byte size, the number stays legible),
in ONE user message, the same way sdk/sessions.py translate_file does, and
asks the model which page numbers it sees.

The Claude Code CLI silently strips the OLDEST image blocks once a request's
base64 media passes its byte cap (24 MiB on first-party auth; see
Documentation/HISTORY.md, 2026-10-27). With the defaults below (60 pages of
~500 KB base64, 29.7 MiB) the model sees only P22–P60. Keep --kb under ~700:
the CLI recompresses larger single images, which hides the cap.

Costs a few cents on the subscription. Run from the repo root:
    .venv/bin/python -m scripts.probe_image_cap [--pages 60] [--kb 500] [--model claude-opus-5-5]
"""

import argparse
import asyncio
import base64
import io
import os

from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, query
from PIL import Image, ImageDraw, ImageFont


def synthetic_page(number: int, b64_kb: int) -> str:
    """A PNG whose base64 is ~b64_kb KB: the page number on top, noise below."""
    width = 600
    noise_rows = max(1, int(b64_kb * 1024 * 0.75 / (width * 3)))
    img = Image.new("RGB", (width, 200 + noise_rows), "white")
    noise = Image.frombytes("RGB", (width, noise_rows), os.urandom(width * noise_rows * 3))
    img.paste(noise, (0, 200))
    try:
        font = ImageFont.truetype("/System/Library/Fonts/Helvetica.ttc", 120)
    except OSError:
        font = ImageFont.load_default()
    ImageDraw.Draw(img).text((40, 30), f"P{number}", fill="black", font=font)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("utf-8")


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pages", type=int, default=60)
    ap.add_argument("--kb", type=int, default=500, help="target base64 KB per page")
    ap.add_argument("--model", default="claude-opus-5-5")
    args = ap.parse_args()

    os.environ.pop("ANTHROPIC_API_KEY", None)   # subscription, as in agent_sdk
    pages = [synthetic_page(i + 1, args.kb) for i in range(args.pages)]
    total = sum(len(p) for p in pages)
    print(f"{args.pages} pages, {total / 2**20:.1f} MiB base64 in one message")

    content = [{"type": "text", "text": (
        f"I attached {args.pages} images, each labelled P<number> at the top. "
        "List every label you can see, in order, comma-separated, then on a "
        "new line the count. Nothing else.")}]
    for p in pages:
        content.append({"type": "image",
                        "source": {"type": "base64", "media_type": "image/png", "data": p}})

    async def stream():
        yield {"type": "user", "message": {"role": "user", "content": content}}

    options = ClaudeAgentOptions(model=args.model, tools=[], max_turns=1,
                                 permission_mode="dontAsk")
    async for m in query(prompt=stream(), options=options):
        if isinstance(m, ResultMessage):
            print("model saw:", (m.result or "").strip())


if __name__ == "__main__":
    asyncio.run(main())
