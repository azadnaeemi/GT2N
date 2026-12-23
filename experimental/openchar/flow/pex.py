#!/usr/bin/env python3
"""First-order RC extraction of GT2N standard cells from GDS + the GT2N ITF (MODELLED).

Open characterisation flow for GT2N; not a signoff extractor.
No StarRC/QRC is available, so this builds, per cell:
  * devices: every active GATE line (GATE - GCUT - DUMMY) crossing an ACT row is one
    nanosheet device (n under NSEL, p under PSEL), L = gate line width;
  * connectivity: ACT segments - SDCON - VSD - M0 - V0 - M1, SDCON - VBPR - BPR,
    GATE - VG - M0 (union of touching shapes);
  * resistance: each rectangle is a 1-D wire along its long axis, R = RPSQ * length / width
    between the points that touch it (vias, device terminals, labels, other rectangles);
    each via = its ITF RPV. ACT-SDCON contact resistance is not in the ITF and is 0 here.
  * capacitance: lumped between nets, sidewall C = e0 er H Lov / s for same-tier shapes
    (FEOL GATE/SDCON er 7.0, VSD/VG er 3.9, M0/M1 er 2.4; s <= 60 nm) and overlap
    C = e0 er A / d between M0 and FEOL (d 23 nm, er 3.9) and M1 and M0 (d 24 nm, er 2.4),
    times a fringe factor (default 1.5, the factor ORFS gt2n itf_to_rc.py uses).
Values (RPSQ, RPV, thicknesses) are the GT2N ITF's (nxtgrd/GT2.itf).

  pex.py <gds> <out.sp> <vt> [--nfin N] [--fringe F] [cell ...]
Writes one ngspice subckt per cell with the same name and port order as the CDL.
"""
import argparse
import re
import sys
from collections import defaultdict
from pathlib import Path

import klayout.db as db

E0 = 8.854e-21  # F/nm
RPSQ = {"GATE": 6.9565, "SDCON": 12.5, "M0": 7.461, "M1": 6.125, "BPR": 0.7778}
RPV = {"VSD": 36.86, "VG": 31.94, "V0": 54.99, "VBPR": 32.0}
LAYERS = {"ACT": 2, "GATE": 3, "DUMMY": 4, "GCUT": 5, "NSEL": 6, "PSEL": 7, "BPR": 8, "VBPR": 9,
          "SDCON": 10, "VSD": 11, "VG": 12, "M0": 20, "V0": 22, "M1": 25}
VIA_CONN = {"VSD": ("SDCON", "M0"), "VG": ("GATE", "M0"), "V0": ("M0", "M1"), "VBPR": ("SDCON", "BPR")}
TIER = {"GATE": "feol", "SDCON": "feol", "VSD": "ct", "VG": "ct", "M0": "m0", "M1": "m1"}
TIER_ER = {"feol": 7.0, "ct": 3.9, "m0": 2.4, "m1": 2.4}
THICK = {"GATE": 65.0, "SDCON": 53.0, "VSD": 23.0, "VG": 23.0, "M0": 24.0, "M1": 28.0}
SMAX = 60.0


def boxes(region):
    out = []
    for p in region.each():
        if p.is_box():
            out.append(p.bbox())
        else:
            for t in db.Region(p).decompose_trapezoids_to_region(db.Region.TD_htrapezoids).each():
                out.append(t.bbox())
    return out


class UF:
    def __init__(self):
        self.p = {}

    def f(self, x):
        self.p.setdefault(x, x)
        while self.p[x] != x:
            self.p[x] = self.p[self.p[x]]
            x = self.p[x]
        return x

    def u(self, a, b):
        self.p[self.f(a)] = self.f(b)


def touch(a, b):
    return a.left <= b.right and b.left <= a.right and a.bottom <= b.top and b.bottom <= a.top


def overlap_box(a, b):
    return db.Box(max(a.left, b.left), max(a.bottom, b.bottom), min(a.right, b.right), min(a.top, b.top))


def extract_cell(ly, cellname, vt, nfin, fringe):
    dbu = ly.dbu * 1000.0  # nm per dbu
    cell = ly.cell(cellname)

    def reg(name, dt=0):
        return db.Region(cell.begin_shapes_rec(ly.layer(LAYERS[name], dt)))

    gate_all = reg("GATE") - reg("GCUT")
    gate = gate_all - reg("DUMMY")
    act = reg("ACT")
    nrow, prow = act & reg("NSEL"), act & reg("PSEL")
    shapes = {k: boxes(reg(k)) for k in ("SDCON", "VSD", "VG", "M0", "V0", "M1", "VBPR", "BPR")}
    shapes["GATE"] = boxes(gate)
    labels = []
    for lay in (25, 8):
        it = cell.begin_shapes_rec(ly.layer(lay, 251))
        while not it.at_end():
            s = it.shape()
            if s.is_text():
                t = s.text.transformed(it.trans())
                labels.append((t.string, lay, t.x, t.y))
            it.next()
    # --- devices and diffusion segments
    gx = sorted(boxes(gate_all), key=lambda b: b.left)
    devices = []
    segs = {}   # (rowkey, idx) -> box
    for kind, rows in (("n", nrow), ("p", prow)):
        for rb in boxes(rows):
            cuts = [g for g in gx if g.left < rb.right and g.right > rb.left]
            xs = [rb.left] + [v for g in cuts for v in (g.left, g.right)] + [rb.right]
            sl = []
            for i in range(0, len(xs), 2):
                if xs[i + 1] > xs[i]:
                    sl.append(db.Box(xs[i], rb.bottom, xs[i + 1], rb.top))
            rk = (kind, rb.bottom)
            for i, sb in enumerate(sl):
                segs[(rk, i)] = sb
            for g in boxes(gate):
                if g.left < rb.right and g.right > rb.left and g.bottom <= rb.bottom and g.top >= rb.top:
                    left = [k for k, sb in segs.items() if k[0] == rk and sb.right == g.left]
                    right = [k for k, sb in segs.items() if k[0] == rk and sb.left == g.right]
                    if left and right:
                        devices.append({"kind": kind, "g": g, "row": rb, "sl": left[0], "sr": right[0],
                                        "L": (g.right - g.left) * dbu, "W": (rb.top - rb.bottom) * dbu})
    # --- connectivity
    uf = UF()
    allsh = [(k, i, b) for k, lst in shapes.items() for i, b in enumerate(lst)]
    for v, (lo, hi) in VIA_CONN.items():
        for i, vb in enumerate(shapes[v]):
            for j, b in enumerate(shapes[lo]):
                if touch(vb, b):
                    uf.u((v, i), (lo, j))
            for j, b in enumerate(shapes[hi]):
                if touch(vb, b):
                    uf.u((v, i), (hi, j))
    for k in ("SDCON", "M0", "M1", "BPR", "GATE"):
        lst = shapes[k]
        for i in range(len(lst)):
            for j in range(i + 1, len(lst)):
                if touch(lst[i], lst[j]):
                    uf.u((k, i), (k, j))
    for sk, sb in segs.items():
        for j, b in enumerate(shapes["SDCON"]):
            if touch(sb, b) and overlap_box(sb, b).area() > 0:
                uf.u(("SEG", sk), ("SDCON", j))
        uf.f(("SEG", sk))
    for d in devices:
        for j, b in enumerate(shapes["GATE"]):
            if touch(d["g"], b):
                uf.u(("GD", id(d)), ("GATE", j))
    # net names from labels
    names = {}
    for s, lay, x, y in labels:
        k = "M1" if lay == 25 else "BPR"
        for j, b in enumerate(shapes[k]):
            if b.contains(db.Point(x, y)):
                names[uf.f((k, j))] = s
    # --- resistor graph
    res = []          # (nodeA, nodeB, ohm)
    pts = defaultdict(list)   # (layer, idx) -> [(x, y, node)]
    nodecount = [0]

    def newnode(tag):
        nodecount[0] += 1
        return f"{tag}_{nodecount[0]}"

    for v, (lo, hi) in VIA_CONN.items():
        for i, vb in enumerate(shapes[v]):
            c = vb.center()
            na, nb = newnode("v"), newnode("v")
            for lay, n in ((lo, na), (hi, nb)):
                for j, b in enumerate(shapes[lay]):
                    if touch(vb, b):
                        pts[(lay, j)].append((c.x, c.y, n))
            res.append((na, nb, RPV[v]))
    term = {}
    for sk, sb in segs.items():
        n = newnode("sd")
        term[("SEG", sk)] = n
        for j, b in enumerate(shapes["SDCON"]):
            ob = overlap_box(sb, b)
            if touch(sb, b) and ob.area() > 0:
                c = ob.center()
                pts[("SDCON", j)].append((c.x, c.y, n))
    for d in devices:
        n = newnode("g")
        d["gnode"] = n
        cy = (d["row"].bottom + d["row"].top) // 2
        for j, b in enumerate(shapes["GATE"]):
            if touch(d["g"], b):
                pts[("GATE", j)].append(((b.left + b.right) // 2, cy, n))
    pinnode = {}
    for s, lay, x, y in labels:
        k = "M1" if lay == 25 else "BPR"
        for j, b in enumerate(shapes[k]):
            if b.contains(db.Point(x, y)):
                n = newnode("pin")
                pts[(k, j)].append((x, y, n))
                pinnode.setdefault(s, []).append(n)   # e.g. two vss rails in a double-height cell
    # same-layer rectangle junctions
    for k in ("SDCON", "M0", "M1", "BPR", "GATE"):
        lst = shapes[k]
        for i in range(len(lst)):
            for j in range(i + 1, len(lst)):
                if touch(lst[i], lst[j]):
                    c = overlap_box(lst[i], lst[j]).center()
                    n = newnode("j")
                    pts[(k, i)].append((c.x, c.y, n))
                    pts[(k, j)].append((c.x, c.y, n))
    for (k, j), plist in pts.items():
        b = shapes[k][j]
        wx, wy = b.width(), b.height()
        horiz = wx >= wy
        w = (wy if horiz else wx) * dbu
        plist.sort(key=lambda p: p[0] if horiz else p[1])
        for a, bb in zip(plist, plist[1:]):
            dist = abs((bb[0] - a[0]) if horiz else (bb[1] - a[1])) * dbu
            r = RPSQ[k] * dist / w if dist > 0 else 0.0
            res.append((a[2], bb[2], max(r, 1e-3)))
    # net of every node (for caps / pins)
    netof = {}
    for (k, j), plist in pts.items():
        root = uf.f((k, j))
        for p in plist:
            netof[p[2]] = root
    for (tk), n in term.items():
        netof[n] = uf.f(tk)
    for d in devices:
        netof[d["gnode"]] = uf.f(("GD", id(d)))
    for a, b, r in res:
        netof.setdefault(a, netof.get(b))
        netof.setdefault(b, netof.get(a))
    # --- capacitance between nets (lumped)
    capm = defaultdict(float)
    tiers = defaultdict(list)
    for k in ("GATE", "SDCON", "VSD", "VG", "M0", "M1"):
        for j, b in enumerate(shapes[k]):
            tiers[TIER[k]].append((k, b, uf.f((k, j))))
    for t, lst in tiers.items():
        er = TIER_ER[t]
        for i in range(len(lst)):
            for j in range(i + 1, len(lst)):
                ka, a, na = lst[i]
                kb, b, nb = lst[j]
                if na == nb:
                    continue
                h = min(THICK[ka], THICK[kb])
                # separated in x, overlapping in y
                ov_y = min(a.top, b.top) - max(a.bottom, b.bottom)
                ov_x = min(a.right, b.right) - max(a.left, b.left)
                if ov_y > 0 and ov_x < 0:
                    s = -ov_x * dbu
                    if s <= SMAX:
                        capm[tuple(sorted((na, nb), key=str))] += E0 * er * h * ov_y * dbu / s
                elif ov_x > 0 and ov_y < 0:
                    s = -ov_y * dbu
                    if s <= SMAX:
                        capm[tuple(sorted((na, nb), key=str))] += E0 * er * h * ov_x * dbu / s
    for (lo_t, hi_k, d_nm, er) in ((("GATE", "SDCON"), "M0", 23.0, 3.9), (("M0",), "M1", 24.0, 2.4)):
        for kl in lo_t:
            for i, a in enumerate(shapes[kl]):
                na = uf.f((kl, i))
                for j, b in enumerate(shapes[hi_k]):
                    nb = uf.f((hi_k, j))
                    if na == nb or not touch(a, b):
                        continue
                    ob = overlap_box(a, b)
                    area = max(0, ob.width()) * max(0, ob.height()) * dbu * dbu
                    if area > 0:
                        capm[tuple(sorted((na, nb), key=str))] += E0 * er * area / d_nm
    # --- emit
    port_nets = {}
    netname = {}
    k = 0
    for root in set(uf.f(x) for x in uf.p):
        if root in names:
            netname[root] = names[root]
        else:
            k += 1
            netname[root] = f"int{k}"
    # representative node per net for caps: pin node if any, else first node seen
    rep = {}
    for n, root in netof.items():
        if root is None:
            continue
        if names.get(root) in pinnode:
            cand = [p for p in pinnode[names[root]] if netof.get(p) == root]
            rep[root] = cand[0] if cand else pinnode[names[root]][0]
        else:
            rep.setdefault(root, n)
    lines = []
    for i, (a, b, r) in enumerate(res):
        lines.append(f"R{i} {a} {b} {r:.4g}")
    vdd_n, vss_n = pinnode["vdd"][0], pinnode["vss"][0]
    for i, d in enumerate(devices):
        model = f"{'nmos' if d['kind'] == 'n' else 'pmos'}_{vt}"
        bulk = vss_n if d["kind"] == "n" else vdd_n
        sl, sr = term[("SEG", d["sl"])], term[("SEG", d["sr"])]
        extra = f" nfin={nfin:g}" if nfin else ""
        lines.append(f"N{i} {sl} {d['gnode']} {sr} {bulk} {model} l={d['L']:.3g}n{extra}")
    ctot = defaultdict(float)
    for i, ((na, nb), c) in enumerate(capm.items()):
        c *= fringe
        if na in rep and nb in rep:
            lines.append(f"C{i} {rep[na]} {rep[nb]} {c:.4e}")
            ctot[netname[na]] += c
            ctot[netname[nb]] += c
    devlist = [(d["kind"], netname[uf.f(("GD", id(d)))], netname[uf.f(("SEG", d["sl"]))],
                netname[uf.f(("SEG", d["sr"]))], d["g"].left) for d in devices]
    return devices, lines, pinnode, ctot, names, devlist


def cdl_ports(cdl_text):
    ports = {}
    for ln in cdl_text.splitlines():
        t = ln.split()
        if len(t) > 1 and t[0].lower() == ".subckt":
            ports[t[1]] = t[2:]
    return ports


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("gds")
    ap.add_argument("out")
    ap.add_argument("vt")
    ap.add_argument("--cdl", required=True, help="converted cells_*.sp (for port order)")
    ap.add_argument("--nfin", type=float, default=0)
    ap.add_argument("--fringe", type=float, default=1.5)
    ap.add_argument("--report")
    ap.add_argument("--devices", action="store_true", help="print extracted devices with nets (LVS by eye)")
    ap.add_argument("cells", nargs="*")
    a = ap.parse_intermixed_args()
    ly = db.Layout()
    ly.read(a.gds)
    ports = cdl_ports(Path(a.cdl).read_text())
    cells = a.cells or [ly.cell(i).name for i in range(ly.cells())]
    out = ["* First-order RC extraction of GT2N cells (MODELLED, ITF values)\n"]
    rep = []
    for cn in cells:
        if cn not in ports:
            continue
        devs, lines, pins, ctot, names, devlist = extract_cell(ly, cn, a.vt, a.nfin, a.fringe)
        if a.devices:
            for dv in sorted(devlist, key=lambda x: (x[0], x[4])):
                print(cn, *dv)
        pl = ports[cn]
        missing = [p for p in pl if p not in pins]
        if missing or not devs:
            rep.append(f"{cn}: skipped (missing pins {missing}, {len(devs)} devices)")
            continue
        out.append(f".subckt {cn} {' '.join(pl)}")
        # tie port names to their pin nodes
        for p in pl:
            for i, pn in enumerate(pins[p]):
                out.append(f"Rport_{p}_{i} {p} {pn} 1e-3")
        out += lines
        out.append(f".ends {cn}\n")
        rep.append(f"{cn}: {len(devs)} devices, {len(lines)} elements, net C (fF): "
                   + ", ".join(f"{k}={v * 1e15:.3f}" for k, v in sorted(ctot.items())))
    Path(a.out).write_text("\n".join(out))
    txt = "\n".join(rep)
    print(txt)
    if a.report:
        Path(a.report).write_text(txt + "\n")


if __name__ == "__main__":
    main()
