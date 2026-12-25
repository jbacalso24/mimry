from __future__ import annotations

import json
import posixpath
import tomllib
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlparse
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[1]
SITE = ROOT / "site"
BASE = "https://jbacalso24.github.io/mimry/"
PAGES = {
    "": SITE / "index.html",
    "claude-code/": SITE / "claude-code" / "index.html",
    "codex/": SITE / "codex" / "index.html",
    "context-retrieval/": SITE / "context-retrieval" / "index.html",
    "reduce-claude-code-tokens/": SITE / "reduce-claude-code-tokens" / "index.html",
    "mcp-code-search/": SITE / "mcp-code-search" / "index.html",
    "agents/": SITE / "agents" / "index.html",
    "changelog/": SITE / "changelog" / "index.html",
}
# Guides carry a TechArticle with dates and a visible "Updated" line.
GUIDES = (
    "claude-code/",
    "codex/",
    "context-retrieval/",
    "reduce-claude-code-tokens/",
    "mcp-code-search/",
    "agents/",
)
LASTMOD = "2026-12-25"
IMAGE = BASE + "social-preview.png"
NOT_FOUND = SITE / "404.html"


def _norm(text: str) -> str:
    return " ".join(text.split())


class FaqParser(HTMLParser):
    """Question and answer text of each h3 and p in the FAQ."""

    def __init__(self) -> None:
        super().__init__()
        self.pairs: list[tuple[str, str]] = []
        self._in_faq = False
        self._in_h3 = False
        self._in_p = False
        self._question: list[str] = []
        self._answer: list[str] = []
        self._pending = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "section" and dict(attrs).get("id") == "faq":
            self._in_faq = True
        elif self._in_faq and tag == "h3":
            self._in_h3, self._question = True, []
        elif self._in_faq and tag == "p":
            self._in_p, self._answer = True, []

    def handle_endtag(self, tag: str) -> None:
        if tag == "section":
            self._in_faq = False
        elif tag == "h3" and self._in_h3:
            self._in_h3 = False
            self._pending = _norm("".join(self._question))
        elif tag == "p" and self._in_p:
            self._in_p = False
            self.pairs.append((self._pending, _norm("".join(self._answer))))

    def handle_data(self, data: str) -> None:
        if self._in_h3:
            self._question.append(data)
        if self._in_p:
            self._answer.append(data)


class PageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.title = ""
        self._in_title = False
        self.meta: list[dict[str, str]] = []
        self.links: list[str] = []
        self.h1_count = 0
        self._json_ld = False
        self._json_chunks: list[str] = []
        self.json_ld: list[object] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {key: value or "" for key, value in attrs}
        if tag == "title":
            self._in_title = True
        elif tag == "meta":
            self.meta.append(values)
        elif tag == "link":
            if values.get("rel") == "canonical":
                self.meta.append({"canonical": values.get("href", "")})
            if values.get("href"):
                self.links.append(values["href"])
        elif tag == "a" and values.get("href"):
            self.links.append(values["href"])
        elif tag == "h1":
            self.h1_count += 1
        elif tag == "script" and values.get("type") == "application/ld+json":
            self._json_ld = True
            self._json_chunks = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "title":
            self._in_title = False
        elif tag == "script" and self._json_ld:
            self.json_ld.append(json.loads("".join(self._json_chunks)))
            self._json_ld = False

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
        if self._json_ld:
            self._json_chunks.append(data)


def parse(path: Path) -> PageParser:
    parser = PageParser()
    parser.feed(path.read_text(encoding="utf-8"))
    return parser


def meta_value(parser: PageParser, key: str, value: str | None = None) -> str:
    for item in parser.meta:
        if value is None and key in item:
            return item[key]
        if value is not None and item.get(key) == value:
            return item.get("content", "")
    return ""


def nodes(parser: PageParser) -> list[dict]:
    """Every JSON-LD node, with @graph members spread out."""
    found: list[dict] = []
    for value in parser.json_ld:
        assert isinstance(value, dict)
        found.extend(value["@graph"] if "@graph" in value else [value])
    return found


def local_target(page_key: str, href: str) -> Path | None:
    parsed = urlparse(href)
    if parsed.scheme or href.startswith("//") or href.startswith("#"):
        return None
    path = parsed.path
    if path.startswith("/mimry/"):  # the 404 page uses site-root paths
        path, page_key = path[len("/mimry/") :], ""
    rel = posixpath.normpath(posixpath.join(page_key, path))
    if path.endswith("/") or rel == ".":
        rel = posixpath.join(rel, "index.html")
    target = SITE / rel
    if target == SITE / "llms.txt":
        target = ROOT / "llms.txt"  # copied to the deployment root by pages.yml
    return target


def test_static_pages_have_unique_search_metadata_and_valid_schema() -> None:
    titles: set[str] = set()
    descriptions: set[str] = set()
    canonicals: set[str] = set()
    for key, path in PAGES.items():
        parser = parse(path)
        description = meta_value(parser, "name", "description")
        canonical = meta_value(parser, "canonical")
        assert parser.title and parser.title not in titles
        assert len(parser.title) <= 60, f"{key} title is {len(parser.title)} characters"
        assert 70 <= len(description) <= 160, f"{key} description is {len(description)} characters"
        assert description not in descriptions
        assert canonical == BASE + key and canonical not in canonicals
        assert meta_value(parser, "property", "og:title") == parser.title
        assert meta_value(parser, "property", "og:description") == description
        assert meta_value(parser, "property", "og:url") == canonical
        assert meta_value(parser, "name", "twitter:title") == parser.title
        assert meta_value(parser, "name", "twitter:description") == description
        assert parser.h1_count == 1
        assert parser.json_ld
        for value in parser.json_ld:
            assert isinstance(value, dict)
            assert value.get("@context") == "https://schema.org"
            assert "@type" in value or "@graph" in value
        for node in nodes(parser):
            assert node.get("@type"), f"{key} has a JSON-LD node without @type"
        titles.add(parser.title)
        descriptions.add(description)
        canonicals.add(canonical)


def test_every_page_has_a_social_image_under_the_site_and_in_site() -> None:
    assert (SITE / "social-preview.png").is_file()
    for key, path in list(PAGES.items()) + [("404.html", NOT_FOUND)]:
        parser = parse(path)
        for name in ("og:image", "twitter:image"):
            image = meta_value(parser, "property", name) or meta_value(parser, "name", name)
            assert image == IMAGE, f"{key} {name} is {image!r}"
        assert meta_value(parser, "property", "og:image:alt"), f"{key} has no og:image:alt"


def test_every_page_but_home_has_a_breadcrumb() -> None:
    for key, path in PAGES.items():
        crumbs = [node for node in nodes(parse(path)) if node.get("@type") == "BreadcrumbList"]
        assert len(crumbs) == (0 if key == "" else 1), f"{key} breadcrumb count is {len(crumbs)}"


def test_guides_have_dates_and_a_visible_update_line() -> None:
    for key in GUIDES:
        parser = parse(PAGES[key])
        articles = [node for node in nodes(parser) if node.get("@type") == "TechArticle"]
        assert len(articles) == 1, key
        assert articles[0]["dateModified"] == LASTMOD
        assert articles[0]["datePublished"] <= LASTMOD
        assert "Updated 25 December 2026" in PAGES[key].read_text(encoding="utf-8"), key


def test_faq_json_ld_equals_the_visible_faq_text() -> None:
    for key, path in PAGES.items():
        faq = FaqParser()
        faq.feed(path.read_text(encoding="utf-8"))
        schema = [node for node in nodes(parse(path)) if node.get("@type") == "FAQPage"]
        if not faq.pairs:
            assert not schema, f"{key} has FAQPage JSON-LD but no visible FAQ"
            continue
        assert len(schema) == 1, f"{key} needs one FAQPage"
        marked = [
            (item["name"], item["acceptedAnswer"]["text"]) for item in schema[0]["mainEntity"]
        ]
        assert marked == [(_norm(q), _norm(a)) for q, a in faq.pairs], f"{key} FAQ JSON-LD differs"


def test_home_page_has_the_two_new_faq_entries() -> None:
    faq = FaqParser()
    faq.feed((SITE / "index.html").read_text(encoding="utf-8"))
    names = [q for q, _ in faq.pairs]
    assert "How does MIMRY reduce token usage?" in names
    assert "Does MIMRY work with Cursor and GitHub Copilot?" in names
    home = (SITE / "index.html").read_text(encoding="utf-8")
    for target in ("reduce-claude-code-tokens/", "mcp-code-search/", "agents/"):
        assert f'href="{target}"' in home.split('<section id="faq"')[1], target


def test_not_found_page_is_noindex_and_not_in_the_sitemap() -> None:
    parser = parse(NOT_FOUND)
    assert meta_value(parser, "name", "robots") == "noindex"
    sitemap = (SITE / "sitemap.xml").read_text(encoding="utf-8")
    assert "404" not in sitemap


def test_all_internal_links_resolve_in_pages_artifact() -> None:
    failures: list[str] = []
    for key, path in list(PAGES.items()) + [("", NOT_FOUND)]:
        for href in parse(path).links:
            target = local_target(key, href)
            if target is not None and not target.exists():
                failures.append(f"{path.relative_to(ROOT)} -> {href} ({target.relative_to(ROOT)})")
    assert not failures, "Broken internal links:\n" + "\n".join(failures)


def test_sitemap_lists_each_canonical_and_llms_with_current_lastmod() -> None:
    tree = ElementTree.parse(SITE / "sitemap.xml")
    namespace = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    entries = {
        item.findtext("sm:loc", namespaces=namespace): item.findtext(
            "sm:lastmod", namespaces=namespace
        )
        for item in tree.findall("sm:url", namespace)
    }
    expected = {BASE + key: LASTMOD for key in PAGES} | {BASE + "llms.txt": LASTMOD}
    assert entries == expected


def test_site_software_version_matches_pyproject() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    version = pyproject["project"]["version"]
    site_versions = [
        item["softwareVersion"]
        for item in nodes(parse(SITE / "index.html"))
        if "softwareVersion" in item
    ]
    assert site_versions, "site/index.html has no softwareVersion in its JSON-LD"
    assert site_versions == [version], (
        f"site/index.html softwareVersion is {site_versions[0]!r} but pyproject.toml "
        f"version is {version!r}; update site/index.html to match"
    )


def test_robots_is_truthful_about_project_scope() -> None:
    robots = (SITE / "robots.txt").read_text(encoding="utf-8")
    assert "Allow: /" in robots
    assert f"Sitemap: {BASE}sitemap.xml" in robots
    assert "cannot publish /mimry/robots.txt only" not in robots
    assert "project can publish /mimry/robots.txt only" in robots
    assert "cannot\n# create GitHub Pages' host-root /robots.txt" in robots


def test_llms_txt_lists_the_default_mcp_tools() -> None:
    import re

    from mimry.mcp_server import CORE_TOOLS

    text = (ROOT / "llms.txt").read_text(encoding="utf-8")
    line = next(line for line in text.splitlines() if "By default the server lists" in line)
    listed = re.findall(r"`(mimry_\w+)`", line)
    assert f"lists {len(CORE_TOOLS)} tools" in line
    assert sorted(listed) == sorted(CORE_TOOLS)
