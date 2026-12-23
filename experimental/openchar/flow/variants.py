#!/usr/bin/env python3
"""Derive W13/W31 x LVT/SVT/HVT views of the generated cells from the W31 LVT generation.

The generated geometry does not depend on the Vt flavour (GT2N marks Vt per library, the ORFS gt2n platform adds
implant layers itself) or on the sheet width except for the ACT rows (W31 52-114 / 174-236, W13 70-96 / 192-218,
mirrored in the upper row of double-height cells), so each variant is the W31 LVT layout with renamed cells and,
for W13, the ACT rows redrawn. CDL: model names and W follow the variant. LEF: renamed macros, same geometry.

  variants.py <src dir with cells.json, *.gds, all.cdl, from W31 LVT> <out dir>
"""
import json
import re
import sys
from pathlib import Path

import klayout.db as db

ACT = {"w31": ((52, 114), (174, 236)), "w13": ((70, 96), (192, 218))}


def main():
    src, out = Path(sys.argv[1]), Path(sys.argv[2])
    meta = json.loads((src / "cells.json").read_text())
    cdl_src = (src / "all.cdl").read_text()
    for w in ("w31", "w13"):
        for vt in ("lvt", "svt", "hvt"):
            d = out / f"{w}_{vt}"
            d.mkdir(parents=True, exist_ok=True)
            vm = {}
            for name, m in meta.items():
                base = name[: -len("_w31_lvt")]
                nn = f"{base}_{w}_{vt}"
                ly = db.Layout()
                ly.read(str(src / f"{name}.gds"))
                c = ly.top_cell()
                c.name = nn
                if w != "w31":
                    li = ly.layer(2, 0)
                    c.shapes(li).clear()
                    W = c.bbox().right if False else int(m["W"])
                    (n0, n1), (p0, p1) = ACT[w]
                    for a, b in ((n0, n1), (p0, p1)):
                        c.shapes(li).insert(db.Box(0, a, W, b))
                        if m["rows"] == 2:
                            c.shapes(li).insert(db.Box(0, 576 - b, W, 576 - a))
                ly.write(str(d / f"{nn}.gds"))
                mm = dict(m)
                mm["name"] = nn
                vm[nn] = mm
            cdl = cdl_src.replace("_w31_lvt", f"_{w}_{vt}").replace("nmos_lvt", f"nmos_{vt}") \
                .replace("pmos_lvt", f"pmos_{vt}").replace("W=0.031u", f"W={0.031 if w == 'w31' else 0.013}u")
            hdr = (f"* Generated cells for the GT2N 2 nm template ({w} {vt}). "
                   f"Layouts unverified against the official ICV deck.\n")
            (d / f"gt2_6tg_cells_{w}_{vt}.cdl").write_text(hdr + cdl)
            (d / "cells.json").write_text(json.dumps(vm, indent=1))
            lefs = []
            nm = lambda v: f"{v * 0.0005:.4f}".rstrip("0").rstrip(".")
            for nn, m in vm.items():
                L = [f"MACRO {nn}", "  CLASS CORE ;", "  ORIGIN 0 0 ;", "  SYMMETRY X Y ;", "  SITE gt2_6t ;",
                     f"  FOREIGN {nn} 0 0 ;", f"  SIZE {nm(m['W'])} BY {nm(m['HH'])} ;"]
                for p in m["inputs"] + m["outputs"]:
                    L += [f"  PIN {p}", f"    DIRECTION {'INPUT' if p in m['inputs'] else 'OUTPUT'} ;",
                          "    USE SIGNAL ;", "    PORT", "      LAYER M1 ;"]
                    L += [f"        RECT {nm(r[0])} {nm(r[1])} {nm(r[2])} {nm(r[3])} ;" for r in m["pins"][p]]
                    L += ["    END", f"  END {p}"]
                L += ["  PIN vdd", "    DIRECTION INOUT ;", "    USE POWER ;", "    PORT", "      LAYER BPR ;",
                      f"        RECT 0 0.128 {nm(m['W'])} 0.16 ;", "    END", "  END vdd",
                      "  PIN vss", "    DIRECTION INOUT ;", "    USE GROUND ;", "    PORT", "      LAYER BPR ;",
                      f"        RECT 0 -0.016 {nm(m['W'])} 0.016 ;"]
                if m["rows"] == 2:
                    L.append(f"        RECT 0 0.272 {nm(m['W'])} 0.304 ;")
                L += ["    END", "  END vss", f"END {nn}\n"]
                lefs.append("\n".join(L))
            (d / f"gt2_6tg_cells_{w}_{vt}.lef").write_text(
                "# " + hdr[2:] + 'VERSION 5.8 ;\nBUSBITCHARS "[]" ;\nDIVIDERCHAR "/" ;\n\n' + "\n".join(lefs)
                + "END LIBRARY\n")
            print(w, vt, len(vm), "cells")


if __name__ == "__main__":
    main()
