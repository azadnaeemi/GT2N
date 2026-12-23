# Open characterisation flow and generated cells for GT2N

A contribution to GT2N (BSD-3), self-contained in `experimental/openchar/`; nothing outside this folder is changed.
Everything here runs on open-source tools: ngspice with an OSDI build of BSIM-CMG, OpenVAF-Reloaded and KLayout.
It adds five things:

1. **Characterisation** (`flow/mkspice.py`, `gt2char.py`, `mklib.py`, `compare.py`, `summarize.py`,
   `pex.py`, `multivolt.py`): GT2N model cards to ngspice/OSDI, first-order RC extraction from GDS and the
   ITF, template-based Liberty characterisation (delay, transition, pin capacitance, internal power,
   leakage, setup/hold, latch and clock-gate checks), multi-voltage libraries and a point-by-point
   comparison against a reference Liberty.
2. **A cell generator** (`flow/cellgen.py`, `mktemplate.py`, `variants.py`): static-CMOS cells in the 6-track
   nanosheet template, single or double height, with GDS, CDL, LEF and Liberty skeletons.
3. **A KLayout DRC deck** (`flow/gt2n_fe.drc`, `drcsum.py`): about 60 front-end and M0/V0/M1 rules transcribed
   from the ICV runset. **Not verified against the official ICV deck.** On the shipped cells it flags the V0.M1.1
   enclosure in `gt2_6t_mux2_x1` reported in #20.
4. **A light LVS** (`flow/lvslite.py`): extracts devices and connectivity from the GDS and graph-matches
   them against the CDL. It is not the official LVS.
5. **Generated cells** (`cells/`): 13 cells × W31/W13 × LVT/SVT/HVT, with GDS, LEF, CDL (3- and
   4-terminal) and Liberty at tt 0.5/0.6/0.7/0.8/0.9 V 25 C, calibrated like the shipped libraries
   (effective NFIN 2 on W31, 2.23 on W13; see #30). Every cell matches its CDL in the light LVS and is clean on the deck
   above, except one SDCON.2 hit in each of three double-height cells (icg_x1, latch_x1, xnor2_x2). We believe that
   is a same-net false positive of the transcribed rule; the rule also fires on the shipped `gt2_6t_mux2_x1`. The Liberty files hold NLDM delay/transition/power and setup/hold tables only: no CCS or
   noise data, no recovery/removal or minimum-pulse-width checks.

## Requirements
- ngspice 42 or later. If ngspice is built with OpenMP, set `OMP_NUM_THREADS=1` when running parallel jobs.
- BSIM-CMG 111.2.1 Verilog-A compiled to OSDI with OpenVAF-Reloaded. Point `BSIMCMG_OSDI` at the `.osdi` file.
- Python 3.10+ and the `klayout` Python module.
- `GT2N_PDK` set to a GT2N checkout.

## Model-card conversion notes (`mkspice.py`)
- HSPICE `DEVTYPE` (1 = n, 0 = p) maps to the Verilog-A `TYPE` (1 / -1). Without this, every PMOS simulates as
  an NMOS.
- Quoted expressions such as `VSAT1="10**4.42"` are evaluated to numbers.
- `level`, `version`, `capmod`, `coremod`, `fech` and `prwg` are dropped. They are not 111.2.1 Verilog-A
  parameters, and the card values are defaults or have no effect with `rdsmod=0`.

## Validation against the shipped tt 0.7 V W31 LVT library (17 cells, every table point)
Run on the model cards and libraries at GT2N commit 5bc689f; the logic-device cards are unchanged on main since
(6d28c1e only adds SRAM-Vt cards).
With effective NFIN = 2 per device and first-order RC (see issue #30 on the NFIN the shipped libraries
correspond to), mean absolute errors are:
- delay: 2–10% for x1/x2 logic and DFF CLK→Q;
- transition: 2–10% for x1/x2 cells;
- hold: 3.8 ps; setup: +7 to +8 ps (the pass criterion here is a 10% CLK→Q push-out);
- pin capacitance: 6–22%; cycle energy: 11–34%.

Larger drives (x3–x12) are 8–21% fast on delay, because the extracted reference cells carry about
120 Ω of shared resistance that first-order extraction does not reproduce. Leakage follows no single
state-averaging rule in the shipped libraries, so it is reported but not calibrated. Leakage is the mean over input states;
for latches and clock gates the stored value is set first (a plain DC solve of a holding latch can converge to its
metastable point).

With the cards at NFIN = 3 as shipped, the flow runs about 28% faster than the shipped libraries.

## Generated cells and their limits
nand3_x2, nor3_x2, aoi21_x2, oai21_x2, aoi22_x2, aoi222_x1, maj3_x1, ha_x1, xor2_x2, xnor2_x2, latch_x1
(transparent while E is high) and icg_x1 / icg_x2 (latch-based positive-edge clock gates, Liberty
`clock_gating_integrated_cell : latch_posedge`). They are named `gt2_6tg_*` (g = generated) to keep them apart
from the original cells and from other contributed libraries. ha_x1 and icg_x2 were routed with the generator's
flexible source/drain-contact option (`CG_FLEX=1`).

The template has gate contacts on one M0 track only, so cells with more than one stage need double height.
Single-stage cells come out as dense as the original cells. Multi-stage cells are 1.8–2.7× the area a hand
layout would need: this is a router limit, not a template limit.

Limits, in short:
- the DRC deck is a transcription, not verified against ICV;
- lvslite is a light device/connectivity match, not the official LVS;
- parasitics are first-order ITF RC (modelled), not signoff extraction;
- every number is a simulation on the GT2N model cards; none comes from silicon.

## Usage (sketch)
```
cd experimental/openchar
export GT2N_PDK=$(git rev-parse --show-toplevel) BSIMCMG_OSDI=/path/to/bsimcmg.osdi
python3 flow/mkspice.py ...                     # cards -> sp/models_<w>_<vt>.inc, CDL -> instances
python3 flow/pex.py <cell.gds> <out.sp> lvt --nfin 2 --cdl <cells.cdl> <cell>
python3 flow/gt2char.py --lib <template.lib> --models sp/models_w31_lvt.inc --cells pex.sp \
    --osdi $BSIMCMG_OSDI --vdd 0.7 --out res.json <cells...>
python3 flow/mklib.py <template.lib> <out.lib> <libname> 0.7 res.json
python3 flow/compare.py ...                     # error table against a reference Liberty
klayout -b -r flow/gt2n_fe.drc -rd input=<cell.gds> -rd report=<out.lyrdb>
```
Each script's docstring gives its exact arguments.

## Licence
BSD-3 (see LICENSE). GT2N cell netlists, layouts and model cards remain under GT2N's own licence.
