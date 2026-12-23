#!/usr/bin/env python3
"""Compare open-flow-characterised results (gt2char.py json) against the shipped GT2N liberty.

  compare.py <shipped.lib> <results.json> [--md out.md] [--csv out.csv]

Errors are (ours - shipped) / shipped per table point, for timing tables and constraints.
Internal power is compared on the total switching energy (internal + C V^2 for a rising
output) because the shipped internal tables clamp small/negative values to 0.
"""
import argparse
import json
import statistics as st
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import liberty  # noqa: E402
import gt2char  # noqa: E402


def pct(a, b):
    return 100.0 * (a - b) / b if b else float("nan")


def summarise(errs):
    e = [x for x in errs if x == x]
    if not e:
        return None
    return {"n": len(e), "mean": st.mean(e), "mae": st.mean(abs(x) for x in e), "max": max(e, key=abs)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("lib")
    ap.add_argument("res", nargs="+")
    ap.add_argument("--md")
    ap.add_argument("--csv")
    ap.add_argument("--vector", type=int, default=0)
    a = ap.parse_args()
    lib = liberty.parse(Path(a.lib).read_text())
    res = {}
    vdd = 0.7
    for f in a.res:
        j = json.loads(Path(f).read_text())
        res.update(j["res"])
        vdd = j["meta"]["vdd"]
    cells = sorted({k.split("|")[0] for k in res})
    rows = []
    points = []
    for cn in cells:
        cg = lib.group("cell", cn)
        errs = defaultdict(list)
        # pin caps
        ours_cap = {}
        for k, v in res.items():
            p = k.split("|")
            if p[0] != cn or "err" in v:
                continue
            if p[1] == "cap":
                ours_cap[p[2]] = (v["cap_rise"] + v["cap_fall"]) / 2
        if not cg.group("ff"):
            ins = [pg.arg for pg in cg.groups("pin") if pg.attr("direction") != "output"]
            for pin in ins:
                # comb: mid-slew, min-load point of the arc's first vector
                cands = [(k, v) for k, v in res.items() if k.startswith(f"{cn}|arc|{pin}|0|") and "err" not in v]
                if cands:
                    i1 = sorted({float(k.split("|")[4]) for k, _ in cands})
                    i2 = sorted({float(k.split("|")[5]) for k, _ in cands})
                    s, c = i1[len(i1) // 2], i2[0]
                    v = res[f"{cn}|arc|{pin}|0|{s}|{c}"] if f"{cn}|arc|{pin}|0|{s}|{c}" in res else cands[0][1]
                    ours_cap[pin] = (v["cap_rise"] + v["cap_fall"]) / 2
        for pin, c in ours_cap.items():
            ship = float(cg.group("pin", pin).attr("capacitance"))
            errs["pin_cap"].append(pct(c, ship))
            points.append((cn, "pin_cap", pin, "", "", ship, c))
        # leakage
        lk = [v["leak_uw"] for k, v in res.items() if (k.startswith(f"{cn}|") and k.split("|")[1] == "leak") and "err" not in v]
        if lk:
            ship = float(cg.attr("cell_leakage_power"))
            ours = sum(lk) / len(lk)
            errs["leakage"].append(pct(ours, ship))
            points.append((cn, "leakage", "", "", "", ship, ours))
        # timing + power
        for op in cg.groups("pin"):
            if op.attr("direction") != "output":
                continue
            ipw = {ip.attr("related_pin"): ip for ip in op.groups("internal_power")}
            ins = [pg.arg for pg in cg.groups("pin") if pg.attr("direction") != "output"]
            for tm in op.groups("timing"):
                rel = tm.attr("related_pin")
                tt = tm.attr("timing_type") or "combinational"
                if tt not in ("combinational", "rising_edge"):
                    continue
                vi = a.vector
                if tt == "combinational" and op.attr("function"):
                    vi = gt2char.vector_for_sense(gt2char.logic_fn(op.attr("function"), ins), ins, rel,
                                                 tm.attr("timing_sense"))
                for q in ("cell_rise", "cell_fall", "rise_transition", "fall_transition"):
                    g = tm.group(q)
                    if g is None:
                        continue
                    i1, i2, vals = liberty.table(g)
                    for a_, s in enumerate(i1):
                        for b_, c in enumerate(i2):
                            key = (f"{cn}|clk2q|{s}|{c}" if tt == "rising_edge"
                                   else f"{cn}|arc|{rel}|{vi}|{s}|{c}")
                            v = res.get(key)
                            if not v or "err" in v:
                                continue
                            errs[q].append(pct(v[q], vals[a_][b_]))
                            points.append((cn, q, rel, s, c, vals[a_][b_], v[q]))
                ip = ipw.get(rel)
                if ip is None:
                    continue
                cyc = defaultdict(lambda: [0.0, 0.0, 0])
                for q in ("rise_power", "fall_power"):
                    g = ip.group(q)
                    if g is None or not g.cattr("index_2"):
                        continue
                    i1, i2, vals = liberty.table(g)
                    for a_, s in enumerate(i1):
                        for b_, c in enumerate(i2):
                            key = (f"{cn}|clk2q|{s}|{c}" if tt == "rising_edge"
                                   else f"{cn}|arc|{rel}|{vi}|{s}|{c}")
                            v = res.get(key)
                            if not v or "err" in v:
                                continue
                            cv2 = c * vdd * vdd if q == "rise_power" else 0.0
                            tot_s = vals[a_][b_] + cv2
                            tot_o = v[q] + cv2
                            errs[q + "_total"].append(pct(tot_o, tot_s))
                            errs[q + "_abs_fJ"].append(1000 * (v[q] - vals[a_][b_]))
                            cy = cyc[(s, c)]
                            cy[0] += tot_s
                            cy[1] += tot_o
                            cy[2] += 1
                            points.append((cn, q, rel, s, c, vals[a_][b_], v[q]))
                for (s, c), (ts, to, n) in cyc.items():
                    if n == 2:   # rise + fall internal energy + C V^2: energy of one full output cycle
                        errs["cycle_energy"].append(pct(to, ts))
        # constraints
        dp = cg.group("pin", "D")
        if cg.group("ff") and dp is not None:
            for tm in dp.groups("timing"):
                tt = tm.attr("timing_type")
                for kind in ("rise_constraint", "fall_constraint"):
                    i1, i2, vals = liberty.table(tm.group(kind))
                    for a_, ds in enumerate(i1):
                        for b_, cs in enumerate(i2):
                            v = res.get(f"{cn}|{tt}|{kind}|{ds}|{cs}")
                            if not v or "err" in v:
                                continue
                            errs[f"{tt.split('_')[0]}_ps"].append(v["value"] - vals[a_][b_])
                            points.append((cn, f"{tt}:{kind}", "CLK", ds, cs, vals[a_][b_], v["value"]))
        for q, e in errs.items():
            s = summarise(e)
            if s:
                rows.append((cn, q, s))
    # print
    lines = ["| cell | quantity | n | mean err | mean abs err | worst |", "|---|---|---|---|---|---|"]
    for cn, q, s in rows:
        unit = " ps" if q.endswith("_ps") else (" fJ" if q.endswith("_fJ") else " %")
        lines.append(f"| {cn} | {q} | {s['n']} | {s['mean']:+.2f}{unit} | {s['mae']:.2f}{unit} | {s['max']:+.2f}{unit} |")
    txt = "\n".join(lines)
    print(txt)
    if a.md:
        Path(a.md).write_text(txt + "\n")
    if a.csv:
        with open(a.csv, "w") as f:
            f.write("cell,quantity,related,slew_ps,load_pf,shipped,ours\n")
            for p in points:
                f.write(",".join(str(x) for x in p) + "\n")


if __name__ == "__main__":
    main()
