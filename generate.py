"""Generate a combined Newgrounds RSS with bounded ranking history."""
import argparse
import hashlib
import html
import json
import re
import time
import urllib.error
import urllib.request
import urllib.robotparser
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import format_datetime, parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit

BASE = Path(__file__).resolve().parent
STATE = BASE / "state.json"
SITE = BASE / "site"
FEED = SITE / "feed.xml"
PUBLISHED = BASE / ".published.sha256"
PUBLIC_URL = "https://nagatori-artworks.github.io/newgrounds-top-rss/feed.xml"
SOURCES = {
    "daily": ("https://rss.ngfiles.com/dailytop5.xml", 5),
    "weekly": ("https://rss.ngfiles.com/weeklytop10.xml", 10),
}
HISTORY_LIMITS = {"daily": 8, "weekly": 3}
CDN = "https://picon.ngfiles.com"
AGENT = "PersonalNewgroundsRSS/1.0 (+https://github.com/nagatori-artworks/newgrounds-top-rss)"
MEDIA = "http://search.yahoo.com/mrss/"
ATOM = "http://www.w3.org/2005/Atom"
ET.register_namespace("media", MEDIA)
ET.register_namespace("atom", ATOM)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Client:
    def __init__(self):
        self.opener = urllib.request.build_opener(NoRedirect())
        self.paused = set()
        self.last = {}
        self.delay = {}

    def get(self, url, *, image=False, cap=1_000_000):
        p = urlsplit(url)
        host = p.hostname
        if p.scheme != "https" or host not in ("rss.ngfiles.com", "picon.ngfiles.com"):
            raise ValueError("Unexpected source URL")
        if host in self.paused:
            return 0, b"", ""
        for attempt in range(3):
            time.sleep(max(0, self.delay.get(host, 2) - (time.monotonic() - self.last.get(host, 0))))
            headers = {"User-Agent": AGENT, "Accept": "image/*" if image else "*/*"}
            if image:
                headers["Range"] = "bytes=0-65535"
            retry_after = None
            try:
                self.last[host] = time.monotonic()
                with self.opener.open(urllib.request.Request(url, headers=headers), timeout=20) as r:
                    data = r.read(cap if image else cap + 1)
                    if not image and len(data) > cap:
                        raise ValueError("Source exceeds size limit")
                    print(f"{url} HTTP {r.status}", flush=True)
                    return r.status, data, r.headers.get("Content-Type", "")
            except urllib.error.HTTPError as e:
                status = e.code
                retry_after = e.headers.get("Retry-After") if e.headers else None
                e.close()
            except OSError as e:
                print(f"{url}: {e}", flush=True)
                status = 0
            print(f"{url}: HTTP {status}, attempt {attempt + 1}/3", flush=True)
            if status in (401, 403, 429):
                self.paused.add(host)
                return status, b"", ""
            if attempt == 2 or status not in (0, 408, 425, 500, 502, 503, 504):
                return status, b"", ""
            pause = (10, 20)[attempt]
            if retry_after:
                try:
                    delay = int(retry_after) if retry_after.isdigit() else (parsedate_to_datetime(retry_after) - datetime.now(timezone.utc)).total_seconds()
                    pause = max(pause, delay)
                except (ValueError, TypeError, OverflowError):
                    self.paused.add(host)
                    return status, b"", ""
            if pause > 60:
                self.paused.add(host)
                return status, b"", ""
            time.sleep(pause)
        return 0, b"", ""


def parse_feed(data, count):
    root = ET.fromstring(data)
    channel = root.find("channel")
    if root.tag != "rss" or channel is None:
        raise ValueError("Not RSS")
    build = parsedate_to_datetime(channel.findtext("lastBuildDate") or "")
    if build.tzinfo is None:
        raise ValueError("Build date lacks timezone")
    items = []
    for item in channel.findall("item"):
        title = (item.findtext("title") or "").strip()
        match = re.fullmatch(r"(\d+)\.\s+(.+)", title, re.S)
        link = (item.findtext("link") or "").strip()
        ident = re.fullmatch(r"https://www\.newgrounds\.com/portal/view/(\d+)/?", link)
        if not match or not ident:
            raise ValueError("Invalid ranking entry")
        rank, name = int(match[1]), match[2].strip()
        work_id = ident[1]
        items.append({"rank": rank, "id": work_id, "title": name,
                      "link": f"https://www.newgrounds.com/portal/view/{work_id}"})
    items.sort(key=lambda x: x["rank"])
    if len(items) != count or [x["rank"] for x in items] != list(range(1, count + 1)) or len({x["id"] for x in items}) != count:
        raise ValueError("Incomplete or duplicate ranking")
    return {"date": build.date().isoformat(), "build": build.isoformat(), "items": items}


def merge_snapshot(previous, incoming):
    if previous and incoming["date"] < previous["date"]:
        return previous
    # Ignore regenerated timestamps when the ranking has not changed.
    if previous and incoming["date"] == previous["date"] and incoming["items"] == previous["items"]:
        return previous
    if previous and incoming["date"] == previous["date"] and datetime.fromisoformat(incoming["build"]) < datetime.fromisoformat(previous["build"]):
        return previous
    return incoming


def normalize_rankings(rankings):
    """Migrate the original single-snapshot state without losing any entries."""
    result = {}
    for kind, value in rankings.items():
        if kind not in HISTORY_LIMITS:
            raise ValueError(f"Unknown ranking: {kind}")
        snapshots = [value] if isinstance(value, dict) else value
        if not isinstance(snapshots, list):
            raise ValueError("Invalid ranking history")
        by_date = {}
        for snap in snapshots:
            date = snap["date"]
            by_date[date] = merge_snapshot(by_date.get(date), snap)
        if by_date:
            result[kind] = [by_date[d] for d in sorted(by_date, reverse=True)[:HISTORY_LIMITS[kind]]]
    return result


def merge_history(kind, history, incoming):
    """Keep the newest captured ranking periods, replacing same-date corrections."""
    if history and incoming["date"] < history[0]["date"]:
        return history
    if history and incoming["date"] == history[0]["date"]:
        return [merge_snapshot(history[0], incoming), *history[1:]]
    return [incoming, *history][:HISTORY_LIMITS[kind]]


def ranking_groups(state):
    return sorted(
        ((kind, snap) for kind, history in state["rankings"].items() for snap in history),
        key=lambda kv: (kv[1]["date"], kv[0] == "daily"),
        reverse=True,
    )


def image_candidates(ident):
    stem = f"{CDN}/{int(ident)//1000*1000}/flash_{ident}"
    return stem + "_card_fallback.jpg", stem + "_card.png"


def image_kind(data, mime):
    if mime.lower().startswith("image/"):
        if data.startswith(b"\xff\xd8\xff"):
            return "image/jpeg"
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
    return ""


def image_policy(client):
    status, data, mime = client.get(CDN + "/robots.txt", cap=500_000)
    if status in (404, 410):
        return lambda url: True
    if status != 200 or re.search(rb"(?i)<\s*(html|!doctype)", data) or not ("text/plain" in mime.lower() or re.search(rb"(?im)^\s*user-agent\s*:", data)):
        print("Image robots policy unavailable; skipping image lookups.")
        return lambda url: False
    rp = urllib.robotparser.RobotFileParser()
    rp.parse(data.decode("utf-8", errors="replace").splitlines())
    delay = max(2, rp.crawl_delay(AGENT) or 0)
    rate = rp.request_rate(AGENT)
    if rate and rate.requests:
        delay = max(delay, rate.seconds / rate.requests)
    client.delay["picon.ngfiles.com"] = delay
    return lambda url: delay <= 60 and rp.can_fetch(AGENT, url)


def resolve_image(client, ident, allowed):
    for url in image_candidates(ident):
        if not allowed(url):
            return None
        status, data, mime = client.get(url, image=True, cap=65536)
        if status in (200, 206) and image_kind(data, mime):
            return url
        # Only try another published format after a missing-file response.
        if status not in (404, 410):
            return None
    return None


def render(state):
    root = ET.Element("rss", {"version": "2.0"})
    ch = ET.SubElement(root, "channel")
    ET.SubElement(ch, "title").text = "Newgrounds Daily & Weekly Top"
    ET.SubElement(ch, "link").text = "https://www.newgrounds.com/"
    ET.SubElement(ch, "description").text = "Independent RSS of Newgrounds Daily Top 5 and Weekly Top 10, linking to original entries."
    ET.SubElement(ch, "language").text = "en"
    ET.SubElement(ch, f"{{{ATOM}}}link", {"href": PUBLIC_URL, "rel": "self", "type": "application/rss+xml"})
    ET.SubElement(ch, "lastBuildDate").text = format_datetime(datetime.fromisoformat(state["updated_at"]))
    # Newest ranking first; daily first on the same ranking date.
    groups = ranking_groups(state)
    for kind, snap in groups:
        label = kind.capitalize()
        for work in snap["items"]:
            item = ET.SubElement(ch, "item")
            title = f"【{label} {work['rank']}位】{work['title']}"
            ET.SubElement(item, "title").text = title
            ET.SubElement(item, "link").text = work["link"]
            ET.SubElement(item, "guid", {"isPermaLink": "false"}).text = f"urn:newgrounds:{kind}:{snap['date']}:{work['id']}"
            ET.SubElement(item, "pubDate").text = format_datetime(datetime.fromisoformat(snap["build"]))
            ET.SubElement(item, "category").text = label
            image = state["images"].get(work["id"])
            desc = f"{label} #{work['rank']} / {snap['date']} (Newgrounds)"
            if image:
                ET.SubElement(item, f"{{{MEDIA}}}thumbnail", {"url": image})
                desc = f'<a href="{html.escape(work["link"], quote=True)}"><img src="{html.escape(image, quote=True)}" alt="{html.escape(work["title"], quote=True)}"></a><p>{desc}</p>'
            ET.SubElement(item, "description").text = desc
    ET.indent(root, space="  ")
    return ET.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n"


def atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.read_bytes() == data:
        return
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


def read_state():
    if not STATE.exists():
        return {"rankings": {}, "images": {}, "updated_at": None}
    state = json.loads(STATE.read_text(encoding="utf-8"))
    state["rankings"] = normalize_rankings(state["rankings"])
    return state


def run():
    old = read_state()
    state = json.loads(json.dumps(old))
    client = Client()
    failed = []
    for kind, (url, count) in SOURCES.items():
        try:
            status, data, _ = client.get(url)
            if status != 200:
                raise ValueError(f"HTTP {status}")
            incoming = parse_feed(data, count)
            previous = state["rankings"].get(kind, [])
            if previous and incoming["date"] < previous[0]["date"]:
                raise ValueError("Older snapshot received")
            state["rankings"][kind] = merge_history(kind, previous, incoming)
            print(f"{kind}: {incoming['date']} ({count} entries)", flush=True)
        except (ValueError, ET.ParseError, TypeError, OSError, OverflowError) as e:
            failed.append(kind)
            print(f"::warning::{kind} fetch/parse failed: {e}; retaining last good snapshot", flush=True)

    if not state["rankings"]:
        raise SystemExit("Neither feed has a valid snapshot; no files changed.")

    current = list(dict.fromkeys(w["id"] for _, snap in ranking_groups(state) for w in snap["items"]))
    missing = [ident for ident in current if not state["images"].get(ident)]
    if missing:
        try:
            allowed = image_policy(client)
            for ident in missing:
                if "picon.ngfiles.com" in client.paused:
                    break
                try:
                    url = resolve_image(client, ident, allowed)
                    if url:
                        state["images"][ident] = url
                except (ValueError, OSError) as e:
                    print(f"::warning::Image {ident}: {e}")
        except (ValueError, OSError) as e:
            print(f"::warning::Image policy check failed: {e}")
    # Keep up to 500 recent successful image URLs; never evict current entries.
    images = state["images"]
    for ident in current:
        if ident in images:
            images[ident] = images.pop(ident)
    state["images"] = dict(list(images.items())[-500:])
    # Comparison of mappings ignores insertion order.
    changed = state["rankings"] != old["rankings"] or state["images"] != old["images"]
    if changed or not old.get("updated_at"):
        state["updated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    data = render(state)
    atomic_write(STATE, (json.dumps(state, ensure_ascii=False, indent=2) + "\n").encode())
    atomic_write(FEED, data)
    atomic_write(SITE / "index.html", b'<!doctype html><html lang="en"><meta charset="utf-8"><title>Newgrounds ranking RSS</title><h1>Newgrounds ranking RSS</h1><p>Unofficial personal feed. All works and thumbnails belong to their respective owners.</p><p><a href="feed.xml">Subscribe to the combined RSS</a></p><p><a href="https://www.newgrounds.com/">Newgrounds</a></p></html>\n')
    atomic_write(SITE / ".nojekyll", b"")
    count = sum(len(snap["items"]) for _, snap in ranking_groups(state))
    print("Ranking history: " + ", ".join(f"{kind} {len(state['rankings'].get(kind, []))}/{limit} periods" for kind, limit in HISTORY_LIMITS.items()), flush=True)
    unresolved = [i for i in current if not state["images"].get(i)]
    if unresolved:
        print(f"::warning::Missing images ({len(unresolved)}): {', '.join(unresolved)}; entries retained and later runs will retry.")
    if failed:
        print("::warning::Feed(s) using previous snapshot or absent: " + ", ".join(failed))
    print(f"RSS: {count} entries; {len(current)-len(unresolved)}/{len(current)} unique works with images; sha256={hashlib.sha256(data).hexdigest()}", flush=True)


if __name__ == "__main__":
    run()
