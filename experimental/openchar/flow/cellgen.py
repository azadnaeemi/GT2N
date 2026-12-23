#!/usr/bin/env python3
"""Standard-cell generator for the GT2N 6-track nanosheet template (contributed generator).

Cells are written as static-CMOS stages. Each stage drives one net through a pull-down network (nmos, to vss)
and a pull-up network (pmos, from vdd), both given as series-parallel expressions over gate nets
("&" = series, "|" = parallel, "pu=dual" = De Morgan dual of the pull-down). Every gate column carries one
complementary pair (the same gate net on the N and the P device), as in the GT2N kit.

Layout follows the kit's 6-track pattern (dbu 0.5 nm): CPP 84 (42 nm), gate 28 wide, cell height 288,
N/P ACT rows (W31: 52-114 / 174-236, W13: 70-96 / 192-218), SDCON 32 wide centred between gates, buried power
rails with VBPR at the rail contacts, five M0 tracks (y 36+48t .. 60+48t, t = 0..4; gate contacts (VG) only on
the middle track, source/drain contacts (VSD) on track 1 (N) / 3 (P)), vertical M1, V0 between them, M1 pins.
Placement: per stage, a shared-gate Euler trail through both networks (Uehara-van Cleemput); stages and trail
breaks are separated by a dummy gate (diffusion break, DUMMY layer) unless the boundary nets match in both rows.
Routing: a grid router (half-CPP x five M0 tracks, M0 horizontal / M1 vertical) whose spacing constraints are
transcribed from the GT2N ICV deck (M0 TtT 17 nm, M1 space 14 / TtT 20 nm, V0 same-track 14 nm, corners), with
rip-up over net orders and placement variants.
Outputs per cell: GDS (kit layer map), CDL (3- and 4-terminal), LEF abstract, a JSON description (pins, function,
stages) for the characterisation and Liberty template steps.

  cellgen.py --w w31|w13 --vt lvt|svt|hvt --out DIR [cell ...]     (cells from CELLS below; default all)
"""
import argparse
import itertools
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

# ---------------------------------------------------------------- cell definitions
# stage: (out_net, pulldown_expr, pullup_expr | "dual", multiplier)
def inv(o, a, m=1):
    return (o, a, "dual", m)


CELLS = {
    # --- arithmetic
    "fa_x1": dict(inputs=["A", "B", "CI"], outputs=["CO", "S"],
                  function={"CO": "((A&B)|(A&CI)|(B&CI))", "S": "(A^B^CI)"},
                  stages=[("con", "(A&B)|(CI&(A|B))", "(A&B)|(CI&(A|B))", 1),      # mirror carry
                          inv("CO", "con"),
                          ("son", "(A&B&CI)|(con&(A|B|CI))", "(A&B&CI)|(con&(A|B|CI))", 1),
                          inv("S", "son")]),
    "ha_x1": dict(inputs=["A", "B"], outputs=["CO", "S"],
                  function={"CO": "(A&B)", "S": "(A^B)"},
                  stages=[("con", "A&B", "dual", 1), inv("CO", "con"),
                          ("S", "(A&B)|con", "dual", 1)]),            # S = !(AB + !(AB)... ) -> xor via nor(A&B? ) see note
    "maj3_x1": dict(inputs=["A", "B", "C"], outputs=["Y"], function={"Y": "((A&B)|(A&C)|(B&C))"},
                    stages=[("yn", "(A&B)|(C&(A|B))", "(A&B)|(C&(A|B))", 1), inv("Y", "yn")]),
    "xor3_x1": dict(inputs=["A", "B", "C"], outputs=["Y"], function={"Y": "(A^B^C)"},
                    stages=[("an", "A", "dual", 1), ("bn", "B", "dual", 1), ("cn", "C", "dual", 1),
                            ("x", "(A&B)|(an&bn)", "dual", 1),            # x = !(A xnor B) = A xor B
                            ("xn", "x", "dual", 1),
                            ("Y", "(x&cn)|(xn&C)", "dual", 1)]),            # Y = !(x!c + !x c) = x xnor c ... fixed below
    # --- sequential
    # latch / icg: static mux-latches with a consensus term (D&q) so the select skew between the enable and its
    # single inverted copy cannot glitch the stored value; no second enable inverter.
    # dff_x1: reset-free positive-edge DFF = the kit's gt2_6t_dffasync_x1 netlist (6 NAND3, three SR latches) with
    # SETN = RESETN = 1 folded in: five NAND2 + one NAND3, 26 transistors (kit: 36). Q is driven by the output
    # latch NAND, as in the kit cell. (Round 1 tried two static mux-latches, 32 T; it never routed and would have
    # been larger than the kit's async DFF.)
    "dff_x1": dict(inputs=["CLK", "D"], outputs=["Q"], seq="dff", function={"Q": "IQ"},
                   stages=[("n7", "n9&n5", "dual", 1),
                           ("n5", "n7&CLK", "dual", 1),
                           ("n13", "CLK&n9&n5", "dual", 1),
                           ("n9", "n13&D", "dual", 1),
                           ("Q", "n5&n21", "dual", 1),
                           ("n21", "n13&Q", "dual", 1)]),
    "latch_x1": dict(inputs=["E", "D"], outputs=["Q"], seq="latch", function={"Q": "IQ"},
                     stages=[("en", "E", "dual", 1),
                             ("qn", "(D&E)|(q&en)|(D&q)", "dual", 1), ("q", "qn", "dual", 1),
                             inv("Q", "qn")]),
    "icg_x1": dict(inputs=["CLK", "E"], outputs=["GCLK"], seq="icg", function={"GCLK": "(CLK&E)"},
                   stages=[("ckn", "CLK", "dual", 1),
                           ("ln", "(E&ckn)|(l&CLK)|(E&l)", "dual", 1), ("l", "ln", "dual", 1),  # open while CLK=0
                           ("gn", "CLK&l", "dual", 1), inv("GCLK", "gn")]),
}

# corrected definitions (kept explicit, each stage = complementary static CMOS):
#   HA: S = A xor B = !( (A&B) | !(A|B) ) -> stage "on" = !(A|B) (NOR), then S = AOI21(A,B,on)
CELLS["ha_x1"]["stages"] = [("con", "A&B", "dual", 1), inv("CO", "con"),
                            ("on", "A|B", "dual", 1),
                            ("S", "(A&B)|on", "dual", 1)]
#   XOR3: x = A xnor B = AOI22(A,B,an,bn) gives !(AB + !A!B) = A xor B; name it x (xor).
#   Y = x xor C = AOI22(x, C, xn, cn)' ... AOI22(x,cn ; xn,C) = !(x!C + !xC) = x xnor C -> invert once more.
CELLS["xor3_x1"]["stages"] = [("an", "A", "dual", 1), ("bn", "B", "dual", 1), ("cn", "C", "dual", 1),
                              ("x", "(A&B)|(an&bn)", "dual", 1),          # x = A ^ B
                              ("xn", "x", "dual", 1),
                              ("yn", "(x&cn)|(xn&C)", "dual", 1),         # yn = !(x ^ C)
                              inv("Y", "yn")]
CELLS["xnor3_x1"] = dict(inputs=["A", "B", "C"], outputs=["Y"], function={"Y": "!(A^B^C)"},
                         stages=CELLS["xor3_x1"]["stages"][:-2] + [("Y", "(x&cn)|(xn&C)", "dual", 1)])
#   4:2 compressor = two full adders in one cell (internal sum s1 not a pin):
CELLS["cmp42_x1"] = dict(inputs=["A", "B", "C", "D", "CI"], outputs=["CO", "C1", "S"],
                         function={"C1": "((A&B)|(A&C)|(B&C))",
                                   "CO": "(((A^B^C)&D)|((A^B^C)&CI)|(D&CI))", "S": "(A^B^C^D^CI)"},
                         stages=[("c1n", "(A&B)|(C&(A|B))", "(A&B)|(C&(A|B))", 1), inv("C1", "c1n"),
                                 ("s1n", "(A&B&C)|(c1n&(A|B|C))", "(A&B&C)|(c1n&(A|B|C))", 1), inv("s1", "s1n"),
                                 ("con", "(s1&D)|(CI&(s1|D))", "(s1&D)|(CI&(s1|D))", 1), inv("CO", "con"),
                                 ("son", "(s1&D&CI)|(con&(s1|D|CI))", "(s1&D&CI)|(con&(s1|D|CI))", 1),
                                 inv("S", "son")])
# extra drive strengths of kit functions common in datapath logic (x2: every stage doubled)
for base, ins, fn, pd in (("xnor2", ["A", "B"], "!(A^B)", None), ("xor2", ["A", "B"], "(A^B)", None),
                          ("aoi21", ["A1", "A2", "B"], "!((A1&A2)|B)", "(A1&A2)|B"),
                          ("oai21", ["A1", "A2", "B"], "!((A1|A2)&B)", "(A1|A2)&B"),
                          ("nand3", ["A", "B", "C"], "!(A&B&C)", "A&B&C"),
                          ("nor3", ["A", "B", "C"], "!(A|B|C)", "A|B|C"),
                          ("aoi22", ["A1", "A2", "B1", "B2"], "!((A1&A2)|(B1&B2))", "(A1&A2)|(B1&B2)")):
    if pd:
        CELLS[f"{base}_x2"] = dict(inputs=ins, outputs=["Y"], function={"Y": fn}, stages=[("Y", pd, "dual", 2)])
CELLS["xor2_x2"] = dict(inputs=["A", "B"], outputs=["Y"], function={"Y": "(A^B)"},
                        stages=[("an", "A", "dual", 1), ("bn", "B", "dual", 1),
                                ("Y", "(A&B)|(an&bn)", "dual", 2)])
CELLS["xnor2_x2"] = dict(inputs=["A", "B"], outputs=["Y"], function={"Y": "!(A^B)"},
                         stages=[("an", "A", "dual", 1), ("bn", "B", "dual", 1),
                                 ("Y", "(A&bn)|(an&B)", "dual", 2)])
CELLS["aoi222_x1"] = dict(inputs=["A1", "A2", "B1", "B2", "C1", "C2"], outputs=["Y"],
                          function={"Y": "!((A1&A2)|(B1&B2)|(C1&C2))"},
                          stages=[("Y", "(A1&A2)|(B1&B2)|(C1&C2)", "dual", 1)])
CELLS["dff_x2"] = dict(CELLS["dff_x1"], stages=[st if st[0] != "Q" else ("Q", "n5&n21", "dual", 2)
                                                 for st in CELLS["dff_x1"]["stages"]])
CELLS["icg_x2"] = dict(CELLS["icg_x1"], stages=CELLS["icg_x1"]["stages"][:-1] + [inv("GCLK", "gn", 2)])
# ---------------------------------------------------------------- geometry (dbu = 0.5 nm)
CPP, GW, H = 84, 28, 288
ACT = {"w31": ((52, 114), (174, 236)), "w13": ((70, 96), (192, 218))}
TRK = [(36 + 48 * t, 60 + 48 * t) for t in range(5)]       # M0 tracks
L = {"NWELL": (1, 0), "ACT": (2, 0), "GATE": (3, 0), "DUMMY": (4, 0), "GCUT": (5, 0), "NSEL": (6, 0),
     "PSEL": (7, 0), "BPR": (8, 0), "BPRPIN": (8, 251), "VBPR": (9, 0), "SDCON": (10, 0), "VSD": (11, 0),
     "VG": (12, 0), "M0": (20, 0), "V0": (22, 0), "M1": (25, 0), "M1PIN": (25, 251), "BND": (235, 250)}
SUP = {"vdd", "vss"}


# ---------------------------------------------------------------- SP expressions -> networks
def parse(expr):
    toks = re.findall(r"[A-Za-z_][A-Za-z0-9_]*|[&|()]", expr)
    pos = 0

    def p_or():
        nonlocal pos
        terms = [p_and()]
        while pos < len(toks) and toks[pos] == "|":
            pos += 1
            terms.append(p_and())
        return terms[0] if len(terms) == 1 else ("P", terms)

    def p_and():
        nonlocal pos
        terms = [p_atom()]
        while pos < len(toks) and toks[pos] == "&":
            pos += 1
            terms.append(p_atom())
        return terms[0] if len(terms) == 1 else ("S", terms)

    def p_atom():
        nonlocal pos
        t = toks[pos]
        pos += 1
        if t == "(":
            e = p_or()
            pos += 1
            return e
        return ("G", t)

    return p_or()


def dual(t):
    if t[0] == "G":
        return t
    return ("P" if t[0] == "S" else "S", [dual(x) for x in t[1]])


class Net:
    n = 0


def build(tree, a, b, edges, prefix):
    """Transistors for SP tree between nodes a and b: edges (u, v, gate)."""
    if tree[0] == "G":
        edges.append((a, b, tree[1]))
    elif tree[0] == "P":
        for x in tree[1]:
            build(x, a, b, edges, prefix)
    else:
        nodes = [a]
        for _ in tree[1][:-1]:
            Net.n += 1
            nodes.append(f"{prefix}_i{Net.n}")
        nodes.append(b)
        for x, u, v in zip(tree[1], nodes, nodes[1:]):
            build(x, u, v, edges, prefix)


def stage_networks(st, idx):
    out, pd, pu, m = st
    tpd = parse(pd)
    tpu = dual(tpd) if pu == "dual" else parse(pu)
    if m > 1:
        tpd, tpu = ("P", [tpd] * m), ("P", [tpu] * m)
    ne, pe = [], []
    build(tpd, out, "vss", ne, f"s{idx}n")
    build(tpu, "vdd", out, pe, f"s{idx}p")
    return ne, pe


# ---------------------------------------------------------------- shared-gate Euler trails
def trails(ne, pe, max_breaks=4):
    """Segments: list of (nnodes, pnodes, gates). Minimise breaks (diffusion breaks)."""
    ne = list(ne)
    pe = list(pe)
    nodes_n = {u for e in ne for u in e[:2]}
    nodes_p = {u for e in pe for u in e[:2]}
    best = None

    def adj(edges, used, node):
        for i, (u, v, g) in enumerate(edges):
            if i in used:
                continue
            if u == node:
                yield i, v, g
            elif v == node:
                yield i, u, g

    sys.setrecursionlimit(10000)

    sols = []

    def span_cost(sol):
        pos = defaultdict(list)
        c = 0
        for s in sol:
            for row in (0, 1):
                for i, n in enumerate(s[row]):
                    pos[(row, n)].append(c + i)
            c += len(s[0]) + 1
        gpos = defaultdict(list)
        c = 0
        for s in sol:
            for i, g in enumerate(s[2]):
                gpos[g].append(c + i)
            c += len(s[2]) + 1
        dif = sum(max(v) - min(v) for (row, n), v in pos.items() if n not in SUP and len(v) > 1)
        gat = sum(max(v) - min(v) - (len(v) - 1) for v in gpos.values() if len(v) > 1)   # 0 when adjacent
        return dif + 2 * gat

    def search(breaks, used_n, used_p, segs, cur):
        nonlocal best
        if best is not None and len(segs) + 1 > best[0]:
            return
        if len(sols) > 200:
            return
        if len(used_n) == len(ne):
            sol = segs + [cur]
            if best is None or len(sol) < best[0]:
                best = (len(sol), [s for s in sol])
                sols.clear()
            if len(sol) == best[0]:
                sols.append([s for s in sol])
            return
        cn, cp = cur[0][-1], cur[1][-1]
        moved = False
        for i, vn, g in list(adj(ne, used_n, cn)):
            for j, vp, gp in list(adj(pe, used_p, cp)):
                if gp != g:
                    continue
                moved = True
                search(breaks, used_n | {i}, used_p | {j}, segs,
                       (cur[0] + [vn], cur[1] + [vp], cur[2] + [g]))
        if not moved and breaks < max_breaks:
            starts_n = {u for k, e in enumerate(ne) if k not in used_n for u in e[:2]}
            starts_p = {u for k, e in enumerate(pe) if k not in used_p for u in e[:2]}
            for sn in sorted(starts_n):
                for sp in sorted(starts_p):
                    search(breaks + 1, used_n, used_p, segs + [cur], ([sn], [sp], []))

    for sn in sorted(nodes_n):
        for sp in sorted(nodes_p):
            search(0, frozenset(), frozenset(), [], ([sn], [sp], []))
    sols.sort(key=span_cost)
    uniq, seen = [], set()
    for sol in sols:
        k = tuple((tuple(a), tuple(b), tuple(c)) for a, b, c in sol)
        if k not in seen:
            seen.add(k)
            uniq.append([x for x in sol if x[2]])
    return uniq


# ---------------------------------------------------------------- rows (single or double height)
# Global M0 track index g: row 0 = 0..4 (y 36+48g), row 1 = 5..9 (mirror of row 0 about y = 288).
TRK2 = TRK + [(576 - TRK[9 - g][1], 576 - TRK[9 - g][0]) for g in range(5, 10)]
RT = {0: {"n": 1, "n_out": 0, "p": 3, "p_out": 4, "vg": 2},          # terminal tracks per row
      1: {"n": 8, "n_out": 9, "p": 6, "p_out": 5, "vg": 7}}
MIR = lambda y: 576 - y


# ---------------------------------------------------------------- placement
_TRAIL_CACHE = {}


def stage_trails(cell_key, k, st):
    key = (cell_key, k)
    if key not in _TRAIL_CACHE:
        Net.n = 1000 * (k + 1)
        ne, pe = stage_networks(st, k)
        _TRAIL_CACHE[key] = trails(ne, pe)
    return _TRAIL_CACHE[key]


def build_row(segs, pad):
    """pad = (left, between, right) empty columns. Returns (cols, gates)."""
    cols, gates = [], []
    for _ in range(pad[0]):
        cols.append(("_pad", "_pad"))
        gates.append(None)
    for si, s in enumerate(segs):
        first = (s[0][0], s[1][0])
        if cols and cols[-1] == first and not (pad[1] and si):
            pass
        elif cols and cols[-1] != ("_pad", "_pad"):
            gates.append(None)
            if pad[1] and si:
                cols.append(("_pad", "_pad"))
                gates.append(None)
            cols.append(first)
        else:
            cols.append(first)
        for i, g in enumerate(s[2]):
            gates.append(g)
            cols.append((s[0][i + 1], s[1][i + 1]))
    for _ in range(pad[2]):
        gates.append(None)
        cols.append(("_pad", "_pad"))
    return cols, gates


def place(cell, cell_key, choice=None, flips=None, stage_order=None, pad=(0, 0, 0), nrows=1, split=None):
    so = stage_order or list(range(len(cell["stages"])))
    stage_segs = []
    for k in so:
        sols = stage_trails(cell_key, k, cell["stages"][k])
        c = (choice or {}).get(k, 0) % len(sols)
        stage_segs.append(sols[c])
    segs = [s for ss in stage_segs for s in ss]
    if flips:
        segs = [(s[0][::-1], s[1][::-1], s[2][::-1]) if f else s for s, f in zip(segs, flips)]
    if nrows == 1:
        return [build_row(segs, pad)]
    # split the segment list into two rows (default: balance gate counts)
    if split is None:
        tot = sum(len(s[2]) + 1 for s in segs)
        acc, split = 0, len(segs)
        for i, s in enumerate(segs):
            if acc >= tot / 2:
                split = i
                break
            acc += len(s[2]) + 1
    rows = [build_row(segs[:split], pad), build_row(segs[split:], pad)]
    w = max(len(r[0]) for r in rows)
    for r in rows:                                  # equal widths: pad the shorter row on the right
        while len(r[0]) < w:
            r[1].append(None)
            r[0].append(("_pad", "_pad"))
    return rows


# ---------------------------------------------------------------- terminals
def terminals(rows, pins, outer=None):
    count = defaultdict(int)
    gate_nets = set()
    for ri, (cols, gates) in enumerate(rows):
        for c in cols:
            for d in (0, 1):
                count[(d, c[d])] += 1
        gate_nets |= {g for g in gates if g}
    term = defaultdict(list)
    contacts = []
    for ri, (cols, gates) in enumerate(rows):
        rt = RT[ri]
        for ci, c in enumerate(cols):
            for d in (0, 1):                        # 0 = N device row, 1 = P device row
                net = c[d]
                if net == "_pad":
                    continue
                need = net in SUP or net in pins or net in gate_nets or count[(d, net)] > 1 or \
                    count[(1 - d, net)] > 0
                if not need:
                    continue
                if net in SUP:
                    contacts.append((ri, ci, d, net, None))
                    continue
                pol = "n" if d == 0 else "p"
                if FLEX:                            # the router picks the inner or the outer track
                    trk = (rt[pol], rt[pol + "_out"])
                else:
                    multi = count[(d, net)] > 1 and count[(1 - d, net)] == 0 and net not in pins and net not in gate_nets
                    use_outer = outer.get((d, net), multi) if outer is not None else multi
                    trk = rt[pol + ("_out" if use_outer else "")]
                term[net].append((3 + 6 * ci, trk, "vsd"))
                contacts.append((ri, ci, d, net, trk))
        for gi, g in enumerate(gates):
            if g:
                term[g].append((6 * (gi + 1), rt["vg"], "vg"))
    return term, contacts


# ---------------------------------------------------------------- negotiated-congestion router (PathFinder)
STEP = 14
import os as _os
FLEX = _os.environ.get("CG_FLEX", "0") == "1"   # S/D contacts: router chooses inner/outer track (else fixed per try)


def alts(t):
    """M0 tracks a terminal may land on: one fixed track, or (inner, outer) for a flexible S/D contact."""
    return t if isinstance(t, tuple) else (t,)


def conflicts_of(lay, x, t):
    out = []
    if lay == "m0":
        for dx in range(-5, 6):
            out.append(("m0", x + dx, t))
    elif lay == "m1":
        for dx in range(-4, 5):
            for dt in (-1, 0, 1):
                if abs(dx) <= 3 or (abs(dx) == 4 and dt != 0):
                    out.append(("m1", x + dx, t + dt))
    else:
        for dx in range(-3, 4):
            for dt in (-1, 0, 1):
                if dx == 0 and dt != 0:
                    continue
                out.append(("v0", x + dx, t + dt))
    return out


class Routed:
    def __init__(self):
        self.m0, self.m1, self.v0 = {}, {}, {}


def route_pf(rows, pins, outer=None, iters=30):
    import heapq
    ncols = len(rows[0][0])
    ntr = 5 * len(rows)
    X = 6 * ncols
    term, contacts = terminals(rows, pins, outer)
    for p in pins:
        term.setdefault(p, [])
    nets = [n for n in term if term[n] or n in pins]
    fixed = {}
    for n in nets:
        for x, t, k in term[n]:
            if not isinstance(t, tuple):
                fixed[("m0", x, t)] = n
    lo0, hi0, lo1, hi1 = 3, X - 3, 2, X - 2
    hist = defaultdict(float)
    usage = {n: set() for n in nets}

    def occ_map():
        m = defaultdict(set)
        for n, us in usage.items():
            for u in us:
                m[u].add(n)
        for u, n in fixed.items():
            m[u].add(n)
        return m

    def clash(n, u, v, o):
        """Does net o at node v conflict with net n at node u? Different nets: always (within the window).
        Same net: V0s at different positions (V0 spacing/corner rules apply whatever the net) and M1 lines at a
        different x (would merge into a non-14 nm line, breaking V0 alignment)."""
        if o != n:
            return True
        if u == v:
            return False
        return (u[0] == "v0") or (u[0] == "m1" and v[1] != u[1])

    def node_cost(n, u, occ, pf):
        bad = 0
        for v in conflicts_of(*u):
            for o in occ.get(v, ()):
                if clash(n, u, v, o):
                    bad += 1
        return hist[u] + pf * bad

    def astar(n, tree, is_goal, goal, occ, pf):
        dist = {m: 0.0 for m in tree}
        prev = {}
        h = (lambda m: abs(m[0] - goal[0]) * 0.35 + abs(m[1] - goal[1])) if goal else (lambda m: 0)
        pq = [(h(m), 0.0, m) for m in tree]
        heapq.heapify(pq)
        while pq:
            f, d, m = heapq.heappop(pq)
            if d > dist.get(m, 1e18):
                continue
            if m not in tree and is_goal(m):
                path = [m]
                while m in prev:
                    m = prev[m]
                    path.append(m)
                return path
            x, t, lay = m
            moves = []
            if lay == 0:
                for dx in (-1, 1):
                    nx = x + dx
                    if lo0 <= nx <= hi0 and fixed.get(("m0", nx, t), n) == n:
                        moves.append(((nx, t, 0), 0.35 + node_cost(n, ("m0", nx, t), occ, pf)))
                if lo1 <= x <= hi1:
                    moves.append(((x, t, 1), 3.0 + node_cost(n, ("v0", x, t), occ, pf) +
                                  node_cost(n, ("m1", x, t), occ, pf)))
            else:
                for dt in (-1, 1):
                    nt = t + dt
                    if 0 <= nt < ntr:
                        moves.append(((x, nt, 1), 1.2 + node_cost(n, ("m1", x, nt), occ, pf)))
                if lo0 <= x <= hi0 and fixed.get(("m0", x, t), n) == n:
                    moves.append(((x, t, 0), 3.0 + node_cost(n, ("v0", x, t), occ, pf) +
                                  node_cost(n, ("m0", x, t), occ, pf)))
            for mm, c in moves:
                nd = d + c
                if nd < dist.get(mm, 1e18):
                    dist[mm] = nd
                    prev[mm] = m
                    heapq.heappush(pq, (nd + h(mm), nd, mm))
        return None

    def route_one(n, occ, pf):
        tl = sorted(term[n], key=lambda g: isinstance(g[1], tuple))     # fixed terminals first
        tree = set()
        if tl:
            x, t, k = tl.pop(0)
            tree.add((x, alts(t)[0], 0))
        elif n in pins:
            return set()
        while tl:
            tl.sort(key=lambda g: min(abs(g[0] - a[0]) + abs(alts(g[1])[0] - a[1]) for a in tree))
            x, t, k = tl.pop(0)
            goals = {(x, tt, 0) for tt in alts(t)}
            if goals & tree:
                continue
            path = astar(n, tree, lambda m: m in goals, (x, alts(t)[0], 0), occ, pf)
            if path is None:
                return None
            tree.update(path)
        m1 = {(m[0], m[1]) for m in tree if m[2] == 1}
        if n in pins and not any((x, t + 1) in m1 for x, t in m1):
            path = astar(n, tree, lambda m: m[2] == 1, None, occ, pf)
            if path is None:
                return None
            tree.update(path)
        for (x, t) in [(m[0], m[1]) for m in list(tree) if m[2] == 1]:
            if (x, t - 1, 1) not in tree and (x, t + 1, 1) not in tree:
                opts = [s for s in (t + 1, t - 1) if 0 <= s < ntr]
                s = min(opts, key=lambda s: node_cost(n, ("m1", x, s), occ, pf))
                tree.add((x, s, 1))
        return tree

    def tree_usage(tree):
        us = set()
        for x, t, lay in tree:
            us.add(("m0" if lay == 0 else "m1", x, t))
            if (x, t, 1 - lay) in tree:
                us.update({("v0", x, t), ("m0", x, t), ("m1", x, t)})
        return us

    order = sorted(nets, key=lambda n: (-len(term[n]), n))
    import os
    iters = int(os.environ.get("PF_ITERS", iters))
    growth = float(os.environ.get("PF_GROWTH", 1.6))
    hinc = float(os.environ.get("PF_HIST", 1.0))          # history cost added per congested node per iteration
    pfmax = float(os.environ.get("PF_MAX", 1e18))         # cap on the present-congestion factor
    for it in range(iters):
        pf = min(pfmax, 0.6 * (growth ** it))
        for n in order:
            usage[n] = set()
            tr = route_one(n, occ_map(), pf)
            if tr is None:
                return None
            usage[n] = tree_usage(tr)
        occ = occ_map()
        bad = set()
        for n, us in usage.items():
            for u in us:
                if any(clash(n, u, v, o) for v in conflicts_of(*u) for o in occ.get(v, ())):
                    bad.add(u)
        if not bad:
            R = Routed()
            for n, us in usage.items():
                for lay, x, t in us:
                    getattr(R, lay)[(x, t)] = n
            for (lay, x, t), n in fixed.items():
                R.m0[(x, t)] = n
            if FLEX:                                 # resolve each flexible contact to the track its net used
                res_c = []
                for ri, ci, d, net, trk in contacts:
                    if isinstance(trk, tuple):
                        x = 3 + 6 * ci
                        trk = next((tt for tt in trk if ("m0", x, tt) in usage[net]), trk[0])
                    res_c.append((ri, ci, d, net, trk))
                contacts = res_c
            return R, contacts, term
        for u in bad:
            hist[u] += hinc
    return None


# ---------------------------------------------------------------- emit
def emit(name, cell, rows, R, contacts, w, vt, outdir):
    import klayout.db as db
    ly = db.Layout()
    ly.dbu = 0.0005
    top = ly.create_cell(name)
    lay = {k: ly.layer(*v) for k, v in L.items()}
    nrows = len(rows)
    W = CPP * len(rows[0][0])
    HH = H * nrows
    box = lambda k, x0, y0, x1, y1: top.shapes(lay[k]).insert(
        db.Box(int(min(x0, x1)), int(min(y0, y1)), int(max(x0, x1)), int(max(y0, y1))))
    (n0, n1), (p0, p1) = ACT[w]
    box("BND", 0, 0, W, HH)
    box("BPR", 0, -32, W, 32)
    box("BPR", 0, 256, W, 320)
    box("BPRPIN", 0, -32, W, 32)
    box("BPRPIN", 0, 256, W, 320)
    top.shapes(lay["BPRPIN"]).insert(db.Text("vss", db.Trans(db.Point(32, 0))))
    top.shapes(lay["BPRPIN"]).insert(db.Text("vdd", db.Trans(db.Point(39, 288))))
    box("GCUT", -14, -10, W + 14, 10)
    box("GCUT", -14, 278, W + 14, 298)
    if nrows == 1:
        box("NWELL", 0, 144, W, H)
        box("NSEL", 0, 0, W, 144)
        box("PSEL", 0, 144, W, H)
        box("ACT", 0, n0, W, n1)
        box("ACT", 0, p0, W, p1)
    else:
        box("NWELL", 0, 144, W, 432)
        box("NSEL", 0, 0, W, 144)
        box("NSEL", 0, 432, W, 576)
        box("PSEL", 0, 144, W, 432)
        for a, b in ((n0, n1), (p0, p1)):
            box("ACT", 0, a, W, b)
            box("ACT", 0, MIR(b), W, MIR(a))
        box("BPR", 0, 544, W, 608)
        box("BPRPIN", 0, 544, W, 608)
        top.shapes(lay["BPRPIN"]).insert(db.Text("vss", db.Trans(db.Point(32, 576))))
        box("GCUT", -14, 566, W + 14, 586)
    for ri, (cols, gates) in enumerate(rows):
        fy = (lambda y: y) if ri == 0 else MIR
        allg = [None] + gates + [None]
        for i, g in enumerate(allg):
            x = CPP * i
            box("GATE", x - 14, fy(0), x + 14, fy(288))
            if g is None:
                box("DUMMY", x - 14, fy(0), x + 14, fy(288))
            else:
                box("VG", x - 14, TRK2[RT[ri]["vg"]][0], x + 14, TRK2[RT[ri]["vg"]][1])
    for ri, ci, d, net, trk in contacts:
        xc = 42 + CPP * ci
        fy = (lambda y: y) if ri == 0 else MIR
        if d == 0:
            if net == "vss":
                box("SDCON", xc - 16, fy(10), xc + 16, fy(124))
                box("VBPR", xc - 16, fy(10), xc + 16, fy(32))
            else:
                outer = trk == RT[ri]["n_out"]
                box("SDCON", xc - 16, fy(30 if outer else 42), xc + 16, fy(124))
                box("VSD", xc - 13, TRK2[trk][0], xc + 13, TRK2[trk][1])
        else:
            if net == "vdd":
                box("SDCON", xc - 16, fy(164), xc + 16, fy(278))
                box("VBPR", xc - 16, fy(256), xc + 16, fy(278))
            else:
                outer = trk == RT[ri]["p_out"]
                box("SDCON", xc - 16, fy(164), xc + 16, fy(258 if outer else 246))
                box("VSD", xc - 13, TRK2[trk][0], xc + 13, TRK2[trk][1])
    segs = defaultdict(list)
    for (xi, t), net in R.m0.items():
        segs[(t, net)].append(xi)
    for (t, net), xs in segs.items():
        xs = sorted(set(xs))
        run = [xs[0]]
        for x in xs[1:] + [None]:
            if x is not None and x == run[-1] + 1:
                run.append(x)
                continue
            box("M0", STEP * run[0] - 24, TRK2[t][0], STEP * run[-1] + 24, TRK2[t][1])
            if x is not None:
                run = [x]
    for (xi, t), net in R.v0.items():
        box("V0", STEP * xi - 14, TRK2[t][0], STEP * xi + 14, TRK2[t][1])
    pins = {}
    m1 = defaultdict(list)
    for (xi, t), net in R.m1.items():
        m1[(xi, net)].append(t)
    for (xi, net), ts in m1.items():
        ts = sorted(set(ts))
        run = [ts[0]]
        for t in ts[1:] + [None]:
            if t is not None and t == run[-1] + 1:
                run.append(t)
                continue
            r = (STEP * xi - 14, TRK2[run[0]][0] - 8, STEP * xi + 14, TRK2[run[-1]][1] + 8)
            box("M1", *r)
            if net in cell["inputs"] + cell["outputs"] and len(run) >= 2:
                box("M1PIN", *r)
                pins.setdefault(net, []).append(r)
            if t is not None:
                run = [t]
    for net, rs in pins.items():
        r = max(rs, key=lambda r: r[3] - r[1])
        top.shapes(lay["M1PIN"]).insert(db.Text(net, db.Trans(db.Point((r[0] + r[2]) // 2, (r[1] + r[3]) // 2))))
    full = f"{name}_{w}_{vt}"
    top.name = full
    ly.write(str(outdir / f"{full}.gds"))
    return W, HH, pins


def cdl(name, cell, w, vt, with4):
    Net.n = 0
    ports = cell["inputs"] + cell["outputs"] + ["vdd", "vss"]
    lines = [f".subckt {name}_{w}_{vt} {' '.join(ports)}",
             "*.PININFO " + " ".join([f"{p}:I" for p in cell["inputs"]] + [f"{p}:O" for p in cell["outputs"]]
                                     + ["vdd:B", "vss:B"])]
    k = 0
    wum = 0.031 if w == "w31" else 0.013
    for i, st in enumerate(cell["stages"]):
        ne, pe = stage_networks(st, i)
        for u, v, g in pe:
            lines.append(f"MP{k} {u} {g} {v}{' vdd' if with4 else ''} pmos_{vt} W={wum}u L=0.014u M=1")
            k += 1
        for u, v, g in ne:
            lines.append(f"MN{k} {u} {g} {v}{' vss' if with4 else ''} nmos_{vt} W={wum}u L=0.014u M=1")
            k += 1
    lines.append(f".ends {name}_{w}_{vt}\n")
    return "\n".join(lines)


def lef(name, w, vt, W, HH, pins, inputs, outputs):
    nm = lambda v: f"{v * 0.0005:.4f}".rstrip("0").rstrip(".")
    out = [f"MACRO {name}_{w}_{vt}", "  CLASS CORE ;", "  ORIGIN 0 0 ;", "  SYMMETRY X Y ;", "  SITE gt2_6t ;",
           f"  FOREIGN {name}_{w}_{vt} 0 0 ;", f"  SIZE {nm(W)} BY {nm(HH)} ;"]
    for p in inputs + outputs:
        out += [f"  PIN {p}", f"    DIRECTION {'INPUT' if p in inputs else 'OUTPUT'} ;", "    USE SIGNAL ;",
                "    PORT", "      LAYER M1 ;"]
        out += [f"        RECT {nm(r[0])} {nm(r[1])} {nm(r[2])} {nm(r[3])} ;" for r in pins.get(p, [])]
        out += ["    END", f"  END {p}"]
    out += ["  PIN vdd", "    DIRECTION INOUT ;", "    USE POWER ;", "    PORT", "      LAYER BPR ;",
            f"        RECT 0 0.128 {nm(W)} 0.16 ;", "    END", "  END vdd",
            "  PIN vss", "    DIRECTION INOUT ;", "    USE GROUND ;", "    PORT", "      LAYER BPR ;",
            f"        RECT 0 -0.016 {nm(W)} 0.016 ;"]
    if HH > H:
        out.append(f"        RECT 0 0.272 {nm(W)} 0.304 ;")
    out += ["    END", "  END vss", f"END {name}_{w}_{vt}\n"]
    return "\n".join(out)


# ---------------------------------------------------------------- search
def placement_score(rows, pins):
    """Cheap routability estimate: width + per-net horizontal span + outer-track demand."""
    width = len(rows[0][0])
    term, _ = terminals(rows, pins)
    span = 0
    longnets = 0
    for n, ts in term.items():
        if len(ts) > 1:
            xs = [x for x, t, k in ts]
            sp = (max(xs) - min(xs)) / 6
            span += sp
            longnets += sp > 2
    return width * 4 + span + 3 * longnets


def generate(name, cell, w, vt, outdir, budget=60, seed=1, nrows_options=(1, 2), dry=False, ncand=3000):
    """Scored candidates (dense first), then random ones with escalating padding; keep the smallest routed
    result found within the budget (area = rows x width in CPP)."""
    import random
    rnd = random.Random(seed)
    nst = len(cell["stages"])
    nsol = [len(stage_trails(name, k, st)) for k, st in enumerate(cell["stages"])]
    pins_all = set(cell["inputs"] + cell["outputs"])

    def rand_cfg(nrows, i):
        choice = {k: rnd.randrange(n) for k, n in enumerate(nsol)}
        fl = rnd.getrandbits(48)
        so = list(range(nst))
        if i % 2:
            rnd.shuffle(so)
        nseg = sum(len(stage_trails(name, k, cell["stages"][k])[choice[k]]) for k in range(nst))
        sp = None if nrows == 1 else rnd.choice(list(range(1, max(2, nseg))))
        return nrows, choice, fl, so, sp

    scored = []
    for nrows in nrows_options:
        for i in range(ncand // len(nrows_options)):
            cfg = rand_cfg(nrows, i)
            rows = place(cell, name, choice=cfg[1], flips=[(cfg[2] >> b) & 1 for b in range(48)],
                         stage_order=cfg[3], nrows=nrows, split=cfg[4])
            scored.append((placement_score(rows, pins_all) * nrows, cfg))
    scored.sort(key=lambda c: c[0])
    queue = [(c, pad) for c in [s[1] for s in scored[: budget // 2]] for pad in ((0, 0, 0), (0, 0, 1))]
    for i in range(budget):
        cfg = rand_cfg(nrows_options[i % len(nrows_options)], i)
        queue.append((cfg, [(0, 0, 0), (0, 0, 1), (1, 0, 1), (1, 1, 1)][min(3, 4 * i // budget)]))
    best, tried, found_at = None, 0, None
    for (nrows, choice, fl, so, sp), pad in queue:
        if found_at is not None and tried > found_at + budget // 2:
            break
        rows = place(cell, name, choice=choice, flips=[(fl >> b) & 1 for b in range(48)], stage_order=so,
                     nrows=nrows, split=sp, pad=pad)
        area = len(rows) * len(rows[0][0])
        if best is not None and area >= best[0]:
            continue
        outer = None if tried % 2 == 0 else {(d, c[d]): bool(rnd.getrandbits(1)) for r in rows for c in r[0]
                                              for d in (0, 1)}
        tried += 1
        r = route_pf(rows, pins_all, outer=outer, iters=40)
        if r:
            best = (area, rows, r)
            found_at = found_at if found_at is not None else tried
    if best is None:
        return None
    area, rows, (R, contacts, term) = best
    ntr = sum(len(stage_networks(s, i)[0]) * 2 for i, s in enumerate(cell["stages"]))
    meta = dict(name=f"{name}_{w}_{vt}", width_cpp=len(rows[0][0]), rows=len(rows), inputs=cell["inputs"],
                outputs=cell["outputs"], function=cell["function"], seq=cell.get("seq"), transistors=ntr,
                tries=tried)
    if dry:
        return meta
    W, HH, pins = emit(name, cell, rows, R, contacts, w, vt, outdir)
    if [p for p in cell["inputs"] + cell["outputs"] if p not in pins]:
        return None
    meta.update(area_um2=round(W * HH * 0.0005 ** 2, 6), W=W, HH=HH, pins=pins)
    return meta


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--w", default="w31")
    ap.add_argument("--vt", default="lvt")
    ap.add_argument("--out", required=True)
    ap.add_argument("--budget", type=int, default=60)
    ap.add_argument("--rows", default="1,2", help="row counts to try, e.g. 2 for double height only")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("cells", nargs="*")
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    names = a.cells or list(CELLS)
    meta, cdl3, cdl4, lefs = {}, [], [], []
    for n in names:
        r = generate(f"gt2_6tg_{n}", CELLS[n], a.w, a.vt, out, budget=a.budget, seed=a.seed,
                     nrows_options=tuple(int(x) for x in a.rows.split(",")))
        if r is None:
            print(f"{n}: FAILED to route", flush=True)
            continue
        meta[r["name"]] = r
        cdl3.append(cdl(f"gt2_6tg_{n}", CELLS[n], a.w, a.vt, False))
        cdl4.append(cdl(f"gt2_6tg_{n}", CELLS[n], a.w, a.vt, True))
        lefs.append(lef(f"gt2_6tg_{n}", a.w, a.vt, r["W"], r["HH"], r["pins"], CELLS[n]["inputs"], CELLS[n]["outputs"]))
        print(f"{n}: {r['rows']} row(s) x {r['width_cpp']} CPP = {r['area_um2']} um2, {r['transistors']} T, "
              f"tries {r['tries']}", flush=True)
    hdr = (f"* Generated cells for the GT2N 2 nm template ({a.w} {a.vt}). "
           f"Layouts unverified against the official ICV deck.\n")
    (out / f"gt2_6tg_cells_{a.w}_{a.vt}.cdl").write_text(hdr + "\n".join(cdl3))
    (out / f"gt2_6tg_cells_{a.w}_{a.vt}_4n.cdl").write_text(hdr + "\n".join(cdl4))
    (out / f"gt2_6tg_cells_{a.w}_{a.vt}.lef").write_text(
        f"# {hdr[2:]}VERSION 5.8 ;\nBUSBITCHARS \"[]\" ;\nDIVIDERCHAR \"/\" ;\n\n" + "\n".join(lefs) + "\nEND LIBRARY\n")
    (out / f"gt2_6tg_cells_{a.w}_{a.vt}.json").write_text(json.dumps(meta, indent=1))


if __name__ == "__main__":
    main()
