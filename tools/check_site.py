"""Check discoverability of the static site without requesting any URLs."""
from collections import defaultdict
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import sys
from urllib.parse import unquote, urljoin, urlsplit
import xml.etree.ElementTree as ET

SITE = Path(__file__).resolve().parents[1] / "site"
BOTS = ("*", "Googlebot", "Bingbot", "OAI-SearchBot", "Claude-SearchBot", "PerplexityBot")
ASSETS = ("src", "poster", "data-src", "data-poster", "data-film-src", "data-film-poster")
NS = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9", "v": "http://www.google.com/schemas/sitemap-video/1.1"}


class Page(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.fields = {"title": [], "description": [], "h1": [], "canonical": [], "json": []}
        self.capture = None
        self.in_head = False
        self.ids = set()
        self.links = set()
        self.assets = set()
        self.media = set()
        self.blocked = set()
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        a = {key: value or "" for key, value in attrs}
        rel = a.get("rel", "").lower().split()
        if tag == "head":
            self.in_head = True
        # Inline SVGs contain their own title elements.
        if tag == "h1" or (tag == "title" and self.in_head):
            self.capture = tag
            self.fields[tag].append("")
        if tag == "script" and a.get("type", "").lower() == "application/ld+json":
            self.capture = "json"
            self.fields["json"].append("")
        if tag == "link" and self.in_head and "canonical" in rel:
            self.fields["canonical"].append(a.get("href", ""))
        if tag == "meta":
            name = a.get("name", a.get("property", "")).lower()
            content = a.get("content", "")
            if name == "description" and self.in_head:
                self.fields[name].append(content)
            if name in ("og:image", "og:video", "twitter:image"):
                self.assets.add(content)
            if name == "robots" or name.endswith("bot"):
                if re.search(r"\b(noindex|nofollow|none)\b", content, re.I):
                    self.blocked.add(name)
        if "id" in a:
            self.ids.add(a["id"])
        if "href" in a:
            crawlable = tag in ("a", "area") and "nofollow" not in rel
            (self.links if crawlable else self.assets).add(a["href"])
        if tag in ("video", "source"):
            self.media.update(a[key] for key in ("poster", "src") if key in a)
        self.assets.update(a[key] for key in ASSETS if key in a)
        if "srcset" in a and "data:" not in a["srcset"]:
            self.assets.update(item.split()[0] for item in a["srcset"].split(",") if item.strip())

    def handle_endtag(self, tag):
        if tag == "head":
            self.in_head = False
        if tag == self.capture or (tag == "script" and self.capture == "json"):
            self.capture = None

    def handle_data(self, data):
        if self.capture:
            self.fields[self.capture][-1] += data


def crawl_errors(text, paths):
    # Python 3.12's robotparser takes the first prefix and misses "/*" rules.
    groups = defaultdict(list)
    agents = []
    in_rules = False
    for raw in text.splitlines():
        key, _, value = raw.partition("#")[0].partition(":")
        key, value = key.strip().lower(), value.strip()
        if key == "user-agent":
            if in_rules:
                agents = []
            agents.append(value.lower())
            in_rules = False
        elif key in ("allow", "disallow"):
            in_rules = True
            if value:
                pattern = re.escape(value.removesuffix("$")).replace(r"\*", ".*")
                match = re.compile(pattern + ("$" if value.endswith("$") else "")).match
                for agent in agents:
                    groups[agent].append((len(value), key == "allow", match))
    for bot in BOTS:
        rules = groups.get(bot.lower(), groups["*"])
        for path in paths:
            # Most specific rule wins, with Allow breaking ties.
            matches = ((length, allow) for length, allow, match in rules if match(path))
            if not max(matches, default=(0, True))[1]:
                yield f"{path}: robots.txt blocks {bot}"


def watch_errors(sitemap, videos):
    """Each dedicated watch page has one primary video and one corresponding sitemap entry."""
    listed = set()
    for entry in sitemap.findall("s:url", NS):
        url = entry.findtext("s:loc", namespaces=NS)
        for video in entry.findall("v:video", NS):
            if url not in videos or url in listed:
                yield f"{url}: unexpected video sitemap entry"
                continue
            listed.add(url)
            data = videos[url]
            for tag, key in (("title", "name"), ("description", "description"), ("thumbnail_loc", "thumbnailUrl"),
                             ("content_loc", "contentUrl"), ("publication_date", "uploadDate")):
                value = video.findtext("v:" + tag, namespaces=NS)
                if not value or value != data.get(key):
                    yield f"{url}: video:{tag} does not match VideoObject.{key}"
            duration = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", data.get("duration", ""))
            hours, minutes, seconds = map(int, duration.groups("0")) if duration else (0, 0, 0)
            seconds += 3600 * hours + 60 * minutes
            if not seconds or str(seconds) != video.findtext("v:duration", namespaces=NS):
                yield f"{url}: inconsistent or invalid video duration"
    for url in videos.keys() - listed:
        yield f"{url}: missing video sitemap entry"


def check(site):
    host = (site / "CNAME").read_text().strip()
    origin = "https://" + host
    # Compare names exactly, even on case-insensitive developer filesystems.
    files = {"/" + p.relative_to(site).as_posix(): p for p in site.rglob("*") if p.is_file()}
    pages = {re.sub(r"/index\.html$", "/", path): Page(file.read_text(encoding="utf-8"))
             for path, file in files.items() if path.endswith(".html")
             and not re.fullmatch(r"/(404|google[0-9a-f]+)\.html", path)}
    errors = list(crawl_errors((site / "robots.txt").read_text(), pages))
    sitemap = ET.parse(site / "sitemap.xml")
    # Only top-level URL entries count, never video or image extensions.
    locs = [e.text for e in sitemap.findall("s:url/s:loc", NS)]
    if len(set(locs)) != len(locs):
        errors.append("sitemap.xml: duplicate URL")
    for mismatch in set(locs) ^ {origin + path for path in pages}:
        errors.append(f"sitemap.xml: {'unexpected' if mismatch in locs else 'missing'} {mismatch}")

    def resolve(base, ref):
        url = urlsplit(urljoin(origin + base, ref))
        if url.hostname != host:
            return None
        path = unquote(url.path) or "/"
        if path + "/" in pages:
            path += "/"
        if path.endswith("/index.html"):
            path = path.removesuffix("index.html")
        if path not in files and path not in pages:
            errors.append(f"{base}: missing target {ref!r}")
        elif path in pages and url.fragment and unquote(url.fragment) not in pages[path].ids:
            errors.append(f"{base}: missing fragment in {ref!r}")
        return path

    for tag in ("thumbnail_loc", "content_loc", "player_loc"):
        for element in sitemap.findall(f".//v:{tag}", NS):
            resolve("/sitemap.xml", element.text or "")
    for ref in re.findall(r"\]\(([^)]+)\)", (site / "llms.txt").read_text()):
        resolve("/llms.txt", ref)

    graph = {}
    seen = {}
    videos = {}
    for path, page in pages.items():
        if page.fields["canonical"] != [origin + path]:
            errors.append(f"{path}: expected a single canonical {origin + path}")
        for field in ("title", "description", "h1"):
            values = page.fields[field]
            if len(values) != 1 or not values[0].strip():
                errors.append(f"{path}: expected one nonempty {field}")
            elif field != "h1":
                key = field, " ".join(values[0].casefold().split())
                other = seen.setdefault(key, path)
                if other != path:
                    errors.append(f"{path}: duplicate {field} with {other}")
        for data in page.fields["json"]:
            try:
                schema = json.loads(data)
                if isinstance(schema, dict) and schema.get("@type") == "VideoObject":
                    videos[origin + path] = schema
                    for key in ("contentUrl", "thumbnailUrl"):
                        if urljoin(path, urlsplit(schema.get(key, "")).path) not in {
                            urljoin(path, asset) for asset in page.media
                        }:
                            errors.append(f"{path}: VideoObject.{key} is missing from the page")
            except json.JSONDecodeError as exc:
                errors.append(f"{path}: invalid JSON-LD: {exc}")
        if page.blocked:
            errors.append(f"{path}: restrictive meta directives for {sorted(page.blocked)}")
        graph[path] = {resolve(path, ref) for ref in page.links} & pages.keys()
        for ref in page.assets:
            resolve(path, ref)
    for path, file in files.items():
        if path.endswith(".css"):
            for ref in re.findall(r"""url\(\s*["']?([^"')\s]+)""", file.read_text()):
                resolve(path, ref)

    errors.extend(watch_errors(sitemap, videos))
    visited = set()
    todo = {"/"}
    while todo:
        path = todo.pop()
        visited.add(path)
        todo.update(graph.get(path, set()) - visited)
    for path in pages.keys() - visited:
        errors.append(f"{path}: unreachable by links from the homepage")
    if "/" not in pages:
        errors.append("missing homepage")
    if errors:
        sys.exit("\n".join(sorted(errors)))
    print(f"Verified {len(pages)} public pages, sitemap, crawl rules and internal references.")


if __name__ == "__main__":
    try:
        check(SITE)
    except (ET.ParseError, OSError) as exc:
        sys.exit(str(exc))
