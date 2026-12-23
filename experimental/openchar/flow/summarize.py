#!/usr/bin/env python3
"""Compact step-1 error table: one row per cell, mean |error| per quantity, for one or more configs.

  summarize.py <shipped.lib> name=results.json [name=results.json ...] > table.md
All columns are mean absolute errors except leakage (signed). Delay = cell_rise+cell_fall, transition = rise+fall transition (over all table points of
vector 0); pin cap = mean |%| over input pins; leakage = signed %; energy = mean |%| of total switching
energy of one full output cycle (rise + fall internal energy + C V^2); setup/hold = mean |ps|.
"""
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).parent


def rows(lib, res):
    out = subprocess.run([sys.executable, str(HERE / "compare.py"), lib, res], capture_output=True, text=True).stdout
    d = defaultdict(dict)
    for ln in out.splitlines()[2:]:
        p = [x.strip() for x in ln.strip("|").split("|")]
        cell, q, n, mean, mae = p[0], p[1], int(p[2]), p[3], p[4]
        num = lambda s: float(s.split()[0])
        d[cell][q] = (n, num(mean), num(mae))
    return d


def agg(r, qs, signed=False):
    tot = sum(r[q][0] for q in qs if q in r)
    if not tot:
        return "-"
    k = 1 if signed else 2
    v = sum(r[q][k] * r[q][0] for q in qs if q in r) / tot
    return f"{v:+.1f}" if signed else f"{v:.1f}"


def main():
    lib = sys.argv[1]
    cfgs = [a.rsplit("=", 1) for a in sys.argv[2:]]
    data = {n: rows(lib, f) for n, f in cfgs}
    cells = sorted({c for d in data.values() for c in d},
                   key=lambda c: (c.split("_")[2], int(re.search(r"_x(\d+)_", c).group(1)) if re.search(r"_x(\d+)_", c) else 0))
    cols = [("delay %", ["cell_rise", "cell_fall"], False), ("transition %", ["rise_transition", "fall_transition"], False),
            ("pin cap %", ["pin_cap"], False), ("leakage %", ["leakage"], True),
            ("cycle energy %", ["cycle_energy"], False),
            ("setup ps", ["setup_ps"], False), ("hold ps", ["hold_ps"], False)]
    for n, _ in cfgs:
        print(f"\n**{n}**\n")
        print("| cell | " + " | ".join(c[0] for c in cols) + " |")
        print("|---" * (len(cols) + 1) + "|")
        for c in cells:
            r = data[n].get(c)
            if not r:
                continue
            short = re.sub(r"_w\d+_[a-z]+$", "", c.replace("gt2_6t_", ""))
            print(f"| {short} | " + " | ".join(agg(r, qs, sg) for _, qs, sg in cols) + " |")


if __name__ == "__main__":
    main()
