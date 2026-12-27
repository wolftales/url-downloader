#!/usr/bin/env python3
"""
urldl.py — mine download links out of pasted text (message dumps, URL lists),
build a deduped list of the most recent ones, verify they resolve, and
download them.

A URL counts as a download if its path ends in a known file extension
(default: .zip .pdf — widen with --ext). Everything else (store pages,
youtube, kickstarter chrome) is ignored. Use --host to additionally
restrict to certain hosts.

Stdlib only (no pip install needed).

Typical use:
    # 1. See the deduped, most-recent list (no network)
    python3 urldl.py dump.txt --list

    # 2. Verify every link resolves (HEAD requests, no download)
    python3 urldl.py dump.txt --verify

    # 3. Download everything into ./downloads/<vendor>/
    python3 urldl.py dump.txt --download

    # Read from the clipboard instead of a file (macOS)
    pbpaste | python3 urldl.py -

    # Widen the extension filter, restrict hosts, change output dir
    python3 urldl.py dump.txt --download --ext zip,pdf,epub --host dropbox.com --out /path/to/dir

Exit status: 0 = success, 1 = nothing found or some links failed, 2 = bad usage.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import shutil
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime

# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

# A line that is just a message date: "Jan 31 2026" or "January 31, 2026"
DATE_RE = re.compile(r"^([A-Z][a-z]{2,8})\.?\s+(\d{1,2}),?\s+(\d{4})$")
MONTHS = {m: i for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
     "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], start=1)}

# Stops at whitespace, <, > and ", and where one URL is joined to the next by a
# comma/semicolon/pipe or by markdown's "](". A URL embedded in another (e.g.
# web.archive.org/web/2020/https://...) stays in one piece.
URL_RE = re.compile(
    r'https?://(?:(?![,;|]https?://|\]\()[^\s<>"])+')
TAG_RE = re.compile(r"<[^>]*>?")
MD_LABEL_RE = re.compile(r"\[([^\]]*)\]\($")

# URL paths ending in one of these are treated as downloadable files;
# everything else is noise (web pages). Override with --ext.
DEFAULT_EXTS = "zip,pdf"


@dataclass
class Link:
    url: str
    label: str
    msg_date: datetime | None
    line_no: int
    vendor: str = ""
    filename: str = ""
    # populated by --verify and --download
    ok: bool | None = None
    status: str = ""
    size: int | None = None
    last_modified: str = ""

    @property
    def date_str(self) -> str | None:
        return self.msg_date.strftime("%Y-%m-%d") if self.msg_date else None

    def to_dict(self) -> dict:
        return {"url": self.url, "label": self.label, "vendor": self.vendor,
                "filename": self.filename, "msg_date": self.date_str}


def parse_message_date(line: str) -> datetime | None:
    m = DATE_RE.match(line.strip())
    if not m:
        return None
    mon, day, year = m.group(1)[:3], int(m.group(2)), int(m.group(3))
    if mon not in MONTHS:
        return None
    try:
        return datetime(year, MONTHS[mon], day)
    except ValueError:  # e.g. "June 31, 2026" in prose
        return None


# Legacy S3 bucket names may contain underscores; those hostnames fail strict
# TLS hostname checks (python rejects what browsers/curl tolerate) in
# virtual-hosted style, so rewrite bucket.s3[.region].amazonaws.com/key to
# path-style s3[.region].amazonaws.com/bucket/key.
S3_UNDERSCORE_RE = re.compile(
    r"^([^.]*_[^.]*)\.(s3(?:[.-][a-z0-9-]+)?\.amazonaws\.com)$")


def trim_url(raw: str) -> str:
    """Drop punctuation that belongs to the surrounding text, not the URL."""
    url = raw
    while url:
        if url[-1] in ".,;:!?'*]`\u2019\u201d\u2026":
            url = url[:-1]
        elif url[-1] == ")" and url.count(")") > url.count("("):
            url = url[:-1]
        else:
            break
    return url


def clean_url(raw: str) -> str:
    """Strip trailing junk and normalise share links to direct download."""
    url = trim_url(raw).replace("&amp;", "&")  # links copied from HTML source
    # Rewrite dropbox ?dl=0 to ?dl=1 so it downloads the file directly.
    if "dropbox.com" in url:
        parts = urllib.parse.urlsplit(url)
        q = urllib.parse.parse_qs(parts.query)
        q["dl"] = ["1"]
        new_q = urllib.parse.urlencode({k: v[-1] for k, v in q.items()})
        url = urllib.parse.urlunsplit(
            (parts.scheme, parts.netloc, parts.path, new_q, parts.fragment))
    else:
        parts = urllib.parse.urlsplit(url)
        m = S3_UNDERSCORE_RE.match(parts.netloc.lower())
        if m:
            bucket, endpoint = m.group(1), m.group(2)
            url = urllib.parse.urlunsplit(
                (parts.scheme, endpoint, f"/{bucket}{parts.path}",
                 parts.query, parts.fragment))
    return url


def is_file_link(url: str, exts: tuple[str, ...],
                 hosts: tuple[str, ...] = ()) -> bool:
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https"):
        return False
    if hosts and not any(h in host_of(url) for h in hosts):
        return False
    return parts.path.lower().endswith(exts)


def host_of(url: str) -> str:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def safe_name(name: str) -> str:
    """Decode a URL component into a single, safe path component."""
    name = re.split(r"[/\\]", urllib.parse.unquote(name))[-1]
    name = re.sub(r"[\x00-\x1f\x7f]", "", name).strip()
    return "" if name in (".", "..") else name


def vendor_of(url: str) -> str:
    # darkwizardgames.com -> darkwizardgames
    first = host_of(url).split(".")[0]
    if first == "s3":  # path-style S3: the bucket is the first path segment
        path = urllib.parse.urlsplit(url).path
        first = safe_name(path.lstrip("/").split("/", 1)[0]) or first
    return safe_name(first) or "other"


def filename_of(url: str) -> str:
    return safe_name(urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1])


def clean_label(text: str) -> str:
    """Reduce the text before a URL to a label, dropping link markup."""
    text = TAG_RE.sub("", text)
    m = MD_LABEL_RE.search(text)
    if m:
        text = m.group(1)
    return text.strip(" \t,;|\"'").lstrip(")]").rstrip(":([").strip()


def parse_text(text: str, exts: tuple[str, ...],
               hosts: tuple[str, ...] = ()) -> list[Link]:
    """Return all file links found in text, minus repeats and superseded ones."""
    cur_date: datetime | None = None
    last_label = ""
    found: list[Link] = []

    for i, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line:
            continue

        d = parse_message_date(line)
        if d is not None:
            cur_date = d
            continue

        n_before, prev_end = len(found), 0
        for m in URL_RE.finditer(line):
            before, prev_end = line[prev_end:m.start()], m.end()
            try:
                url = clean_url(m.group(0))
                if not is_file_link(url, exts, hosts):
                    continue
            except ValueError:  # malformed URL, e.g. "http://[oops"
                continue
            # Label is the text on the same line before the URL, else the last
            # non-empty text line we saw.
            found.append(Link(
                url=url,
                label=clean_label(before) or last_label.rstrip(":").strip(),
                msg_date=cur_date,
                line_no=i,
                vendor=vendor_of(url),
                filename=filename_of(url),
            ))
        # A line without file links is a candidate label for the next one.
        last_label = "" if len(found) > n_before else line

    links = drop_superseded(found)
    links.sort(key=lambda l: (l.vendor, l.filename.lower()))
    return links


def drop_superseded(found: list[Link]) -> list[Link]:
    """Collapse repeats of a URL, then drop links replaced by a later message.

    A link is only superseded when another with the same host and filename has
    a strictly later message date. Otherwise there is no evidence that one
    replaces the other, so both are kept."""
    by_url: dict[str, Link] = {}
    for link in found:
        prev = by_url.get(link.url)
        if prev is None or _newer(link, prev):
            by_url[link.url] = link

    def key(link: Link) -> tuple[str, str, str]:
        return host_of(link.url), link.vendor, link.filename.lower()

    latest: dict[tuple[str, str, str], datetime] = {}
    for link in by_url.values():
        if link.msg_date:
            latest[key(link)] = max(link.msg_date,
                                    latest.get(key(link), datetime.min))
    kept = []
    for link in by_url.values():
        if link.msg_date and link.msg_date < latest[key(link)]:
            print(f"note: skipping superseded link for {link.filename} "
                  f"(a newer link with the same name exists): {link.url}",
                  file=sys.stderr)
        else:
            kept.append(link)
    return kept


def _newer(a: Link, b: Link) -> bool:
    ad = a.msg_date or datetime.min
    bd = b.msg_date or datetime.min
    if ad != bd:
        return ad > bd
    return a.line_no > b.line_no


def dedupe_filenames(links: list[Link], flat: bool) -> None:
    """Different URLs can yield the same filename; suffix -2, -3, ... rather
    than silently overwriting each other on download."""
    taken: set[tuple[str, str]] = set()
    for link in sorted(links, key=lambda l: l.line_no):
        folder = "" if flat else link.vendor.lower()
        root, ext = os.path.splitext(link.filename)
        name, n = link.filename, 1
        while (folder, name.lower()) in taken:
            n += 1
            name = f"{root}-{n}{ext}"
        link.filename = name
        taken.add((folder, name.lower()))


# ---------------------------------------------------------------------------
# Verify / download
# ---------------------------------------------------------------------------

UA = "Mozilla/5.0 (urldl; +stdlib urllib)"


def _open(url: str, method: str = "GET", extra: dict | None = None):
    headers = {"User-Agent": UA}
    if extra:
        headers.update(extra)
    req = urllib.request.Request(url, method=method, headers=headers)
    return urllib.request.urlopen(req, timeout=30)


def content_length(resp) -> int | None:
    """Full size of the file, also when resp is a partial (Range) response."""
    if resp.status == 206:
        value = resp.headers.get("Content-Range", "").rpartition("/")[2]
    else:
        value = resp.headers.get("Content-Length", "")
    return int(value) if value.isdigit() else None


def verify(link: Link) -> Link:
    try:
        # Prefer HEAD; fall back to a 1-byte GET if the server rejects it.
        try:
            resp = _open(link.url, method="HEAD")
        except urllib.error.HTTPError as e:
            if e.code in (403, 405, 501):
                resp = _open(link.url, method="GET", extra={"Range": "bytes=0-0"})
            else:
                raise
        with resp:
            link.ok = 200 <= resp.status < 400
            link.status = str(resp.status)
            link.size = content_length(resp)
            link.last_modified = resp.headers.get("Last-Modified", "")
    except Exception as e:  # noqa: BLE001 - report, don't crash the batch
        link.ok = False
        link.status = f"{type(e).__name__}: {e}"
    return link


def human(n: int | None) -> str:
    if n is None:
        return "?"
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f}{unit}" if unit == "B" else f"{size:.1f}{unit}"
        size /= 1024
    return f"{size:.1f}GB"


def download(link: Link, out_dir: str, flat: bool, force: bool) -> Link:
    subdir = out_dir if flat else os.path.join(out_dir, link.vendor)
    dest = os.path.join(subdir, link.filename)
    tmp = dest + ".part"

    try:
        os.makedirs(subdir, exist_ok=True)
        with _open(link.url) as resp:
            total = content_length(resp)
            link.last_modified = resp.headers.get("Last-Modified", "")
            if (not force and total is not None and os.path.exists(dest)
                    and os.path.getsize(dest) == total):
                link.ok, link.size = True, total
                link.status = f"skip (exists, {human(total)})"
                return link
            try:
                with open(tmp, "wb") as out:
                    shutil.copyfileobj(resp, out, 1 << 16)
                size = os.path.getsize(tmp)
                if total is not None and size != total:
                    raise OSError(f"incomplete download: got {size} of {total} bytes")
                os.replace(tmp, dest)
            finally:
                if os.path.exists(tmp):
                    os.remove(tmp)
        link.ok, link.size = True, size
        link.status = f"ok ({human(size)})"
    except Exception as e:  # noqa: BLE001 - report, don't crash the batch
        link.ok = False
        link.status = f"FAIL {type(e).__name__}: {e}"
    return link


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def cmd_list(links: list[Link], as_json: bool) -> None:
    if as_json:
        print(json.dumps([l.to_dict() for l in links], indent=2))
        return
    by_vendor: dict[str, list[Link]] = {}
    for l in links:
        by_vendor.setdefault(l.vendor, []).append(l)
    for vendor, items in by_vendor.items():
        print(f"\n# {vendor} ({len(items)})")
        for l in items:
            print(f"  [{l.date_str or '-' * 10}] {l.filename}")
            print(f"            {l.url}")
    print(f"\nTotal unique files: {len(links)}")


def run_pool(fn, links, workers, label):
    """Run fn over links in parallel; results come back in input order."""
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(fn, l) for l in links]
        for i, _ in enumerate(concurrent.futures.as_completed(futs), 1):
            print(f"\r{label}: {i}/{len(links)}", end="", file=sys.stderr, flush=True)
    print("", file=sys.stderr)
    return [f.result() for f in futs]


def positive_int(value: str) -> int:
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return n


def read_input(path: str) -> str:
    if path == "-":
        return sys.stdin.buffer.read().decode("utf-8", errors="replace")
    with open(path, encoding="utf-8", errors="replace") as fh:
        return fh.read()


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("input", help="path to the message dump / URL list text file, "
                                 "or - to read stdin")
    p.add_argument("--ext", default=DEFAULT_EXTS,
                   help="comma-separated extensions that count as downloadable "
                        f"files (default: {DEFAULT_EXTS})")
    p.add_argument("--host", default=None,
                   help="only keep URLs whose host contains one of these "
                        "comma-separated strings (default: any host)")
    p.add_argument("--list", action="store_true",
                   help="print the deduped, most-recent list and exit")
    p.add_argument("--json", action="store_true", help="with --list: emit JSON")
    p.add_argument("--verify", action="store_true",
                   help="check every link resolves (HEAD, no download)")
    p.add_argument("--download", action="store_true", help="download the files")
    p.add_argument("--out", default="downloads",
                   help="output directory (default: ./downloads)")
    p.add_argument("--flat", action="store_true",
                   help="do not create per-vendor subfolders")
    p.add_argument("--force", action="store_true",
                   help="re-download even if a same-size file already exists")
    p.add_argument("--workers", type=positive_int, default=4,
                   help="parallel connections (default: 4)")
    p.add_argument("--manifest", default=None,
                   help="write a JSON manifest here (default: <out>/manifest.json "
                        "when downloading/verifying)")
    args = p.parse_args(argv)

    try:
        text = read_input(args.input)
    except OSError as e:
        print(f"error: cannot read {args.input}: {e.strerror}", file=sys.stderr)
        return 2

    exts = tuple("." + e.strip().lstrip(".").lower()
                 for e in args.ext.split(",") if e.strip())
    hosts = tuple(h.strip().lower()
                  for h in (args.host or "").split(",") if h.strip())

    links = parse_text(text, exts, hosts)
    if not links:
        print("No downloadable file links found.", file=sys.stderr)
        return 1
    dedupe_filenames(links, args.flat)

    # Default action is --list if nothing else specified.
    if not (args.verify or args.download):
        cmd_list(links, args.json)
        _maybe_manifest(args, links)
        return 0

    if args.list:
        cmd_list(links, args.json)

    if args.verify:
        run_pool(verify, links, args.workers, "verify")
        for l in links:
            flag = "OK " if l.ok else "ERR"
            print(f"{flag} {l.status:>4}  {human(l.size):>8}  {l.filename}")
        bad = sum(1 for l in links if not l.ok)
        print(f"\n{len(links)-bad}/{len(links)} reachable, {bad} problem(s).")
        _maybe_manifest(args, links)
        if args.download and bad:
            print("Some links failed verification; downloading the rest.",
                  file=sys.stderr)

    if args.download:
        # ok is None unless --verify ran; only skip links known to be bad.
        todo = [l for l in links if l.ok is not False]
        run_pool(lambda l: download(l, args.out, args.flat, args.force),
                 todo, args.workers, "download")
        for l in todo:
            print(f"{l.status:<28} {l.filename}")
        present = sum(1 for l in links if l.ok)
        print(f"\n{present}/{len(links)} downloaded/present in {args.out}/")
        _maybe_manifest(args, links)

    return 0 if all(l.ok for l in links) else 1


def _maybe_manifest(args, links) -> None:
    path = args.manifest
    if path is None and (args.download or args.verify):
        path = os.path.join(args.out, "manifest.json")
    if not path:
        return
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    data = [{**l.to_dict(), "ok": l.ok, "status": l.status, "size": l.size,
             "last_modified": l.last_modified} for l in links]
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    print(f"Manifest written to {path}", file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())
