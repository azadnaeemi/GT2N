#!/usr/bin/env python3
"""Write an open-flow-characterised Liberty from gt2char.py results, using a shipped GT2N lib as template.

  mklib.py <template.lib> <out.lib> <libname> <vdd> results.json [...] [--note "text"] [--temp C] [--no-phys]

Only measured content is written. For every cell in the results:
  * timing/power tables of combinational arcs and CLK->Q, setup/hold constraint tables,
    pin capacitances (rise/fall/average) and cell_leakage_power are replaced by measured values;
  * groups the flow does not measure (CCSN/noise, recovery/removal and non-sequential checks,
    clear/preset arcs, min_pulse_width) are REMOVED rather than carried over from the 0.7 V
    shipped lib. Designs that tie SETN/RESETN high do not exercise the removed async checks.
Cells without results are dropped (the output never mixes shipped and measured cells).
The library header (units, thresholds, templates) is kept; voltages are set to <vdd>.
"""
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import liberty  # noqa: E402
import gt2char  # noqa: E402  (vector selection, shared with the characteriser)

DROP_GROUPS = {"ccsn_first_stage", "ccsn_last_stage", "receiver_capacitance", "output_current_rise",
               "output_current_fall", "noise_immunity_high", "noise_immunity_low", "leakage_power"}
DROP_TIMING = {"recovery_rising", "removal_rising", "non_seq_hold_rising", "non_seq_setup_rising",
               "clear", "preset"}


TEMPLATES = {}   # name -> (kind, var1, var2, n1, n2)


def axes(res, prefix):
    """Measured axis values for keys '<prefix><a>|<b>' or '<prefix><a>'."""
    a, b = set(), set()
    for k, v in res.items():
        if k.startswith(prefix) and "err" not in v:
            rest = k[len(prefix):].split("|")
            a.add(float(rest[0]))
            if len(rest) > 1:
                b.add(float(rest[1]))
    return sorted(a), sorted(b)


def retemplate(g, i1, i2):
    """Point table g at the measured axes; switch to a template of matching size."""
    old = g.args[0] if g.args else ""
    if old == "scalar":
        return
    base = old.rsplit("_", 1)[0]
    name = f"{base}_{len(i1)}x{len(i2)}" if i2 else f"{base}_{len(i1)}"
    TEMPLATES[name] = old
    g.args = [name]
    g.set_cattr("index_1", [", ".join(str(x) for x in i1)])
    if i2:
        g.set_cattr("index_2", [", ".join(str(x) for x in i2)])


def fill_table(g, fn, i1=None, i2=None):
    if i1 is not None:
        if not i1 or (g.cattr("index_2") is not None and not i2):
            return False
        i2 = i2 if g.cattr("index_2") is not None else []
        retemplate(g, i1, i2)
    else:
        i1, i2, _ = liberty.table(g)
    rows = []
    for a, s in enumerate(i1):
        row = []
        for b, c in enumerate(i2 or [None]):
            v = fn(s, c)
            if v is None:
                return False
            row.append(v)
        rows.append(row)
    if not i2:                      # one-axis table: one row of N values (Liberty; OpenSTA drops N rows of 1)
        rows = [[r[0] for r in rows]]
    liberty.set_values(g, rows)
    return True


def strip(g):
    g.items = [it for it in g.items if not (it[0] == "group" and it[1].name in DROP_GROUPS)]
    for it in g.items:
        if it[0] == "group":
            strip(it[1])


def main():
    argv = sys.argv[1:]
    no_phys = "--no-phys" in argv           # add-on libraries: only the measured cells, no physical-cell copies
    if no_phys:
        argv.remove("--no-phys")
    note = ""
    if "--note" in argv:
        i = argv.index("--note")
        note = argv[i + 1]
        del argv[i:i + 2]
    temp = 25.0
    if "--temp" in argv:
        i = argv.index("--temp")
        temp = float(argv[i + 1])
        del argv[i:i + 2]
    tmpl, out, libname, vdd = argv[0], argv[1], argv[2], float(argv[3])
    m = re.search(r"_(tt|ss|ff)_(\w+)$", libname)
    opc = m.group(2) if m else libname.rsplit("_", 1)[-1]     # e.g. 0p7v125c / 0p7vn40c
    res = {}
    for f in argv[4:]:
        res.update(json.loads(Path(f).read_text())["res"])
    lib = liberty.parse(Path(tmpl).read_text())
    lib.args = [libname]
    lib.set_attr("nom_voltage", f"{vdd:g}")
    lib.set_cattr("voltage_map", ["vdd", f"{vdd:g}"])
    lib.set_attr("nom_temperature", f"{temp:g}")
    for g in lib.groups("operating_conditions"):
        g.args = [opc]
        g.set_attr("voltage", f"{vdd:g}")
        g.set_attr("temperature", f"{temp:g}")
    lib.set_attr("default_operating_conditions", opc)
    for g in lib.groups("input_voltage") + lib.groups("output_voltage"):
        for k in ("vih", "vimax", "voh", "vomax"):
            if g.attr(k) is not None:
                g.set_attr(k, f"{vdd:g}")
    have = {k.split("|")[0] for k in res}
    keep = []
    PHYS = ("filler", "tapfspdn", "tapbspdn", "decapcc", "tiehigh", "tielow")
    for it in lib.items:
        if it[0] == "group" and it[1].name == "cell":
            cg = it[1]
            if cg.arg not in have:
                if not no_phys and any(f"_{p}_" in cg.arg for p in PHYS):   # physical/tie cell: copy (no arcs)
                    keep.append(it)
                continue
            ok = fill_cell(cg, res, vdd)
            if not ok:
                print("incomplete, dropped:", cg.arg)
                continue
            strip(cg)
        keep.append(it)
    # add the templates the resized tables now name
    tmpl_groups = {g.arg: g for g in lib.groups("lu_table_template") + lib.groups("power_lut_template")}
    first_cell = next(i for i, it in enumerate(keep) if it[0] == "group" and it[1].name == "cell")
    for name, old in sorted(TEMPLATES.items()):
        if name in tmpl_groups or old not in tmpl_groups:
            continue
        og = tmpl_groups[old]
        ng = liberty.Group(og.name, [name])
        for it in og.items:
            if it[0] == "attr":
                ng.items.append(it)
        n = name.rsplit("_", 1)[1].split("x")
        ng.set_cattr("index_1", [", ".join(str(i + 1) for i in range(int(n[0])))])
        if len(n) > 1:
            ng.set_cattr("index_2", [", ".join(str(i + 1) for i in range(int(n[1])))])
        keep.insert(first_cell, ("group", ng))
    lib.items = keep
    hdr = (f"/* {libname}: open-flow-characterised (MEASURED: ngspice + BSIM-CMG 111.2.1 via OpenVAF) at "
           f"tt {vdd:g} V 25 C on GT2N cells. Not an original GT2N release. Cell netlists, layouts and model\n"
           f"   cards: GT2N (Georgia Tech, BSD-3, see LICENSE). Structure and table indices follow the GT2N tt 0.7 V lib.\n"
           + (f"   {note}\n" if note else "") + "*/\n")
    Path(out).write_text(hdr + liberty.write(lib) + "\n")


def fill_cell(cg, res, vdd):
    cn = cg.arg
    leak = [v["leak_uw"] for k, v in res.items() if (k.startswith(cn + "|") and k.split("|")[1] == "leak") and "err" not in v]
    if not leak:
        return False
    cg.set_attr("cell_leakage_power", liberty.fmt(sum(leak) / len(leak)))
    gated = cg.group("latch") is not None or cg.attr("clock_gating_integrated_cell") is not None
    seq = cg.group("ff") is not None or gated
    outs = [p.arg for p in cg.groups("pin") if p.attr("direction") == "output"]
    ins_all = [p.arg for p in cg.groups("pin") if p.attr("direction") not in ("output", "internal")]
    rising = {tm.attr("related_pin") for p in cg.groups("pin") for tm in p.groups("timing")
              if tm.attr("timing_type") == "rising_edge"}
    for pg in cg.groups("pin"):
        pin = pg.arg
        if pg.attr("direction") == "internal":
            continue
        if pg.attr("direction") != "output":
            if seq:
                cs = sorted((k for k in res if k.startswith(f"{cn}|cap|{pin}|") and "err" not in res[k]),
                            key=lambda k: float(k.split("|")[-1]))
                v = res[cs[len(cs) // 2]] if cs else None
            else:
                cands = sorted((k for k in res if k.startswith(f"{cn}|arc|") and k.split("|")[2].split("/")[-1] == pin
                                and k.split("|")[3] == "0" and "err" not in res[k]))
                v = res[cands[len(cands) // 2]] if cands else None
            if not v or "err" in v:
                return False
            pg.set_attr("capacitance", liberty.fmt((v["cap_rise"] + v["cap_fall"]) / 2))
            pg.set_attr("rise_capacitance", liberty.fmt(v["cap_rise"]))
            pg.set_attr("fall_capacitance", liberty.fmt(v["cap_fall"]))
            pg.items = [it for it in pg.items if not (it[0] == "attr" and it[1].startswith("min_pulse_width"))]
            for ip in pg.groups("internal_power"):
                for q in ("rise_power", "fall_power"):
                    g = ip.group(q)
                    if g is None or g.cattr("index_1") is None:
                        continue
                    kind = "cap" if seq else "hidden"
                    a1, _ = axes(res, f"{cn}|{kind}|{pin}|")
                    ip_ok = len(a1) > 1 and fill_table(
                        g, lambda s, c, kind=kind: res.get(f"{cn}|{kind}|{pin}|{s}", {}).get(q), a1, [])
                    if not ip_ok:
                        pg.items = [it for it in pg.items if not (it[0] == "group" and it[1] is ip)]
                        break
            new = []
            for it in pg.items:
                if it[0] == "group" and it[1].name == "timing":
                    tm = it[1]
                    tt = tm.attr("timing_type")
                    if tt in DROP_TIMING:
                        continue
                    if tt and (tt.startswith("setup") or tt.startswith("hold")):
                        for kind in ("rise_constraint", "fall_constraint"):
                            a1, a2 = axes(res, f"{cn}|{tt}|{kind}|")
                            if not fill_table(tm.group(kind), lambda s, c, kind=kind, tt=tt:
                                              res.get(f"{cn}|{tt}|{kind}|{s}|{c}", {}).get("value"), a1, a2):
                                return False
                new.append(it)
            pg.items = new
        else:
            new = []
            for it in pg.items:
                if it[0] == "group" and it[1].name == "timing":
                    tm = it[1]
                    tt = tm.attr("timing_type") or "combinational"
                    if tt in DROP_TIMING:
                        continue
                    rel = tm.attr("related_pin")
                    vi = 0
                    if tt != "rising_edge" and not seq:
                        vi = gt2char.vector_for_sense(gt2char.logic_fn(pg.attr("function"), ins_all), ins_all, rel,
                                                     tm.attr("timing_sense"))
                    akey = gt2char.arc_rel(outs, pin, rel)
                    for q in ("cell_rise", "cell_fall", "rise_transition", "fall_transition"):
                        g = tm.group(q)
                        if g is None:
                            continue
                        pre = f"{cn}|clk2q|" if tt == "rising_edge" else f"{cn}|arc|{akey}|{vi}|"
                        a1, a2 = axes(res, pre)
                        if not fill_table(g, lambda s, c, q=q, pre=pre: res.get(f"{pre}{s}|{c}", {}).get(q), a1, a2):
                            return False
                elif it[0] == "group" and it[1].name == "internal_power":
                    ip = it[1]
                    rel = ip.attr("related_pin")
                    if cg.group("ff") is not None and rel != "CLK":
                        continue
                    for q in ("rise_power", "fall_power"):
                        g = ip.group(q)
                        if g is None or g.cattr("index_2") is None:
                            continue
                        pre = f"{cn}|clk2q|" if rel in rising else f"{cn}|arc|{gt2char.arc_rel(outs, pin, rel)}|0|"
                        a1, a2 = axes(res, pre)
                        if not fill_table(g, lambda s, c, q=q, pre=pre: res.get(f"{pre}{s}|{c}", {}).get(q), a1, a2):
                            return False
                new.append(it)
            pg.items = new
            for k in ("max_capacitance",):
                pass
    return True


if __name__ == "__main__":
    main()
