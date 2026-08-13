# url-downloader

Mine download links out of pasted text, verify they resolve, and download them.

Paste anything into a text file — a whole Kickstarter messages page, a backer
email, a plain list of URLs — and `urldl.py` finds the links whose path ends in
a real file extension, ignores the noise (store pages, nav chrome, YouTube),
and fetches the files. One stdlib-only Python file; no pip install, no config,
no accounts. Copy it anywhere and it works.

## Quick start

```bash
python3 urldl.py dump.txt              # list what it found (no network)
python3 urldl.py dump.txt --verify     # HEAD-check every link resolves
python3 urldl.py dump.txt --download   # fetch into ./downloads/<vendor>/
```

Re-running `--download` is idempotent: files already present at the correct
size are skipped.

## Options

| Flag | Meaning |
|------|---------|
| `--ext zip,pdf,epub` | extensions that count as files (default `zip,pdf`) |
| `--host dropbox.com` | only keep URLs from matching hosts (default: any) |
| `--out DIR` | where files land (default `./downloads`) |
| `--flat` | no per-vendor subfolders |
| `--force` | re-download even if a same-size file exists |
| `--workers N` | parallel connections (default 4) |
| `--manifest PATH` | where to write the JSON manifest |
| `--json` | with `--list`: emit JSON instead of text |

## Behavior worth knowing

- **Most recent link wins.** Links are deduped by filename per vendor; when a
  creator re-posts or replaces a link, the newest one (by message date, then
  position) is kept and the superseded one is noted on stderr.
- **Collisions get suffixes.** Two different URLs yielding the same filename
  become `name.zip` and `name-2.zip` — never a silent overwrite.
- **Link normalization.** Dropbox share links are rewritten to direct download
  (`dl=1`); S3 buckets with underscores in the name are rewritten to path-style
  URLs so TLS verification passes.
- **Deliberately not included:** dependencies, config files, logins/cookies,
  per-site scrapers, spidering. Anything needing a session isn't this tool's
  job.

## Layout

- `urldl.py` — the tool
- `inputs/` — message dumps and URL lists (gitignored: they contain private
  backer links)
- `downloads/` — fetched files and manifests (gitignored)
- `gen_readme.py` — generates the Dark Wizard Games catalog README inside
  `downloads/`
