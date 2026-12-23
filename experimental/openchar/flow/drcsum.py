#!/usr/bin/env python3
"""Run the transcribed GT2N deck on cells of a GDS; print violation counts per rule per cell."""
import subprocess, sys, re, os, tempfile
from collections import Counter
import klayout.db as db
deck, gds = sys.argv[1], sys.argv[2]
cells = sys.argv[3:]
ly = db.Layout(); ly.read(gds)
if not cells:
    cells = [ly.cell(i).name for i in range(ly.cells()) if ly.cell(i).is_top()]
tot = Counter()
for c in cells:
    rep = tempfile.mktemp(suffix=".lyrdb")
    subprocess.run(["klayout", "-b", "-r", deck, "-rd", f"input={gds}", "-rd", f"report={rep}", "-rd", f"topcell={c}"],
                   capture_output=True, text=True)
    txt = open(rep).read() if os.path.exists(rep) else ""
    cnt = Counter(re.findall(r"<category>'?([A-Z0-9_./a]+)'?</category>", txt))
    os.path.exists(rep) and os.unlink(rep)
    tot.update({k: 1 for k in cnt})
    print(f"{c}: " + (", ".join(f"{k}={v}" for k, v in sorted(cnt.items())) or "clean"))
print("cells with each rule violated:", dict(tot))
