# Architecture, accuracy and limits

An overview of `labctl`: what it does, how a run goes from a profile to a report, how precise the measurements are and what the lab can't show. For the details, see `CONTRACTS.md` (interfaces and file formats), `MODELS.md` (link media, CPU calibration, physical models and their sources) and `INSTALL.md` (setup).

## 1. What it does

`labctl` plays **event profiles** against an emulated routed network and measures what routing and traffic do. A profile describes a real phenomenon as a chain (a storm over a microwave hop, a dirty fiber connector, a vehicle driving away from its Wi-Fi access point): cause → physical quantity over time → link parameters over time. One command deploys the network, starts traffic and state collection, plays the profile, cleans up and writes a report with per-event metrics. Repeated runs and whole experiment matrices are summarised as mean ± sd.

The questions it answers:
- How long does OSPF take to notice each kind of failure (loud, silent, router hang, daemon hang) with default, tuned and BFD timers?
- **Routing blind spot:** how long does OSPF keep traffic on a link that is losing capacity or frames, because it only sees carrier and hellos?
- **TCP recovery vs routing recovery:** how long after the route is back does TCP carry data again?
- Does bandwidth notification (OSPF cost following the link's rate) remove the blind spot?

## 2. The network

Containerlab 0.81, FRR 10.7 (OSPFv2, optional BFD), netshoot hosts with iperf3 and ping, on one Linux host. Five routers, two hosts:

```
            fiber 1G (10)          fiber 1G (10)
   h1 ── r1 ───────────── r2 ──────────────── r4 ── h2
          │ \               │ copper 100M (15)  / │
          │  \ microwave    │                  /  │
          │   \ 400M (20)   r3 ── microwave ──/   │
          │                      400M (20)        │
          └── LTE 20M (50) ── r5 ── LTE 20M (50) ─┘
```

Primary path r1-r2-r4 (cost 20), backup r1-r3-r4 (40), cross link r2-r3, last resort over LTE (100). Every link has a **medium** (fiber, copper, microwave, wifi, lte) whose baseline (rate, delay, jitter, buffer) is a netem qdisc on both ends, from cited sources (MODELS §1). A profile can swap a link's medium (`medium_overrides`), e.g. make r1-r2 Wi-Fi. Links run at MTU 1500. OSPF profiles: `default` (hello 10 s, dead 40 s), `tuned` (1 s / 3 s), `bfd` (tuned + BFD 3 × 100 ms).

## 3. Components

Two layers; the network layer never imports the orchestration layer.

| Layer | Module | Does |
|---|---|---|
| Network | `labctl.topology` | renders FRR and Containerlab configs from `lab/topology.yaml`, deploys, applies and checks the media baselines, waits for convergence |
| | `labctl.faults` | 8 fault primitives with apply / update / revert, rollback on failure, one JSON line per action: `link_down`, `link_quality`, `link_silent`, `link_flap`, `node_freeze`, `node_reboot`, `daemon_freeze`, `ospf_cost` |
| | `labctl.models` | 10 physical link models: pure, deterministic functions of time (`wifi_distance`, `interference`, `handover`, `rain_fade`, `fiber_degradation`, `cell_load`, and generic ramp/step/sine/random walk) |
| Orchestration | `labctl.engine` | profile schema and validation, `when:` conditions, the scheduler, the run itself, experiment matrices |
| | `labctl.traffic` | ping probe (10 ms, `-D` timestamps) and iperf3 UDP/TCP flows (`--json-stream`, restarted after a failed connect) |
| | `labctl.collect` | polls every router's OSPF neighbours, routes, BFD peers (0.5 s), qdiscs and links (1 s) |
| | `labctl.report` | per-event metrics, the timeline figure, the run report, summaries of repeats, matrix comparisons |

## 4. A run, step by step

```
profile.yaml ─► validate ─► render + deploy ─► wait converged
                                                    │
     collectors start ─► traffic starts (baseline) ─► t0: scheduler plays the events ─► t_end: revert all
                                                    │
                     cooldown ─► stop traffic and collectors ─► copy FRR logs ─► destroy ─► report
```

1. **Validate** (no lab needed): schema and units, one anchor per event, references between events, cycles, actions, targets, params, model specs, condition names, and events that would hold the same link at the same time.
2. **Deploy** with the profile's OSPF profile and medium overrides; wait until every adjacency is Full, hosts reach each other and the routing tables have been stable for 3 s.
3. **Collectors** start: one long-lived `docker exec -i sh` loop per (router, kind), ticked by the host, so there is no exec start-up cost per poll and a frozen router leaves a gap, not a burst.
4. **Traffic** starts 1.5 s later: the baseline period.
5. At **t0** the scheduler plays the events, all on one clock. An event starts at `at`, after another event has applied (`after` + `delay`), or when a condition on the collected state holds (`when: route_changed(r1)`, `ospf_neighbor_down(r2, r4)`, `link_state(r2-r4, down)`).
   - A plain event applies once and reverts after its `duration`.
   - A **model event** samples its model every `update` seconds and at every instant where the model's output jumps (`next_change()`), so a 30 ms Wi-Fi handover is not missed between 1 s samples. The first sample applies `link_quality`; later samples update only the fields that changed; the model's "link down" applies a separate `link_down` (carrier loss) and reverts it when the link comes back.
   - With **bandwidth notification**, every `link_quality` event also sets the link's OSPF cost from its current rate: configured cost × baseline rate ÷ rate.
6. At **t_end** everything still active is reverted; the cooldown follows.
7. **Cleanup** runs on every exit, Ctrl+C included: revert every fault, stop traffic and collectors (host processes and `pkill` inside the containers), copy this run's part of the FRR logs and the configs, destroy the lab (or keep it for the next run of a matrix), write `meta.json`.
8. **Report**: `report/index.html` (timeline figure, per-event tables) and `report/metrics.json`.

A run directory holds everything needed to rebuild the report later: the profile, `meta.json` (git commit and dirty flag, environment fingerprint, seed, media, timeline), `events.jsonl`, `state.jsonl`, `metrics.jsonl`, the raw ping/iperf3/FRR output and the rendered configs.

**Reproducibility:** pinned versions (`setup/versions.env`, image digests, hashed Python requirements), `verify.sh` fingerprints the environment into every run, and every random choice (flap timing, handover times, cell load) comes from a seed derived from the profile's seed and the event id.

## 5. How the measurements work

All containers share the host kernel, so every timestamp (fault actions, ping replies, iperf3 intervals, collector samples, FRR logs) is on the same clock and can be compared directly.

| Quantity | Source | Resolution |
|---|---|---|
| when a fault was applied | the injector's log line (`ts_actual`); lag = `ts_actual` − planned | ~1 ms (measured lag: median < 2 ms, timing test < 50 ms) |
| adjacency lost / Full again | FRR log (`log-adjacency-changes detail`, ms timestamps) | 1 ms |
| SPF runs | FRR log (`debug ospf event`) | 1 ms |
| the h1 → h2 path | each router's OSPF next hops, polled every 0.5 s, traced hop by hop; a change is dated to the first SPF run (on a router of the old or new path) between the two polls | ~1 ms when an SPF explains it, else 0.5 s |
| outage, connectivity back | ping every 10 ms with `-D` reply timestamps: last reply before the gap → first reply after it | 10 ms |
| UDP throughput, loss, jitter | iperf3 receiver intervals (0.5 s); loss = 1 − received/sent per interval, pairing sender and receiver intervals (iperf3's own count books an outage's losses late) | 0.5 s |
| TCP goodput, retransmissions, cwnd, RTT | iperf3 receiver (goodput) and sender (the rest) intervals | 0.5 s |

Per-event metrics (CONTRACTS §11) combine them: detection (adjacency lost, first SPF, path changed), the outage, connectivity back, failback, UDP and TCP impact, **TCP silent after connectivity back** (TCP recovery vs routing recovery) and the **blind spot** (time with UDP loss > 5 % or TCP below half its earlier goodput while the path still crosses the faulty link or node).

## 6. Accuracy limits

What the emulation does not reproduce, and what that means for the results.

**Link emulation (netem)**
- **Control traffic has its own band.** Real routers send OSPF and BFD ahead of the data; a single netem would queue hellos with the data, and under overload the adjacency dies (measured: MODELS §2). Every link therefore has a control band (OSPF, BFD, ARP) with the link's delay, jitter and loss but no shared queue (CONTRACTS §2). It is a strict priority without a rate of its own: control traffic does not take capacity from the data (it is tiny). `control_priority: false` shows the unprotected case.
- **Loss does not depend on packet size.** On a dirty fiber a 100-byte hello fails about 15 times less often than a 1518-byte data frame; netem drops both alike. Real routers keep the adjacency longer than the lab does, so the **real blind spot is longer** than measured.
- **Wi-Fi is a point-to-point link with a rate, delay and loss**, not a shared medium: no CSMA/CA contention between stations, no rate adaptation feedback, MAC overhead not modelled (150 Mbit/s is the PHY rate). The `wifi_distance` model computes the rate, loss and delay from the physics (path loss, MCS thresholds, retries), and netem applies them.
- **Burst loss is per packet**, not per unit of time (netem's Gilbert-Elliott model), so an interference burst lasts longer in time at low traffic rates.
- **Changing netem takes about 50 ms** (one `docker exec` per link end). Two model changes closer than that are applied one after the other.

**Models**
- Every physical constant comes from a cited source (MODELS §4); scenario values (distances, storm strength, timing) are choices stated in each profile's header.
- ITU-R P.1238's indoor path-loss model is valid to 30 m (office) or 110 m (industrial). The Wi-Fi profiles use the industrial row and a 15 dBm client, so the link drops at about 121 m, just past the model's range.
- `cell_load`'s range comes from measured LTE throughput distributions; its time behaviour (a random walk) is a scenario choice.
- The 10GBASE-R loss-of-sync BER is used for the 1 Gbit/s fiber (order of magnitude).

**Host**
- One host runs everything. On the reference machine the CPU forwards 2.68 Gbit/s of single-stream TCP, 2.7 times the fastest medium, so the links, not the CPU, are the bottleneck (MODELS §2). A slower machine must be checked the same way.
- The last-resort path crosses two LTE links (r1-r5 and r5-r4), so its idle RTT is 121 ms.

**Measurement**
- Metrics from iperf3 intervals have 0.5 s resolution; the route polls have 0.5 s resolution unless an SPF run dates the change.
- The blind spot is attributed to every event whose target the path crosses, even if another event caused the loss; with equal-cost paths only the first next hop is followed.
- TCP's "silent after connectivity back" is a lower bound (the start of the first interval in which TCP carried data).

## 7. Known problems

- `docker stop` + `docker start` on a Containerlab node loses its data interfaces (the veth pairs die with the network namespace). Node failures are therefore emulated with `docker pause` (`node_freeze`, plus an ingress drop because the kernel keeps forwarding) or an in-place reboot (`node_reboot`).
- A daemon stopped for more than 90 s is killed by FRR's watchdog; `daemon_freeze` freezes `watchfrr` first.
- Plain `vtysh` blocks while any daemon of the router is frozen; every query uses `vtysh -d <daemon>` with a timeout.
- FRR log timestamps are UTC wall clock; they are converted before merging.
- iperf3 3.21: the UDP server's end summary is empty; its per-interval stream is used instead.

## 8. Future work

The experiments and their results are in `RESULTS.md`. Things the lab could do next:


- **Size-dependent loss** for bit-error models (an eBPF or `tc` filter per packet size class).
- **More protocols:** IS-IS, OSPF fast reroute (LFA), BGP with BFD; ECMP-aware path tracing.
- **A shared Wi-Fi medium** (several stations contending) instead of a point-to-point link.
- **Traces as input:** replay measured link traces (e.g. a real LTE capture) through the `step` model.
- **Distributed runs:** the matrix on several machines, each with its own calibration.
