# Contracts: interfaces and file formats

The code has two layers:

- **Network and fault injection:** topology, link media, FRR, the "how to break it" primitives, physical link models (`labctl.topology`, `labctl.faults`, `labctl.models`).
- **Orchestration and observability:** the CLI, the profile engine (the "when to break it"), traffic, collectors, metrics, the report (`labctl.engine`, `labctl.traffic`, `labctl.collect`, `labctl.report`, `labctl.cli`).

This file describes the interfaces between them and the files a run produces. The code follows it: when an interface or a file format changes, this file changes in the same commit.

1. [Repository layout](#1-repository-layout)
2. [Naming, addressing and link media](#2-naming-addressing-and-link-media)
3. [Topology API](#3-topology-api)
4. [Fault primitive API](#4-fault-primitive-api)
5. [Physical link models](#5-physical-link-models)
6. [Event log `events.jsonl`](#6-event-log-eventsjsonl)
7. [State and metrics logs](#7-state-and-metrics-logs)
8. [Run directory layout](#8-run-directory-layout)
9. [Event profile file](#9-event-profile-file)
10. [Time](#10-time)
11. [Per-event metrics](#11-per-event-metrics)
12. [Experiment matrix](#12-experiment-matrix)

---

## 1. Repository layout

```
setup/                  environment: install.sh, verify.sh, versions.env, vm/
lab/                    the emulated network
  topology.yaml           single source of truth: nodes, links, media, costs, OSPF profiles
  templates/              Jinja2 templates for frr.conf, daemons, clab topology
  build/<ospf-profile>/   rendered files (git-ignored, regenerated on every deploy)
labctl/                 Python package, run with .venv/bin/python
  topology/               render, deploy (+ link baselines), destroy, convergence
  faults/                 fault primitives: apply / update / revert
  models/                 physical link models, notified_cost
  engine/                 profile schema, validation, conditions, scheduler, run, matrix
  traffic/                iperf3 runners, ping probe
  collect/                state collectors
  report/                 per-event metrics, plots, run report, summary of repeats, matrix comparison
  cli.py, __main__.py     `labctl` command line (typer)
profiles/               event profiles (*.yaml)
experiments/            experiment matrices for `labctl matrix` (*.yaml)
tests/                  pytest; tests that need a deployed lab are marked `lab`
runs/                   results, one directory per run (git-ignored)
docs/                   INSTALL, ARCHITECTURE, CONTRACTS, MODELS, RESULTS
```

Rule: the network layer never imports the orchestration layer. The orchestration layer uses the network layer only through the APIs in sections 3–5.

## 2. Naming, addressing and link media

| Thing | Convention | Example |
|---|---|---|
| Lab name | `netlab` | |
| Routers | `r1` … `r5` | |
| Hosts | `h1` (behind r1), `h2` (behind r4) | |
| Container name | `clab-netlab-<node>` | `clab-netlab-r2` |
| Interfaces | `eth1`, `eth2`, … (`eth0` = Containerlab management, **never touched** by faults) | `r2:eth2` |
| Endpoint | `<node>:<iface>` | `r2:eth2` |
| Link, canonical form | `<endpoint><-><endpoint>`, ends in topology order | `r2:eth2<->r4:eth1` |
| Link, alias | `<node>-<node>`, either order | `r2-r4` = `r4-r2` |
| Node target | the node name | `r3` |

Both link forms are accepted everywhere; logs always contain the **canonical** form.

### Addressing, costs and media (defined in `lab/topology.yaml`)

| Link | Role | Medium | Subnet | Endpoints | OSPF cost |
|---|---|---|---|---|---|
| r1-r2 | primary | fiber | 10.0.12.0/24 | r1:eth1 – r2:eth1 | 10 |
| r2-r4 | primary | fiber | 10.0.24.0/24 | r2:eth2 – r4:eth1 | 10 |
| r1-r3 | backup | microwave | 10.0.13.0/24 | r1:eth2 – r3:eth1 | 20 |
| r3-r4 | backup | microwave | 10.0.34.0/24 | r3:eth2 – r4:eth2 | 20 |
| r2-r3 | cross | copper | 10.0.23.0/24 | r2:eth3 – r3:eth3 | 15 |
| r1-r5 | last resort | lte | 10.0.15.0/24 | r1:eth3 – r5:eth1 | 50 |
| r5-r4 | last resort | lte | 10.0.45.0/24 | r5:eth2 – r4:eth3 | 50 |
| h1 LAN | access | lan | 192.168.1.0/24 | r1:eth4 (.1) – h1:eth1 (.10) | passive |
| h2 LAN | access | lan | 192.168.2.0/24 | r4:eth4 (.1) – h2:eth1 (.10) | passive |

- On a router link, router `rX` has the address `.X`.
- Loopbacks are `10.255.0.X/32`, which is also the router ID.
- The cross-link cost is 15 rather than 10, so there is never an equal-cost tie (ECMP).

Expected h1 → h2 paths:

| Failure | Path | Cost |
|---|---|---|
| none | r1 → r2 → r4 | 20 |
| r1-r2 or r2-r4 | r1 → r3 → r4 | 40 |
| r2-r4 + r1-r3 | r1 → r2 → r3 → r4 | 45 |
| r1-r2 + r1-r3 | r1 → r5 → r4 | 100 |

### Link media

Every link has a **medium**. The medium sets the link's **baseline**: the netem state applied to both ends when the lab is deployed, and the state every fault returns to when it is reverted.

| Medium | `rate_mbit` | `delay_ms` | `jitter_ms` | `buffer_ms` | Stands for |
|---|---|---|---|---|---|
| `fiber` | 1000 | 0.2 | 0 | 50 | metro fiber between routers |
| `copper` | 100 | 0.1 | 0 | 50 | 100BASE-TX patch link |
| `microwave` | 400 | 0.2 | 0 | 50 | point-to-point radio link with adaptive modulation |
| `wifi` | 150 | 2 | 1 | 100 | 802.11 link between two nodes |
| `lte` | 20 | 30 | 5 | 300 | cellular backup uplink (deep buffers) |
| `lan` | none | 0 | 0 | — | host access LAN, never the bottleneck |

Sources for these values are in `docs/MODELS.md`. The CPU calibration there (§2) showed that the reference machine needs no scaling. On a slower machine, all rates can be scaled down by one common factor so the fastest medium stays well below what the CPU can forward; the ratios between media stay the same.

- `buffer_ms` is the queue depth at the link's rate: netem `limit` = rate × buffer_ms ÷ (8 × 1500 B) packets.
- **Control-plane priority:** every router link end has a qdisc tree, not a single netem: a `prio` root (handle `1:`) with a **control band** (`1:1` → netem `10:`) and a **data band** (`1:2` → netem `20:`). Filters send OSPF (IP protocol 89), BFD (UDP 3784/3785) and ARP to the control band; everything else goes to the data band (priomap). The control netem has the link's delay, jitter and loss but no rate and no shared queue, so overload delays and drops data, not the routers' own control traffic, as on real routers (control traffic at IP precedence 6 goes ahead). `control_priority: false` in `topology.yaml` or in a profile removes the filters: one shared FIFO, the behaviour of a router without control-plane protection (hellos drown under overload: MODELS §2). Every netem change sets both bands in one `sh -c` (`netem.set_bands`). `check_baselines()` checks the root, both netems and the filters.
- **MTU:** every lab link, host LANs included, has MTU 1500 (`mtu` in `topology.yaml`; Containerlab's default would be 9500). The netem limits assume 1500-byte packets, and iperf3 and TCP then send real-sized packets.
- **Medium overrides:** a profile may give a link a different medium for its run (`medium_overrides`, section 9). This is how Wi-Fi profiles get a Wi-Fi link without changing the reference topology.

## 3. Topology API

Module `labctl.topology`.

```python
from labctl.topology import Lab, LabError

lab = Lab.load("lab/topology.yaml")          # parse + validate (pydantic)
lab.render(ospf_profile="default",           # -> lab/build/default/  (clab yml + frr configs)
           medium_overrides={"r1-r3": "wifi"})   # optional, per run
lab.deploy()                                 # containerlab deploy (--reconfigure) + apply every link's baseline
lab.wait_converged(timeout=90)               # adjacencies Full + hosts reachable + routes stable 3 s
lab.destroy()                                # containerlab destroy --cleanup; safe to call twice
lab.copy_config_to(run_dir)                  # topology.yaml + rendered configs + effective media, for the record

lab.medium("r1-r3")                          # -> "wifi" (after overrides)
lab.baseline("r1-r3")                        # -> {"rate_mbit": 150, "delay_ms": 2, "jitter_ms": 1, "buffer_ms": 100}
lab.ospf_cost("r1-r3")                       # -> 20 (as configured in topology.yaml)
lab.effective_media()                        # per link: medium, overridden?, baseline (for meta.json)
lab.check_baselines()                        # [] when every link end has exactly its baseline (no fault active)

lab.frr_log("r2")                            # host path of r2's FRR log (readable, survives destroy; UTC timestamps)
lab.vtysh_json("r2", "show ip ospf neighbor json", "ospfd")   # one daemon (vtysh -d), 10 s timeout
lab.ospf_routes("r1")                        # {prefix: [next-hop interfaces]}
lab.exec("h1", "ping", "-c", "1", "192.168.2.10")   # docker exec -> CompletedProcess
lab.container("r2")                          # -> "clab-netlab-r2"
lab.resolve_link("r2-r4")                    # -> Link(a=Endpoint("r2","eth2"), b=Endpoint("r4","eth1"), ...)
lab.resolve_router("r2")                     # -> "r2" (KeyError for hosts and unknown names)
lab.data_ifaces("r1")                        # -> ["eth1", "eth2", "eth3", "eth4"]  (links + host LAN; not lo/eth0)
lab.enable_debug_logging("r2")               # SPF runs into frr.log (deploy() does it for every router)
lab.ensure_congestion_control("bbr")         # before runs with BBR: loads tcp_bbr if needed, LabError if missing
lab.congestion_controls("h1")                # -> ["reno", "cubic", "bbr"]
lab.routers, lab.hosts, lab.links            # parsed model objects
```

- `ospf_profile` is one of the profiles in `topology.yaml`:
  - `default`: hello 10 s, dead 40 s.
  - `tuned`: hello 1 s, dead 3 s.
  - `bfd`: tuned plus BFD at 100 ms × 3.
- `deploy` and `destroy` raise `LabError` on failure. The orchestrator must call `destroy()` in a `finally` block.
- `wait_converged` also waits until no router's OSPF routes have changed for 3 s: Full adjacencies alone don't mean SPF has finished.
- `render()` can be called on a running lab; it never touches the live FRR logs. `deploy()` starts them empty.
- `deploy()` applies every link's baseline and raises `LabError` if `check_baselines()` finds a mismatch.
- **Always query FRR through one daemon** (`vtysh -d ospfd`, `-d zebra`, `-d bfdd`) and with a timeout. Plain `vtysh` connects to every daemon, `watchfrr` included, and blocks while any of them is frozen (`daemon_freeze`, `node_reboot`). Even with `-d`, a query to a frozen daemon blocks until it resumes; `vtysh_json` raises `LabError` after its timeout. A daemon that isn't running fails fast ("ospfd is not running").
- **SPF logging:** `deploy()` switches on `debug ospf event` on every router (`DEBUG_COMMANDS`). It has to be done at runtime: in FRR 10.7 the same line in `frr.conf` shows in the running config but doesn't switch the debug on. See section 7 for the markers.
- `deploy()` records the OSPF profile and medium overrides in `lab/build/deployed.json`; `destroy()` removes it. `Lab.load()` picks it up, so any tool that loads the lab while it runs (the faults CLI, collectors) sees the same media and baselines.
- Manual helper: `python -m labctl.topology {render,deploy,destroy,status} [--ospf PROFILE]`.

## 4. Fault primitive API

Module `labctl.faults`. It is async, because the profile scheduler is asyncio.

```python
from labctl.faults import FaultInjector, FaultError, JsonlLog, ACTIONS

inj = FaultInjector(lab, event_log)          # event_log: anything with .write(dict), e.g. the run's JSONL writer

h = await inj.apply("link_quality", "r1-r3", {"rate_mbit": 100, "loss_pct": 2},
                    event_id="rain", ts_planned=t0 + 30.0)
await inj.update(h, {"rate_mbit": 50, "loss_pct": 5}, ts_planned=...)   # only for updatable actions
await inj.revert(h, ts_planned=...)          # back to the link's baseline / original state
await inj.revert_all()                       # cleanup on crash / Ctrl+C: reverts every active handle, newest first
```

Contract rules:

- **`apply`** returns once the change is in effect in the kernel or container. It returns a `Handle` (`id`, `event_id`, `action`, `target` in canonical form, `params`, `ts_applied`).
- **Baseline-relative:** `link_quality` parameters are the link's **effective** values (absolute, not added to the baseline). Any field not given keeps the medium's baseline value. `revert` restores the baseline, never an ideal link.
- **`update`** merges the new fields into the current ones. To return a single field to its baseline value, send it as `null`.
- **`revert`** is idempotent: reverting twice is not an error. It undoes the apply steps in reverse order.
- **Background actions** (`link_flap`, `node_reboot`): `apply` returns at once, and the action runs as a background task. When it completes by itself, the injector reverts it and logs the `revert` line (same `event_id`). Calling `revert` earlier stops it after its current step. Each step writes an `update` line (section 6). `await h.finished.wait()` waits for the end of any handle (it is set by every revert).
- **Errors:** an invalid action, target or params raises `FaultError` **before** anything is changed. A command that fails partway rolls back what was already applied, then raises `FaultError`.
- **Logging:** every apply, update and revert writes one line to `event_log` (section 6), whether it succeeds or fails. The engine doesn't log primitives itself, only its own scheduler events.
- **One active handle per target and mechanism:** a second handle on the same target and mechanism is rejected with `FaultError`. The mechanisms are:
  - `netem` (link): `link_quality`, `link_silent`;
  - `admin` (link): `link_down`, `link_flap`, and `node_reboot` on every link of its router (it takes them down);
  - `cost` (link): `ospf_cost`;
  - `node` (router): `node_freeze`, `node_reboot`, `daemon_freeze`. These overlap (all of them stop daemons), so a router has at most one of them at a time; freeze several daemons with one `daemon_freeze`.

  Combine parameters in one handle instead of stacking handles.

### Actions

| Action | Target | Params | Mechanism | Revert | update |
|---|---|---|---|---|---|
| `link_down` | link | — | `ip link set <a> down`; the peer loses carrier: a **loud** failure | `ip link set up` | no |
| `link_quality` | link | `rate_mbit`, `delay_ms`, `jitter_ms`, `loss_pct`, `loss_corr_pct`, `ge`, `corrupt_pct`, `reorder_pct`, `duplicate_pct`, `buffer_ms`, `direction` (see below) | `tc qdisc change` of both bands' netem (data: all parameters; control: the same without rate and queue) on the egress of each affected end | baseline netem | **yes** |
| `link_silent` | link | `direction` | baseline + `loss 100%`; the interface stays up: a **silent** failure, found only by hello/dead or BFD | baseline netem | no |
| `link_flap` | link | `down_s`, `up_s` (seconds or `[min, max]`, drawn uniformly per cycle), `count` (default: until revert), `speedup` (each cycle's holds × this factor; < 1 = faster; default 1.0), `seed` (default: random, logged) | background loop of `link_down`-style down/up, holds at least 0.1 s | stop the loop, link up | no |
| `node_freeze` | router | — | all ingress dropped on every data interface (`tc` ingress `matchall action drop`), then `docker pause`. Links keep carrier: a **silent** node failure, a black hole | `docker unpause`, ingress filters removed | no |
| `node_reboot` | router | `down_s` (default 5) | data interfaces down (**loud**), `watchfrr` frozen, every FRR daemon terminated (zebra withdraws its routes); background wait `down_s`; then the boot: `watchfrr` resumes and restarts the daemons from `frr.conf`, interfaces up, wait until ospfd answers (about 5 s), SPF logging back on | the boot, early | no |
| `daemon_freeze` | router | `daemon`: `ospfd`\|`bfdd`\|`zebra` or a list of them (default `ospfd`) | `kill -STOP` on `watchfrr`, then on the daemons: a **control-plane hang**; the kernel keeps forwarding on stale routes | `kill -CONT` on the daemons, then `watchfrr` | no |
| `ospf_cost` | link | `cost` (1–65535), `direction` (`both` \| `a2b` = the cost on a's interface \| `b2a`) | `ip ospf cost` through `vtysh -d ospfd`. Used for bandwidth notification (section 5) | the cost from `topology.yaml` | **yes** |

`link_quality` parameter details:
- `ge`: Gilbert-Elliott burst loss, `{p_pct, r_pct, bad_loss_pct=100, good_loss_pct=0}`. These are the chance per packet of good→bad and bad→good, and the loss in each state. Use either `ge` or `loss_pct`, not both.
- `direction`: `both` | `a2b` | `b2a`, default `both`. netem shapes only outgoing traffic, so `both` applies it at both ends.
- `jitter_ms` and `reorder_pct` need an effective `delay_ms > 0` (the baseline's counts).
- `buffer_ms` changes the queue depth; the netem limit is recomputed from the effective rate, so a rate cut keeps the same buffer in milliseconds.
- The logged `params` are the full effective state (baseline + given fields).

Why the node and daemon actions work the way they do (all measured on the lab, 2026-12-09):
- **`watchfrr` is the container's main process** (`tini` → `docker-start` → `watchfrr`). Stopping it (`frrinit.sh stop`) stops the container, which loses its veth links, like `docker stop`. So no action stops `watchfrr`; they freeze it.
- **Why freeze `watchfrr`:** it is a watchdog. A daemon stopped for 90 s gets SIGINT from it; the signal stays pending, so the daemon dies the moment it is resumed, and `watchfrr` restarts it only after a 60 s backoff. With `watchfrr` frozen too, the hang is clean and `SIGCONT` resumes the same process.
- **Why `node_freeze` also drops ingress:** `docker pause` freezes processes only. The kernel of the paused container keeps forwarding and answering pings, so a paused router alone is a frozen control plane, not a dead box. After a 95 s freeze every daemon resumes with the same PID.
- **`daemon_freeze` vs `node_freeze`:** with `ospfd` frozen, BFD (in `bfdd`) keeps running and the kernel keeps forwarding, so BFD does not detect the hang; neighbors find it only after the OSPF dead interval. Freeze `["ospfd", "bfdd"]` to make BFD notice.

Measured on r2 (primary path h1-r1-r2-r4-h2), OSPF profile `tuned`, h1 pinging h2 every 10 ms, single runs:

| Fault on r2 | h1 → h2 outage | What happens |
|---|---|---|
| `daemon_freeze` ospfd | none | r1 and r4 drop r2 after the dead interval and reroute; r2's kernel forwards on its old routes meanwhile |
| `node_freeze` | 2.2 s | black hole until r1 and r4 declare r2 dead (dead 3 s minus the hello phase) |
| `node_reboot` (down 5 s) | 0.01 s | carrier loss, immediate reroute; the boot took about 5 s after `down_s` |
| `link_flap` | — | schedule lag ≤ 2.5 ms per step, each step about 28 ms to execute |

Manual use: `python -m labctl.faults ACTION TARGET [key=value ...] [--for SECONDS] [--log FILE]`. For example, `python -m labctl.faults link_quality r1-r2 delay_ms=50 loss_pct=2 --for 30`. Background actions with an end (`link_flap` with `count`, `node_reboot`) also stop the CLI when they finish.

Measured on the 5-router lab without baselines, failing r2-r4 while h1 pings h2 every 10 ms (single runs):

| OSPF profile | `link_down` (loud) | `link_silent` (silent) |
|---|---|---|
| default (hello 10 / dead 40) | 0.03 s | 31.0 s |
| tuned (hello 1 / dead 3) | 0.04 s | 3.0 s |
| bfd (100 ms × 3) | 0.04 s | 0.26 s |

## 5. Physical link models

Module `labctl.models`, unit tests in `tests/test_models.py`. These are pure, deterministic functions of time: no I/O, and the same output for the same spec, seed and baseline, in whatever order you sample.

```python
from labctl.models import build_model, cost_for_rate, notified_cost, MODELS

m = build_model({"name": "rain_fade", "frequency_ghz": 23, "length_km": 5, "peak_mm_h": 60,
                 "build_s": 60, "hold_s": 30, "decay_s": 90},
                seed=42, baseline=lab.baseline("r1-r3"))
m.duration                 # seconds until the model ends (None = runs until the profile ends)
m.params_at(t)             # t = seconds since the event started
# -> {"rate_mbit": 130.612, "loss_pct": 0.0, "link": "up"}
m.next_change(t)           # the next instant after t where the output jumps (None = no more jumps)
cost_for_rate(130.612)     # -> 77: reference bandwidth / rate
notified_cost(130.612, 20, 400)   # -> 61: the link's cost 20 scaled by the capacity lost (bandwidth notification)
```

- **Output of `params_at`:** a dict of `link_quality` fields plus `"link": "up"|"down"`. A model returns only the fields it governs; the rest stay at the baseline. Values are effective (absolute), like `link_quality`. A field can be `None` = back to its baseline (for example `"ge": None` when periodic interference is off). Every output is accepted by `link_quality` on the model's medium (tested).
- **`baseline`** is the link's baseline (section 2). Models use it as their starting point, for example the medium's full rate before a fade. `wifi_distance` and `rain_fade` need a medium with a rate.
- **`build_model`** raises `ValueError` for an unknown name, a missing field or a bad value, so `labctl validate` can call it (with the baseline of the target link's medium). `MODELS` maps the names to their classes.
- **Engine contract:**
  1. Sample `params_at(t)` every `update` seconds, **and also at every `next_change(t)`**: handover outages last 30–400 ms and would fall between 1 s samples, and link up/down and modulation steps happen at exact instants.
  2. The first sample → `inj.apply("link_quality", …)`; later samples → `inj.update(…)` with the changed fields.
  3. `link` turns `"down"` → `inj.apply("link_down", …)` and keep sampling; back `"up"` → revert that handle.
  4. At `t ≥ duration` (or the event's own `duration`, whichever is first) → revert everything the event applied.
- **How the engine does it** (`labctl.engine.scheduler`):
  - Values are compared at 4 significant digits; a sample that changes nothing writes no line, and an update sends only the fields that changed (a field that is no longer returned is sent as `None` = back to the baseline).
  - The netem change and the link_down apply/revert of one sample run at the same time (they are separate handles), so a link going down is not delayed by the netem change (about 50 ms for two `docker exec`).
  - If the engine falls more than one `update` behind, it samples the present instead of replaying the samples it missed.
  - Two changes closer together than one netem change (about 50 ms) are applied one after the other, so the second one shows that much lag (e.g. `rain_fade`'s first step, 10 ms after its start).
- **Bandwidth notification** (`bandwidth_notification: true` in the profile): every `link_quality` event (model or fixed params) also sets the link's OSPF cost from its current rate, through one `ospf_cost` handle per event (same `event_id`). It is applied the first time the cost differs from the configured one, updated whenever it changes, and reverted when the event ends. The cost is **`notified_cost(rate, configured_cost, baseline_rate)`** = configured cost × baseline rate ÷ rate, clamped to 1–65535: a link at full rate keeps the cost `topology.yaml` gives it (so the topology's cost design is not overridden), and the cost grows in proportion to the capacity lost. A medium without a rate falls back to `cost_for_rate`. The cost change follows the rate change it reports, so its `ts_planned` is the moment that rate change was done (vtysh takes about 25 ms per router, much slower than tc).
- **`cost_for_rate(rate_mbit)`** = reference bandwidth ÷ rate, clamped to 1–65535. The reference bandwidth is `REFERENCE_MBIT` = 10 000 Mbit/s, which gives the 1 Gbit/s fiber its configured cost of 10. (Not used by the engine unless a medium has no rate; the topology's costs don't follow one reference bandwidth, see `docs/MODELS.md`.)

### Model catalogue

Formulas, defaults and sources are in `docs/MODELS.md`, section 3. Fields with a default are optional. The defaults of physical constants come from cited sources; scenario fields (timing, distances, storm strength) have no defaults.

| `name` | Real phenomenon | Spec fields (default) | Returns |
|---|---|---|---|
| `ramp` | generic linear change | `field`, `from`, `to`, `over_s` | that field |
| `step` | generic step changes | `field`, `steps: [[t_s, value], …]` (baseline before the first step) | that field |
| `sine` | generic periodic change | `field`, `mean`, `amplitude`, `period_s` | that field |
| `random_walk` | generic drift | `field`, `start`, `step`, `min`, `max`, `every_s` | that field |
| `wifi_distance` | Wi-Fi nodes moving apart and back | `waypoints: [[t_s, distance_m], …]`, `tx_dbm` (20), `frequency_ghz` (5.2), `width_mhz` (40), `environment` (`office_nlos`; any ITU-R P.1238 Table 2 row), `path_loss_exp` (from the environment), `noise_dbm` (−88), `reconnect_s` (0.4), `retry_limit` (7), `packet_bytes` (1500) | rate, loss, delay, jitter, link |
| `interference` | another transmitter, busy channel | `p_pct`, `r_pct`, `bad_loss_pct` (100), `good_loss_pct` (0), `contention_jitter_ms`, `on_s` + `off_s` (optional periodicity, starts on) | ge, jitter |
| `handover` | roaming between access points | `every_s` (number or `[min, max]`), `outage_ms` (`[30, 400]`) | loss (100 % during the outage; the interface stays up) |
| `rain_fade` | rain on a microwave link | `frequency_ghz`, `length_km`, `peak_mm_h`, `build_s`, `hold_s`, `decay_s`, `polarization` (`h`), `design_mm_h` (32), `margin_db` (from the design), `hysteresis_db` (0) | rate, loss, link |
| `fiber_degradation` | dirty or bent fiber connector | `ber_from` (1e-12), `ber_to`, `over_s`, `packet_bytes` (1518), `los_ber` (4e-4) | loss (frames failing the FCS are dropped), link |
| `cell_load` | LTE cell load changing | `rate_min` (0.569), `rate_max` (24.229), `delay_min_ms` (15), `delay_max_ms` (35), `every_s` (1), `step` (0.1), `start_load` (0.5) | rate, delay |

Two design choices: `handover` returns loss instead of link down (roaming doesn't drop the routers' carrier, so OSPF must not see a loud failure); `fiber_degradation` returns loss instead of corruption (on real Ethernet a frame with a bit error fails its FCS and is dropped; netem `corrupt` would deliver it to IP).

## 6. Event log `events.jsonl`

One JSON object per line, appended in the order things happen. The fault injector writes the `apply`/`update`/`revert` lines; the engine writes the `scheduler` lines (`trigger`, `skip`, `start`, `end`).

```json
{"ts_actual": 1761000030.0123, "ts_planned": 1761000030.0, "event_id": "degrade", "handle": "h3",
 "action": "link_quality", "target": "r2:eth2<->r4:eth1", "params": {"delay_ms": 50, "loss_pct": 2},
 "phase": "apply", "ok": true, "error": null, "exec_ms": 41.7,
 "commands": ["docker exec clab-netlab-r2 tc qdisc replace dev eth2 root netem delay 50ms loss 2%", "..."]}
```

| Field | Type | Meaning |
|---|---|---|
| `ts_actual` | float | Unix epoch seconds when execution **started** |
| `ts_planned` | float \| null | when the profile wanted it (null for manual or cleanup actions) |
| `event_id` | string | id from the profile (`"manual"` / `"cleanup"` otherwise) |
| `handle` | string \| null | handle id, linking `apply` → `update`s → `revert` |
| `action` | string | action name from section 4, or `scheduler` |
| `target` | string | canonical link, node name, or `""` |
| `params` | object | the effective parameters (for model events: the model's output) |
| `phase` | `apply` \| `update` \| `revert` \| `trigger` \| `skip` \| `start` \| `end` | |
| `ok`, `error` | bool, string \| null | outcome |
| `exec_ms` | float | how long the commands took |
| `commands` | list[string] | exact commands run (for reproducibility and debugging) |

Lag (`ts_actual − ts_planned`) shows how precise the scheduler is. Report it.

**Background actions** write one `update` line per step, on their own schedule (`ts_planned` = the apply's planned time + the holds so far, so their lag is measurable too). `link_flap` step params: `{"link": "down"|"up", "cycle": n, "hold_s": seconds this state is held}` (`hold_s` is null after the last `up`). `node_reboot` writes no steps: `apply` = the shutdown, `revert` = the boot.

`commands` are shell-quoted (`shlex.join`), so a line can be copied and run as it is.

**Scheduler lines** (`action: "scheduler"`, `handle: null`): `start` / `end` of the profile; `trigger` when an event starts (params `{"anchor": "at"|"after"|"when"}`; for `when` also `condition`, `armed_ts`, `observed_ts` = the timestamp of the state sample that showed the condition, and `detail`, e.g. `"192.168.2.0/24: eth1 -> eth2"`); `skip` with the reason in `error` (`after` failed, the profile ended first, the condition never held). A model event writes all its handles (link_quality, link_down, ospf_cost) under its own `event_id`.

## 7. State and metrics logs

Written by the collectors (`labctl.collect`) and the traffic runners (`labctl.traffic`). This section fixes the format and the commands to poll.

**`state.jsonl`** has one line per poll per node:
`{"ts": float, "node": "r1", "kind": "<kind>", "data": <parsed JSON>}`

`ts` = the moment the poll's output was complete. Module `labctl.collect`: one long-lived `docker exec -i <router> sh` loop per (router, kind) runs the command each time the host sends it a newline, so there is no `docker exec` start-up cost per poll and the host keeps the schedule. All routers poll on the same ticks. A tick is skipped while the previous poll of that (router, kind) still runs, so a frozen daemon or a paused router leaves a gap, not a burst afterwards; `meta.json` → `collector` counts samples and skipped ticks. About 85 KB/s of state for the 5 routers (about 26 MB for a 5-minute run). `Collector.latest` holds the newest sample of each (node, kind) and `Collector.sample_event()` is set by the next sample; the scheduler's `when:` conditions read them (section 9).

| kind | Command (`docker exec clab-netlab-<r> …`) | Interval |
|---|---|---|
| `ospf_neighbors` | `vtysh -d ospfd -c 'show ip ospf neighbor json'` | 0.5 s |
| `routes` | `vtysh -d zebra -c 'show ip route ospf json'` | 0.5 s |
| `bfd_peers` | `vtysh -d bfdd -c 'show bfd peers json'` (only with the `bfd` profile) | 0.5 s |
| `qdisc` | `tc -s -j qdisc show` (netem drops, backlog, parameters in force) | 1 s |
| `links` | `ip -j -s link` | 1 s |

Polling rules:
- Always `vtysh -d <daemon>` (section 3): plain `vtysh` blocks while any daemon of that router is frozen.
- Every poll runs under `timeout 2` inside the container; on timeout or error nothing is written for that poll. During `daemon_freeze` the frozen daemon's queries hang; during `node_freeze` `docker exec` fails at once ("container is paused"); during `node_reboot` vtysh says "ospfd is not running". The gap in `state.jsonl` is itself the record.

**FRR log:** each router writes millisecond timestamps (`log timestamp precision 3`), every adjacency change (`log-adjacency-changes detail`) and every SPF run (`debug ospf event`, section 3). An SPF run starts at `SPF: Timer (SPF calculation expire)` (FRR message id `[P43T9-HM2M6]`), its cause is in `Reason(s) for SPF` (`[GWR1S-5R9KH]`), and it ends at `SPF Processing Time(usecs): N` (`[HRX11-4AW3M]`). Match the ids, not the text. The debug adds about 9 lines/s per router at idle (tuned timers) and about 300 lines per SPF run. On the host it is at `lab.frr_log(node)` and survives `destroy`; the orchestrator copies it to `raw/frr-<node>.log`. **FRR log timestamps are UTC wall-clock** (`2026/10/20 18:20:46.874`), not epoch; convert them when merging.

**`metrics.jsonl`** has one line per sample:
`{"ts": float, "source": "<source>", "flow": "<flow id>", "metric": "<metric>", "value": float}`

| source | metric | Meaning |
|---|---|---|
| `ping` | `rtt_ms` | round-trip time of a reply |
| `ping` | `lost` | 1 per lost probe, at its send time |
| `iperf3-udp` | `throughput_mbps` | received rate in the interval, from the **receiver** (server) side |
| `iperf3-udp` | `sender_mbps` | sent rate in the interval (the client side) |
| `iperf3-udp` | `loss_pct` | 1 − received ÷ sent datagrams of the same interval (the sender's and the receiver's reports paired by interval start). Not iperf3's `lost_percent`: iperf3 counts a datagram as lost only when a later one arrives, so all the losses of an outage land in the interval in which traffic resumes |
| `iperf3-udp` | `jitter_ms` | iperf3's jitter estimate (intervals in which something arrived) |
| `iperf3-tcp` | `goodput_mbps` | **bytes received** in the interval (receiver side) |
| `iperf3-tcp` | `sender_mbps` | bytes sent in the interval (includes retransmissions) |
| `iperf3-tcp` | `retransmits` | retransmitted segments in the interval |
| `iperf3-tcp` | `cwnd_kb` | the sender's congestion window, summed over the streams |
| `iperf3-tcp` | `rtt_ms` | the sender's smoothed RTT, averaged over the streams |
| `iperf3-*` | `restart` | 1 each time a test ended early (a connection that failed during an outage) and was started again for the rest of the flow's time |

`ts` = the end of the sample's interval: for iperf3, the moment its interval line arrived (`--json-stream` flushes every line); for ping, the reply's `-D` timestamp (`lost`: the estimated send time). `flow` = the traffic `id` from the profile.

**Traffic rules:**
- iperf3 is the main load; ping is a 10 ms probe for outage boundaries only.
- iperf3 (3.21 in the host image) must run with `--json-stream`, so samples arrive live and survive a stalled test. One server (`iperf3 -s -1 -p <port>`, ports from 5201 in flow order) per test, then the client with `--connect-timeout 3000`; every interval 0.5 s unless the flow sets `interval`.
- A flow never ends early because of an outage: a test that ends before the flow's time is up is started again (after 0.5 s) for the remaining time.
- Ping runs as `timeout -s INT <seconds> ping -D -n -i 0.01 -W 1 <dst>`. **Never** use `ping -w`: it exits early on ICMP errors ("Destination Host Unreachable" during silent failures).
- An outage = the gaps in `icmp_seq` between replies. Its **duration** = the timestamp (`-D`) of the first reply after the gap minus that of the last reply before it. Not lost probes × 10 ms: while replies are missing, ping sends more slowly (measured: 130 probes lost in a 2.2 s outage).

## 8. Run directory layout

```
runs/<YYYYmmdd-HHMMSS>-<profile-name>[-<repeat>]/
  meta.json             git commit (+ "dirty" flag), verify.sh fingerprint, seed, ospf profile,
                        effective link media, host, flows, the run's timeline, status
  profile.yaml          copy of the event profile
  lab/                  copy of topology.yaml + rendered build/ (frr.conf per router)
  events.jsonl          section 6
  state.jsonl           section 7
  metrics.jsonl         section 7
  raw/                  ping-<flow>.txt, iperf3-<flow>-{client,server}.jsonl, frr-<node>.log
  report/               index.html, timeline.png, metrics.json (section 11)

runs/<YYYYmmdd-HHMMSS>-<profile-name>-summary/     after --repeat N (or `labctl summary`)
  summary.html, summary.csv, summary.json, boxes.png
```

`meta.json` timeline fields (epoch seconds): `started`, `traffic_start`, `t0` (profile start: t = 0 of the events), `t_end` (t0 + duration), `traffic_end` (t_end + cooldown), `ended`. `status` is `running`, `ok`, `failed` (+ `error`) or `interrupted`; it is written at the start and again at the end, so a crashed run shows `running`.

A run, in order (`labctl.engine.run`): render with the profile's OSPF profile and `medium_overrides`, deploy, `wait_converged`; start the collectors; 1.5 s later start the traffic (baseline); at t0 play the events; at `t_end` revert whatever is still active; cooldown; stop traffic and collectors; copy the FRR logs and configs; destroy the lab (unless `--keep`); build the report. With `--repeat N` the lab is redeployed for every run, a failed run doesn't stop the others, and a summary is written at the end. Any exception or Ctrl+C runs the same cleanup (revert every fault, stop traffic and collectors, destroy).

### Command line

```bash
python -m labctl run PROFILE [--ospf default|tuned|bfd] [--repeat N] [--out runs/] [--keep] [--no-report]
python -m labctl validate PROFILE...        # schema + references + actions/targets/params/models; no lab needed
python -m labctl report RUN_DIR             # rebuild a report from the saved data
python -m labctl summary RUN_DIR... [--out DIR]   # mean ± sd over runs (done by `run --repeat` itself)
python -m labctl matrix EXPERIMENT [--resume DIR] [--report-only]   # section 12
python -m labctl deploy [--ospf PROFILE]    # by hand; a run deploys by itself
python -m labctl destroy
```

## 9. Event profile file

The schema is `labctl/engine/schema.py` (pydantic). A profile describes a **real phenomenon**: its `description` states cause → what happens physically → expected reaction of routing and traffic.

```yaml
name: microwave-rain-fade
description: >
  The primary fiber is cut, traffic fails over to the microwave backup, then a storm
  passes over the microwave path. Adaptive modulation steps capacity down, the link
  drops at the peak and comes back as the rain passes. OSPF keeps routing over the
  degraded link until it is down; TCP goodput collapses before that.
seed: 42
ospf_profile: bfd                  # optional; the CLI flag overrides it
duration: 300s
baseline: 30s                      # traffic before the first event (default 30s)
cooldown: 30s                      # traffic after the profile (default 30s)
bandwidth_notification: false      # optional; see section 5 (ospf_cost from notified_cost)
medium_overrides: {}               # optional, e.g. {r1-r3: wifi}
traffic:
  - {id: probe, type: ping, src: h1, dst: h2, interval: 10ms}
  - {id: udp1, type: iperf3-udp, src: h1, dst: h2, rate: 50M}
  - {id: tcp1, type: iperf3-tcp, src: h1, dst: h2, streams: 1, congestion: cubic}
events:
  - {id: cut-primary, at: 20s, action: link_down, target: r2-r4}
  - id: rain
    after: cut-primary
    delay: 10s
    action: link_quality
    target: r1-r3
    model: {name: rain_fade, frequency_ghz: 23, length_km: 5, peak_mm_h: 80, build_s: 60, hold_s: 30, decay_s: 90}
    update: 1s
  - {id: freeze, when: "route_changed(r1)", after: rain, action: node_freeze, target: r3, duration: 20s}
```

Rules:
- Event times are measured from the end of `baseline` (t = 0 = profile start).
- **Traffic** times are measured from the start of the baseline, when traffic starts. Without `start` a flow starts with the baseline; without `duration` it runs until the end of the cooldown.
- Each event has exactly one anchor:
  - `at`;
  - `after` (+ optional `delay`): starts when the named event's apply has succeeded;
  - `when`, optionally gated by `after`: the condition is armed only once that event has started.
- **Conditions** (`labctl/engine/conditions.py`), evaluated on the collectors' samples (section 7):
  - `route_changed(rX)`: rX's OSPF next hops (interface + gateway of each selected route) differ from the last `routes` sample taken **before** arming. So a reroute caused by the `after` event is not missed when it happens within the first poll interval.
  - `ospf_neighbor_down(rX, rY)`: the first `ospf_neighbors` sample of rX taken after arming has no Full adjacency with rY's router id. rX and rY must share a link.
  - `link_state(rX-rY, down)`: the first `links` sample after arming in which either end is not `operstate UP`. `up`: both ends UP in samples taken after arming.
  - A condition fires up to one poll interval after the change (routes and neighbors 0.5 s, links 1 s); `observed_ts` in the trigger line is the sample's time, so the detection delay is measurable. A router that is frozen produces no samples, so its conditions wait.
  - Armed at the profile start, or, with `after`, when that event's apply succeeded. A condition that never holds ends as a `skip` line.
- `duration` = automatic revert. Without it, the effect lasts to the end of the profile, and cleanup reverts it.
- An event has either `params` (fixed values) or `model` (+ `update`, default 1s, at least 100ms), not both. A `model` event's `action` is `link_quality`.
- **Traffic** `type` is `ping` (field `interval`, default 10ms), `iperf3-udp` (`rate`, optional `length` = datagram payload in bytes) or `iperf3-tcp` (`streams`, default 1; `congestion`: `cubic`|`bbr`|`reno`, default the kernel's). All types take `src`, `dst`, `start` and `duration`; iperf3 flows also `interval` (reporting interval, default 500ms). `src` and `dst` are hosts.
- `link_flap` events without a `seed` in their params get one derived from the profile's `seed` and the event id, so a profile replays the same flaps.
- An `after` event whose predecessor failed to apply is skipped (a `skip` line); so is an event whose time comes after the profile's end.
- **`labctl validate`** also reports two `at` events that hold the same lock on one target at the same time (e.g. `link_flap` during a `link_down` of the same link), because the second apply would fail at run time.
- **Units:** durations as `500ms`, `20s`, `2m`; rates as `500K`, `50M`, `1G` (bits per second).
- `action`, `target`, `params` and `model` pass through unchanged to sections 4 and 5. The engine validates `action` against `ACTIONS`, targets with `lab.resolve_link` / `lab.routers`, and `model` with `build_model`.

## 10. Time

- All timestamps are **Unix epoch seconds as a float** (`time.time()`) from the host clock.
- All containers share the host kernel and therefore its clock, so timestamps from traffic, FRR logs and primitives can be compared directly.
- Durations in profiles are strings with a unit; in Python APIs they are float seconds.

## 11. Per-event metrics

Module `labctl.report.metrics`; written to `report/metrics.json` (`{"run", "profile", "ospf_profile", "repeat", "status", "events": {event_id: {"action", "target", "t_apply", <metric>: value | null}}}`) and shown in the report. `labctl.report.summary` aggregates them over runs: n, mean, sample sd, min, max per event and metric, leaving out runs whose status isn't `ok`.

- **One event** = all handles with its `event_id` (a model event has link_quality, link_down and ospf_cost handles), active from its first apply (*a*) to its last revert (*z*). Without a revert, *z* = the end of traffic.
- **Flows:** the first flow of each type (ping, iperf3-udp, iperf3-tcp); the path is that of the first flow's ends.
- **Reference:** the `PRE_S` = 5 s before *a*, not the run's baseline, so an event during an earlier failover is measured against the failed-over state.
- `null` = not applicable or never happened (e.g. no adjacency lost during a degradation: that is the point of the blind-spot metric).

| Metric | Definition | Source, resolution |
|---|---|---|
| `active_s` | *z* − *a* | event log |
| `adj_down_s` | first adjacency out of Full involving the target (both ends of a link; any neighbor of a node) − *a* | FRR log, 1 ms |
| `spf_s` | first SPF run on any router − *a* | FRR log, 1 ms |
| `reroute_s` | first change of the h1 → h2 path − *a*. A change is seen by the route polls; it is dated to the **first SPF run that ended between the poll that showed it and the previous one, on a router of the old or the new path** (routes change only through SPF, and the first SPF after a change already sees the LSA that caused it), else to the poll | polls 0.5 s, refined by the FRR log |
| `outage_max_s`, `outage_total_s`, `lost_probes` | ping outages overlapping [*a*, *z*]: longest, sum, probes lost. Outage = last reply before the gap → first reply after it | ping `-D` timestamps |
| `restored_s` | first reply after the first outage − *a* (connectivity back) | ping |
| `failback_outage_s` | longest outage starting within 10 s after *z* | ping |
| `path_back_s` | first time after *z* the path is the one before *a* again − *z* (0 = it never changed) | as `reroute_s` |
| `udp_loss_pct`, `udp_jitter_ms` | mean over the UDP intervals whose middle is in [*a*, *z*) | iperf3 intervals (0.5 s) |
| `udp_bad_s` | time in intervals with loss > 5 % | same |
| `tcp_pre_mbps`, `tcp_during_mbps`, `tcp_drop_pct` | mean goodput before / during; drop = 1 − during ÷ before | same |
| `tcp_retransmits` | sum over the intervals in [*a*, *z*) | same |
| `tcp_lag_s` | **TCP recovery vs routing recovery:** from connectivity back (`restored_s`) to the start of the first interval with goodput ≥ 1 % of before (a stalled TCP sends only single retransmissions, far below that). A lower bound, one interval of resolution | ping + iperf3 |
| `tcp_recovered_s` | from *z* to the end of the first interval starting after *z* with goodput ≥ 90 % of before | iperf3 |
| `blind_udp_s`, `blind_tcp_s` | **routing blind spot:** time in intervals with UDP loss > 5 % (TCP goodput < 50 % of before) while the h1 → h2 path, at the interval's middle, still crosses the target link (or node) | iperf3 + path |

Known limits: interval metrics have 0.5 s resolution (a 40 ms outage makes one "bad" interval); the blind spot is attributed to every event whose target the path crosses, even if another event caused the loss; with ECMP only the first next hop is followed.

## 12. Experiment matrix

`labctl matrix experiments/<name>.yaml` (module `labctl.engine.matrix`, comparison `labctl.report.matrix`).

```yaml
name: blind-spot
description: ...
repeat: 3                          # runs per cell
ospf: [tuned]                      # OSPF profiles; default: each profile's own
profiles: [../profiles/wifi-walk-away-and-back.yaml, ...]   # relative to the experiment file
variants:                          # optional; default one variant "base" (the profile as it is)
  - {name: bn-off, set: {bandwidth_notification: false}}    # `set`: top-level profile fields
  - {name: bbr, tcp_congestion: bbr}                         # every iperf3-tcp flow
```

- **Cells** = profiles × variants × OSPF profiles; each is run `repeat` times. Every variant profile is written to the matrix directory and validated (all cells) before the first run.
- **Order and lab reuse:** runs are grouped by (OSPF profile, medium overrides). The lab is deployed once per group and reused for the next run when every link baseline is back in force (`check_baselines()`) and the previous run succeeded; otherwise it is redeployed. Each run still waits for convergence. Inside a group the repeats are interleaved (repeat 1 of every cell, then repeat 2, ...), so a drift of the machine over hours spreads over all cells. A reused lab's FRR log continues; each run copies only its own part.
- **Output:** `runs/<stamp>-matrix-<name>/`: `profiles/` (the variant profiles), `runs/` (every run, a normal run directory), `matrix.json` (the plan and every run's outcome, written after each run), `matrix.html`, `matrix.csv` (profile, variant, ospf, event, metric, n, mean, sd, min, max) and `boxes-<profile>--<event>.png`.
- **Resume:** `--resume DIR` continues an interrupted matrix: finished runs are kept, failed ones run again. `--resume DIR --report-only` rebuilds the comparison.
- A failed run is recorded and left out of the statistics; the matrix goes on.
