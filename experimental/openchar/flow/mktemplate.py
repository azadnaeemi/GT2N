#!/usr/bin/env python3
"""Liberty skeletons for the generated GT2N cells, appended to a copy of a shipped GT2N lib.

The skeleton is what gt2char.py reads as its template (arcs, senses, index points) and what mklib.py
fills with measured numbers. Values written here are zeros; nothing in a skeleton is a measurement.

  mktemplate.py <shipped.lib> <cells.json from cellgen> <out_template.lib>

Index points come from shipped cells of the same drive: x1 cells borrow gt2_6t_nand2_x1's slew/load
indices, x2 cells nand2_x2's, sequential cells the dffasync_x1 CLK->Q and constraint indices.
Combinational arcs: one timing group per (output, input); non-unate inputs get one group per sense,
as the GT2N libs list them. Flop: ff(IQ,IQN) next_state D clocked_on CLK. Latch: latch(IQ,IQN)
enable E data_in D, timing D->Q (combinational) and E->Q (rising_edge), setup/hold_falling vs E.
Clock gate: clock_gating_integrated_cell "latch_posedge", GCLK = CLK & latched E.
"""
import itertools
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import liberty  # noqa: E402
import gt2char  # noqa: E402


def tbl(name, tmpl, i1, i2=None):
    g = liberty.Group(name, [tmpl])
    g.set_cattr("index_1", [", ".join(str(x) for x in i1)])
    if i2 is not None:
        g.set_cattr("index_2", [", ".join(str(x) for x in i2)])
        g.set_cattr("values", [", ".join("0" for _ in i2) for _ in i1])
    else:
        g.set_cattr("values", [", ".join("0" for _ in i1)])
    return g


def pgpins(cell):
    for n, t in (("vdd", "primary_power"), ("vss", "primary_ground")):
        g = liberty.Group("pg_pin", [n])
        g.set_attr("pg_type", t)
        g.set_attr("voltage_name", n)
        cell.items.append(("group", g))


def sense(fn, ins, rel):
    vecs = gt2char.sensitising_vectors(fn, ins, rel)
    pos = {p for _, p in vecs}
    return ["positive_unate"] if pos == {True} else ["negative_unate"] if pos == {False} else \
        ["negative_unate", "positive_unate"]


def timing_group(rel, tt, ts, i1, i2):
    t = liberty.Group("timing", [])
    t.set_attr("related_pin", f'"{rel}"')
    if ts:
        t.set_attr("timing_sense", ts)
    t.set_attr("timing_type", tt)
    for q in ("cell_rise", "cell_fall", "rise_transition", "fall_transition"):
        t.items.append(("group", tbl(q, "tmg_ntin_oload_8x8", i1, i2)))
    return t


def power_group(rel, i1, i2):
    p = liberty.Group("internal_power", [])
    if rel:
        p.set_attr("related_pin", f'"{rel}"')
    for q in ("rise_power", "fall_power"):
        p.items.append(("group", tbl(q, "pwr_tin_oload_8x8" if i2 else "pwr_tin_8", i1, i2)))
    return p


def constraint_group(rel, tt, i1):
    t = liberty.Group("timing", [])
    t.set_attr("related_pin", f'"{rel}"')
    t.set_attr("timing_type", tt)
    for q in ("rise_constraint", "fall_constraint"):
        t.items.append(("group", tbl(q, "cnst_ctin_rtin_8x8", i1, i1)))
    return t


def in_pin(name, i1, hidden=True):
    p = liberty.Group("pin", [name])
    p.set_attr("capacitance", "0")
    p.set_attr("direction", "input")
    if hidden:
        p.items.append(("group", power_group(None, i1, None)))
    return p


def main():
    shipped, cj, out = sys.argv[1:4]
    lib = liberty.parse(Path(shipped).read_text())
    cells = json.loads(Path(cj).read_text())
    suf = re.search(r"(_w\d+_[a-z]+)$", lib.groups("cell")[0].arg).group(1)
    ref = lambda n: liberty.table(lib.group("cell", f"gt2_6t_{n}{suf}").group("pin", "Y").groups("timing")[0]
                                  .group("cell_rise"))
    s1, l1, _ = ref("nand2_x1")
    s2, l2, _ = ref("nand2_x2")
    dff = lib.group("cell", f"gt2_6t_dffasync_x1{suf}")
    dq = [t for t in dff.group("pin", "Q").groups("timing") if t.attr("timing_type") == "rising_edge"][0]
    ds, dl, _ = liberty.table(dq.group("cell_rise"))
    cs = liberty.table([t for t in dff.group("pin", "D").groups("timing")][0].group("rise_constraint"))[0]
    for name, m in cells.items():
        cell = liberty.Group("cell", [name])
        cell.set_attr("area", f"{m['area_um2']:.6g}")
        cell.set_attr("cell_leakage_power", "0")
        pgpins(cell)
        x2 = "_x2" in name
        si, li = (s2, l2) if x2 else (s1, l1)
        ins, outs, seq = m["inputs"], m["outputs"], m.get("seq")
        if seq == "dff":
            ff = liberty.Group("ff", ["IQ", "IQN"])
            ff.set_attr("next_state", '"D"')
            ff.set_attr("clocked_on", '"CLK"')
            cell.items.append(("group", ff))
            ck = in_pin("CLK", ds)
            ck.set_attr("clock", "true")
            d = in_pin("D", ds)
            d.items.append(("group", constraint_group("CLK", "hold_rising", cs)))
            d.items.append(("group", constraint_group("CLK", "setup_rising", cs)))
            q = liberty.Group("pin", ["Q"])
            q.set_attr("direction", "output")
            q.set_attr("function", '"IQ"')
            q.set_attr("max_capacitance", str(dl[-1]))
            q.set_attr("min_capacitance", str(dl[0]))
            q.items.append(("group", power_group("CLK", ds, dl)))
            q.items.append(("group", timing_group("CLK", "rising_edge", "non_unate", ds, dl)))
            for p in (ck, d, q):
                cell.items.append(("group", p))
        elif seq == "latch":
            la = liberty.Group("latch", ["IQ", "IQN"])
            la.set_attr("enable", '"E"')
            la.set_attr("data_in", '"D"')
            cell.items.append(("group", la))
            e = in_pin("E", ds)
            e.set_attr("clock", "true")
            d = in_pin("D", ds)
            d.items.append(("group", constraint_group("E", "hold_falling", cs)))
            d.items.append(("group", constraint_group("E", "setup_falling", cs)))
            q = liberty.Group("pin", ["Q"])
            q.set_attr("direction", "output")
            q.set_attr("function", '"IQ"')
            q.set_attr("max_capacitance", str(dl[-1]))
            q.set_attr("min_capacitance", str(dl[0]))
            q.items.append(("group", power_group("E", ds, dl)))
            q.items.append(("group", power_group("D", ds, dl)))
            q.items.append(("group", timing_group("D", "combinational", "positive_unate", ds, dl)))
            q.items.append(("group", timing_group("E", "rising_edge", "non_unate", ds, dl)))
            for p in (e, d, q):
                cell.items.append(("group", p))
        elif seq == "icg":
            cell.set_attr("clock_gating_integrated_cell", '"latch_posedge"')
            st = liberty.Group("statetable", ['"CLK E"', '"IQ"'])
            st.set_attr("table", '"L L : - : L, L H : - : H, H - : - : N"')
            cell.items.append(("group", st))
            ck = in_pin("CLK", si)
            ck.set_attr("clock", "true")
            ck.set_attr("clock_gate_clock_pin", "true")
            e = in_pin("E", si)
            e.set_attr("clock_gate_enable_pin", "true")
            e.items.append(("group", constraint_group("CLK", "hold_rising", cs)))
            e.items.append(("group", constraint_group("CLK", "setup_rising", cs)))
            iq = liberty.Group("pin", ["IQ"])
            iq.set_attr("direction", "internal")
            iq.set_attr("internal_node", '"IQ"')
            g = liberty.Group("pin", ["GCLK"])
            g.set_attr("direction", "output")
            g.set_attr("clock_gate_out_pin", "true")
            g.set_attr("state_function", '"CLK & IQ"')
            g.set_attr("max_capacitance", str(li[-1]))
            g.set_attr("min_capacitance", str(li[0]))
            g.items.append(("group", power_group("CLK", si, li)))
            g.items.append(("group", timing_group("CLK", "combinational", "positive_unate", si, li)))
            for p in (ck, e, iq, g):
                cell.items.append(("group", p))
        else:
            for p in ins:
                cell.items.append(("group", in_pin(p, si, hidden=len(ins) > 1)))
            for o in outs:
                fstr = m["function"][o]
                fn = gt2char.logic_fn(fstr, ins)
                op = liberty.Group("pin", [o])
                op.set_attr("direction", "output")
                op.set_attr("function", f'"{fstr}"')
                op.set_attr("max_capacitance", str(li[-1]))
                op.set_attr("min_capacitance", str(li[0]))
                for p in ins:
                    if not gt2char.sensitising_vectors(fn, ins, p):
                        continue
                    op.items.append(("group", power_group(p, si, li)))
                for p in ins:
                    if not gt2char.sensitising_vectors(fn, ins, p):
                        continue
                    for ts in sense(fn, ins, p):
                        op.items.append(("group", timing_group(p, "combinational", ts, si, li)))
                cell.items.append(("group", op))
        lib.items.append(("group", cell))
    Path(out).write_text(liberty.write(lib) + "\n")
    print(f"template with {len(cells)} new cells -> {out}")


if __name__ == "__main__":
    main()
