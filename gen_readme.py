#!/usr/bin/env python3
"""Generate downloads/README.md describing the downloaded catalog."""
import json, os, re

man = json.load(open('downloads/.enriched.json'))

def human(n):
    n=float(n or 0)
    for u in ('B','KB','MB','GB'):
        if n<1024 or u=='GB': return f"{n:.0f} {u}" if u=='B' else f"{n:.1f} {u}"
        n/=1024

EXTRA = {
    'All_64_1E_Pre-Generated_Characters_07_06_23.zip',
    'All_Posters_18x24_and_24x36.zip',
    'DWG_CharacterSheets.zip',
    'Recipes_from_the_Inn_of_the_Whistling_Pig.pdf',
}
def category(x):
    fn=x['filename']
    if x['vendor']=='dropbox' or fn in EXTRA:
        return 'extras'
    if 'FULL_RELEASE' in fn and ('Mutants' in fn or 'Battle_Arena' in fn
                                 or 'Cult_of_Kluckee' in fn or 'Vigilantes' in fn):
        return 'wastelands'
    if fn.isupper() or re.match(r'[A-Z_]+\.zip', fn):  # ALLCAPS classic modules
        return 'classic'
    return 'modules'

for x in man:
    x['cat']=category(x)
    p=os.path.join('downloads', x['vendor'], x['filename'])
    x['size']=os.path.getsize(p) if os.path.exists(p) else (x['size'] or 0)
    x['h']=human(x['size'])

order=['modules','wastelands','classic','extras']
titles={
 'modules':'Adventure Modules (1E / 5E)',
 'wastelands':'Warriors of the Wastelands (Post-Apocalyptic Series)',
 'classic':'Classic "Maximum Mayhem" Modules',
 'extras':'Bonus Material (Character Sheets, Maps, Posters, Recipes)',
}
buckets={k:[] for k in order}
for x in man: buckets[x['cat']].append(x)
for k in buckets: buckets[k].sort(key=lambda x:x['best'].lower() or x['filename'].lower())

total=sum(x['size'] or 0 for x in man)
lines=[]
w=lines.append
w("# Dark Wizard Games — Download Catalog\n")
w("This folder contains the complete set of PDF/adventure files shared by "
  "**Mark Taormino** (Dark Wizard Games, the *Maximum Mayhem Dungeons* line) "
  "through Kickstarter backer messages. These are old-school fantasy tabletop "
  "RPG adventure modules and supplements.\n")
w("## What's here\n")
w(f"- **{len(man)} unique files**, **{human(total)}** total")
w("- Sourced from a Kickstarter message-thread dump (see `inputs/`) and deduplicated to the latest version of each file")
w("- `manifest.json` — machine-readable metadata (URL, size, last-modified, source date) for every file")
w("- Files are organized by origin: `darkwizardgames/` (main downloads) and `dropbox/` (bonus files)\n")
w("### About the editions")
w("Most adventures ship in two versions — pick the one matching your game:\n")
w("- **1E** = compatible with 1st-Edition / OSR (old-school) rules")
w("- **5E** = compatible with 5th-Edition D&D")
w("- **1E & 5E** = a single file containing both rules sets (Mark's newer releases bundle them together)\n")
w("> Note: where a module was updated over time, the newest version is included here. "
  "The dates below are the creator's own \"Last Updated\" stamps from the source messages.\n")
w("---\n")

for k in order:
    items=buckets[k]
    if not items: continue
    w(f"## {titles[k]}\n")
    w("| File | Description | Size |")
    w("|------|-------------|------|")
    for x in items:
        desc=(x['best'] or '').replace('|','\\|')
        w(f"| `{x['filename']}` | {desc} | {x['h']} |")
    w("")

w("---\n")
w("## Regenerating / updating\n")
w("When new files are posted, append them to the input dump in `inputs/` and re-run:\n")
w("```bash\npython3 urldl.py inputs/kickstarter_url_list_Mark-Taormino-Dark-Wizard-Games.txt --download\n```\n")
w("The downloader is idempotent — it skips files already present at the correct "
  "size and only fetches what's new or changed. Regenerate this README with "
  "`python3 gen_readme.py`.\n")

open('downloads/README.md','w').write("\n".join(lines))
print("wrote downloads/README.md")
for k in order: print(f"  {k}: {len(buckets[k])}")
