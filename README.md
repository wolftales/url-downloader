# url-downloader

Mine download links out of pasted text, verify they resolve, and download them.

Paste anything into a text file — a whole Kickstarter messages page, a backer
email, a plain list of URLs — and `urldl.py` finds the links whose path ends in
a real file extension, ignores the noise (store pages, nav chrome, YouTube),
and fetches the files. One stdlib-only Python file; no pip install, no config,
no accounts. Copy it anywhere and it works.

## Quick start

Needs Python 3.9+. **From a web page** (macOS), select the part with the links
or download buttons, copy it, then:

```bash
python3 urldl.py --clipboard                                      # list what it found
python3 urldl.py --clipboard --download --out downloads/my-game   # fetch it
```

`--clipboard` reads the addresses behind links and buttons, which pasting into a
text file loses. If it finds nothing, save the page from the browser ("Webpage,
Complete" in Chrome) and use the `.html` file as the input instead.

**From a file** of pasted messages, URLs or a saved page:

```bash
python3 urldl.py inputs/dump.txt              # list what it found (no network)
python3 urldl.py inputs/dump.txt --verify     # check every link resolves
python3 urldl.py inputs/dump.txt --download   # fetch into ./downloads/dump/
```

Each file shows its own progress, speed and time left. Press Ctrl-C to stop; run
the same command again to pick up where it left off.

Each input gets its own folder and manifest, named after the input file.

Re-running `--download` is idempotent: files already present at the correct
size are skipped, unless they turn out to be damaged. `--verify` and `--download` also write a JSON manifest to
`<out>/manifest.json`, replacing the one from that folder's previous run.

The exit status is 0 on success, 1 if nothing was found or any link failed, and
2 for bad usage, 130 if stopped with Ctrl-C. With `--verify --download`, links that fail the check are not
downloaded.

## Options

| Flag | Meaning |
|------|---------|
| `--clipboard` | read what you last copied instead of a file (macOS) |
| `--list` | print the links found (the default action) |
| `--verify` | check that every link resolves, without downloading |
| `--download` | download the files |
| `--ext zip,pdf,epub` | extensions that count as files (default `zip,pdf`) |
| `--host dropbox.com` | only keep URLs from matching hosts (default: any) |
| `--follow HOSTS` | also follow links on these redirecting hosts (bit.ly and other common shorteners are built in) |
| `--out DIR` | folder for the files (default `./downloads/<input name>`, or `clipboard` / `stdin`) |
| `--by-vendor` | sort files into a subfolder per site |
| `--force` | re-download even if a same-size file exists |
| `--workers N` | parallel connections (default 4) |
| `--manifest PATH` | where to write the JSON manifest (default `<out>/manifest.json`; when listing, only written if given) |
| `--json` | when listing: emit JSON instead of text |

## Behavior worth knowing

- **Later messages win.** When a creator re-posts a file, the same filename on
  the same host in a message with a later date replaces the older link, which is
  noted on stderr. Dates are read from lines like `Jan 31 2026`.
- **Otherwise both are kept.** Same-named files at different URLs, without
  dates showing that one replaced the other, become `name.zip` and `name-2.zip`.
- **Shared hosts can still clash.** Two unrelated `map.zip` links on, say,
  Dropbox in messages with different dates look like a re-post. Check stderr
  for `superseded` notes, or put different creators' messages in separate files
  with their own `--out`.
- **Links are found anywhere in a line**, including several per line and links
  inside HTML, markdown, quotes or `<...>`.
- **Short links are followed** to the file behind them with `--verify` or
  `--download`; plain listing stays offline and just shows them. The manifest
  keeps the original in `source_url`. For click-tracking links in emails, name
  the host: `--follow links.example.com`.
- **Google Drive and Dropbox.** Shared Drive files and Dropbox files work
  directly; a Dropbox folder arrives as one zip. Their names are looked up like
  short links. Not supported: Drive folders (the tool tells you to open it in
  your browser, click the folder name and choose Download), Google Docs/Sheets, and anything that needs a login.
- **Interrupted downloads resume**, in the same run or a later one, if the server
  supports it and the file hasn't changed. The unfinished part is kept as
  `name.part` next to a small `name.part.json`; both go away when it completes.
- **Same file, new signature = one file.** Links that differ only after the `?`
  are treated as copies of one file, and the last one is used.
- **Signed links expire.** BackerKit download links last about an hour. Expired
  ones are reported as such, unless you already have the file. Copy fresh links
  and re-run to get the rest.
- **Web pages are not files.** If a site answers with a login or error page
  instead of the zip or PDF, that is a failure and nothing is saved.
- **Temporary failures are retried** twice: dropped connections, timeouts and
  busy servers.
- **Zips and PDFs are checked before they are saved.** Every file inside a zip
  (also `.epub` and `.cbz`) is tested, and a PDF must have its start and end.
  Damaged ones are retried, then discarded and reported. Password-protected zips
  and other file types can't be checked this way.
- **Partial downloads are failures.** A file shorter than the server promised is
  reported and never saved under its real name.
- **Link normalization.** Dropbox share links are rewritten to direct download
  (`dl=1`); S3 buckets with underscores in the name are rewritten to path-style
  URLs so TLS verification passes.
- **Deliberately not included:** dependencies, config files, logins/cookies,
  per-site scrapers, spidering. Anything needing a session isn't this tool's
  job.

## Layout

The contents of `inputs/` and `downloads/` stay on each machine: a fresh clone
has both folders, but empty. Copy the contents over yourself if you want them on
a new computer.

- `urldl.py` — the tool
- `test_urldl.py` — tests; run with `python3 -m unittest` (no network needed)
- `inputs/` — message dumps, URL lists and saved pages (gitignored, as are
  `.txt` and `.html` files next to the script: they contain private backer links)
- `downloads/` — fetched files, manifests, and any per-catalog helper scripts
  (gitignored)
