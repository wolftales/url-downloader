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

    # Widen the extension filter, restrict hosts, change output dir
    python3 urldl.py dump.txt --download --ext zip,pdf,epub --host dropbox.com --out /path/to/dir
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime

# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

# A line that is just a message date: "Jan 31 2026" or "January 31, 2026"
DATE_RE = re.compile(r"^([A-Z][a-z]{2,8})\.?\s+(\d{1,2}),?\s+(\d{4})$")
MONTHS = {m: i for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
     "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], start=1)}

URL_RE = re.compile(r"https?://\S+")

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
    # populated by --verify
    ok: bool | None = None
    status: str = ""
    size: int | None = None
    last_modified: str = ""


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


def clean_url(raw: str) -> str:
    """Strip trailing junk and normalise share links to direct download."""
    url = raw.strip().strip(".,)")
    # The dump sometimes concatenates trailing text, e.g. "...share=1youtube.com".
    # Cut at the first whitespace already handled by the regex; here trim a known
    # dropbox tail so ?dl=0 downloads the file directly.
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
    if hosts and not any(h in parts.netloc.lower() for h in hosts):
        return False
    return parts.path.lower().endswith(exts)


def vendor_of(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    host = parts.netloc.lower().split(":")[0]
    if host.startswith("www."):
        host = host[4:]
    first = host.split(".")[0] if host else "other"
    if first == "s3":  # path-style S3: the bucket is the first path segment
        bucket = parts.path.lstrip("/").split("/", 1)[0]
        return bucket or first
    # darkwizardgames.com -> darkwizardgames
    return first


def filename_of(url: str) -> str:
    path = urllib.parse.urlsplit(url).path
    name = os.path.basename(path)
    return urllib.parse.unquote(name)


def parse_file(path: str, exts: tuple[str, ...],
               hosts: tuple[str, ...] = ()) -> list[Link]:
    """Return all file links, deduped by (vendor, filename), keeping the
    most-recent link — a corrected/replacement link posted later supersedes
    an older one with the same filename (noted on stderr)."""
    with open(path, encoding="utf-8", errors="replace") as fh:
        lines = fh.readlines()

    cur_date: datetime | None = None
    last_label = ""
    occurrences: dict[tuple[str, str], Link] = {}
    superseded: list[Link] = []

    for i, raw in enumerate(lines, start=1):
        line = raw.rstrip("\n")
        stripped = line.strip()
        if not stripped:
            continue

        d = parse_message_date(stripped)
        if d is not None:
            cur_date = d
            continue

        m = URL_RE.search(stripped)
        if not m:
            # candidate label for the next URL line
            last_label = stripped
            continue

        url = clean_url(m.group(0))
        if not is_file_link(url, exts, hosts):
            last_label = stripped
            continue

        # Label is the text on the same line before the URL, else the last
        # non-empty text line we saw.
        inline = stripped[:m.start()].strip()
        label = inline or last_label

        link = Link(
            url=url,
            label=label.rstrip(":").strip(),
            msg_date=cur_date,
            line_no=i,
            vendor=vendor_of(url),
            filename=filename_of(url),
        )

        key = (link.vendor, link.filename.lower())
        prev = occurrences.get(key)
        if prev is None:
            occurrences[key] = link
        elif _newer(link, prev):
            if prev.url != link.url:
                superseded.append(prev)
            occurrences[key] = link
        elif prev.url != link.url:
            superseded.append(link)
        last_label = ""

    for old in superseded:
        print(f"note: skipping superseded link for {old.filename} "
              f"(a newer link with the same name exists): {old.url}",
              file=sys.stderr)

    links = list(occurrences.values())
    links.sort(key=lambda l: (l.vendor, l.filename.lower()))
    return links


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
        folder = "" if flat else link.vendor
        root, ext = os.path.splitext(link.filename)
        name, n = link.filename, 1
        while (folder, name.lower()) in taken:
            n += 1
            name = f"{root}-{n}{ext}"
        if name != link.filename:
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
            cl = resp.headers.get("Content-Length")
            link.size = int(cl) if cl and cl.isdigit() else None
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


def download(link: Link, out_dir: str, flat: bool, force: bool) -> tuple[Link, str]:
    subdir = out_dir if flat else os.path.join(out_dir, link.vendor)
    os.makedirs(subdir, exist_ok=True)
    dest = os.path.join(subdir, link.filename)

    try:
        with _open(link.url, method="GET") as resp:
            total = resp.headers.get("Content-Length")
            total = int(total) if total and total.isdigit() else None
            if (not force and os.path.exists(dest)
                    and total is not None
                    and os.path.getsize(dest) == total):
                link.size = total
                return link, f"skip (exists, {human(total)})"
            tmp = dest + ".part"
            with open(tmp, "wb") as out:
                while True:
                    chunk = resp.read(1 << 16)
                    if not chunk:
                        break
                    out.write(chunk)
            os.replace(tmp, dest)
            link.size = os.path.getsize(dest)
            return link, f"ok ({human(link.size)})"
    except Exception as e:  # noqa: BLE001
        return link, f"FAIL {type(e).__name__}: {e}"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def cmd_list(links: list[Link], as_json: bool) -> None:
    if as_json:
        print(json.dumps([
            {"url": l.url, "label": l.label, "vendor": l.vendor,
             "filename": l.filename,
             "msg_date": l.msg_date.strftime("%Y-%m-%d") if l.msg_date else None}
            for l in links], indent=2))
        return
    by_vendor: dict[str, list[Link]] = {}
    for l in links:
        by_vendor.setdefault(l.vendor, []).append(l)
    for vendor, items in by_vendor.items():
        print(f"\n# {vendor} ({len(items)})")
        for l in items:
            d = l.msg_date.strftime("%Y-%m-%d") if l.msg_date else "----------"
            print(f"  [{d}] {l.filename}")
            print(f"            {l.url}")
    print(f"\nTotal unique files: {len(links)}")


def run_pool(fn, links, workers, label):
    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(fn, l): l for l in links}
        for i, fut in enumerate(concurrent.futures.as_completed(futs), 1):
            results.append(fut.result())
            print(f"\r{label}: {i}/{len(links)}", end="", file=sys.stderr, flush=True)
    print("", file=sys.stderr)
    return results


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("input", help="path to the message dump / URL list text file")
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
    p.add_argument("--workers", type=int, default=4, help="parallel connections")
    p.add_argument("--manifest", default=None,
                   help="write a JSON manifest here (default: <out>/manifest.json "
                        "when downloading/verifying)")
    args = p.parse_args(argv)

    if not os.path.exists(args.input):
        print(f"error: no such file: {args.input}", file=sys.stderr)
        return 2

    exts = tuple("." + e.strip().lstrip(".").lower()
                 for e in args.ext.split(",") if e.strip())
    hosts = tuple(h.strip().lower()
                  for h in (args.host or "").split(",") if h.strip())

    links = parse_file(args.input, exts, hosts)
    if not links:
        print("No downloadable file links found.", file=sys.stderr)
        return 1
    dedupe_filenames(links, args.flat)

    # Default action is --list if nothing else specified.
    if not (args.verify or args.download):
        cmd_list(links, args.json)
        return 0

    if args.list:
        cmd_list(links, args.json)

    if args.verify:
        links = run_pool(verify, links, args.workers, "verify")
        bad = [l for l in links if not l.ok]
        for l in sorted(links, key=lambda x: (x.vendor, x.filename.lower())):
            flag = "OK " if l.ok else "ERR"
            print(f"{flag} {l.status:>4}  {human(l.size):>8}  {l.filename}")
        print(f"\n{len(links)-len(bad)}/{len(links)} reachable, {len(bad)} problem(s).")
        _maybe_manifest(args, links)
        if args.download and bad:
            print("Some links failed verification; downloading the rest.",
                  file=sys.stderr)

    if args.download:
        results = run_pool(
            lambda l: download(l, args.out, args.flat, args.force),
            links, args.workers, "download")
        ok = sum(1 for _, s in results if s.startswith(("ok", "skip")))
        for l, status in sorted(results, key=lambda r: r[0].filename.lower()):
            print(f"{status:<28} {l.filename}")
        print(f"\n{ok}/{len(results)} downloaded/present in {args.out}/")
        _maybe_manifest(args, links)

    return 0


def _maybe_manifest(args, links) -> None:
    path = args.manifest
    if path is None and (args.download or args.verify):
        os.makedirs(args.out, exist_ok=True)
        path = os.path.join(args.out, "manifest.json")
    if not path:
        return
    data = [{
        "url": l.url, "label": l.label, "vendor": l.vendor,
        "filename": l.filename,
        "msg_date": l.msg_date.strftime("%Y-%m-%d") if l.msg_date else None,
        "ok": l.ok, "status": l.status, "size": l.size,
        "last_modified": l.last_modified,
    } for l in links]
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    print(f"Manifest written to {path}", file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())
