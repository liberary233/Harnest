"""Translate explicit provider citations to portable Markdown, without changing storage."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from urllib.parse import quote, unquote

from markdown_it import MarkdownIt

# Match only named directives with quoted attributes. Never infer file access from prose.
_DIRECTIVE = re.compile(r':([a-z][a-z0-9-]*)\{((?:\s*[\w-]+\s*=\s*"(?:[^"\\\r\n]|\\.)*")+)\s*\}')
_ATTR = re.compile(r'([\w-]+)\s*=\s*("(?:[^"\\\r\n]|\\.)*")')



@dataclass(frozen=True)
class Reference:
    path: str

    def markdown(self) -> str:
        path = self.path
        if path.startswith("file:///"):
            path = unquote(path[len("file://"):])
        if not path or path.startswith("//") or re.match(r"^[a-zA-Z][\w+.-]*:", path):
            raise ValueError("not a local file")
        if any(ord(c) < 32 for c in path):
            raise ValueError("invalid path")
        label = PurePosixPath(path).name
        if not label:
            raise ValueError("missing filename")
        label = re.sub(r'([\\[\]`*_<>|$&~])', r'\\\1', label)
        return f"[{label}](<{quote(path, safe='/:-._~')}>)"


def codex_file(attrs):
    return Reference(attrs["path"])


# Register formats here, independent of model name, account or CLI transport.
ADAPTERS = {"codex-file-citation": codex_file}


def normalize(text: str, parser: MarkdownIt) -> str:
    if not any(":" + tag + "{" in text for tag in ADAPTERS):
        return text
    # Let the Markdown parser identify literal contexts, including multiline
    # code spans and fences. Replace only markers that survived as ordinary text.
    prefix = "\ue123REF"
    while prefix in text:
        prefix += "_"
    marker = re.compile(re.escape(prefix) + r"(\d+)\ue124")
    matches = []

    def mark(match):
        matches.append(match)
        return f"{prefix}{len(matches) - 1}\ue124"

    marked = _DIRECTIVE.sub(mark, text)
    if not matches:
        return text
    eligible = set()
    for block in parser.parse(marked):
        in_link = False
        for child in block.children or ():
            if child.type in ("link_open", "link_close"):
                in_link = child.type == "link_open"
            elif child.type == "text" and not in_link:
                eligible.update(marker.findall(child.content))

    def convert(slot):
        match = matches[int(slot[1])]
        adapter = ADAPTERS.get(match[1])
        if not adapter or slot[1] not in eligible:
            return match[0]
        try:
            pairs = _ATTR.findall(match[2])
            attrs = {key: json.loads(value) for key, value in pairs}
            if len(attrs) != len(pairs):
                return match[0]
            return adapter(attrs).markdown()
        except (KeyError, ValueError):
            return match[0]

    return marker.sub(convert, marked)
