#!/usr/bin/env python3
"""Check relative file links and heading fragments in repository Markdown files."""

from __future__ import annotations

import argparse
import sys
import unicodedata
from pathlib import Path
from urllib.parse import unquote, urlsplit

from markdown_it import MarkdownIt
from markdown_it.token import Token


def markdown_files(root: Path) -> list[Path]:
    return sorted((*root.glob("*.md"), *root.glob("docs/*.md")))


def _plain_heading(tokens: list[Token]) -> str:
    """Return visible heading text, excluding markup and inline HTML."""
    parts: list[str] = []
    for token in tokens:
        if token.type in ("text", "code_inline"):
            parts.append(token.content)
        elif token.type in ("softbreak", "hardbreak"):
            parts.append(" ")
        elif token.type == "image":
            parts.append(token.content)
    return "".join(parts)


def heading_slug(text: str) -> str:
    """Build a GitHub-style heading slug, retaining Unicode letters and numbers."""
    text = text.lower()
    kept: list[str] = []
    for char in text:
        category = unicodedata.category(char)
        if char == " ":
            kept.append("-")
        elif char == "_" or char == "-" or category[0] in ("L", "N") or category in ("Mn", "Mc"):
            kept.append(char)
    return "".join(kept)


def _document(file: Path) -> tuple[list[tuple[str, str]], set[str]]:
    source = file.read_text(encoding="utf-8")
    tokens = MarkdownIt().enable(["table", "strikethrough"]).parse(source)
    links: list[tuple[str, str]] = []
    headings: set[str] = set()
    for index, token in enumerate(tokens):
        if token.type == "heading_open" and index + 1 < len(tokens) and tokens[index + 1].type == "inline":
            base = heading_slug(_plain_heading(tokens[index + 1].children or []))
            slug = base
            suffix = 0
            while slug in headings:
                suffix += 1
                slug = f"{base}-{suffix}"
            headings.add(slug)
        if token.type == "inline":
            for child in token.children or []:
                if child.type == "link_open":
                    href = child.attrGet("href")
                    if href is not None:
                        links.append((href, str(token.map[0] + 1) if token.map else ""))
    return links, headings


def check(root: Path) -> list[str]:
    root = root.resolve()
    diagnostics: list[str] = []
    heading_cache: dict[Path, set[str]] = {}
    for source in markdown_files(root):
        try:
            links, headings = _document(source)
        except (OSError, UnicodeError) as error:
            diagnostics.append(f"{source.relative_to(root)}: cannot read Markdown: {error}")
            continue
        heading_cache[source.resolve()] = headings
        for href, location in links:
            parsed = urlsplit(href)
            if parsed.scheme or parsed.netloc or href.startswith("//"):
                continue
            target_path = unquote(parsed.path)
            if target_path.startswith("/"):
                target = (root / target_path.lstrip("/")).resolve()
            else:
                target = (source.parent / target_path).resolve() if target_path else source.resolve()
            try:
                target.relative_to(root)
            except ValueError:
                suffix = f":{location}" if location else ""
                diagnostics.append(f"{source.relative_to(root)}{suffix}: link escapes repository: {href}")
                continue
            if not target.exists():
                suffix = f":{location}" if location else ""
                diagnostics.append(f"{source.relative_to(root)}{suffix}: broken relative link: {href}")
                continue
            fragment = unquote(parsed.fragment)
            if fragment and target.suffix.lower() == ".md":
                if target not in heading_cache:
                    try:
                        _, target_headings = _document(target)
                    except (OSError, UnicodeError) as error:
                        diagnostics.append(f"{target.relative_to(root)}: cannot read Markdown: {error}")
                        continue
                    heading_cache[target] = target_headings
                if fragment not in heading_cache[target]:
                    diagnostics.append(
                        f"{source.relative_to(root)}{':' + location if location else ''}: broken heading anchor "
                        f"#{fragment} in {target.relative_to(root)}"
                    )
    return diagnostics


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args(argv)
    diagnostics = check(args.root)
    if diagnostics:
        print("Markdown link check failed:")
        for diagnostic in diagnostics:
            print(f"  {diagnostic}")
        return 1
    print("Markdown links and heading anchors are valid.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
