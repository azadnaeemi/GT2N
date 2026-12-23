#!/usr/bin/env python3
"""Multi-voltage driver: open-flow-characterised GT2N libraries at several supply voltages.

  multivolt.py --widths w31,w13 --vts lvt,svt,hvt --volts 0.7,0.5,0.6,0.8,0.9 [--nfin 2] [--cells-file f] [--jobs N]

Per (width, Vt): first-order ITF RC extraction of every cell from the GT2N GDS (pex.py, effective NFIN).
Per voltage: slew scale k(V) = 30-70 % output transition of inv_x1 driving 5.9 fF from a 28.57 ps (x k) input,
relative to 0.7 V, iterated once (self-consistent); then gt2char.py on all cells with
5x5 slew/load tables (template indices 0,2,4,6,7 x 0,1,2,4,7; slews x k) and 3x3 setup/hold (indices 0,4,7, x k).
Results: results/<w>_<vt>_nf<N>_<v>.json; k values in results/scales.json.
"""
import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import gt2char  # noqa: E402

HOME = Path.home()
PDK = Path(os.environ.get("GT2N_PDK", "GT2N"))
OSDI = os.environ.get("BSIMCMG_OSDI", "bsimcmg.osdi")
PICK_S, PICK_L, CONS = "0,2,4,6,7", "0,1,2,4,7", "0,4,7"


def tag(v):
    return f"{v:g}".replace(".", "p")


def run(cmd, log):
    with open(log, "w") as f:
        r = subprocess.run(cmd, stdout=f, stderr=subprocess.STDOUT)
    if r.returncode:
        raise SystemExit(f"failed: {' '.join(cmd)} (see {log})")


def slew_scale(models, cells, w, vt, vdd):
    gt2char.ENV.update({"osdi": OSDI, "models": os.path.abspath(models), "cells": os.path.abspath(cells),
                       "extra": [], "temp": 25, "reltol": 1e-4})
    cn = f"gt2_6t_inv_x1_{w}_{vt}"
    ports = gt2char.subckt_ports(cells, cn)

    def tr(v, s):
        r = gt2char.comb_point((cn, ports, ["A"], "Y", "A", {}, False, s, 0.005889, v, 12e3 * 4))
        return (r["rise_transition"] + r["fall_transition"]) / 2

    ref = tr(0.7, 28.57)
    k = 1.0
    for _ in range(2):
        k = tr(vdd, 28.57 * k) / ref
    return k


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--widths", default="w31,w13")
    ap.add_argument("--vts", default="lvt,svt,hvt")
    ap.add_argument("--volts", default="0.7,0.5,0.6,0.8,0.9")
    ap.add_argument("--nfin", type=float, default=2.0,
                    help="effective nanosheets per device (calibration: W31 2, W13 2.23; the cards say 3)")
    ap.add_argument("--model-tag", default="", help="model file suffix (sp/models_<w>_<vt><tag>.inc), for an alternative set of cards")
    ap.add_argument("--cells-file", default=str(HOME / "char" / "step2_cells.txt"))
    ap.add_argument("--jobs", type=int, default=os.cpu_count())
    a = ap.parse_args()
    os.chdir(HOME / "char")
    Path("results").mkdir(exist_ok=True)
    scales_f = Path("results/scales.json")
    scales = json.loads(scales_f.read_text()) if scales_f.exists() else {}
    base = [c.strip() for c in Path(a.cells_file).read_text().split() if c.strip()]
    for w in a.widths.split(","):
        for vt in a.vts.split(","):
            cells = [f"{c}_{w}_{vt}" for c in base]
            gds = PDK / "gds" / f"gt2_6t_std_cells_{w}_{vt}.gds"
            nf = f"{a.nfin:g}"
            pex = f"sp/pex_{w}_{vt}_nf{nf}.sp"
            if not Path(pex).exists():
                run([sys.executable, str(HERE / "pex.py"), str(gds), pex, vt, "--nfin", nf,
                     "--cdl", f"sp/cells_{w}_{vt}.sp", "--report", f"results/pex_{w}_{vt}_nf{nf}.txt"] + cells,
                    f"results/pex_{w}_{vt}_nf{nf}.log")
            models = f"sp/models_{w}_{vt}{a.model_tag}.inc"
            lib = PDK / "lib" / "tt" / f"gt2_6t_{w}_{vt}_tt_0p7v25c.lib"
            for v in [float(x) for x in a.volts.split(",")]:
                name = f"{w}_{vt}_nf{nf}{a.model_tag}_{tag(v)}"
                out = f"results/{name}.json"
                if Path(out).exists():
                    continue
                key = f"{w}_{vt}_nf{nf}{a.model_tag}_{v}"
                if key not in scales:
                    scales[key] = 1.0 if v == 0.7 else slew_scale(models, pex, w, vt, v)
                    scales_f.write_text(json.dumps(scales, indent=1))
                k = scales[key]
                print(f"{name}: slew scale {k:.4f}", flush=True)
                run([sys.executable, str(HERE / "gt2char.py"), "--lib", str(lib), "--models", models, "--cells", pex,
                     "--osdi", OSDI, "--vdd", str(v), "--jobs", str(a.jobs), "--pick-slew", PICK_S,
                     "--pick-load", PICK_L, "--cons-pick", CONS, "--slew-scale", f"{k:.5f}", "--out", out] + cells,
                    f"results/{name}.log")


if __name__ == "__main__":
    main()
