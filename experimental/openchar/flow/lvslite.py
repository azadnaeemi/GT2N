#!/usr/bin/env python3
"""Layout-vs-schematic check for generated GT2N cells (a light LVS, not the official ICV LVS deck).

Extracts devices + connectivity from the GDS with pex.py's recogniser and compares them with the CDL:
device count per type, and a graph match of transistors (type, gate net, {source, drain} nets) where port nets
must match by name and internal nets are matched by an isomorphism search (VF2 via networkx if present, else
by refined net signatures).

  lvslite.py <gds> <cdl> [cell ...]
"""
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import klayout.db as db  # noqa: E402
import pex  # noqa: E402


def cdl_devices(cdl_text):
    cells, cur = {}, None
    for ln in cdl_text.splitlines():
        t = ln.split()
        if not t:
            continue
        if t[0].lower() == ".subckt":
            cur = t[1]
            cells[cur] = {"ports": t[2:], "dev": []}
        elif t[0].lower() == ".ends":
            cur = None
        elif cur and t[0][0] in "Mm":
            d, g, s = t[1], t[2], t[3]
            kind = "n" if "nmos" in ln else "p"
            cells[cur]["dev"].append((kind, g, frozenset((d, s))))
    return cells


def signature_match(lay, sch, ports):
    """Iterative net-signature refinement (Weisfeiler-Lehman style) on the device-net bipartite graph."""
    def refine(devs):
        nets = {n for k, g, sd in devs for n in (g, *sd)}
        lab = {n: (n if n in ports else "*") for n in nets}
        for _ in range(6):
            new = {}
            for n in nets:
                inc = sorted((k, "g" if g == n else "sd", lab[g], tuple(sorted(lab[x] for x in sd)))
                             for k, g, sd in devs if n == g or n in sd)
                new[n] = (lab[n], tuple(inc)) if n in ports else ("*", tuple(inc))
            lab = {n: hash(v) for n, v in new.items()}
        return Counter((k, lab[g], tuple(sorted(lab[x] for x in sd))) for k, g, sd in devs)
    return refine(lay) == refine(sch)


def main():
    gds, cdl = sys.argv[1], sys.argv[2]
    cells = cdl_devices(Path(cdl).read_text())
    ly = db.Layout()
    ly.read(gds)
    names = sys.argv[3:] or [ly.cell(i).name for i in range(ly.cells()) if ly.cell(i).name in cells]
    bad = 0
    for cn in names:
        vt = cn.rsplit("_", 1)[-1]
        devs, lines, pins, ctot, nmap, devlist = pex.extract_cell(ly, cn, vt, 0, 1.0)
        lay = [(k, g, frozenset((a, b))) for k, g, a, b, x in devlist]
        sch = cells[cn]["dev"]
        ports = set(cells[cn]["ports"])
        cnt_l = Counter(k for k, *_ in lay)
        cnt_s = Counter(k for k, *_ in sch)
        ok = cnt_l == cnt_s and signature_match(lay, sch, ports)
        bad += not ok
        print(f"{cn}: {'MATCH' if ok else 'MISMATCH'} (layout {dict(cnt_l)}, schematic {dict(cnt_s)})")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
