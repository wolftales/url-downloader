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

import urldl

EXTS = (".zip", ".pdf")


def parse(text, hosts=()):
    """Parse text and apply collision suffixes; returns (links, stderr)."""
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        links = urldl.parse_text(text, EXTS, hosts)
    urldl.dedupe_filenames(links, flat=False)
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


class Handler(http.server.BaseHTTPRequestHandler):
    BODY = b"x" * 200

    def log_message(self, *args):
        pass

    def do_HEAD(self):
        if "nohead" in self.path:
            self.send_error(403)
        else:
            self.do_GET()

    def do_GET(self):
        self.server.requests.append((self.command, self.path))
        if "missing" in self.path:
            self.send_error(404)
            return
        body, length = self.BODY, len(self.BODY)
        if self.headers.get("Range"):
            self.send_response(206)
            self.send_header("Content-Range", f"bytes 0-0/{length}")
            body, length = body[:1], 1
        else:
            self.send_response(200)
        if "truncated" in self.path:
            length += 1000
        self.send_header("Content-Length", str(length))
        self.end_headers()
        if self.command == "GET":
            self.wfile.write(body)


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.requests = []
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
            os.path.join(self.out, "localhost", "a.zip")))
        code, out = self.run_cli(["a.zip"], "--download")
        self.assertEqual(code, 0)
        self.assertIn("skip", out)

    def test_traversal_stays_inside_output(self):
        self.run_cli(["..%2F..%2F..%2Fevil.zip"], "--download")
        self.assertTrue(os.path.isfile(
            os.path.join(self.out, "localhost", "evil.zip")))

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
        self.assertEqual(self.manifest()["nohead.zip"]["size"], 200)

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
