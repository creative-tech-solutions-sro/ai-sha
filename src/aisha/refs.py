"""@file / @url context references (Hermes-style inline expansion).

Any ``@path`` token in a prompt that resolves to a file inside the project
root — or an ``@https://…`` URL — is expanded: the message keeps the token
and gets the content appended in a labelled block. Bot mentions (``@helper``)
and emails are never expanded (only resolvable paths/URLs are).
"""

from __future__ import annotations

import base64
import re
from pathlib import Path
from urllib.parse import urlparse

import httpx

from .tools.web import _UA, html_to_text

REF_RE = re.compile(
    r"(?<![\w@./\\-])@"                       # @ not part of email/word/path
    r"(?P<ref>"
    r"https?://[^\s)\]}>\"']+"                # URL
    r"|[\w.\-]+(?:[/\\][\w.\-]+)+"            # path containing a separator
    r"|[^\s@/\\]+\.[A-Za-z0-9]{1,8}"          # file with an extension
    r")"
)

REF_LIMIT = 40_000
DIR_LISTING_MAX = 200

# vision: @image tokens become multimodal content parts, not text
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
IMAGE_MAX_BYTES = 4_000_000
IMAGE_MAX_COUNT = 4
_MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
         ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp"}


async def expand_refs(prompt: str, root: Path,
                      limit: int = REF_LIMIT) -> tuple[str, list[str]]:
    """Append content for every resolvable @ref. Returns (prompt, attached)."""
    if "@" not in prompt:
        return prompt, []
    matches = list(REF_RE.finditer(prompt))
    if not matches:
        return prompt, []

    root = root.resolve()
    blocks: list[str] = []
    attached: list[str] = []
    seen: set[str] = set()
    for m in matches:
        ref = m.group("ref")
        if ref in seen:
            continue
        seen.add(ref)
        if _is_image_ref(ref, root):
            continue                      # images are handled by collect_images
        text = await _load_ref(ref, root, limit)
        if text is None:
            continue
        attached.append(ref)
        blocks.append(f"[reference: @{ref}]\n{text}\n[/reference]")
    if not blocks:
        return prompt, []
    return prompt.rstrip() + "\n\n" + "\n\n".join(blocks), attached


def _image_path(ref: str, root: Path) -> Path | None:
    """Resolve an @ref to a local image path inside root (None if not one)."""
    if ref.startswith(("http://", "https://")):
        return None
    p = Path(ref)
    if not p.is_absolute():
        p = root / p
    if p.suffix.lower() not in IMAGE_EXTS:
        return None
    try:
        p = p.resolve()
        p.relative_to(root.resolve())      # must stay inside the project root
    except (ValueError, OSError):
        return None
    return p


def _is_image_ref(ref: str, root: Path) -> bool:
    if ref.startswith(("http://", "https://")):
        return Path(urlparse(ref).path).suffix.lower() in IMAGE_EXTS
    return _image_path(ref, root) is not None


def collect_images(prompt: str, root: Path,
                   max_images: int = IMAGE_MAX_COUNT,
                   max_bytes: int = IMAGE_MAX_BYTES) -> list[str]:
    """Resolve @image refs to data: URLs for multimodal messages.

    Local files (inside the project root) are base64-encoded; remote image
    URLs pass through for the provider to fetch. Never raises.
    """
    if "@" not in prompt:
        return []
    root = root.resolve()
    out: list[str] = []
    seen: set[str] = set()
    for m in REF_RE.finditer(prompt):
        ref = m.group("ref")
        if ref in seen or len(out) >= max_images:
            continue
        seen.add(ref)
        if ref.startswith(("http://", "https://")):
            if Path(urlparse(ref).path).suffix.lower() in IMAGE_EXTS:
                out.append(ref)
            continue
        p = _image_path(ref, root)
        if p is None or not p.is_file():
            continue
        try:
            if p.stat().st_size > max_bytes:
                continue
            data = p.read_bytes()
        except OSError:
            continue
        out.append(f"data:{_MIME.get(p.suffix.lower(), 'image/png')};"
                   f"base64,{base64.b64encode(data).decode('ascii')}")
    return out


async def _load_ref(ref: str, root: Path, limit: int) -> str | None:
    if ref.startswith(("http://", "https://")):
        return await _fetch_url(ref, limit)

    p = Path(ref)
    if not p.is_absolute():
        p = root / p
    try:
        p = p.resolve()
        p.relative_to(root)                 # must stay inside the project root
    except (ValueError, OSError):
        return None
    if p.is_dir():
        names: list[str] = []
        try:
            for child in sorted(p.iterdir())[:DIR_LISTING_MAX]:
                names.append(f"- {child.name}{'/' if child.is_dir() else ''}")
        except OSError:
            return None
        return "(directory listing)\n" + "\n".join(names)
    if not p.is_file():
        return None
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if len(text) > limit:
        text = text[:limit] + f"\n…[truncated at {limit} chars]"
    return text


async def _fetch_url(url: str, limit: int) -> str | None:
    try:
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True,
                                     headers={"user-agent": _UA}) as client:
            resp = await client.get(url)
        if resp.status_code >= 400:
            return None
        ctype = resp.headers.get("content-type", "")
        body = resp.text
    except (httpx.HTTPError, OSError, ValueError):
        return None
    text = html_to_text(body) if (
        "html" in ctype or body.lstrip()[:1] == "<") else body
    if len(text) > limit:
        text = text[:limit] + f"\n…[truncated at {limit} chars]"
    return text
