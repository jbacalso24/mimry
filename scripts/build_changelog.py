#!/usr/bin/env python3
"""Write the site's changelog page from CHANGELOG.md.

Run it after a release is added to CHANGELOG.md, so the site shows it:

    uv run python scripts/build_changelog.py

The page is plain HTML written with the standard library. The reader
accepts only the Markdown that CHANGELOG.md uses and raises ValueError,
naming the line, for anything else, so a new construct cannot render
wrong without anyone noticing.
"""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "CHANGELOG.md"
OUTPUT = ROOT / "site" / "changelog" / "index.html"
URL = "https://jbacalso24.github.io/mimry/changelog/"
DESCRIPTION = (
    "Every MIMRY release with its notes, dates and links to GitHub and PyPI, "
    "from the project changelog for the local code search and MCP server."
)
TITLE = "MIMRY changelog: every release and its notes"
IMAGE = "https://jbacalso24.github.io/mimry/social-preview.png"
IMAGE_ALT = "MIMRY: local code search and MCP server for AI coding agents"
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
RELEASE = re.compile(r"## ([0-9][0-9A-Za-z.+-]*) - (\d{4}-\d{2}-\d{2})")
# Block starts this reader does not support: tables, quotes, headings
# below ###, bullets other than "- ", fences, rules and ordered lists.
UNSUPPORTED = re.compile(r"(?:[|>#]|[-*+](?:\s|$)|-{3}|`{3}|~{3}|\d+[.)](?:\s|$))")
INLINE = re.compile(r"`(?P<code>[^`]+)`|\[(?P<label>[^\]]+)\]\((?P<url>https?://[^)\s]+)\)")

FAVICON = (
    "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16'%3E"
    "%3Cdefs%3E%3ClinearGradient id='b' x1='0' y1='0' x2='0' y2='1'%3E"
    "%3Cstop offset='0' stop-color='%23FFF'/%3E"
    "%3Cstop offset='.12' stop-color='%23FFF'/%3E"
    "%3Cstop offset='.5' stop-color='%236CF0FD'/%3E"
    "%3Cstop offset='1' stop-color='%2300CFFD'/%3E%3C/linearGradient%3E"
    "%3ClinearGradient id='a' x1='0' y1='0' x2='0' y2='1'%3E"
    "%3Cstop offset='0' stop-color='%23FFD02E'/%3E"
    "%3Cstop offset='.5' stop-color='%23FFA305'/%3E"
    "%3Cstop offset='1' stop-color='%23F98505'/%3E%3C/linearGradient%3E"
    "%3CradialGradient id='t' cx='.5' cy='.46' r='.62'%3E"
    "%3Cstop offset='0' stop-color='%2303254F'/%3E"
    "%3Cstop offset='.72' stop-color='%23000E22'/%3E"
    "%3Cstop offset='1' stop-color='%23000714'/%3E%3C/radialGradient%3E"
    "%3C/defs%3E%3Crect width='16' height='16' rx='3.5' fill='url(%23t)'/%3E"
    "%3Cg fill='url(%23b)'%3E%3Crect x='1' y='2' width='2' height='12' rx='1'/%3E"
    "%3Crect x='4' y='3' width='2' height='6' rx='1'/%3E"
    "%3Crect x='10' y='3' width='2' height='6' rx='1'/%3E"
    "%3Crect x='13' y='2' width='2' height='12' rx='1'/%3E%3C/g%3E"
    "%3Crect x='7' y='7' width='2' height='7' rx='1' fill='url(%23a)'/%3E"
    "%3C/svg%3E"
)

BRAND_MARK = (
    '<svg viewBox="0 0 16 16" aria-hidden="true" focusable="false"><defs>'
    '<linearGradient id="mimry-b" x1="0" y1="0" x2="0" y2="1">'
    '<stop offset="0" stop-color="#FFF"/><stop offset=".12" stop-color="#FFF"/>'
    '<stop offset=".5" stop-color="#6CF0FD"/>'
    '<stop offset="1" stop-color="#00CFFD"/></linearGradient>'
    '<linearGradient id="mimry-a" x1="0" y1="0" x2="0" y2="1">'
    '<stop offset="0" stop-color="#FFD02E"/>'
    '<stop offset=".5" stop-color="#FFA305"/>'
    '<stop offset="1" stop-color="#F98505"/></linearGradient>'
    '<radialGradient id="mimry-t" cx=".5" cy=".46" r=".62">'
    '<stop offset="0" stop-color="#03254F"/>'
    '<stop offset=".72" stop-color="#000E22"/>'
    '<stop offset="1" stop-color="#000714"/></radialGradient></defs>'
    '<rect width="16" height="16" rx="3.5" fill="url(#mimry-t)"/>'
    '<rect x="1" y="2" width="2" height="12" rx="1" fill="url(#mimry-b)"/>'
    '<rect x="4" y="3" width="2" height="6" rx="1" fill="url(#mimry-b)"/>'
    '<rect x="7" y="7" width="2" height="7" rx="1" fill="url(#mimry-a)"/>'
    '<rect x="10" y="3" width="2" height="6" rx="1" fill="url(#mimry-b)"/>'
    '<rect x="13" y="2" width="2" height="12" rx="1" fill="url(#mimry-b)"/></svg>'
)

# Restores the homepage theme before first paint. Kept out of the
# template so its braces need no escaping and the line fits the limit.
THEME_SCRIPT = (
    "<script>\n"
    'try { var t = localStorage.getItem("theme");'
    ' if (t === "light" || t === "dark") document.documentElement.dataset.theme = t; }'
    " catch (e) {}\n"
    "</script>"
)

PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<meta name="description" content="{description}">
<link rel="canonical" href="{url}">
<meta property="og:type" content="website">
<meta property="og:site_name" content="MIMRY">
<meta property="og:title" content="{title}">
<meta property="og:description" content="{description}">
<meta property="og:url" content="{url}">
<meta property="og:image" content="{image}">
<meta property="og:image:width" content="1280">
<meta property="og:image:height" content="640">
<meta property="og:image:alt" content="{image_alt}">
<meta name="twitter:card" content="summary_large_image">
<meta name="twitter:title" content="{title}">
<meta name="twitter:description" content="{description}">
<meta name="twitter:image" content="{image}">
<meta name="twitter:image:alt" content="{image_alt}">
<link rel="icon" href="{favicon}">
{theme_script}
<link rel="stylesheet" href="../guide.css">
<link rel="preload" href="../fonts/dm-sans.woff2" as="font" type="font/woff2" crossorigin>
<link rel="preload" href="../fonts/space-mono.woff2" as="font" type="font/woff2" crossorigin>
<script type="application/ld+json">
{json_ld}
</script>
</head>
<body>
<a class="skip" href="#main">Skip to content</a>
<header class="wrap top"><a class="brand" href="../">{brand_mark}MIMRY</a>
<nav aria-label="Main">
<a href="../claude-code/">Claude Code</a>
<a href="../codex/">Codex</a>
<a href="../context-retrieval/">Context retrieval</a>
<a href="../changelog/" aria-current="page">Changelog</a>
<a href="https://github.com/jbacalso24/mimry">GitHub</a>
</nav></header>
<main class="wrap" id="main">
<p class="breadcrumb"><a href="../">MIMRY</a> / Changelog</p>
<h1>Changelog</h1>
{lede}
<nav class="jump" aria-label="Jump to a release"><span>Jump to</span>{jump}</nav>
{articles}
</main>
<footer><div class="wrap"><span>MIMRY is local, open-source software.</span>
<nav aria-label="Project">
<a href="../">Home</a>
<a href="../claude-code/">Claude Code setup</a>
<a href="../codex/">Codex setup</a>
<a href="../agents/">Other agents</a>
<a href="../reduce-claude-code-tokens/">Reduce Claude Code tokens</a>
<a href="../mcp-code-search/">MCP code search</a>
<a href="../context-retrieval/">Context retrieval</a>
<a href="https://github.com/jbacalso24/mimry/blob/main/README.md">Documentation</a>
<a href="../llms.txt">llms.txt</a>
</nav></div></footer>
</body>
</html>
"""


@dataclass
class Section:
    title: str
    # ("p", lines) is a paragraph. ("ul", items) is a list whose items
    # are lists of lines: one bullet and its indented continuations.
    blocks: list[tuple[str, list]] = field(default_factory=list)


@dataclass
class Release:
    version: str
    day: date
    sections: list[Section] = field(default_factory=list)


def _fail(number: int, reason: str) -> ValueError:
    return ValueError(f"CHANGELOG.md line {number}: {reason}")


def _parse(markdown: str) -> tuple[list[str], list[Release]]:
    intro: list[str] = []
    releases: list[Release] = []
    section: Section | None = None
    # "p" or "li" while a paragraph or bullet is open, else None.
    open_block: str | None = None
    for number, raw in enumerate(markdown.split("\n"), start=1):
        line = raw.rstrip()
        match = RELEASE.fullmatch(line)
        if not line:
            open_block = None
        elif line == "# Changelog" and not releases and not intro:
            continue  # the page has its own h1
        elif line.startswith("# "):
            raise _fail(number, "the only title is '# Changelog'")
        elif match:
            try:
                day = date.fromisoformat(match.group(2))
            except ValueError:
                raise _fail(number, f"no such date {match.group(2)}") from None
            releases.append(Release(match.group(1), day))
            section = None
            open_block = None
        elif line.startswith("## "):
            raise _fail(number, "a release heading must read '## <version> - <YYYY-MM-DD>'")
        elif line.startswith("### "):
            if not releases:
                raise _fail(number, "a section must come after a release heading")
            section = Section(line[4:].strip())
            releases[-1].sections.append(section)
            open_block = None
        elif line.startswith("#"):
            raise _fail(number, "only the title, release and section headings are supported")
        elif line.startswith("- "):
            if section is None:
                raise _fail(number, "a bullet must be inside a ### section")
            if not section.blocks or section.blocks[-1][0] != "ul":
                section.blocks.append(("ul", []))
            section.blocks[-1][1].append([line[2:]])
            open_block = "li"
        elif line.startswith("  "):
            text = line[2:]
            if open_block != "li" or text[:1].isspace() or UNSUPPORTED.match(text):
                raise _fail(number, "an indented line must continue the bullet above it")
            section.blocks[-1][1][-1].append(text)
        elif line.startswith(" ") or UNSUPPORTED.match(line):
            raise _fail(number, f"unsupported Markdown: {line.strip()!r}")
        elif open_block == "li":
            raise _fail(number, "a bullet's continuation lines must be indented two spaces")
        elif section is None:
            if releases:
                raise _fail(number, "text must be inside a ### section")
            if open_block is None and intro:
                raise _fail(number, "only one intro paragraph is supported")
            intro.append(line)
            open_block = "p"
        else:
            if open_block == "p":
                section.blocks[-1][1].append(line)
            else:
                section.blocks.append(("p", [line]))
            open_block = "p"
    if not releases:
        raise ValueError("CHANGELOG.md has no release sections")
    return intro, releases


def _inline(text: str) -> str:
    out: list[str] = []
    end = 0
    for match in INLINE.finditer(text):
        out.append(html.escape(text[end : match.start()], quote=False))
        if match.group("code") is not None:
            out.append(f"<code>{html.escape(match.group('code'), quote=False)}</code>")
        else:
            href = html.escape(match.group("url"))
            label = html.escape(match.group("label"), quote=False)
            out.append(f'<a href="{href}">{label}</a>')
        end = match.end()
    out.append(html.escape(text[end:], quote=False))
    return "".join(out)


def _blocks(section: Section) -> str:
    out: list[str] = []
    for kind, content in section.blocks:
        if kind == "p":
            out.append(f"<p>{_inline(' '.join(content))}</p>")
        else:
            items = "".join(f"<li>{_inline(' '.join(lines))}</li>" for lines in content)
            out.append(f"<ul>{items}</ul>")
    return "\n".join(out)


def _article(release: Release, latest: bool) -> str:
    day = release.day
    version = release.version  # the pattern allows only URL-safe characters
    tag = ' <span class="tag">Latest</span>' if latest else ""
    sections = "\n".join(f"<h3>{_inline(s.title)}</h3>\n{_blocks(s)}" for s in release.sections)
    return (
        f'<article class="release" id="v{version}">\n'
        '<header class="release-meta">\n'
        f"<h2>{version}</h2>\n"
        f'<p class="release-date"><time datetime="{day.isoformat()}">'
        f"{day.day} {MONTHS[day.month - 1]} {day.year}</time>{tag}</p>\n"
        '<ul class="release-links">\n'
        f'<li><a href="https://github.com/jbacalso24/mimry/releases/tag/v{version}">'
        "Release notes on GitHub</a></li>\n"
        f'<li><a href="https://pypi.org/project/mimry/{version}/">PyPI</a></li>\n'
        "</ul>\n"
        "</header>\n"
        f'<div class="release-notes">\n{sections}\n</div>\n'
        "</article>"
    )


def render(markdown: str) -> str:
    intro, releases = _parse(markdown)
    lede = f'<p class="lede">{_inline(" ".join(intro))}</p>' if intro else ""
    jump = "".join(f'<a href="#v{r.version}">{r.version}</a>' for r in releases)
    articles = "\n".join(_article(r, latest=i == 0) for i, r in enumerate(releases))
    json_ld = json.dumps(
        {
            "@context": "https://schema.org",
            "@graph": [
                {
                    "@type": "CollectionPage",
                    "name": TITLE,
                    "url": URL,
                    "description": DESCRIPTION,
                },
                {
                    "@type": "BreadcrumbList",
                    "itemListElement": [
                        {
                            "@type": "ListItem",
                            "position": 1,
                            "name": "MIMRY",
                            "item": "https://jbacalso24.github.io/mimry/",
                        },
                        {"@type": "ListItem", "position": 2, "name": "Changelog", "item": URL},
                    ],
                },
            ],
        },
        separators=(",", ":"),
    )
    return PAGE.format(
        title=TITLE,
        description=DESCRIPTION,
        image=IMAGE,
        image_alt=IMAGE_ALT,
        url=URL,
        favicon=FAVICON,
        theme_script=THEME_SCRIPT,
        brand_mark=BRAND_MARK,
        json_ld=json_ld,
        lede=lede,
        jump=jump,
        articles=articles,
    )


def main() -> None:
    markdown = SOURCE.read_text(encoding="utf-8")
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    # Bytes, not text mode, so Windows never writes CRLF.
    OUTPUT.write_bytes(render(markdown).encode("utf-8"))
    print(f"Wrote {OUTPUT.relative_to(ROOT).as_posix()}")


if __name__ == "__main__":
    main()
