"""Small comment-preserving TOML editor for aisha.toml.

Used to persist backbone options (e.g. ``[backbones.hermes.options]``
admin login settings) without rewriting the whole file — the same
regex-replacement style the web UI uses for [core]/[harness].
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any


def toml_quote(v: Any) -> str:
    """TOML literal for a scalar — multi-line strings use \"\"\" blocks."""
    s = str(v)
    if "\n" in s or "\r" in s:
        body = s.replace("\\", "\\\\").replace('"""', '\\"\\"\\"')
        if body.endswith('"'):
            body = body[:-1] + '\\"'
        return '"""' + body + '"""'
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _fmt_line(key: str, v: Any) -> str:
    if isinstance(v, bool):
        return f"{key} = {'true' if v else 'false'}"
    if isinstance(v, (int, float)):
        return f"{key} = {v}"
    if isinstance(v, list):
        return f"{key} = [{', '.join(toml_quote(x) for x in v)}]"
    return f"{key} = {toml_quote(v)}"


def set_toml_key(path: Path, table: str, key: str, value: Any) -> None:
    """Set ``key = <value>`` inside ``[table]`` (creates the table if absent)."""
    path = Path(path)
    content = path.read_text(encoding="utf-8") if path.is_file() else ""
    line = _fmt_line(key, value)
    header = f"[{table}]"
    # existing table? replace or append the key inside it
    m = re.search(rf"^\[{re.escape(table)}\]", content, re.M)
    if m:
        start = m.end()
        nxt = re.search(r"^\[", content[start:], re.M)
        end = start + nxt.start() if nxt else len(content)
        block = content[start:end]
        key_pat = rf"(?m)^\s*{re.escape(key)}\s*=.*$"
        if re.search(key_pat, block):
            block = re.sub(key_pat, lambda _m: line, block, count=1)
        else:
            if block and not block.endswith("\n"):
                block += "\n"
            block += line + "\n"
        content = content[:start] + block + content[end:]
    else:
        if content and not content.endswith("\n"):
            content += "\n"
        content += f"\n{header}\n{line}\n"
    path.write_text(content, encoding="utf-8")


def delete_toml_key(path: Path, table: str, key: str) -> bool:
    """Remove ``key`` from ``[table]``. Returns True if a line was removed.

    If the table is left with no real keys (only blanks/comments), the
    header line is removed too so no empty section lingers.
    """
    path = Path(path)
    if not path.is_file():
        return False
    content = path.read_text(encoding="utf-8")
    m = re.search(rf"^\[{re.escape(table)}\][^\n]*\n?", content, re.M)
    if not m:
        return False
    start = m.end()
    nxt = re.search(r"^\[", content[start:], re.M)
    end = start + nxt.start() if nxt else len(content)
    block = content[start:end]
    new_block, n = re.subn(rf"(?m)^\s*{re.escape(key)}\s*=.*\n?", "", block,
                           count=1)
    if not n:
        return False
    # drop the header too when nothing but blanks/comments remain
    remainder = [ln for ln in new_block.splitlines()
                 if ln.strip() and not ln.strip().startswith("#")]
    if not remainder:
        content = content[:m.start()] + content[end:]
        if content and not content.endswith("\n"):
            content += "\n"
    else:
        content = content[:start] + new_block + content[end:]
    path.write_text(content, encoding="utf-8")
    return True
