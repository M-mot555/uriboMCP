"""Read Quill editor content out of BEEF+ pages.

The lesson body is not in the page HTML: BEEF+ ships a ``QuillUtil`` script that
stores a JSON delta in a string literal and renders it in the browser.  This
module pulls that literal out with a regular expression and reads it as data;
it never runs the page's script.
"""
from __future__ import annotations

import json
import re

# Only these editors hold a page's own description.  A grader may fill other
# editors (``reportSubmissionText`` and friends) with text a student typed, so
# they are not readable here.
ALLOWED_NAMES = ("reportContents", "courseContents", "onlineContents")

_JS_STRING = r'"((?:\\.|[^"\\])*)"'


def quill_text(html: str, name: str) -> str | None:
    """Return the plain text of the Quill editor ``name`` in ``html``.

    Returns ``None`` when the editor is absent, its name is not allowed, or its
    payload cannot be read.  ``{"formula": "x"}`` inserts become ``$x$``; other
    object inserts (images, embeds) are dropped.
    """
    if name not in ALLOWED_NAMES:
        return None
    call = re.search(
        r"_QuillUtil\." + re.escape(name) + r"\.setJsonData\(\s*" + _JS_STRING,
        html,
        re.S,
    )
    if not call:
        return None
    try:
        # The argument is a JavaScript string literal: decoding it as a JSON
        # string undoes \uXXXX, \" and \n the same way the browser would.
        payload = json.loads('"' + call.group(1) + '"')
        data = json.loads(payload)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    ops = data.get("ops")
    if not isinstance(ops, list):
        return None
    parts: list[str] = []
    for op in ops:
        insert = op.get("insert") if isinstance(op, dict) else None
        if isinstance(insert, str):
            parts.append(insert)
        elif isinstance(insert, dict) and isinstance(insert.get("formula"), str):
            parts.append("$" + insert["formula"] + "$")
    return "".join(parts).strip()
