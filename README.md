# Automated emulation of network events in a virtual topology

Coursework for the Computer Networks course at the Ukrainian Catholic University.
Authors: Arsenii Stratiuk, Ivan Maksymchuk.

`labctl` plays realistic network events against an emulated routed network and measures how
routing and traffic react. An event is described as a real phenomenon, not as a loss rate: a
storm over a microwave hop, a dirty fiber connector, a vehicle driving away from its Wi-Fi access
point. Physical models turn the cause into link parameters over time, and one command deploys the
network, plays the events, measures, cleans up and writes a report.

## The lab

Five FRR routers (OSPF, optionally BFD) and two hosts in Containerlab, on one Linux machine.
Links are fiber, copper, microwave and LTE, each with a rate, delay and buffer emulated by
`tc netem`; a profile can turn any link into Wi-Fi.

```
            fiber 1G (10)          fiber 1G (10)
   h1 ── r1 ───────────── r2 ──────────────── r4 ── h2
          │ \               │ copper 100M (15)  / │
          │  \ microwave    │                  /  │
          │   \ 400M (20)   r3 ── microwave ──/   │
          │                      400M (20)        │
          └── LTE 20M (50) ── r5 ── LTE 20M (50) ─┘
```

Numbers in brackets are OSPF costs. Every experiment can run with default OSPF timers
(hello 10 s, dead 40 s), tuned timers (1 s / 3 s) or BFD (3 × 100 ms).

## Quick start

```bash
./setup/install.sh            # Docker, Containerlab, images, Python venv (pinned versions)
./setup/verify.sh             # checks the environment and runs a smoke test
.venv/bin/python -m pytest    # offline tests, about 10 s

.venv/bin/python -m labctl validate profiles/*.yaml
.venv/bin/python -m labctl run profiles/demo.yaml                     # about 2 minutes
.venv/bin/python -m labctl matrix experiments/blind-spot.yaml         # a whole experiment
```

Each run writes `runs/<timestamp>-<profile>/` with the raw logs and `report/index.html`.
Details and troubleshooting: [docs/INSTALL.md](docs/INSTALL.md).

## Repository

| Path | Contents |
|---|---|
| `lab/topology.yaml` | the network: nodes, links, media, OSPF costs and timer profiles |
| `labctl/` | the Python package: topology, faults, physical models, engine, traffic, collectors, reports |
| `profiles/` | event profiles, one real phenomenon each |
| `experiments/` | experiment matrices (profiles × variants × OSPF settings, repeated) |
| `results/` | summary of each experiment (mean, sd, min, max per event and metric), as CSV |
| `tests/` | pytest; tests that need a running lab are marked `lab` |
| `setup/` | install and verify scripts, pinned versions, an optional VM |
| `docs/` | documentation, below |

## Documentation

- [ARCHITECTURE.md](docs/ARCHITECTURE.md): how a run works, measurement accuracy, limits
- [CONTRACTS.md](docs/CONTRACTS.md): interfaces, profile format, log formats, metrics
- [MODELS.md](docs/MODELS.md): link media, CPU calibration, physical models and their sources
- [RESULTS.md](docs/RESULTS.md): what the experiments measured
- [INSTALL.md](docs/INSTALL.md): setting up a machine

## Main results

From 138 runs (mean of 3–5 repeats per cell; full tables in [RESULTS.md](docs/RESULTS.md)):

- A fiber cut is rerouted in 34 ms with any timers. A silent failure (link up, frames lost)
  lasts 35 s with default timers, 2–3 s with tuned timers and 0.3 s with BFD.
- After a 35 s black hole, TCP stays silent for another 25 s.
- OSPF keeps traffic on a degrading Wi-Fi link for 56 s. With the OSPF cost following the link's
  rate, traffic moves after 19 s.
- BFD declares Wi-Fi links down on normal roaming gaps; slow default timers ride out flapping
  links and short daemon hangs better.
- Without priority for routing traffic, overload drops the last adjacency (an 8 s outage instead
  of 0.6 s).
- On lossy radio, BBR keeps 91 % of its goodput, CUBIC 44 %.
