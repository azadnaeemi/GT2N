#!/usr/bin/env python3
"""Cell characterisation for GT2N (ngspice + OSDI BSIM-CMG 111.2.1).

Every number this produces is MEASURED in ngspice on the GT2N CDL
(pre-layout unless a parasitic netlist is supplied) with the GT2N tt model cards.

The shipped library is the template: its arcs, index_1/index_2 points, thresholds
(input/output 50 %, slew 30-70 %, linear driver ramp = slew / 0.4) and units
(ps, pF, pJ, uW) are reused so tables line up point by point.

  gt2char.py --lib <template.lib> --models m.inc --cells c.sp --vdd 0.7 --osdi bsimcmg.osdi
            --out results.json [--jobs 16] cell [cell ...]

Conventions (stated, not taken from GT2N, whose tool settings are not published):
  delay       input 50 % -> output 50 %
  transition  output 30 -> 70 % (stored unscaled, slew_derate 1)
  internal    E_vdd over the edge window, minus leakage over the window; for a rising
              output also minus C_load * VDD^2 (energy delivered to the load). pJ.
  pin cap     |charge drawn from the input source over the edge| / VDD, averaged over
              rise and fall, at a mid-table slew and the minimum load. pF.
  leakage     DC, mean over all input states (sequential: over D/CLK/Q states). uW. Latches and ICGs: the stored
              value is set first (transparent, data at its final value), then the enable moves to its final
              level and i(vdd) is averaged after settling; a plain DC solve can land on the latch's metastable
              point and report crowbar current.
  setup/hold  bisection to 0.25 ps; pass = Q settles to the new value with CLK->Q at
              most 10 % above its large-margin value (setup) / Q glitch below 10 % VDD (hold).
"""
import argparse
import itertools
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from multiprocessing import Pool
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import liberty  # noqa: E402

PS = 1e-12
PF = 1e-12
SLEW_FRAC = 0.4  # 30-70 % of the swing
ENV = {}


# ---------------------------------------------------------------- spice plumbing
def header(env):
    return (f"* GT2N cell characterisation (ngspice)\n"
            f".control\npre_osdi {env['osdi']}\n.endc\n"
            f".include {env['models']}\n.include {env['cells']}\n"
            + "".join(f".include {p}\n" for p in env.get("extra", []))
            + f".temp {env['temp']}\n"
            f".option tnom=25 reltol={env['reltol']} abstol=1e-14 vntol=1e-7 chgtol=1e-20 "
            f"method=gear maxord=2 gmin=1e-15\n")


def run_spice(net, want, _retry=True):
    out, log = _run_spice(net, want)
    if _retry and want - set(out) and "method=gear" in net:
        # one retry with looser solver settings (timestep-too-small on very long, heavily loaded windows)
        net2 = net.replace("method=gear maxord=2", "method=trap").replace(f"reltol={ENV['reltol']}", "reltol=1e-3")
        out2, log2 = _run_spice(net2, want)
        if len(out2) > len(out):
            return out2, log2
    return out, log


def _run_spice(net, want):
    with tempfile.NamedTemporaryFile("w", suffix=".sp", delete=False, dir=ENV.get("tmp")) as f:
        f.write(net)
        fn = f.name
    try:
        r = subprocess.run(["ngspice", "-b", fn], capture_output=True, text=True, timeout=600,
                           env={**os.environ, "OMP_NUM_THREADS": "1"})   # one thread per job
    finally:
        os.unlink(fn)
    out = {}
    for ln in r.stdout.splitlines():
        m = re.match(r"^\s*(\w+)\s*=\s*([-+0-9.eE]+)", ln)
        if m and m.group(1).lower() in want:
            out[m.group(1).lower()] = float(m.group(2))
    return out, r.stdout + "\n[stderr]\n" + r.stderr[-1500:]


def pwl(points):
    return "PWL(" + " ".join(f"{t:.6e} {v:.6e}" for t, v in points) + ")"


# ---------------------------------------------------------------- logic helpers
def logic_fn(expr, pins):
    """Liberty function -> callable on 0/1 ints. Python's & > ^ > | precedence matches Liberty's;
    '!x' becomes '(1-x)'-style via '1-' (binds tighter than ^ and |)."""
    e = re.sub(r"\s+", "", expr).replace("*", "&").replace("+", "|").replace("!", "1-")
    code = compile(e, "<fn>", "eval")
    return lambda env: int(eval(code, {}, {k: int(v) for k, v in env.items()})) & 1


def sensitising_vectors(fn, pins, rel):
    others = [p for p in pins if p != rel]
    vecs = []
    for bits in itertools.product([0, 1], repeat=len(others)):
        env = dict(zip(others, bits))
        env[rel] = 0
        y0 = fn(env)
        env[rel] = 1
        y1 = fn(env)
        if y0 != y1:
            vecs.append((dict(zip(others, bits)), y1 > y0))
    return vecs


def full_table_vectors(vecs):
    """Vector indices that get full tables: the first vector of each unateness (non-unate pins such as
    xor/xnor inputs and the mux select get one table per sense, as the GT2N libs list them)."""
    out, seen = set(), set()
    for vi, (_, pos) in enumerate(vecs):
        if pos not in seen:
            seen.add(pos)
            out.add(vi)
    return out


def vector_for_sense(fn, ins, rel, sense):
    """Index of the full-table vector matching a liberty timing_sense (None: first vector)."""
    vecs = sensitising_vectors(fn, ins, rel)
    if sense in ("positive_unate", "negative_unate"):
        want = sense == "positive_unate"
        for vi, (_, pos) in enumerate(vecs):
            if pos == want:
                return vi
    return 0


# ---------------------------------------------------------------- combinational arcs
def window_len(slew_ps, load_pf, r_est):
    rt = slew_ps / SLEW_FRAC * PS
    return 2 * rt + 8 * r_est * load_pf * PF + 300 * PS


def port_nodes(ports):
    """Subckt port order -> testbench nodes (each pin's node carries its own name; vss -> 0)."""
    return " ".join("0" if p.lower() == "vss" else p for p in ports)


def comb_point(args):
    """One (arc, slew, load): input edge up then down. Returns delays/transitions/energies."""
    cell, ports, pins, out_pin, rel, side, pos_unate, slew, load, vdd, r_est = args
    rt = slew / SLEW_FRAC * PS
    T = window_len(slew, load, r_est)
    t0 = 20 * PS
    vh = vdd / 2
    lo, hi = 0.3 * vdd, 0.7 * vdd
    pts = [(0, 0), (t0, 0), (t0 + rt, vdd), (t0 + T, vdd), (t0 + T + rt, 0), (t0 + 2 * T, 0)]
    nodes = port_nodes(ports)
    src = []
    for p in pins:
        if p == rel:
            src.append(f"vin_{p} {p} 0 {pwl(pts)}")
        else:
            src.append(f"v_{p} {p} 0 {vdd * side[p]}")
    o1 = "RISE" if pos_unate else "FALL"   # output edge for input rise
    o2 = "FALL" if pos_unate else "RISE"
    a1, b1 = (lo, hi) if pos_unate else (hi, lo)
    a2, b2 = (hi, lo) if pos_unate else (lo, hi)
    tmax = T / 3000
    net = header(ENV) + f"""
vdd vdd 0 {vdd}
{chr(10).join(src)}
xdut {nodes} {cell}
cl {out_pin} 0 {load * PF:.6e}
.tran {min(0.05 * PS, tmax):.4e} {t0 + 2 * T:.6e} 0 {tmax:.4e}
.meas tran d1 TRIG v({rel}) VAL={vh} RISE=1 TARG v({out_pin}) VAL={vh} {o1}=1
.meas tran s1 TRIG v({out_pin}) VAL={a1} {o1}=1 TARG v({out_pin}) VAL={b1} {o1}=1
.meas tran d2 TRIG v({rel}) VAL={vh} FALL=1 TARG v({out_pin}) VAL={vh} {o2}=1
.meas tran s2 TRIG v({out_pin}) VAL={a2} {o2}=1 TARG v({out_pin}) VAL={b2} {o2}=1
.meas tran e1 INTEG i(vdd) FROM={t0:.6e} TO={t0 + T:.6e}
.meas tran e2 INTEG i(vdd) FROM={t0 + T:.6e} TO={t0 + 2 * T:.6e}
.meas tran l1 AVG i(vdd) FROM={t0 + 0.97 * T:.6e} TO={t0 + T:.6e}
.meas tran l2 AVG i(vdd) FROM={t0 + 1.97 * T:.6e} TO={t0 + 2 * T:.6e}
.meas tran q1 INTEG i(vin_{rel}) FROM={t0:.6e} TO={t0 + T:.6e}
.meas tran q2 INTEG i(vin_{rel}) FROM={t0 + T:.6e} TO={t0 + 2 * T:.6e}
.end
"""
    m, log = run_spice(net, {"d1", "s1", "d2", "s2", "e1", "e2", "l1", "l2", "q1", "q2"})
    if len(m) < 10:
        return {"err": log[-2000:]}
    # supply current is negative when delivering; energy = -vdd*integral
    e1 = -vdd * m["e1"] - (-vdd * m["l1"]) * T
    e2 = -vdd * m["e2"] - (-vdd * m["l2"]) * T
    cv2 = load * PF * vdd * vdd
    r = {}
    out_r_edge = 1 if pos_unate else 2   # which window has the rising output
    d = {1: m["d1"], 2: m["d2"]}
    s = {1: m["s1"], 2: m["s2"]}
    e = {1: e1, 2: e2}
    rw, fw = (1, 2) if pos_unate else (2, 1)
    r["cell_rise"] = d[rw] / PS
    r["cell_fall"] = d[fw] / PS
    r["rise_transition"] = s[rw] / PS
    r["fall_transition"] = s[fw] / PS
    r["rise_power_raw"] = e[rw] / 1e-12      # pJ, before subtracting C V^2
    r["rise_power"] = (e[rw] - cv2) / 1e-12
    r["fall_power"] = e[fw] / 1e-12
    r["cap_rise"] = abs(m["q1"]) / vdd / PF   # input rising edge
    r["cap_fall"] = abs(m["q2"]) / vdd / PF
    return r


def hidden_point(args):
    """Input toggles without output change (input-pin internal power)."""
    cell, ports, pins, out_pin, rel, side, slew, vdd = args
    rt = slew / SLEW_FRAC * PS
    T = 2 * rt + 300 * PS
    t0 = 20 * PS
    pts = [(0, 0), (t0, 0), (t0 + rt, vdd), (t0 + T, vdd), (t0 + T + rt, 0), (t0 + 2 * T, 0)]
    nodes = port_nodes(ports)
    src = [f"vin_{p} {p} 0 {pwl(pts)}" if p == rel else f"v_{p} {p} 0 {vdd * side[p]}" for p in pins]
    tmax = T / 3000
    net = header(ENV) + f"""
vdd vdd 0 {vdd}
{chr(10).join(src)}
xdut {nodes} {cell}
cl {out_pin} 0 1e-15
.tran {tmax:.4e} {t0 + 2 * T:.6e} 0 {tmax:.4e}
.meas tran e1 INTEG i(vdd) FROM={t0:.6e} TO={t0 + T:.6e}
.meas tran e2 INTEG i(vdd) FROM={t0 + T:.6e} TO={t0 + 2 * T:.6e}
.meas tran l1 AVG i(vdd) FROM={t0 + 0.9 * T:.6e} TO={t0 + T:.6e}
.meas tran l2 AVG i(vdd) FROM={t0 + 1.9 * T:.6e} TO={t0 + 2 * T:.6e}
.end
"""
    m, log = run_spice(net, {"e1", "e2", "l1", "l2"})
    if len(m) < 4:
        return {"err": log[-1500:]}
    return {"rise_power": (-vdd * m["e1"] + vdd * m["l1"] * T) / 1e-12,
            "fall_power": (-vdd * m["e2"] + vdd * m["l2"] * T) / 1e-12}


def leak_point(args):
    cell, ports, pins, out_pin, vec, vdd = args
    nodes = port_nodes(ports)
    src = [f"v_{p} {p} 0 {vdd * vec[p]}" for p in pins]
    net = header(ENV) + f"""
vdd vdd 0 {vdd}
{chr(10).join(src)}
xdut {nodes} {cell}
.control
op
print i(vdd)
.endc
.end
"""
    m, log = run_spice(net, set())
    mm = re.search(r"i\(vdd\)\s*=\s*([-+0-9.eE]+)", log)
    if not mm:
        return {"err": log[-1500:]}
    return {"leak_uw": -float(mm.group(1)) * vdd / 1e-6}


# ---------------------------------------------------------------- sequential (dff, latch, icg)
# Per-cell port order and pin roles, filled by plan_cell before the worker pool forks:
#   SEQ[cell] = dict(ports=[...], clk="CLK"|"E", d="D"|"E", q="Q"|"GCLK")
SEQ = {}
LEGACY = dict(ports=["CLK", "D", "Q", "RESETN", "SETN", "vdd", "vss"], clk="CLK", d="D", q="Q")


def seq_nodes(cell):
    """xdut node list: the clock pin -> node CLK, data pin -> D, output -> Q, vss -> 0."""
    sp = SEQ.get(cell, LEGACY)
    m = {sp["clk"]: "CLK", sp["d"]: "D", sp["q"]: "Q", "vss": "0"}
    return " ".join(m.get(p, p) for p in sp["ports"]), sp["ports"]


def dff_net(cell, vdd, clk_pts, d_pts, load, meas, tstop, tmax, setn=None, resetn=None):
    nodes, ports = seq_nodes(cell)
    s = "" if "SETN" not in ports else (f"v_setn SETN 0 {vdd}" if setn is None else f"v_setn SETN 0 {pwl(setn)}")
    r = "" if "RESETN" not in ports else (f"v_resetn RESETN 0 {vdd}" if resetn is None else f"v_resetn RESETN 0 {pwl(resetn)}")
    return header(ENV) + f"""
vdd vdd 0 {vdd}
v_clk CLK 0 {pwl(clk_pts)}
v_d D 0 {pwl(d_pts)}
{s}
{r}
xdut {nodes} {cell}
cl Q 0 {load * PF:.6e}
.tran {min(0.05 * PS, tmax):.4e} {tstop:.6e} 0 {tmax:.4e}
{meas}
.end
"""


def dff_clk2q(args):
    """CLK rising -> Q, both Q directions, at (clk slew, load)."""
    cell, slew, load, vdd, r_est = args
    rt = slew / SLEW_FRAC * PS
    fast = 5 * PS
    T = window_len(slew, load, r_est) + 200 * PS
    t1 = 20 * PS
    # first edge loads D=0 -> Q=0; D rises; edge 2 (test) -> Q rise; D falls; edge 3 (test) -> Q fall
    t2 = t1 + max(400 * PS, T)             # CLK falls after edge 1 (Q must settle under the load)
    td1 = t2 + 5 * PS + 100 * PS           # D rises (after the fast first-edge fall)
    tc2 = td1 + 400 * PS                   # test edge 2 (CLK rise starts)
    tc2f = tc2 + T                         # CLK falls
    td2 = tc2f + rt + 100 * PS             # D falls (after the clock/enable is fully low: matters for latches)
    tc3 = td2 + 400 * PS                   # test edge 3
    tend = tc3 + T
    clk = [(0, 0), (t1, 0), (t1 + fast, vdd), (t2, vdd), (t2 + fast, 0), (tc2, 0), (tc2 + rt, vdd),
           (tc2f, vdd), (tc2f + rt, 0), (tc3, 0), (tc3 + rt, vdd), (tend, vdd)]
    d = [(0, 0), (td1, 0), (td1 + fast, vdd), (td2, vdd), (td2 + fast, 0), (tend, 0)]
    vh = vdd / 2
    lo, hi = 0.3 * vdd, 0.7 * vdd
    meas = f"""
.meas tran dr TRIG v(CLK) VAL={vh} RISE=1 TD={tc2 - 10 * PS:.6e} TARG v(Q) VAL={vh} RISE=1 TD={tc2 - 10 * PS:.6e}
.meas tran sr TRIG v(Q) VAL={lo} RISE=1 TD={tc2:.6e} TARG v(Q) VAL={hi} RISE=1 TD={tc2:.6e}
.meas tran df TRIG v(CLK) VAL={vh} RISE=1 TD={tc3 - 10 * PS:.6e} TARG v(Q) VAL={vh} FALL=1 TD={tc3 - 10 * PS:.6e}
.meas tran sf TRIG v(Q) VAL={hi} FALL=1 TD={tc3:.6e} TARG v(Q) VAL={lo} FALL=1 TD={tc3:.6e}
.meas tran er INTEG i(vdd) FROM={tc2:.6e} TO={tc2f:.6e}
.meas tran ef INTEG i(vdd) FROM={tc3:.6e} TO={tend:.6e}
.meas tran lr AVG i(vdd) FROM={tc2f - 0.03 * T:.6e} TO={tc2f:.6e}
.meas tran lf AVG i(vdd) FROM={tend - 0.03 * T:.6e} TO={tend:.6e}
"""
    tmax = T / 3000
    m, log = run_spice(dff_net(cell, vdd, clk, d, load, meas, tend, tmax),
                       {"dr", "sr", "df", "sf", "er", "ef", "lr", "lf"})
    if len(m) < 8:
        return {"err": log[-2000:]}
    cv2 = load * PF * vdd * vdd
    er = -vdd * m["er"] + vdd * m["lr"] * T
    ef = -vdd * m["ef"] + vdd * m["lf"] * T
    return {"cell_rise": m["dr"] / PS, "rise_transition": m["sr"] / PS,
            "cell_fall": m["df"] / PS, "fall_transition": m["sf"] / PS,
            "rise_power": (er - cv2) / 1e-12, "fall_power": ef / 1e-12, "rise_power_raw": er / 1e-12}


def dff_trial(cell, vdd, clk_slew, d_slew, d_rise, offset_ps, load):
    """D edge placed so that (t_clk50 - t_d50) = offset (setup sense). Returns (q_final_ok, clk2q_ps, q_glitch)."""
    rtc = clk_slew / SLEW_FRAC * PS
    rtd = d_slew / SLEW_FRAC * PS
    fast = 5 * PS
    t1 = 20 * PS
    t2 = t1 + 300 * PS
    tc = t2 + 700 * PS           # test clock edge start (D may move from t2+10 ps)
    tc50 = tc + rtc / 2
    td50 = tc50 - offset_ps * PS
    td = td50 - rtd / 2
    v0, v1 = (0, vdd) if d_rise else (vdd, 0)
    tend = tc + rtc + 700 * PS
    clk = [(0, 0), (t1, 0), (t1 + fast, vdd), (t2, vdd), (t2 + fast, 0), (tc, 0), (tc + rtc, vdd), (tend, vdd)]
    d = [(0, v0), (max(td, t2 + 10 * PS), v0), (max(td, t2 + 10 * PS) + rtd, v1), (tend, v1)]
    vh = vdd / 2
    edge = "RISE" if d_rise else "FALL"
    meas = f"""
.meas tran cq TRIG v(CLK) VAL={vh} RISE=1 TD={t2 + 20 * PS:.6e} TARG v(Q) VAL={vh} {edge}=1 TD={t2 + 20 * PS:.6e}
.meas tran qend FIND v(Q) AT={tend - 1 * PS:.6e}
.meas tran qmax MAX v(Q) FROM={t2 + 50 * PS:.6e} TO={tend:.6e}
.meas tran qmin MIN v(Q) FROM={t2 + 50 * PS:.6e} TO={tend:.6e}
"""
    m, log = run_spice(dff_net(cell, vdd, clk, d, load, meas, tend, 1.0 * PS), {"cq", "qend", "qmax", "qmin"})
    return m


def dff_setup(args):
    cell, clk_slew, d_slew, d_rise, vdd, load = args
    ref = dff_trial(cell, vdd, clk_slew, d_slew, d_rise, 500, load)
    if "cq" not in ref:
        return {"err": "no ref"}
    limit = ref["cq"] * 1.10

    def ok(off):
        m = dff_trial(cell, vdd, clk_slew, d_slew, d_rise, off, load)
        want_hi = d_rise
        if "qend" not in m:
            return False
        good_end = m["qend"] > 0.9 * vdd if want_hi else m["qend"] < 0.1 * vdd
        return good_end and "cq" in m and m["cq"] <= limit

    lo, hi = -150.0, 300.0   # hi passes
    if not ok(hi):
        return {"err": "setup hi fails"}
    while hi - lo > 0.5:
        mid = (lo + hi) / 2
        if ok(mid):
            hi = mid
        else:
            lo = mid
    return {"value": hi, "ref_cq": ref["cq"] / PS}


def dff_hold(args):
    """Hold: data captured before the edge must survive a D change `h` ps after the edge.
    d_rise = constrained D edge (rise_constraint: D rises after CLK, Q must stay 0)."""
    cell, clk_slew, d_slew, d_rise, vdd, load = args

    def ok(h):
        # offset in setup sense = -h (D 50 % crosses h ps after CLK 50 %)
        m = dff_trial(cell, vdd, clk_slew, d_slew, d_rise, -h, load)
        if "qmax" not in m:
            return False
        if d_rise:   # Q held at 0
            return m["qmax"] < 0.1 * vdd
        return m["qmin"] > 0.9 * vdd

    lo, hi = -300.0, 300.0    # hi (late D change) passes
    if not ok(hi):
        return {"err": "hold hi fails"}
    while hi - lo > 0.5:
        mid = (lo + hi) / 2
        if ok(mid):
            hi = mid
        else:
            lo = mid
    return {"value": hi}


def gate_trial(cell, vdd, clk_slew, d_slew, d_rise, offset_ps, load, closing):
    """Latch (closing = enable falling) or ICG (closing = CLK rising, enable latched while CLK low).
    D/E edge with t_edge50 - t_d50 = offset. Returns final/peak output values and the clock-to-output delay."""
    rtc = clk_slew / SLEW_FRAC * PS
    rtd = d_slew / SLEW_FRAC * PS
    fast = 5 * PS
    v0, v1 = (0, vdd) if d_rise else (vdd, 0)
    vh = vdd / 2
    if closing == "latch":            # E high (transparent) from the start, closes at tc
        tc = 1000 * PS
        tend = tc + rtc + 700 * PS
        clk = [(0, vdd), (tc, vdd), (tc + rtc, 0), (tend, 0)]
    else:                             # ICG: CLK low (latch open), rises at tc, falls later
        tc = 1000 * PS
        tend = tc + rtc + 700 * PS
        clk = [(0, 0), (tc, 0), (tc + rtc, vdd), (tend, vdd)]
    tc50 = tc + rtc / 2
    td = tc50 - offset_ps * PS - rtd / 2
    if td < 100 * PS:                 # large offset or slow D slew: move the closing edge later, keep the offset exact
        sh = 150 * PS - td
        tc, tend, tc50, td = tc + sh, tend + sh, tc50 + sh, td + sh
        clk = [(t + sh if i else t, v) for i, (t, v) in enumerate(clk)]
    d = [(0, v0), (td, v0), (td + rtd, v1), (tend, v1)]
    meas = f"""
.meas tran qend FIND v(Q) AT={tend - 1 * PS:.6e}
.meas tran qmax MAX v(Q) FROM={tc:.6e} TO={tend:.6e}
.meas tran qmin MIN v(Q) FROM={tc:.6e} TO={tend:.6e}
.meas tran cq TRIG v(CLK) VAL={vh} RISE=1 TD={tc - 10 * PS:.6e} TARG v(Q) VAL={vh} RISE=1 TD={tc - 10 * PS:.6e}
"""
    m, log = run_spice(dff_net(cell, vdd, clk, d, load, meas, tend, 1.0 * PS), {"qend", "qmax", "qmin"})
    return m


def gate_constraint(args):
    """setup / hold by bisection for latches (vs enable falling) and ICGs (enable vs CLK rising).
    Pass criteria: latch setup: Q ends at the new D; latch hold: Q ends at the old D.
    ICG setup, E rising: GCLK pulses (peak > 90 % VDD); E falling: no pulse (peak < 10 %).
    ICG hold, E rising after CLK: no pulse; E falling after CLK: full pulse."""
    cell, clk_slew, d_slew, d_rise, vdd, load, kind, closing = args

    def ok(off):
        m = gate_trial(cell, vdd, clk_slew, d_slew, d_rise, off, load, closing)
        if "qend" not in m:
            return False
        if closing == "latch":
            new_hi = d_rise
            if kind == "setup":
                return m["qend"] > 0.9 * vdd if new_hi else m["qend"] < 0.1 * vdd
            return m["qend"] < 0.1 * vdd if new_hi else m["qend"] > 0.9 * vdd
        pulse = m["qmax"] > 0.9 * vdd
        if kind == "setup":
            return pulse if d_rise else m["qmax"] < 0.1 * vdd
        return (m["qmax"] < 0.1 * vdd) if d_rise else pulse

    if kind == "setup":
        lo, hi = -150.0, 300.0
        while not ok(hi):             # slow corners (e.g. 0.5 V HVT, slowest slews) can need more than 300 ps
            if hi >= 2400:
                return {"err": "setup hi fails"}
            lo, hi = hi, hi * 2
        while hi - lo > 0.5:
            mid = (lo + hi) / 2
            if ok(mid):
                hi = mid
            else:
                lo = mid
        return {"value": hi}
    lo, hi = -300.0, 300.0           # hold: late change (offset = -h) passes for large h
    if not ok(-hi):
        return {"err": "hold hi fails"}
    while hi - lo > 0.5:
        mid = (lo + hi) / 2
        if ok(-mid):
            hi = mid
        else:
            lo = mid
    return {"value": hi}


def dff_pincap(args):
    """Charge drawn by pin `pin` on a rise+fall ramp while the flop holds state."""
    cell, pin, slew, vdd = args
    rt = slew / SLEW_FRAC * PS
    t0 = 400 * PS   # (also measures the pin's internal energy: Q does not switch)
    T = 2 * rt + 400 * PS
    fast = 5 * PS
    base = {"CLK": 0, "D": 0, "RESETN": 1, "SETN": 1}
    clk = [(0, 0), (20 * PS, 0), (20 * PS + fast, vdd), (200 * PS, vdd), (200 * PS + fast, 0)]
    srcs = []
    nodes, ports = seq_nodes(cell)
    sp = SEQ.get(cell, LEGACY)
    role = {sp["clk"]: "CLK", sp["d"]: "D"}
    pin = role.get(pin, pin)
    for p in [x for x in ["CLK", "D", "RESETN", "SETN"] if x in ("CLK", "D") or x in ports]:
        if p == pin:
            v0 = vdd * base[p]
            v1 = vdd - v0
            pts = [(0, v0), (t0, v0), (t0 + rt, v1), (t0 + T, v1), (t0 + T + rt, v0), (t0 + 2 * T, v0)]
            if p == "CLK":
                pts = clk + [(t0, 0), (t0 + rt, vdd), (t0 + T, vdd), (t0 + T + rt, 0), (t0 + 2 * T, 0)]
            srcs.append(f"vin_{p} {p} 0 {pwl(pts)}")
        elif p == "CLK":
            srcs.append(f"vin_CLK CLK 0 {pwl(clk)}")
        else:
            srcs.append(f"vin_{p} {p} 0 {vdd * base[p]}")
    net = header(ENV) + f"""
vdd vdd 0 {vdd}
{chr(10).join(srcs)}
xdut {nodes} {cell}
cl Q 0 1e-15
.tran 0.05p {t0 + 2 * T:.6e} 0 0.5p
.meas tran q1 INTEG i(vin_{pin}) FROM={t0:.6e} TO={t0 + T:.6e}
.meas tran q2 INTEG i(vin_{pin}) FROM={t0 + T:.6e} TO={t0 + 2 * T:.6e}
.meas tran e1 INTEG i(vdd) FROM={t0:.6e} TO={t0 + T:.6e}
.meas tran e2 INTEG i(vdd) FROM={t0 + T:.6e} TO={t0 + 2 * T:.6e}
.meas tran l1 AVG i(vdd) FROM={t0 + 0.9 * T:.6e} TO={t0 + T:.6e}
.meas tran l2 AVG i(vdd) FROM={t0 + 1.9 * T:.6e} TO={t0 + 2 * T:.6e}
.end
"""
    m, log = run_spice(net, {"q1", "q2", "e1", "e2", "l1", "l2"})
    if len(m) < 6:
        return {"err": log[-1500:]}
    return {"cap_rise": abs(m["q1"]) / vdd / PF, "cap_fall": abs(m["q2"]) / vdd / PF,
            "rise_power": (-vdd * m["e1"] + vdd * m["l1"] * T) / 1e-12,
            "fall_power": (-vdd * m["e2"] + vdd * m["l2"] * T) / 1e-12}


def gate_leak(args, edge=20 * PS):
    """Leakage of one latch / ICG input state with the stored value defined (see the module docstring). Transparent
    states: plain DC. Holding states: transparent for 200 ps with the data at its final value, then the enable moves
    to its holding level (edge 20 ps; one retry at 100 ps); i(vdd) averaged over the last 10 % of a 10 ms settle."""
    cell, ports, pins, out_pin, vec, vdd, en, transparent = args
    if vec[en] == transparent:      # transparent: the stored value follows the data input, a DC solve is defined
        return leak_point((cell, ports, pins, out_pin, vec, vdd))
    nodes = port_nodes(ports)
    T = 10e-3       # settle for 10 ms: internal nodes of HVT cells at -40 C charge through pA (time constants ~10-100 us)
    src = []
    for p in pins:
        if p == en:
            a, b = vdd * transparent, vdd * vec[p]
            src.append(f"v_{p} {p} 0 {pwl([(0, a), (200 * PS, a), (200 * PS + edge, b), (T, b)])}")
        else:
            src.append(f"v_{p} {p} 0 {vdd * vec[p]}")
    net = header(ENV) + f"""
vdd vdd 0 {vdd}
{chr(10).join(src)}
xdut {nodes} {cell}
.tran {1 * PS:.4e} {T:.6e} 0 {T / 50:.4e}
.meas tran il AVG i(vdd) FROM={0.9 * T:.6e} TO={T:.6e}
.end
"""
    m, log = run_spice(net, {"il"})
    if "il" not in m:
        if edge < 100 * PS:
            return gate_leak(args, 100 * PS)
        return {"err": log[-1500:]}
    return {"leak_uw": -m["il"] * vdd / 1e-6}


def dff_leak(args):
    cell, clk, dval, qval, vdd = args
    fast = 5 * PS
    # load Q=qval with an edge, then set CLK/D, wait, measure
    pts_c = [(0, 0), (20 * PS, 0), (20 * PS + fast, vdd), (300 * PS, vdd), (300 * PS + fast, vdd * clk),
             (3000 * PS, vdd * clk)]
    pts_d = [(0, vdd * qval), (320 * PS, vdd * qval), (320 * PS + fast, vdd * dval), (3000 * PS, vdd * dval)]
    meas = f".meas tran il AVG i(vdd) FROM=2500p TO=3000p\n.meas tran qv FIND v(Q) AT=2990p\n"
    m, log = run_spice(dff_net(cell, vdd, pts_c, pts_d, 0.001, meas, 3000 * PS, 2 * PS), {"il", "qv"})
    if "il" not in m:
        return {"err": log[-1500:]}
    return {"leak_uw": -m["il"] * vdd / 1e-6, "q": m["qv"]}


# ---------------------------------------------------------------- driver
def cell_pins(cg):
    ins, outs = [], []
    for p in cg.groups("pin"):
        d = p.attr("direction")
        if d == "internal":
            continue
        (outs if d == "output" else ins).append(p.arg)
    return ins, outs


def subckt_ports(cells_sp, name):
    for ln in Path(cells_sp).read_text().splitlines():
        t = ln.split()
        if len(t) > 1 and t[0].lower() == ".subckt" and t[1] == name:
            return t[2:]
    return []


PLAN = {"pick_s": None, "pick_l": None, "cons_pick": None, "scale": 1.0}


def arc_rel(outs, out, rel):
    """Result-key field for an arc: the related pin, prefixed with the output on multi-output cells."""
    return rel if len(outs) == 1 else f"{out}/{rel}"


def plan_gated(cg, name, ports, ins, outs, vdd, r_est, S, Lo, C):
    """Latch (enable E, data D, output Q) and integrated clock gate (CLK, E -> GCLK, latch_posedge)."""
    tasks = []
    icg = bool(cg.attr("clock_gating_integrated_cell"))
    clk, dat, q = ("CLK", "E", outs[0]) if icg else ("E", "D", outs[0])
    SEQ[name] = dict(ports=ports, clk=clk, d=dat, q=q)
    op = cg.group("pin", q)
    for tm in op.groups("timing"):
        rel = tm.attr("related_pin")
        tt = tm.attr("timing_type") or "combinational"
        i1, i2, _ = liberty.table(tm.group("cell_rise") or tm.group("cell_fall"))
        i1, i2 = S(i1), Lo(i2)
        for s_ in i1:
            for c in i2:
                if tt == "rising_edge":          # latch E -> Q: same stimulus as a flop's CLK -> Q
                    tasks.append((("clk2q", s_, c), dff_clk2q, (name, s_, c, vdd, r_est)))
                else:                            # transparent D -> Q (latch) / CLK -> GCLK (ICG, E held 1)
                    side = {x: 1 for x in ins if x != rel}
                    tasks.append((("arc", rel, 0, s_, c), comb_point,
                                  (name, ports, ins, q, rel, side, True, s_, c, vdd, r_est)))
    dp = cg.group("pin", dat)
    for t in dp.groups("timing"):
        tt = t.attr("timing_type")
        for kind in ("rise_constraint", "fall_constraint"):
            i1, i2, _ = liberty.table(t.group(kind))
            if PLAN["cons_pick"]:
                i1, i2 = C(i1), C(i2)
            for ds in i1:
                for cs in i2:
                    tasks.append(((tt, kind, ds, cs), gate_constraint,
                                  (name, cs, ds, kind == "rise_constraint", vdd, 0.001,
                                   "setup" if tt.startswith("setup") else "hold", "icg" if icg else "latch")))
    cp = cg.group("pin", clk).groups("internal_power")
    ps = S(liberty.table(cp[0].group("rise_power"))[0]) if cp else [28.57 * PLAN["scale"]]
    for p in (clk, dat):
        for s_ in ps:
            tasks.append((("cap", p, s_), dff_pincap, (name, p, s_, vdd)))
    for bits in itertools.product([0, 1], repeat=len(ins)):
        tasks.append((("leak",) + bits, gate_leak, (name, ports, ins, q, dict(zip(ins, bits)), vdd, clk, 0 if icg else 1)))
    return tasks


def _sel(vals, pick, scale=1.0):
    v = [vals[i] for i in pick] if pick else list(vals)
    return [round(x * scale, 4) if scale != 1.0 else x for x in v]


def plan_cell(cg, vdd, cells_sp, r_est, cons_subset=False):
    name = cg.arg
    ports = subckt_ports(cells_sp, name)
    ins, outs = cell_pins(cg)
    tasks = []
    k = PLAN["scale"]
    r_est = r_est * k
    S = lambda v: _sel(v, PLAN["pick_s"], k)      # slews: picked, scaled to this voltage
    Lo = lambda v: _sel(v, PLAN["pick_l"])        # loads: picked
    C = lambda v: _sel(v, PLAN["cons_pick"], k)   # constraint slews
    if not outs:   # physical-only cell (filler, tap, decap): leakage only, if it has a netlist
        return [(("leak",), leak_point, (name, ports, [], None, {}, vdd))] if ports else []
    if cg.group("latch") or cg.attr("clock_gating_integrated_cell"):
        return plan_gated(cg, name, ports, ins, outs, vdd, r_est, S, Lo, C)
    if cg.group("ff"):
        SEQ[name] = dict(ports=ports, clk="CLK", d="D", q="Q")
        q = cg.group("pin", "Q")
        tm = [t for t in q.groups("timing") if t.attr("timing_type") == "rising_edge"][0]
        i1, i2, _ = liberty.table(tm.group("cell_rise"))
        i1, i2 = S(i1), Lo(i2)
        for s in i1:
            for c in i2:
                tasks.append((("clk2q", s, c), dff_clk2q, (name, s, c, vdd, r_est)))
        dpin = cg.group("pin", "D")
        for t in dpin.groups("timing"):
            tt = t.attr("timing_type")
            fnc = dff_setup if tt.startswith("setup") else dff_hold
            for kind in ("rise_constraint", "fall_constraint"):
                i1, i2, _ = liberty.table(t.group(kind))
                if PLAN["cons_pick"]:
                    i1, i2 = C(i1), C(i2)
                sel1 = [i1[0], i1[len(i1) // 2], i1[-1]] if cons_subset else i1
                sel2 = [i2[0], i2[len(i2) // 2], i2[-1]] if cons_subset else i2
                for ds in sel1:
                    for cs in sel2:
                        tasks.append(((tt, kind, ds, cs), fnc, (name, cs, ds, kind == "rise_constraint", vdd, 0.001)))
        cp = cg.group("pin", "CLK").groups("internal_power")
        ps = S(liberty.table(cp[0].group("rise_power"))[0]) if cp else [28.57 * k]
        for p in [x for x in ["CLK", "D", "RESETN", "SETN"] if x in ports]:
            for s in (ps if p in ("CLK", "D") else [ps[len(ps) // 2]]):
                tasks.append((("cap", p, s), dff_pincap, (name, p, s, vdd)))
        for clk, dv, qv in itertools.product([0, 1], repeat=3):
            tasks.append((("leak", clk, dv, qv), dff_leak, (name, clk, dv, qv, vdd)))
        return tasks
    out = outs[0]
    for out in outs:
        op = cg.group("pin", out)
        fn = logic_fn(op.attr("function"), ins)
        done_rel = set()
        for tm in op.groups("timing"):
            rel = tm.attr("related_pin")
            if rel in done_rel:      # a second timing group for the same pin (e.g. xor: other sense)
                continue
            done_rel.add(rel)
            i1, i2, _ = liberty.table(tm.group("cell_rise") or tm.group("cell_fall"))
            i1, i2 = S(i1), Lo(i2)
            vecs = sensitising_vectors(fn, ins, rel)
            full = full_table_vectors(vecs)
            akey = arc_rel(outs, out, rel)
            for vi, (side, pos) in enumerate(vecs):
                pts = [(s, c) for s in i1 for c in i2] if vi in full else [(i1[len(i1) // 2], i2[len(i2) // 2])]
                for s, c in pts:
                    tasks.append((("arc", akey, vi, s, c), comb_point,
                                  (name, ports, ins, out, rel, side, pos, s, c, vdd, r_est)))
    out = outs[0]
    op = cg.group("pin", out)
    fn = logic_fn(op.attr("function"), ins)
    for p in ins:
        pg = cg.group("pin", p)
        ip = pg.groups("internal_power") if pg else []
        if ip:
            i1, _, _ = liberty.table(ip[0].group("rise_power"))
            i1 = S(i1)
            # a non-sensitising vector: output stays put
            others = [x for x in ins if x != p]
            for bits in itertools.product([0, 1], repeat=len(others)):
                env = dict(zip(others, bits))
                if fn({**env, p: 0}) == fn({**env, p: 1}):
                    for s in i1:
                        tasks.append((("hidden", p, s), hidden_point, (name, ports, ins, out, p, env, s, vdd)))
                    break
    for bits in itertools.product([0, 1], repeat=len(ins)):
        tasks.append((("leak",) + bits, leak_point, (name, ports, ins, out, dict(zip(ins, bits)), vdd)))
    return tasks


def _call(t):
    key, fnc, a = t
    try:
        return key, fnc(a)
    except Exception as e:  # keep the batch alive
        return key, {"err": repr(e)}


def init_env(env):
    ENV.update(env)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--lib", required=True)
    ap.add_argument("--models", required=True)
    ap.add_argument("--cells", required=True)
    ap.add_argument("--osdi", required=True)
    ap.add_argument("--extra", action="append", default=[], help="extra include (e.g. parasitic subckts)")
    ap.add_argument("--vdd", type=float, default=0.7)
    ap.add_argument("--temp", type=float, default=25)
    ap.add_argument("--reltol", type=float, default=1e-4)
    ap.add_argument("--r-est", type=float, default=12e3, help="window sizing only (ohm)")
    ap.add_argument("--jobs", type=int, default=os.cpu_count())
    ap.add_argument("--rename", default="", help="old=new cell-name suffix map, e.g. _w31_lvt=_w31_lvt")
    ap.add_argument("--out", required=True)
    ap.add_argument("--pick-slew", default="", help="indices of the template slew axis to use, e.g. 0,2,4,6,7")
    ap.add_argument("--pick-load", default="", help="indices of the template load axis to use")
    ap.add_argument("--cons-pick", default="", help="indices of the constraint slew axes, e.g. 0,4,7")
    ap.add_argument("--slew-scale", type=float, default=1.0,
                    help="multiply template slews (and the window-sizing R) by this, e.g. FO4(V)/FO4(0.7 V)")
    ap.add_argument("--only", default="", help="comma list of task kinds (arc,hidden,leak,clk2q,setup_rising,hold_rising,cap)")
    ap.add_argument("--cons-subset", action="store_true", help="setup/hold at 3x3 table points only")
    ap.add_argument("cellnames", nargs="+")
    a = ap.parse_args()
    env = {"osdi": a.osdi, "models": os.path.abspath(a.models), "cells": os.path.abspath(a.cells),
           "extra": [os.path.abspath(x) for x in a.extra], "temp": a.temp, "reltol": a.reltol,
           "tmp": os.environ.get("GT2CHAR_TMP")}
    init_env(env)
    pk = lambda t: [int(x) for x in t.split(",")] if t else None
    PLAN.update(pick_s=pk(a.pick_slew), pick_l=pk(a.pick_load), cons_pick=pk(a.cons_pick), scale=a.slew_scale)
    lib = liberty.parse(Path(a.lib).read_text())
    tasks = []
    for cn in a.cellnames:
        cg = lib.group("cell", cn)
        if cg is None:
            sys.exit(f"no cell {cn} in template")
        for key, fnc, args in plan_cell(cg, a.vdd, a.cells, a.r_est, a.cons_subset):
            if a.only and key[0] not in a.only.split(","):
                continue
            tasks.append(((cn,) + key, fnc, args))
    print(f"{len(tasks)} simulations on {a.jobs} jobs", flush=True)
    res = {}
    if os.path.exists(a.out + ".part"):      # resume: keep finished, error-free results
        for ln in open(a.out + ".part"):
            k, v = json.loads(ln)
            if "err" not in v:
                res[k] = v
        tasks = [t for t in tasks if "|".join(str(k) for k in t[0]) not in res]
        print(f"resuming: {len(res)} done, {len(tasks)} to run", flush=True)
    part = open(a.out + ".part", "a")
    with Pool(a.jobs, initializer=init_env, initargs=(env,)) as pool:
        for i, (key, r) in enumerate(pool.imap_unordered(_call, tasks, chunksize=1)):
            res["|".join(str(k) for k in key)] = r
            part.write(json.dumps(["|".join(str(k) for k in key), r]) + "\n")
            part.flush()
            if (i + 1) % 200 == 0:
                print(f"  {i + 1}/{len(tasks)}", flush=True)
    meta = {"vdd": a.vdd, "temp": a.temp, "slew_scale": a.slew_scale, "models": a.models, "cells": a.cells, "extra": a.extra,
            "label": "open-flow-characterised (measured, ngspice + OSDI BSIM-CMG 111.2.1)"}
    Path(a.out).write_text(json.dumps({"meta": meta, "res": res}, indent=0))
    nerr = sum(1 for v in res.values() if "err" in v)
    print(f"done, {nerr} errors")


if __name__ == "__main__":
    main()
