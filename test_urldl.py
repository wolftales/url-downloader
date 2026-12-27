"""Tests for urldl.py. Run with: python3 -m unittest"""

import contextlib
import http.server
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile
from unittest import mock

import urldl

EXTS = (".zip", ".pdf")


def parse(text, hosts=()):
    """Parse text and apply collision suffixes; returns (links, stderr)."""
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        links = urldl.select_links(urldl.scan_text(text, EXTS)[0], hosts)
    urldl.dedupe_filenames(links, by_vendor=True)
    return links, err.getvalue()


def urls(text):
    return sorted(l.url for l in parse(text)[0])


class ParsingTests(unittest.TestCase):
    def test_several_links_on_one_line(self):
        a, b = "https://x.com/a.zip", "https://x.com/b.zip"
        for sep in (" and ", ",", ";", "|", ", "):
            with self.subTest(sep=sep):
                self.assertEqual(urls(a + sep + b), [a, b])

    def test_wrapped_links(self):
        u = "https://x.com/a.zip"
        for text in (f"<{u}>", f'"{u}"', f"'{u}'", f"{u};", f"({u}).",
                     f"[m]({u})", f"[{u}]({u})", f"**{u}**",
                     f'<a href="{u}">a</a>', f"<a href='{u}'>a</a>"):
            with self.subTest(text=text):
                self.assertEqual(urls(text), [u])

    def test_embedded_url_and_parens_are_preserved(self):
        for u in ("https://web.archive.org/web/2020/https://x.com/a.zip",
                  "https://x.com/a.zip?v=(1)"):
            with self.subTest(u=u):
                self.assertEqual(urls(u), [u])

    def test_html_escaped_query(self):
        self.assertEqual(urls('<a href="https://x.com/a.zip?p=1&amp;q=2">'),
                         ["https://x.com/a.zip?p=1&q=2"])

    def test_noise_and_malformed_urls_ignored(self):
        self.assertEqual(urls("https://x.com/store http://[oops.zip"), [])

    def test_labels(self):
        for text, label in (
                ("My map: https://x.com/a.zip", "My map"),
                ("Map (v2): https://x.com/a.zip", "Map (v2)"),
                ("Title:\nhttps://x.com/a.zip", "Title"),
                ("[The map](https://x.com/a.zip)", "The map"),
                ('Title\n<a href="https://x.com/a.zip">', "Title")):
            with self.subTest(text=text):
                self.assertEqual(parse(text)[0][0].label, label)

    def test_host_filter(self):
        text = "https://x.com/a.zip https://y.com/b.zip"
        self.assertEqual([l.url for l in parse(text, ("y.com",))[0]],
                         ["https://y.com/b.zip"])

    def test_link_normalization(self):
        self.assertEqual(urls("https://www.dropbox.com/s/k/a.zip?dl=0"),
                         ["https://www.dropbox.com/s/k/a.zip?dl=1"])
        link = parse("https://my_b.s3.amazonaws.com/a.zip")[0][0]
        self.assertEqual(link.url, "https://s3.amazonaws.com/my_b/a.zip")
        self.assertEqual(link.vendor, "my_b")

    def test_names_cannot_leave_the_output_folder(self):
        for u in ("https://x.com/..%2F..%2Fevil.zip",
                  "https://x.com/..%5C..%5Cevil.zip",
                  "https://s3.amazonaws.com/../evil.zip",
                  "https://s3.amazonaws.com/..%2F../evil.zip"):
            with self.subTest(u=u):
                link = parse(u)[0][0]
                self.assertEqual(link.filename, "evil.zip")
                self.assertNotIn(link.vendor, ("", ".", ".."))
                self.assertNotRegex(link.vendor, r"[/\\]")


class DedupeTests(unittest.TestCase):
    def names(self, text):
        return sorted(l.filename for l in parse(text)[0])

    def test_unrelated_same_name_files_are_both_kept(self):
        for text in ("https://x.com/1/m.zip\nhttps://x.com/2/m.zip",
                     "https://cdn.a.com/m.zip\nhttps://cdn.b.com/m.zip",
                     "Jan 1 2026\nhttps://cdn.a.com/m.zip\n"
                     "Feb 1 2026\nhttps://cdn.b.com/m.zip"):
            with self.subTest(text=text):
                self.assertEqual(self.names(text), ["m-2.zip", "m.zip"])

    def test_later_message_supersedes_in_either_order(self):
        old = "Jan 1 2026\nhttps://x.com/1/m.zip\n"
        new = "February 1, 2026\nhttps://x.com/2/m.zip\n"
        for text in (old + new, new + old):
            links, err = parse(text)
            self.assertEqual([l.url for l in links], ["https://x.com/2/m.zip"])
            self.assertIn("superseded", err)

    def test_repeated_url_is_one_link(self):
        self.assertEqual(self.names("https://x.com/m.zip\n" * 3), ["m.zip"])

    def test_same_file_with_a_fresh_signature_is_one_link(self):
        links, _ = parse("https://x.com/m.zip?X-Amz-Signature=old\n"
                         "https://x.com/m.zip?X-Amz-Signature=new")
        self.assertEqual([l.url for l in links],
                         ["https://x.com/m.zip?X-Amz-Signature=new"])


class ShortLinkScanTests(unittest.TestCase):
    def test_short_links_are_separated_and_labelled(self):
        files, shorts = urldl.scan_text(
            "9. City - https://bit.ly/abc\nhttps://notbit.ly/x\n"
            "https://go.example.com/1", EXTS,
            urldl.SHORTENERS + ("example.com",))
        self.assertEqual(files, [])
        self.assertEqual([(l.url, l.label) for l in shorts],
                         [("https://bit.ly/abc", "9. City -"),
                          ("https://go.example.com/1", "https://notbit.ly/x")])

    def test_expiry(self):
        url = "https://x.com/a.zip?X-Amz-Date=20261108T040000Z&X-Amz-Expires=3600"
        self.assertEqual(urldl.expiry_of(url).isoformat(),
                         "2026-11-08T05:00:00+00:00")
        self.assertIsNone(urldl.expiry_of("https://x.com/a.zip"))


PAGE = """<!DOCTYPE html><html><head><title>Digital Downloads</title></head>
<body><div>December 26, 2026</div><table>
<tr><td>Dark Devilry</td><td><a class="btn" href="https://r2.example.com/k/dd.zip?a=1&amp;b=2">
  <svg></svg> download</a></td></tr>
<tr><td>Dark Mythos [PDF]</td><td><button data-url="https://r2.example.com/k/dm.pdf">download</button></td></tr>
<tr><td>Dark Visions</td><td><a href="/files/dv.zip">download</a></td></tr>
</table><img src="https://r2.example.com/logo.zip">
<script>var x = {"u":"https:\\/\\/r2.example.com\\/k\\/js.zip?a=1\\u0026b=2"};</script>
</body></html>"""


class WebPageInputTests(unittest.TestCase):
    def links(self, html):
        self.assertRegex(html, urldl.HTML_RE)
        return {l.filename: l for l in parse(urldl.html_to_text(html))[0]}

    def test_links_buttons_and_script_data(self):
        links = self.links(PAGE)
        self.assertEqual(sorted(links), ["dd.zip", "dm.pdf", "js.zip"])
        self.assertEqual(links["dd.zip"].url,
                         "https://r2.example.com/k/dd.zip?a=1&b=2")
        self.assertEqual(links["js.zip"].url,
                         "https://r2.example.com/k/js.zip?a=1&b=2")
        self.assertEqual(links["dd.zip"].label, "Dark Devilry")
        self.assertEqual(links["dm.pdf"].label, "Dark Mythos [PDF]")
        self.assertEqual(links["dd.zip"].date_str, "2026-12-26")

    def test_relative_links_use_the_saved_page_address(self):
        links = self.links("<!-- saved from url=(0021)https://shop.com/me -->"
                           + PAGE)
        self.assertEqual(links["dv.zip"].url, "https://shop.com/files/dv.zip")

    def test_link_text_becomes_the_label(self):
        links = self.links('<p>x</p><a href="https://x.com/a.zip">The <b>Map</b></a>')
        self.assertEqual(links["a.zip"].label, "The Map")

    def test_plain_links_survive_in_mixed_text(self):
        links = self.links("<b>hi</b><p>a</p>\n<https://x.com/a.zip>\nhttps://x.com/b.zip")
        self.assertEqual(sorted(links), ["a.zip", "b.zip"])

    @unittest.skipUnless(sys.platform == "darwin", "macOS only")
    def test_clipboard_prefers_the_web_version(self):
        def run(html):
            def fake(cmd, **kwargs):
                out = (b"\xc2\xabdata HTML" + PAGE.encode().hex().upper().encode()
                       + b"\xc2\xbb\n") if html else b""
                return mock.Mock(stdout=out if cmd[0] == "osascript" else b"plain")
            with mock.patch.object(urldl.subprocess, "run", fake):
                return urldl.read_clipboard()
        self.assertEqual(run(True), PAGE)
        self.assertEqual(run(False), "plain")

    def test_buttons_without_addresses_are_explained(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            urldl.explain_nothing_found("Title\n download\nOther\n download\n")
        self.assertIn("2 \"download\" button(s)", err.getvalue())


def make_zip():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:  # stored, so CONTENT is visible
        z.writestr("a.txt", b"CONTENT" * 20)
    return buf.getvalue()


class Handler(http.server.BaseHTTPRequestHandler):
    BODY = make_zip()
    PDF = b"%PDF-1.7\n" + b"x" * 200 + b"\n%%EOF\n"

    def log_message(self, *args):
        pass

    def do_HEAD(self):
        if "nohead" in self.path:
            self.send_error(403)
        else:
            self.do_GET()

    def do_GET(self):
        if "missing" in self.path:
            self.server.requests.append((self.command, self.path))
            self.send_error(404)
            return
        # /go/<path> redirects to /<path>; /loop redirects to itself
        if self.path.startswith("/go/") or self.path == "/loop":
            self.send_response(302)
            self.send_header("Location", self.path.replace("/go/", "/", 1))
            self.end_headers()
            return
        self.server.requests.append((self.command, self.path))
        if "flaky" in self.path and len(self.server.requests) < 3:
            self.send_error(503)
            return
        body = self.PDF if ".pdf" in self.path else self.BODY
        if "damaged" in self.path:
            body = body.replace(b"CONTENT", b"CONTEXT", 1)
        if "cutoff" in self.path:
            body = body[:-50]
        length = len(body)
        if self.headers.get("Range"):
            self.send_response(206)
            self.send_header("Content-Range", f"bytes 0-0/{length}")
            body, length = body[:1], 1
        else:
            self.send_response(200)
        if "webpage" in self.path:
            body = b"\n<!DOCTYPE html><html>Please log in</html>"
            length = len(body)
            self.send_header("Content-Type", "text/html; charset=utf-8")
        if "truncated" in self.path:
            length += 1000
        if "attachment" in self.path:
            self.send_header("Content-Disposition",
                             'attachment; filename="../named.zip"')
        self.send_header("Content-Length", str(length))
        self.end_headers()
        if self.command == "GET":
            self.wfile.write(body)


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.requests = []
        patcher = mock.patch.object(urldl, "RETRY_DELAYS", (0, 0))
        patcher.start()
        self.addCleanup(patcher.stop)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.out = os.path.join(self.tmp, "a", "b", "out")

    def run_cli(self, paths, *args):
        base = f"http://localhost:{self.server.server_port}/"
        dump = os.path.join(self.tmp, "dump.txt")
        with open(dump, "w") as fh:
            fh.write("\n".join(base + p for p in paths))
        out = io.StringIO()
        with contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(io.StringIO()):
            code = urldl.main([dump, "--out", self.out, *args])
        return code, out.getvalue()

    def manifest(self):
        with open(os.path.join(self.out, "manifest.json")) as fh:
            return {l["filename"]: l for l in json.load(fh)}

    def files(self):
        return sorted(f for _, _, fs in os.walk(self.tmp) for f in fs
                      if f not in ("dump.txt", "manifest.json"))

    def test_download_then_skip(self):
        self.assertEqual(self.run_cli(["a.zip"], "--download")[0], 0)
        self.assertTrue(os.path.isfile(
            os.path.join(self.out, "a.zip")))
        code, out = self.run_cli(["a.zip"], "--download")
        self.assertEqual(code, 0)
        self.assertIn("skip", out)

    def test_traversal_stays_inside_output(self):
        self.run_cli(["..%2F..%2Fevil.zip"], "--download")
        self.assertTrue(os.path.isfile(
            os.path.join(self.out, "evil.zip")))

    def test_truncated_download_fails_and_leaves_nothing(self):
        code, out = self.run_cli(["truncated.zip"], "--download")
        self.assertEqual(code, 1)
        self.assertIn("FAIL", out)
        self.assertEqual(self.files(), [])

    def test_failure_is_reported_in_exit_code_and_manifest(self):
        code, _ = self.run_cli(["missing.zip", "good.zip"], "--download")
        self.assertEqual(code, 1)
        self.assertEqual(self.files(), ["good.zip"])
        manifest = self.manifest()
        self.assertIs(manifest["good.zip"]["ok"], True)
        self.assertIs(manifest["missing.zip"]["ok"], False)
        self.assertIn("404", manifest["missing.zip"]["status"])

    def test_links_that_fail_verify_are_not_downloaded(self):
        code, _ = self.run_cli(["missing.zip", "good.zip"],
                               "--verify", "--download")
        self.assertEqual(code, 1)
        self.assertNotIn(("GET", "/missing.zip"), self.server.requests)
        self.assertEqual(self.files(), ["good.zip"])

    def test_verify_size_when_head_is_rejected(self):
        self.assertEqual(self.run_cli(["nohead.zip"], "--verify")[0], 0)
        self.assertEqual(self.manifest()["nohead.zip"]["size"],
                         len(Handler.BODY))

    def test_temporary_errors_are_retried(self):
        self.assertEqual(self.run_cli(["flaky.zip"], "--download")[0], 0)
        self.assertEqual(len(self.server.requests), 3)

    def test_permanent_errors_are_not_retried(self):
        self.assertEqual(self.run_cli(["missing.zip"], "--download")[0], 1)
        self.assertEqual(len(self.server.requests), 1)

    def test_web_page_is_not_saved_as_a_file(self):
        for args in (["--download"], ["--verify"]):
            with self.subTest(args=args):
                code, out = self.run_cli(["webpage.zip"], *args)
                self.assertEqual(code, 1)
                self.assertIn("web page", out)
                self.assertEqual(self.files(), [])

    def test_damaged_files_are_retried_then_discarded(self):
        for name in ("damaged.zip", "cutoff.zip", "cutoff.pdf"):
            with self.subTest(name=name):
                self.server.requests.clear()
                code, out = self.run_cli([name], "--download")
                self.assertEqual(code, 1)
                self.assertIn("damaged", out.replace(name, ""))
                self.assertEqual(len(self.server.requests), 3)
                self.assertEqual(self.files(), [])

    def test_good_pdf_is_saved(self):
        self.assertEqual(self.run_cli(["a.pdf"], "--download")[0], 0)
        self.assertEqual(self.files(), ["a.pdf"])

    def test_damaged_file_on_disk_is_replaced(self):
        self.run_cli(["a.zip"], "--download")
        path = os.path.join(self.out, "a.zip")
        with open(path, "wb") as fh:
            fh.write(Handler.BODY.replace(b"CONTENT", b"CONTEXT", 1))
        code, out = self.run_cli(["a.zip"], "--download")
        self.assertEqual(code, 0)
        self.assertNotIn("skip", out)
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), Handler.BODY)

    def test_default_folder_is_named_after_the_input(self):
        dump = os.path.join(self.tmp, "wyrd.txt")
        with open(dump, "w") as fh:
            fh.write(f"http://localhost:{self.server.server_port}/a.zip")
        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)
        os.chdir(self.tmp)
        with contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(urldl.main([dump, "--download"]), 0)
        self.assertEqual(sorted(os.listdir("downloads/wyrd")),
                         ["a.zip", "manifest.json"])

    def test_by_vendor_subfolders(self):
        self.run_cli(["a.zip"], "--download", "--by-vendor")
        self.assertTrue(os.path.isfile(
            os.path.join(self.out, "localhost", "a.zip")))

    def follow(self, paths, *args):
        # The test server's own host plays the shortener. /go/ links are the
        # short ones; everything on the host is followed.
        return self.run_cli(paths, "--follow", "localhost", *args)

    def test_short_link_is_followed_to_a_file(self):
        code, _ = self.follow(["go/go/a.zip"], "--download")
        self.assertEqual(code, 0)
        self.assertEqual(self.files(), ["a.zip"])
        entry = self.manifest()["a.zip"]
        self.assertTrue(entry["source_url"].endswith("/go/go/a.zip"))
        self.assertTrue(entry["url"].endswith("/a.zip"))

    def test_short_link_stops_at_the_first_file_hop(self):
        self.follow(["go/a.zip"], "--verify")
        self.assertEqual(self.server.requests, [("HEAD", "/a.zip")])

    def test_short_link_to_an_attachment_uses_its_safe_name(self):
        self.assertEqual(self.follow(["go/attachment"], "--download")[0], 0)
        self.assertEqual(self.files(), ["named.zip"])

    def test_short_link_to_a_web_page_is_ignored(self):
        code, _ = self.follow(["go/store", "go/a.zip"], "--download")
        self.assertEqual(code, 0)
        self.assertEqual(self.files(), ["a.zip"])

    def test_broken_short_links_fail_the_run(self):
        for bad in ("missing", "loop"):
            with self.subTest(bad=bad):
                code, _ = self.follow([bad, "go/a.zip"], "--download")
                self.assertEqual(code, 1)
                self.assertEqual(self.files(), ["a.zip"])

    def test_listing_never_uses_the_network(self):
        self.follow(["go/a.zip"])
        self.assertEqual(self.server.requests, [])

    def test_expired_link_is_reported_without_a_request(self):
        code, out = self.run_cli(
            ["a.zip?X-Amz-Date=20200101T000000Z&X-Amz-Expires=3600"], "--download")
        self.assertEqual(code, 1)
        self.assertIn("expired", out)
        self.assertEqual(self.server.requests, [])

    def test_manifest_when_listing(self):
        path = os.path.join(self.tmp, "new", "m.json")
        self.assertEqual(self.run_cli(["a.zip"], "--manifest", path)[0], 0)
        self.assertTrue(os.path.isfile(path))

    def test_bad_usage(self):
        with self.assertRaises(SystemExit) as cm:
            self.run_cli(["a.zip"], "--workers", "0")
        self.assertEqual(cm.exception.code, 2)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(urldl.main([os.path.join(self.tmp, "nope")]), 2)

    def test_stdin(self):
        res = subprocess.run([sys.executable, urldl.__file__, "-", "--json"],
                             input=b"https://x.com/a.zip", stdout=subprocess.PIPE)
        self.assertEqual(res.returncode, 0)
        self.assertEqual(json.loads(res.stdout)[0]["filename"], "a.zip")


if __name__ == "__main__":
    unittest.main()
