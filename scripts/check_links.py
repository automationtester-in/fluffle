#!/usr/bin/env python3
"""Check relative file links and heading fragments in repository Markdown files."""

from __future__ import annotations

import argparse
import sys
import unicodedata
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit

from markdown_it import MarkdownIt
from markdown_it.token import Token


class _HTMLDestinations(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[str] = []
        self.anchors: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag in ("a", "img"):
            destination = attributes.get("href" if tag == "a" else "src")
            if destination is not None:
                self.links.append(destination)
        for anchor in (attributes.get("id"), attributes.get("name") if tag == "a" else None):
            if anchor:
                self.anchors.add(anchor)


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
    html = _HTMLDestinations()
    for index, token in enumerate(tokens):
        if token.type == "heading_open" and index + 1 < len(tokens) and tokens[index + 1].type == "inline":
            base = heading_slug(_plain_heading(tokens[index + 1].children or []))
            slug = base
            suffix = 0
            while slug in headings:
                suffix += 1
                slug = f"{base}-{suffix}"
            headings.add(slug)
        location = str(token.map[0] + 1) if token.map else ""
        for child in token.children or [token]:
            if child.type in ("link_open", "image"):
                destination = child.attrGet("href" if child.type == "link_open" else "src")
                if destination is not None:
                    links.append((destination, location))
            elif child.type in ("html_inline", "html_block"):
                html.feed(child.content)
                links.extend((destination, location) for destination in html.links)
                html.links.clear()
    html.close()
    return links, headings | html.anchors


# README.md is also the PyPI project description, where relative links break. It links to this repository's files
# with absolute GitHub URLs, which are checked against the local tree like relative links.
REPOSITORY_URLS = (
    "https://github.com/automationtester-in/fluffle/blob/main/",
    "https://github.com/automationtester-in/fluffle/tree/main/",
)


def _repository_path(href: str) -> str | None:
    """The repository-relative path (with any fragment) for a link to this repository's main branch, else None."""
    for prefix in REPOSITORY_URLS:
        if href.startswith(prefix):
            return href[len(prefix) :]
    return None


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
            source_location = f"{source.relative_to(root)}:{location}" if location else str(source.relative_to(root))
            try:
                parsed = urlsplit(href)
            except ValueError:
                diagnostics.append(f"{source_location}: invalid link: {href}")
                continue
            repo_path = _repository_path(href)
            if repo_path is not None:
                parsed = urlsplit("/" + repo_path)
            elif parsed.scheme or parsed.netloc or href.startswith("//"):
                continue
            target_path = unquote(parsed.path)
            base = root if target_path.startswith("/") else source.parent
            try:
                target = (base / target_path.lstrip("/")).resolve() if target_path else source.resolve()
            except (OSError, RuntimeError, ValueError):
                diagnostics.append(f"{source_location}: invalid link path: {href}")
                continue
            try:
                target.relative_to(root)
            except ValueError:
                diagnostics.append(f"{source_location}: link escapes repository: {href}")
                continue
            if not target.exists():
                diagnostics.append(f"{source_location}: broken relative link: {href}")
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
                        f"{source_location}: broken heading anchor #{fragment} in {target.relative_to(root)}"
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
