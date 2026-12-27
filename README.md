# url-downloader

Mine download links out of pasted text, verify they resolve, and download them.

Paste anything into a text file — a whole Kickstarter messages page, a backer
email, a plain list of URLs — and `urldl.py` finds the links whose path ends in
a real file extension, ignores the noise (store pages, nav chrome, YouTube),
and fetches the files. One stdlib-only Python file; no pip install, no config,
no accounts. Copy it anywhere and it works.

## Quick start

Needs Python 3.9+. On a Mac, copy the text and pipe it straight in:

```bash
pbpaste | python3 urldl.py -              # - reads stdin; add --download to fetch
```

Or save the text you want to mine as a file (the repo ignores
`inputs/`, so that's a safe place for it), then:

```bash
mkdir -p inputs                               # not in a fresh clone
# ...save your pasted text as inputs/dump.txt...
python3 urldl.py inputs/dump.txt              # list what it found (no network)
python3 urldl.py inputs/dump.txt --verify     # HEAD-check every link resolves
python3 urldl.py inputs/dump.txt --download   # fetch into ./downloads/<vendor>/
```

Re-running `--download` is idempotent: files already present at the correct
size are skipped. `--verify` and `--download` also write a JSON manifest to
`<out>/manifest.json`, replacing the one from any previous run.

The exit status is 0 on success, 1 if nothing was found or any link failed, and
2 for bad usage. With `--verify --download`, links that fail the check are not
downloaded.

## Options

| Flag | Meaning |
|------|---------|
| `--list` | print the links found (the default action) |
| `--verify` | check that every link resolves, without downloading |
| `--download` | download the files |
| `--ext zip,pdf,epub` | extensions that count as files (default `zip,pdf`) |
| `--host dropbox.com` | only keep URLs from matching hosts (default: any) |
| `--follow HOSTS` | also follow links on these redirecting hosts (bit.ly and other common shorteners are built in) |
| `--out DIR` | where files land (default `./downloads`) |
| `--flat` | no per-vendor subfolders |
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
  `--download`; plain listing stays offline and just counts them. The manifest
  keeps the original in `source_url`. For click-tracking links in emails, name
  the host: `--follow links.example.com`.
- **Same file, new signature = one file.** Links that differ only after the `?`
  are treated as copies of one file, and the last one is used.
- **Signed links expire.** BackerKit download links last about an hour. Expired
  ones are reported as such; copy fresh links and re-run, and files you already
  have are skipped.
- **Partial downloads are failures.** A file shorter than the server promised is
  discarded and reported, never saved as complete.
- **Link normalization.** Dropbox share links are rewritten to direct download
  (`dl=1`); S3 buckets with underscores in the name are rewritten to path-style
  URLs so TLS verification passes.
- **Deliberately not included:** dependencies, config files, logins/cookies,
  per-site scrapers, spidering. Anything needing a session isn't this tool's
  job.

## Layout

`inputs/` and `downloads/` are local to each machine: a fresh clone has neither,
so copy them over yourself if you want them on a new computer.

- `urldl.py` — the tool
- `test_urldl.py` — tests; run with `python3 -m unittest` (no network needed)
- `inputs/` — message dumps and URL lists (gitignored: they contain private
  backer links)
- `downloads/` — fetched files, manifests, and any per-catalog helper scripts
  (gitignored)
