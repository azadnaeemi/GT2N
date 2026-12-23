#!/usr/bin/env python3
"""Convert GT2N model cards and CDL into ngspice (OSDI BSIM-CMG) netlists.

Open characterisation flow for the GT2N predictive 2 nm PDK (contributed tooling).

  mkspice.py <GT2N dir> <out dir> [w31|w13 ...] [lvt svt hvt ...] [--cards <dir> <tag>]

Model cards (device/tt/gt2_<w>_<vt>_tt.sp) are HSPICE level 72 (BSIM-CMG 111). ngspice
loads BSIM-CMG 111.2.1 compiled by OpenVAF, so:
  - .LIB/.ENDL wrappers, level= and VERSION= are dropped (the OSDI model has no such params);
  - quoted HSPICE expressions ("10**4.4", "2+10**-0.24") are evaluated to numbers;
  - models are renamed nmos_<vt> / pmos_<vt> (the names the CDL uses).
CDL (cdl/with4nodes/*.cdl, the 4-terminal variant): MOS lines become OSDI instances
(N prefix), W= is dropped (the sheet width is HFIN in the card), L and M are kept.
"""
import re
import sys
from pathlib import Path


def eval_expr(s):
    s = s.strip().strip('"').strip("'")
    if not re.fullmatch(r"[0-9eE.+\-*/() ]+", s):
        raise ValueError(f"unexpected expression {s!r}")
    return float(eval(s, {"__builtins__": {}}))


def convert_card(text, vt):
    out = []
    blocks = re.findall(r"\.LIB\s+(\w+)(.*?)\.ENDL", text, flags=re.S | re.I)
    for libname, body in blocks:
        m = re.search(r"\.MODEL\s+(\w+)\s+(NMOS|PMOS)\s*(.*)", body, flags=re.I)
        kind = m.group(2).lower()
        params = {}
        # first line may carry l=...
        lines = [m.group(3)] + body[m.end():].splitlines()
        for ln in lines:
            ln = ln.strip()
            if not ln or ln.startswith("*"):
                continue
            ln = ln.lstrip("+").strip()
            for k, v in re.findall(r"(\w+)\s*=\s*(\"[^\"]*\"|'[^']*'|\S+)", ln):
                params[k.lower()] = v
        for drop in ("level", "version"):
            params.pop(drop, None)
        # HSPICE DEVTYPE (1 n / 0 p) -> BSIM-CMG 111.2.1 VA TYPE (1 n / -1 p)
        if "devtype" in params:
            params["type"] = "1" if float(params.pop("devtype")) == 1 else "-1"
        # Not parameters of the 111.2.1 VA (ngspice would ignore them with a warning):
        # capmod, coremod (0 = default), fech (1), prwg (0, no S/D resistance: rdsmod=0, rdsw=0)
        for drop in ("capmod", "coremod", "fech", "prwg"):
            params.pop(drop, None)
        name = f"{'nmos' if kind == 'nmos' else 'pmos'}_{vt}"
        parts = [f".model {name} bsimcmg_va"]
        for k, v in params.items():
            try:
                val = float(v)
            except ValueError:
                val = eval_expr(v)
            parts.append(f"+ {k}={val:.10g}")
        out.append("\n".join(parts))
    return "\n\n".join(out) + "\n"


def convert_cdl(text):
    out = []
    for ln in text.splitlines():
        s = ln.strip()
        if s.startswith("*") and not s.startswith("*.PININFO"):
            continue
        if s.startswith("*.PININFO"):
            continue
        if re.match(r"^M\w+\s", s, flags=re.I):
            toks = s.split()
            name, d, g, src, b, model = toks[:6]
            kv = dict(t.split("=", 1) for t in toks[6:])
            kv = {k.upper(): v for k, v in kv.items()}
            inst = f"N{name[1:] if name[0] in 'Mm' else name} {d} {g} {src} {b} {model}"
            if "L" in kv:
                inst += f" l={kv['L']}"
            if "NFIN" in kv:
                inst += f" nfin={kv['NFIN']}"
            if kv.get("M", "1") != "1":
                inst += f" m={kv['M']}"
            out.append(inst)
        else:
            out.append(ln)
    return "\n".join(out) + "\n"


def main():
    pdk = Path(sys.argv[1])
    dst = Path(sys.argv[2])
    dst.mkdir(parents=True, exist_ok=True)
    args = sys.argv[3:]
    cards = pdk / "device" / "tt"
    tag = ""
    if "--cards" in args:   # e.g. the April 2026 cards the shipped June libs were built from
        i = args.index("--cards")
        cards = Path(args[i + 1])
        tag = "_" + args[i + 2]
        del args[i:i + 3]
    widths = [a for a in args if a.startswith("w")] or ["w31"]
    vts = [a for a in args if not a.startswith("w")] or ["lvt", "svt", "hvt"]
    hdr = "* Converted from the GT2N model cards (BSD-3) for ngspice/OSDI.\n"
    for w in widths:
        for vt in vts:
            card = (cards / f"gt2_{w}_{vt}_tt.sp").read_text()
            (dst / f"models_{w}_{vt}{tag}.inc").write_text(hdr + convert_card(card, vt))
            cdl = (pdk / "cdl" / "with4nodes" / f"gt2_6t_{w}_{vt}.cdl").read_text()
            (dst / f"cells_{w}_{vt}.sp").write_text(hdr + convert_cdl(cdl))
            print("wrote", w, vt)


if __name__ == "__main__":
    main()
