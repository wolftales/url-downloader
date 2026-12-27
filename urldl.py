#!/usr/bin/env python3
"""
urldl.py — mine download links out of pasted text (message dumps, URL lists),
build a deduped list of the most recent ones, verify they resolve, and
download them.

A URL counts as a download if its path ends in a known file extension
(default: .zip .pdf — widen with --ext). Everything else (store pages,
youtube, kickstarter chrome) is ignored. Use --host to additionally
restrict to certain hosts.

Short links (bit.ly etc.), Google Drive files and Dropbox folders are looked up
when verifying or downloading. Use --follow for other redirecting hosts.

Interrupted downloads resume: run the same command again.

Stdlib only (no pip install needed).

Typical use:
    # 1. See the deduped, most-recent list (no network)
    python3 urldl.py dump.txt --list

    # 2. Verify every link resolves (HEAD requests, no download)
    python3 urldl.py dump.txt --verify

    # 3. Download everything into ./downloads/dump/
    python3 urldl.py dump.txt --download

    # Use what you just copied from a web page, including the addresses behind
    # its links and buttons (macOS)
    python3 urldl.py --clipboard --download --out downloads/my-project

    # Or use a saved web page
    python3 urldl.py page.html --download

    # Widen the extension filter, restrict hosts, change output dir
    python3 urldl.py dump.txt --download --ext zip,pdf,epub --host dropbox.com --out /path/to/dir

Exit status: 0 = success, 1 = nothing found or some links failed, 2 = bad usage,
130 = stopped with Ctrl-C.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import http.client
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser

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

# Hosts whose links only redirect elsewhere. Add more with --follow.
SHORTENERS = ("bit.ly", "buff.ly", "cutt.ly", "db.tt", "goo.gl", "is.gd",
              "ow.ly", "rebrand.ly", "t.co", "tiny.cc", "tinyurl.com")
MAX_REDIRECTS = 10
DRIVE_FILE_HOST = "drive.usercontent.google.com"


@dataclass
class Link:
    url: str
    label: str
    msg_date: datetime | None
    line_no: int
    vendor: str = ""
    filename: str = ""
    source_url: str = ""  # the short link this was reached through, if any
    # populated by --verify and --download
    ok: bool | None = None
    status: str = ""
    size: int | None = None
    last_modified: str = ""

    @property
    def date_str(self) -> str | None:
        return self.msg_date.strftime("%Y-%m-%d") if self.msg_date else None

    def to_dict(self) -> dict:
        return {"url": self.url, "source_url": self.source_url,
                "label": self.label, "vendor": self.vendor,
                "filename": self.filename, "msg_date": self.date_str}

    def point_to(self, url: str, filename: str = "") -> None:
        self.url = url
        self.vendor = vendor_of(url)
        self.filename = filename or filename_of(url)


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
        if url[-1] in "\\.,;:!?'*]`\u2019\u201d\u2026":
            url = url[:-1]
        elif url[-1] == ")" and url.count(")") > url.count("("):
            url = url[:-1]
        else:
            break
    return url


def clean_url(raw: str) -> str:
    """Strip trailing junk and normalise share links to direct download."""
    url = trim_url(raw).replace("&amp;", "&")  # links copied from HTML source
    drive_url = direct_drive_url(url)
    if drive_url:
        return drive_url
    # Rewrite dropbox ?dl=0 to ?dl=1 so it downloads the file directly.
    if host_of(url) == "dropbox.com":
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


def direct_drive_url(url: str) -> str | None:
    """The direct download address for any form of Google Drive file link."""
    parts = urllib.parse.urlsplit(url)
    if host_of(url) not in ("drive.google.com", "docs.google.com",
                            DRIVE_FILE_HOST):
        return None
    q = urllib.parse.parse_qs(parts.query)
    m = re.match(r"/file/(?:u/\d+/)?d/([\w-]+)", parts.path)
    if m:
        file_id = m.group(1)
    elif re.fullmatch(r"(?:/u/\d+)?/(?:open|uc|download)", parts.path) and "id" in q:
        file_id = q["id"][-1]
    else:
        return None
    # confirm=t answers the "too large to scan for viruses" page.
    params = {"id": file_id, "export": "download", "confirm": "t"}
    if "resourcekey" in q:
        params["resourcekey"] = q["resourcekey"][-1]
    return f"https://{DRIVE_FILE_HOST}/download?{urllib.parse.urlencode(params)}"


def is_drive_folder(url: str) -> bool:
    return host_of(url) == "drive.google.com" and "/folders/" in url


def is_cloud_link(url: str) -> bool:
    """A Drive file or Dropbox folder: downloadable, but the name is only known
    by asking the server."""
    path = urllib.parse.urlsplit(url).path
    host = host_of(url)
    return host == DRIVE_FILE_HOST or is_drive_folder(url) or (
        host == "dropbox.com" and path.startswith(("/scl/fo/", "/sh/")))


def file_key(url: str) -> str:
    """Identifies the file behind a link. The query is left out because it holds
    access keys and signatures, which change each time a link is copied."""
    parts = urllib.parse.urlsplit(url)
    key = host_of(url) + parts.path
    if host_of(url) == DRIVE_FILE_HOST:
        key += "?id=" + urllib.parse.parse_qs(parts.query).get("id", [""])[-1]
    return key


def is_file_link(url: str, exts: tuple[str, ...]) -> bool:
    parts = urllib.parse.urlsplit(url)
    return (parts.scheme in ("http", "https")
            and parts.path.lower().endswith(exts))


def host_matches(url: str, hosts: tuple[str, ...]) -> bool:
    return not hosts or any(h in host_of(url) for h in hosts)


def is_short_link(url: str, follow: tuple[str, ...]) -> bool:
    host = host_of(url)
    return any(host == h or host.endswith("." + h) for h in follow)


def expiry_of(url: str) -> datetime | None:
    """When a signed S3/R2 link stops working, or None if it isn't signed."""
    q = {k.lower(): v[-1] for k, v in urllib.parse.parse_qs(
        urllib.parse.urlsplit(url).query).items()}
    try:
        signed = datetime.strptime(q["x-amz-date"], "%Y%m%dT%H%M%SZ")
        return (signed.replace(tzinfo=timezone.utc)
                + timedelta(seconds=int(q["x-amz-expires"])))
    except (KeyError, ValueError, OverflowError):
        return None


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


HTML_RE = re.compile(
    r"^\s*<(?:!doctype|html|head|body|meta)\b|<html[\s>]"
    r"|</(?:a|button|div|li|p|table|td|tr|ul|body)>", re.I)
BLOCK_TAGS = frozenset(
    "address article br button dd div dt form h1 h2 h3 h4 h5 h6 header hr li "
    "ol option p section table td th title tr ul".split())
GENERIC_LINK_TEXT = frozenset(
    ("", "download", "download now", "download file", "click here", "here",
     "link", "get"))


class _LinkText(HTMLParser):
    """Turn a web page into plain lines of text with the addresses written out,
    including ones kept in button attributes or embedded script data."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.base = ""
        self.href = ""
        self.link_start = 0
        self.in_script = False

    def _emit_urls(self, value: str) -> None:
        value = value.replace("\\/", "/").replace("\\u0026", "&")
        for m in URL_RE.finditer(value):
            self.out.append(f"\n{m.group(0)}\n")

    def _end_link(self) -> None:
        if not self.href:
            return
        text = " ".join("".join(self.out[self.link_start:]).split())
        del self.out[self.link_start:]
        # "download" says nothing; let the title before it be the label.
        label = "" if text.lower() in GENERIC_LINK_TEXT else text
        self.out.append(f"\n{label} <{self.href}>\n")
        self.href = ""

    def handle_starttag(self, tag, attrs) -> None:
        if tag.startswith(("http:", "https:")):  # plain text: <https://...>
            self.out.append(self.get_starttag_text() or "")
            return
        if tag in BLOCK_TAGS and not self.href:
            self.out.append("\n")
        self.in_script = tag == "script"
        for name, value in attrs:
            if not value or name in ("src", "srcset", "poster"):
                continue  # page graphics, not downloads
            if tag == "base" and name == "href":
                self.base = value
            elif tag == "a" and name == "href":
                self._end_link()
                try:
                    href = urllib.parse.urljoin(self.base, value.strip())
                except ValueError:
                    continue
                if href.lower().startswith(("http://", "https://")):
                    self.href = href.replace(" ", "%20")
                    self.link_start = len(self.out)
            elif tag != "link":
                if name in ("action", "formaction") or name.startswith("data-"):
                    if value.startswith("/") and self.base:
                        value = urllib.parse.urljoin(self.base, value)
                if self.href:  # keep it out of the link's own text
                    text, self.out = self.out, []
                    self._emit_urls(value)
                    extra, self.out = self.out, text
                    self.out[self.link_start:self.link_start] = extra
                    self.link_start += len(extra)
                else:
                    self._emit_urls(value)

    def handle_endtag(self, tag) -> None:
        if tag == "a":
            self._end_link()
        elif tag == "script":
            self.in_script = False
        elif tag in BLOCK_TAGS and not self.href:
            self.out.append("\n")

    def handle_comment(self, data) -> None:
        # Browsers note the address a saved page came from.
        m = re.match(r"\s*saved from url=\(\d+\)(\S+)", data)
        if m and not self.base:
            self.base = m.group(1)

    def handle_data(self, data) -> None:
        if self.in_script:
            self._emit_urls(data)
        else:
            self.out.append(data)


def html_to_text(html: str) -> str:
    parser = _LinkText()
    parser.feed(html)
    parser.close()
    parser._end_link()
    return "".join(parser.out)


def scan_text(text: str, exts: tuple[str, ...],
              follow: tuple[str, ...] = SHORTENERS) -> tuple[list[Link], list[Link]]:
    """Return (file links, links to look up) found in text, in order. The
    second are short links and cloud links, whose filename isn't in the URL."""
    cur_date: datetime | None = None
    last_label = ""
    files: list[Link] = []
    shorts: list[Link] = []

    for i, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line:
            continue

        d = parse_message_date(line)
        if d is not None:
            cur_date = d
            continue

        matched, prev_end = False, 0
        for m in URL_RE.finditer(line):
            before, prev_end = line[prev_end:m.start()], m.end()
            try:
                url = clean_url(m.group(0))
                is_file = is_file_link(url, exts)
                short = is_short_link(url, follow) or (
                    is_cloud_link(url) and not is_file)
                if not short and not is_file:
                    continue
            except ValueError:  # malformed URL, e.g. "http://[oops"
                continue
            # Label is the text on the same line before the URL, else the last
            # non-empty text line we saw.
            link = Link(
                url=url,
                label=clean_label(before) or last_label.rstrip(":").strip(),
                msg_date=cur_date,
                line_no=i,
            )
            link.point_to(url)
            (shorts if short else files).append(link)
            matched = True
        # A line without file links is a candidate label for the next one.
        last_label = "" if matched else line

    return files, shorts


def select_links(found: list[Link], hosts: tuple[str, ...] = ()) -> list[Link]:
    """Apply the host filter and drop repeats and superseded links."""
    links = drop_superseded([l for l in found if host_matches(l.url, hosts)])
    links.sort(key=lambda l: (l.vendor, l.filename.lower()))
    return links


def drop_superseded(found: list[Link]) -> list[Link]:
    """Collapse repeats of a file, then drop links replaced by a later message.

    See file_key() for what counts as the same file.

    A link is only superseded when another with the same host and filename has
    a strictly later message date. Otherwise there is no evidence that one
    replaces the other, so both are kept."""
    by_file: dict[tuple[str, str], Link] = {}
    for link in found:
        file_id = (file_key(link.url), link.filename)
        prev = by_file.get(file_id)
        if prev and prev.url == link.url and prev.msg_date == link.msg_date:
            continue  # exact repeat: the first mention has the best label
        if prev is None or _newer(link, prev):
            by_file[file_id] = link

    def key(link: Link) -> tuple[str, str, str]:
        return host_of(link.url), link.vendor, link.filename.lower()

    latest: dict[tuple[str, str, str], datetime] = {}
    for link in by_file.values():
        if link.msg_date:
            latest[key(link)] = max(link.msg_date,
                                    latest.get(key(link), datetime.min))
    kept = []
    for link in by_file.values():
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


def dedupe_filenames(links: list[Link], by_vendor: bool) -> None:
    """Different URLs can yield the same filename; suffix -2, -3, ... rather
    than silently overwriting each other on download."""
    taken = {("", "manifest.json")}  # never overwrite our own manifest
    for link in sorted(links, key=lambda l: l.line_no):
        folder = link.vendor.lower() if by_vendor else ""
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


RETRY_DELAYS = (1, 4)  # seconds to wait before the 2nd and 3rd attempts
STOP = threading.Event()  # set on Ctrl-C so running transfers end promptly


class Stopped(Exception):
    pass


class BadLink(Exception):
    """The link itself is the problem; trying again won't help."""


class IncompleteDownload(Exception):
    pass


class DamagedFile(IncompleteDownload):
    pass


def check_contents(path: str, filename: str) -> None:
    """Raise DamagedFile if a zip or PDF is corrupt or cut off. Other types are
    not checked."""
    ext = os.path.splitext(filename)[1].lower()
    if ext in (".zip", ".epub", ".cbz"):
        try:
            with zipfile.ZipFile(path) as z:
                bad = z.testzip()  # reads every member and checks its CRC
        except (RuntimeError, NotImplementedError):
            return  # password-protected or unusual compression: can't test
        except (zipfile.BadZipFile, zlib.error, EOFError) as e:
            raise DamagedFile(f"damaged zip: {e}") from e
        if bad:
            raise DamagedFile(f"damaged zip: bad data in {bad}")
    elif ext == ".pdf":
        with open(path, "rb") as fh:
            head = fh.read(1024)
            fh.seek(max(0, os.path.getsize(path) - 4096))
            tail = fh.read()
        if b"%PDF-" not in head:
            raise DamagedFile("damaged PDF: no PDF header")
        if b"%%EOF" not in tail:
            raise DamagedFile("damaged PDF: the end is missing")


def is_intact(path: str, filename: str) -> bool:
    try:
        check_contents(path, filename)
    except DamagedFile:
        return False
    return True


def is_transient(e: Exception) -> bool:
    if isinstance(e, urllib.error.HTTPError):
        return e.code in (408, 429, 500, 502, 503, 504)
    if isinstance(e, urllib.error.URLError):
        return not isinstance(e.reason, ssl.SSLCertVerificationError)
    return isinstance(e, (IncompleteDownload, ConnectionError, TimeoutError,
                          socket.timeout, http.client.HTTPException))


def with_retries(fn, progressed=lambda: False):
    """Call fn, retrying temporary failures. Attempts that got further than any
    before (progressed) don't use up the retries."""
    tries = 0
    while True:
        try:
            return fn()
        except Exception as e:  # noqa: BLE001 - re-raised unless transient
            if not is_transient(e):
                raise
            if progressed():
                tries = 0
            if tries >= len(RETRY_DELAYS):
                raise
        if STOP.wait(RETRY_DELAYS[tries]):
            raise Stopped("stopped")
        tries += 1


def describe(e: Exception) -> str:
    return str(e) if isinstance(e, (BadLink, IncompleteDownload, Stopped)) \
        else f"{type(e).__name__}: {e}"


def is_web_page(first: bytes, content_type: str) -> bool:
    start = first.lstrip(b"\xef\xbb\xbf \t\r\n")[:64].lower()
    return start.startswith((b"<!doctype html", b"<html")) or (
        start.startswith(b"<") and content_type == "text/html")


def expects_web_page(link: Link) -> bool:
    return link.filename.lower().endswith((".html", ".htm", ".xhtml"))


WEB_PAGE = "got a web page instead of the file (removed, or needs a login?)"


def _open(url: str, method: str = "GET", extra: dict | None = None):
    headers = {"User-Agent": UA}
    if extra:
        headers.update(extra)
    req = urllib.request.Request(url, method=method, headers=headers)
    return urllib.request.urlopen(req, timeout=30)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # makes urllib raise HTTPError for 3xx


def _next_hop(url: str, method: str) -> tuple[str | None, str]:
    """Request url once; return (redirect target or None, attachment name)."""
    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(url, method=method, headers={"User-Agent": UA})
    try:
        with opener.open(req, timeout=30) as resp:
            return None, resp.headers.get_filename() or ""
    except urllib.error.HTTPError as e:
        with e:
            if e.code in (301, 302, 303, 307, 308) and e.headers.get("Location"):
                return urllib.parse.urljoin(url, e.headers["Location"]), ""
        raise


def decode_header_name(name: str) -> str:
    try:  # many servers send raw UTF-8, which http.client reads as latin-1
        return name.encode("latin-1").decode("utf-8")
    except UnicodeError:
        return name


def follow_link(link: Link, exts: tuple[str, ...]) -> Link:
    """Look up a short or cloud link. Sets ok to True (now points at a file),
    None (leads to something we don't want) or False (could not be followed).

    Keeps the first URL that identifies the file rather than the last one:
    Dropbox and others redirect onward to temporary, nameless URLs."""
    start = url = link.url
    cloud = ""
    try:
        for _ in range(MAX_REDIRECTS):
            if is_drive_folder(url):
                raise BadLink("this is a Google Drive folder; open it in your "
                              "browser, click the folder name and choose Download")
            if not cloud and is_cloud_link(url):
                cloud = url
            try:
                target, attachment = with_retries(
                    lambda: _next_hop(url, "HEAD"))
            except urllib.error.HTTPError:  # some servers only answer GET
                target, attachment = with_retries(
                    lambda: _next_hop(url, "GET"))
            if target is None:
                name = safe_name(decode_header_name(attachment))
                if name.lower().endswith(exts):
                    link.point_to(cloud or url, name)
                    link.ok = True
                elif cloud and name:
                    link.status = f"{name} is not a wanted type (see --ext)"
                elif cloud:
                    raise BadLink(WEB_PAGE)
                break
            url = clean_url(target)
            if urllib.parse.urlsplit(url).scheme not in ("http", "https"):
                break
            if not cloud and is_file_link(url, exts):
                link.point_to(url)
                link.ok = True
                break
        else:
            raise BadLink("too many redirects")
        if link.url != start:
            link.source_url = start
    except Exception as e:  # noqa: BLE001 - report, don't crash the batch
        link.ok = False
        link.status = describe(e)
    return link


def unique_links(links: list[Link]) -> list[Link]:
    unique: dict[str, Link] = {}
    for link in links:
        prev = unique.get(link.url)
        if prev is None or _newer(link, prev):
            unique[link.url] = link
    return list(unique.values())


def follow_all(shorts: list[Link], exts: tuple[str, ...],
               workers: int) -> tuple[list[Link], int]:
    """Look up each distinct link once; return (file links, failures)."""
    done = run_pool(lambda l: follow_link(l, exts), unique_links(shorts),
                    workers, "look up links")
    files = [l for l in done if l.ok]
    failed = [l for l in done if l.ok is False]
    for l in failed:
        print(f"warning: could not follow {l.url}: {l.status}", file=sys.stderr)
    for l in done:
        if l.ok is None and l.status:
            print(f"note: skipped {l.url}: {l.status}", file=sys.stderr)
    print(f"Looked up {len(done)} link(s): {len(files)} file(s), "
          f"{len(done)-len(files)-len(failed)} ignored, {len(failed)} failed.",
          file=sys.stderr)
    for l in files:
        l.ok = None  # not verified yet
    return files, len(failed)


def check_expiry(url: str) -> None:
    expires = expiry_of(url)
    if expires and expires <= datetime.now(timezone.utc):
        raise BadLink(f"link expired {expires.astimezone():%Y-%m-%d %H:%M}; "
                      "copy a fresh one from the site")


def content_length(resp) -> int | None:
    """Full size of the file, also when resp is a partial (Range) response."""
    if resp.status == 206:
        value = resp.headers.get("Content-Range", "").rpartition("/")[2]
    else:
        value = resp.headers.get("Content-Length", "")
    return int(value) if value.isdigit() else None


def verify(link: Link) -> Link:
    def attempt() -> None:
        check_expiry(link.url)
        # Prefer HEAD; fall back to a 1-byte GET if the server rejects it.
        try:
            resp = _open(link.url, method="HEAD")
        except urllib.error.HTTPError as e:
            if e.code not in (403, 405, 501):
                raise
            resp = _open(link.url, extra={"Range": "bytes=0-0"})
        with resp:
            if (resp.headers.get_content_type() == "text/html"
                    and not expects_web_page(link)):
                raise BadLink(WEB_PAGE)
            link.status = str(resp.status)
            link.size = content_length(resp)
            link.last_modified = resp.headers.get("Last-Modified", "")

    try:
        with_retries(attempt)
        link.ok = True
    except Exception as e:  # noqa: BLE001 - report, don't crash the batch
        link.ok = False
        link.status = describe(e)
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


class Progress:
    """Live per-file progress on a terminal, or a periodic line in a log."""

    LOG_EVERY = 15  # seconds

    def __init__(self, total_files: int, stream=None) -> None:
        self.stream = stream or sys.stderr
        self.live = self.stream.isatty()
        self.total_files = total_files
        self.finished = 0
        self.lock = threading.Lock()
        self.active: dict[int, dict] = {}
        self.lines = 0
        self.last_log = time.monotonic()

    def update(self, link: Link, done: int, total: int | None,
               note: str = "") -> None:
        now = time.monotonic()
        with self.lock:
            a = self.active.setdefault(
                id(link), {"name": link.filename, "samples": [(now, done)]})
            a.update(done=done, total=total, note=note)
            samples = a["samples"]
            if done < samples[-1][1]:  # started over
                samples[:] = [(now, done)]
            elif now - samples[-1][0] >= 0.25:
                samples.append((now, done))
                while now - samples[0][0] > 5 and len(samples) > 2:
                    samples.pop(0)

    @staticmethod
    def _speed(a: dict, now: float) -> float:
        t0, d0 = a["samples"][0]
        return (a["done"] - d0) / (now - t0) if now - t0 >= 0.5 else 0.0

    def _line(self, a: dict, now: float, width: int) -> str:
        done, total, speed = a["done"], a["total"], self._speed(a, now)
        if total:
            filled = min(20, 20 * done // total)
            stats = (f"[{'#' * filled}{'.' * (20 - filled)}] "
                     f"{100 * done // total:>3}%  {human(done)} of {human(total)}")
        else:
            stats = human(done)
        if a["note"]:
            stats += f"  {a['note']}"
        elif speed:
            stats += f"  {human(int(speed))}/s"
            if total:
                left = int((total - done) / speed)
                stats += f"  {left // 60}:{left % 60:02d} left"
        room = max(10, width - len(stats) - 5)
        name = a["name"]
        if len(name) > room:
            name = name[:room - 3] + "..."
        return f"  {name}  {stats}"[:width - 1]

    def clear(self) -> None:
        if self.lines:
            self.stream.write(f"\x1b[{self.lines}A\x1b[J")
            self.lines = 0
            self.stream.flush()

    def draw(self) -> None:
        now = time.monotonic()
        with self.lock:
            active = [dict(a, samples=list(a["samples"]))
                      for a in self.active.values()]
        speed = sum(self._speed(a, now) for a in active)
        summary = (f"{self.finished}/{self.total_files} files done, "
                   f"{len(active)} in progress, {human(int(speed))}/s")
        if self.live:
            width = shutil.get_terminal_size().columns
            lines = [self._line(a, now, width) for a in active]
            lines.append(summary[:width - 1])
            self.clear()
            self.stream.write("\n".join(lines) + "\n")
            self.stream.flush()
            self.lines = len(lines)
        elif now - self.last_log >= self.LOG_EVERY:
            self.last_log = now
            print(summary, file=self.stream, flush=True)

    def finish(self, link: Link) -> None:
        with self.lock:
            self.active.pop(id(link), None)
        self.finished += 1
        self.clear()
        print(f"{link.status:<28} {link.filename}", flush=True)


def load_resume_point(tmp: str, meta: str, url: str) -> tuple[int, dict]:
    """How much of url is already in tmp, and what it was when we got it."""
    try:
        with open(meta, encoding="utf-8") as fh:
            saved = json.load(fh)
        size = os.path.getsize(tmp)
        if (saved["key"] == file_key(url) and saved["validator"]
                and 0 < size < saved["total"]):
            return size, saved
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return 0, {}


def download(link: Link, folder: str, force: bool,
             progress: Progress | None = None) -> Link:
    dest = os.path.join(folder, link.filename)
    tmp = dest + ".part"
    meta = tmp + ".json"  # lets a later run tell whether it can resume tmp
    resumed_at = furthest = 0

    def discard_partial() -> None:
        for path in (tmp, meta):
            if os.path.exists(path):
                os.remove(path)

    def report(done: int, total: int | None, note: str = "") -> None:
        if progress:
            progress.update(link, done, total, note)

    def have_file() -> bool:
        return not force and os.path.exists(dest)

    def attempt() -> None:
        nonlocal resumed_at
        try:
            check_expiry(link.url)
        except BadLink:
            if have_file() and is_intact(dest, link.filename):
                link.size = os.path.getsize(dest)
                link.status = (f"skip (already have it, {human(link.size)}; "
                               "link has expired)")
                return
            raise
        offset, saved = load_resume_point(tmp, meta, link.url)
        report(offset, saved.get("total"), "connecting")
        try:
            # If-Range: send the rest only if the file hasn't changed.
            resp = _open(link.url, extra={
                "Range": f"bytes={offset}-",
                "If-Range": saved["validator"]} if offset else None)
        except urllib.error.HTTPError as e:
            if e.code == 416 and offset:
                e.close()
                discard_partial()
                raise IncompleteDownload("could not resume") from e
            raise
        with resp:
            total = content_length(resp)
            if offset and resp.status == 206:
                got = resp.headers.get("Content-Range", "")
                if not got.startswith(f"bytes {offset}-") or total != saved["total"]:
                    discard_partial()
                    raise IncompleteDownload("could not resume")
            else:
                offset = 0
            link.last_modified = resp.headers.get("Last-Modified", "")
            chunk = resp.read(128)  # enough to recognise a web page
            if (offset == 0 and not expects_web_page(link)
                    and is_web_page(chunk, resp.headers.get_content_type())):
                raise BadLink(WEB_PAGE)
            if (have_file() and total is not None
                    and os.path.getsize(dest) == total
                    and is_intact(dest, link.filename)):
                discard_partial()
                link.size = total
                link.status = f"skip (exists, {human(total)})"
                return
            if offset == 0:
                discard_partial()
                etag = resp.headers.get("ETag", "")
                validator = etag if etag.startswith('"') else link.last_modified
                if validator and total:
                    with open(meta, "w", encoding="utf-8") as fh:
                        json.dump({"key": file_key(link.url), "total": total,
                                   "validator": validator}, fh)
            resumed_at = offset
            size = offset
            with open(tmp, "ab" if offset else "wb") as out:
                while chunk:
                    out.write(chunk)
                    size += len(chunk)
                    report(size, total)
                    if STOP.is_set():
                        raise Stopped("stopped")
                    # read1 returns what has arrived instead of waiting for
                    # a full block, so slow transfers show progress.
                    chunk = resp.read1(1 << 16)
        if total is not None and size != total:
            if size > total:
                discard_partial()
            raise IncompleteDownload(
                f"incomplete download: got {size} of {total} bytes")
        report(size, total, "checking")
        try:
            check_contents(tmp, link.filename)
        except DamagedFile:
            discard_partial()
            raise
        os.replace(tmp, dest)
        discard_partial()
        link.size = size
        link.status = f"ok ({human(size)}" + (
            f", resumed at {human(resumed_at)})" if resumed_at else ")")

    def progressed() -> bool:
        nonlocal furthest
        size = os.path.getsize(tmp) if os.path.exists(tmp) else 0
        better, furthest = size > furthest, max(size, furthest)
        return better

    try:
        if STOP.is_set():
            raise Stopped("stopped")
        os.makedirs(folder, exist_ok=True)
        with_retries(attempt, progressed)
        link.ok = True
    except Stopped:
        link.ok = None
        link.status = "stopped"
    except Exception as e:  # noqa: BLE001 - report, don't crash the batch
        link.ok = False
        link.status = f"FAIL {describe(e)}"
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
            if l.source_url:
                print(f"            via {l.source_url}")
    print(f"\nTotal unique files: {len(links)}")


def run_pool(fn, links, workers, label="", progress: Progress | None = None):
    """Run fn over links in parallel; results come back in input order. On
    Ctrl-C, stops the running ones and re-raises KeyboardInterrupt."""
    STOP.clear()
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(fn, l): l for l in links}
        pending = set(futs)
        try:
            while pending:
                done, pending = concurrent.futures.wait(
                    pending, timeout=0.25,
                    return_when=concurrent.futures.FIRST_COMPLETED)
                if progress:
                    for f in done:
                        progress.finish(futs[f])
                    if pending:
                        progress.draw()
                elif done:
                    print(f"\r{label}: {len(links)-len(pending)}/{len(links)}",
                          end="", file=sys.stderr, flush=True)
        except KeyboardInterrupt:
            STOP.set()
            for f in pending:
                f.cancel()
            raise
        finally:
            if progress:
                progress.clear()
            else:
                print("", file=sys.stderr)
    return [f.result() for f in futs]


def positive_int(value: str) -> int:
    n = int(value)
    if n < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return n


def split_csv(value: str) -> tuple[str, ...]:
    return tuple(v.strip().lower() for v in value.split(",") if v.strip())


def read_clipboard() -> str:
    """The clipboard's web page version if it has one, since the plain text
    version leaves out link addresses. macOS only."""
    if sys.platform != "darwin":
        raise OSError(0, "--clipboard only works on macOS")
    res = subprocess.run(
        ["osascript", "-e", "the clipboard as \u00abclass HTML\u00bb"],
        capture_output=True)
    m = re.search(rb"HTML([0-9A-Fa-f]+)", res.stdout)
    data = bytes.fromhex(m.group(1).decode()) if m else subprocess.run(
        ["pbpaste"], capture_output=True).stdout
    return data.decode("utf-8", errors="replace")


def explain_nothing_found(text: str) -> None:
    print("No downloadable file links found.", file=sys.stderr)
    buttons = len(re.findall(r"^\s*download\s*$", text, re.I | re.M))
    if buttons and not URL_RE.search(text):
        print(f"There are {buttons} \"download\" button(s) here but no addresses: "
              "copying as plain text drops them.\nCopy that part of the page "
              "again and use --clipboard, or save the page from the browser and "
              "use the .html file.", file=sys.stderr)


def read_input(path: str) -> str:
    if path == "-":
        return sys.stdin.buffer.read().decode("utf-8", errors="replace")
    with open(path, encoding="utf-8", errors="replace") as fh:
        return fh.read()


def main(argv=None) -> int:
    try:
        return run(argv)
    except KeyboardInterrupt:
        print("\nStopped. Run the same command again to pick up where it left "
              "off.", file=sys.stderr)
        return 130


def run(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("input", nargs="?", help="message dump, URL list or saved web "
                                             "page, or - to read stdin")
    p.add_argument("--clipboard", action="store_true",
                   help="read what you last copied, including the addresses "
                        "behind links and buttons (macOS)")
    p.add_argument("--ext", default=DEFAULT_EXTS,
                   help="comma-separated extensions that count as downloadable "
                        f"files (default: {DEFAULT_EXTS})")
    p.add_argument("--host", default="",
                   help="only keep URLs whose host contains one of these "
                        "comma-separated strings (default: any host)")
    p.add_argument("--follow", default="", metavar="HOSTS",
                   help="comma-separated hosts whose links redirect to files, "
                        "in addition to bit.ly and other common shorteners")
    p.add_argument("--list", action="store_true",
                   help="print the deduped, most-recent list and exit")
    p.add_argument("--json", action="store_true", help="with --list: emit JSON")
    p.add_argument("--verify", action="store_true",
                   help="check every link resolves (HEAD, no download)")
    p.add_argument("--download", action="store_true", help="download the files")
    p.add_argument("--out", default=None,
                   help="folder for the files (default: ./downloads/<input name>)")
    p.add_argument("--by-vendor", action="store_true",
                   help="sort files into a subfolder per site")
    p.add_argument("--force", action="store_true",
                   help="re-download even if a same-size file already exists")
    p.add_argument("--workers", type=positive_int, default=4,
                   help="parallel connections (default: 4)")
    p.add_argument("--manifest", default=None,
                   help="write a JSON manifest here (default: <out>/manifest.json "
                        "when downloading/verifying)")
    args = p.parse_args(argv)
    if bool(args.input) == args.clipboard:
        p.error("give either an input file or --clipboard")

    source = "clipboard" if args.clipboard else args.input
    try:
        text = read_clipboard() if args.clipboard else read_input(args.input)
    except OSError as e:
        print(f"error: cannot read {source}: {e.strerror}", file=sys.stderr)
        return 2
    if HTML_RE.search(text):
        text = html_to_text(text)
    if args.out is None:
        name = "stdin" if source == "-" else \
            os.path.splitext(os.path.basename(source))[0]
        args.out = os.path.join("downloads", name)

    exts = tuple("." + e.lstrip(".") for e in split_csv(args.ext))
    online = args.verify or args.download

    files, shorts = scan_text(text, exts, SHORTENERS + split_csv(args.follow))
    follow_failures = 0
    if shorts and online:
        followed, follow_failures = follow_all(shorts, exts, args.workers)
        files += followed
    elif shorts:
        waiting = unique_links(shorts)
        print(f"note: {len(waiting)} link(s) need looking up; --verify or "
              "--download will do that:", file=sys.stderr)
        for l in waiting:
            print(f"  {l.label + ': ' if l.label else ''}{l.url}", file=sys.stderr)

    links = select_links(files, split_csv(args.host))
    if not links:
        if not shorts:
            explain_nothing_found(text)
        elif online:
            print("No files to download.", file=sys.stderr)
        elif args.json:
            print("[]")
        return 1 if online or not shorts else 0
    dedupe_filenames(links, args.by_vendor)

    # Default action is --list if nothing else specified.
    if not online:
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
        def folder(l: Link) -> str:
            return os.path.join(args.out, l.vendor) if args.by_vendor else args.out

        progress = Progress(len(todo))
        try:
            run_pool(lambda l: download(l, folder(l), args.force, progress),
                     todo, args.workers, progress=progress)
        except KeyboardInterrupt:
            _maybe_manifest(args, links)
            raise
        present = sum(1 for l in links if l.ok)
        print(f"\n{present}/{len(links)} downloaded/present in {args.out}/")
        for l in links:
            if not l.ok:
                print(f"  not downloaded: {l.filename}: {l.status}")
        _maybe_manifest(args, links)

    return 0 if all(l.ok for l in links) and not follow_failures else 1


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
