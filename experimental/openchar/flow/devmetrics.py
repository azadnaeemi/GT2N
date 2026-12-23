#!/usr/bin/env python3
"""IRDS-style device metrics for GT2N devices (MEASURED in ngspice, BSIM-CMG 111.2.1).

For each W x Vt x polarity and a given effective NFIN: Id-Vg at |Vds| = VDD, then
  Weff      = NFIN * 2 * (HFIN + TFIN)           (GAA perimeter, the IRDS convention)
  Ioff      = |Id(Vgs=0)| / Weff
  Ion       = |Id(Vgs=VDD)| / Weff
  SS        = min subthreshold slope (mV/dec)
  Ion@Ioff  = |Id| at Vgs = Vg0 + VDD, with Vg0 the gate voltage where |Id|/Weff = IOFF_TARGET
              (IRDS MM-9 normalises Ion to a fixed Ioff: 10 nA/um HP, 100 pA/um HD)
  usage: devmetrics.py --models-dir sp --vdd 0.65 --nfin 2 [--w w31 w13] [--vt lvt svt hvt] --out f.json
"""
import argparse
import json
import math
import os
import re
import subprocess
import tempfile

GEOM = {"w31": (31e-9, 5e-9), "w13": (13e-9, 5e-9)}


def sweep(models, model, vdd, nfin, pol, osdi, temp=25.0):
    s = 1 if pol == "n" else -1
    net = f"""* idvg
.control
pre_osdi {osdi}
.endc
.include {models}
.temp {temp}
.option tnom=25 reltol=1e-5 abstol=1e-16
vd d 0 {s * vdd}
vg g 0 0
n1 d g 0 0 {model} l=14n nfin={nfin}
.control
dc vg {-s * 0.3} {s * (vdd + 0.35)} {s * 0.005}
wrdata /tmp/idvg_{os.getpid()}.txt i(vd)
.endc
.end
"""
    with tempfile.NamedTemporaryFile("w", suffix=".sp", delete=False) as f:
        f.write(net)
        fn = f.name
    subprocess.run(["ngspice", "-b", fn], capture_output=True, text=True)
    os.unlink(fn)
    vg, idd = [], []
    for ln in open(f"/tmp/idvg_{os.getpid()}.txt"):
        t = ln.split()
        if len(t) >= 2:
            vg.append(float(t[0]) * s)
            idd.append(abs(float(t[1])))
    return vg, idd


def interp_vg(vg, idd, target):
    for i in range(1, len(vg)):
        if idd[i - 1] <= target <= idd[i]:
            a, b = math.log10(idd[i - 1]), math.log10(idd[i])
            return vg[i - 1] + (math.log10(target) - a) / (b - a) * (vg[i] - vg[i - 1])
    return None


def at(vg, idd, v):
    for i in range(1, len(vg)):
        if vg[i - 1] <= v <= vg[i]:
            return idd[i - 1] + (idd[i] - idd[i - 1]) * (v - vg[i - 1]) / (vg[i] - vg[i - 1])
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--models-dir", default="sp")
    ap.add_argument("--osdi", default=os.environ.get("BSIMCMG_OSDI", "bsimcmg.osdi"))
    ap.add_argument("--vdd", type=float, default=0.65)
    ap.add_argument("--nfin", type=float, default=3)
    ap.add_argument("--w", nargs="+", default=["w31", "w13"])
    ap.add_argument("--vt", nargs="+", default=["lvt", "svt", "hvt"])
    ap.add_argument("--tag", default="")
    ap.add_argument("--temp", type=float, default=25.0)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    rows = []
    for w in a.w:
        h, t = GEOM[w]
        weff_um = a.nfin * 2 * (h + t) * 1e6
        for vt in a.vt:
            models = os.path.join(a.models_dir, f"models_{w}_{vt}{a.tag}.inc")
            for pol in ("n", "p"):
                vg, idd = sweep(models, f"{'nmos' if pol == 'n' else 'pmos'}_{vt}", a.vdd, a.nfin, pol, a.osdi, a.temp)
                ioff = at(vg, idd, 0.0) / weff_um
                ion = at(vg, idd, a.vdd) / weff_um
                ss = min((vg[i + 4] - vg[i]) / (math.log10(idd[i + 4]) - math.log10(idd[i])) * 1000
                         for i in range(len(vg) - 4) if 1e-12 < idd[i] < idd[i + 4] < 1e-7 * weff_um)
                r = {"w": w, "vt": vt, "pol": pol, "nfin": a.nfin, "vdd": a.vdd, "weff_um": weff_um,
                     "ion_ua_um": ion * 1e6, "ioff_na_um": ioff * 1e9, "ss_mv_dec": ss}
                for tgt, lab in ((10e-9, "hp10n"), (100e-12, "hd100p")):
                    v0 = interp_vg(vg, idd, tgt * weff_um)
                    r[f"ion_at_{lab}_ua_um"] = (at(vg, idd, v0 + a.vdd) / weff_um * 1e6) if v0 is not None and at(vg, idd, v0 + a.vdd) else None
                    r[f"vg_at_{lab}_mv"] = v0 * 1000 if v0 is not None else None
                r["ion_per_sheet_ua"] = ion * weff_um / a.nfin * 1e6
                rows.append(r)
                print(json.dumps({k: (round(v, 3) if isinstance(v, float) else v) for k, v in r.items()}))
    json.dump(rows, open(a.out, "w"), indent=1)


if __name__ == "__main__":
    main()
