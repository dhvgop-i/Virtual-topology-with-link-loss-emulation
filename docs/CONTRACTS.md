# Contracts between the two halves of the project

**Status: DRAFT, proposed by Person A (Ivan) on 2026-10-20, to be agreed with Person B.**
Anything marked *(proposal)* is open for change. Once both of us agree, remove "DRAFT" from the line above and treat changes as breaking: discuss first, then update this file in the same commit as the code.

The project splits like this (see `PROJECT_CONTEXT` §4):

- **Person A, network & fault injection:** topology, FRR, the "how to break it" primitives, dynamic link models.
- **Person B, orchestration & observability:** the CLI, the profile engine (the "when to break it"), traffic, collectors, the report.

This file defines where the two halves meet:

1. [Repository layout](#1-repository-layout)
2. [Naming: lab, nodes, interfaces, links](#2-naming)
3. [Topology API (A → B)](#3-topology-api)
4. [Fault primitive API (A → B)](#4-fault-primitive-api)
5. [Dynamic link models (A → B)](#5-dynamic-link-models)
6. [Event log schema `events.jsonl`](#6-event-log-eventsjsonl)
7. [State and metrics logs (B, with A's command list)](#7-state-and-metrics-logs)
8. [Run directory layout](#8-run-directory-layout)
9. [Profile file (shared, sketch)](#9-event-profile-file-sketch)
10. [Time](#10-time)

---

## 1. Repository layout

```
setup/                  environment: install.sh, verify.sh, versions.env, vm/   (A, done)
lab/                    the emulated network                                     (A)
  topology.yaml           single source of truth: nodes, links, costs, OSPF profiles
  templates/              Jinja2 templates for frr.conf, daemons, clab topology
  build/<ospf-profile>/   rendered files (git-ignored, regenerated on every deploy)
labctl/                 Python package, run with .venv/bin/python
  topology/               render, deploy, destroy, wait for convergence          (A)
  faults/                 fault primitives: apply / update / revert              (A)
  models/                 dynamic link models (distance, Gilbert-Elliott, ...)   (A)
  engine/                 profile schema, scheduler, tracks, triggers            (B)
  traffic/                ping / iperf3 runners                                  (B)
  collect/                state and metric collectors                            (B)
  report/                 metric extraction, plots, HTML                         (B)
  cli.py                  `labctl` command line (typer)                          (B)
profiles/               event profiles (*.yaml)                                  (A+B)
runs/                   results, one directory per run (git-ignored)             (B)
docs/                   INSTALL.md, CONTRACTS.md, ...
```

Rule: A's modules never import B's modules. B's modules import A's only through the APIs in sections 3–5.

## 2. Naming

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

### Addressing and costs (defined in `lab/topology.yaml`)

| Link | Role | Subnet | Endpoints | OSPF cost |
|---|---|---|---|---|
| r1-r2 | primary | 10.0.12.0/24 | r1:eth1 – r2:eth1 | 10 |
| r2-r4 | primary | 10.0.24.0/24 | r2:eth2 – r4:eth1 | 10 |
| r1-r3 | backup | 10.0.13.0/24 | r1:eth2 – r3:eth1 | 20 |
| r3-r4 | backup | 10.0.34.0/24 | r3:eth2 – r4:eth2 | 20 |
| r2-r3 | cross | 10.0.23.0/24 | r2:eth3 – r3:eth3 | 15 |
| r1-r5 | last resort | 10.0.15.0/24 | r1:eth3 – r5:eth1 | 50 |
| r5-r4 | last resort | 10.0.45.0/24 | r5:eth2 – r4:eth3 | 50 |
| h1 LAN | access | 192.168.1.0/24 | r1:eth4 (.1) – h1:eth1 (.10) | passive |
| h2 LAN | access | 192.168.2.0/24 | r4:eth4 (.1) – h2:eth1 (.10) | passive |

- On a router link, router `rX` has the address `.X`.
- Loopbacks are `10.255.0.X/32`, which is also the router ID.

Expected h1 → h2 paths:

| Failure | Path | Cost |
|---|---|---|
| none | r1 → r2 → r4 | 20 |
| r1-r2 or r2-r4 | r1 → r3 → r4 | 40 |
| r2-r4 + r1-r3 | r1 → r2 → r3 → r4 | 45 |
| r1-r2 + r1-r3 | r1 → r5 → r4 | 100 |

The cross-link cost is 15 rather than 10 so that there is never an equal-cost tie (ECMP).

## 3. Topology API

Module `labctl.topology` (A). This is the interface B's orchestrator uses for a run:

```python
from labctl.topology import Lab

lab = Lab.load("lab/topology.yaml")          # parse + validate (pydantic)
lab.render(ospf_profile="default")           # -> lab/build/default/  (clab yml + frr configs)
lab.deploy()                                 # containerlab deploy; idempotent (--reconfigure)
lab.wait_converged(timeout=90)               # all OSPF adjacencies Full + hosts reachable + routes stable 3 s
lab.destroy()                                # containerlab destroy --cleanup; safe to call twice
lab.copy_config_to(run_dir)                  # copies topology.yaml + rendered configs for the record
lab.frr_log("r2")                            # host path of r2's FRR log (bind-mounted, readable, survives destroy)
lab.vtysh_json("r2", "show ip ospf neighbor json")   # helper for collectors

lab.container("r2")                          # -> "clab-netlab-r2"
lab.resolve_link("r2-r4")                    # -> Link(a=Endpoint("r2","eth2"), b=Endpoint("r4","eth1"), ...)
lab.routers, lab.hosts, lab.links            # parsed model objects
```

- `ospf_profile` is one of the profiles in `topology.yaml`:
  - `default`: hello 10 s, dead 40 s.
  - `tuned`: hello 1 s, dead 3 s.
  - `bfd`: tuned plus BFD at 100 ms × 3.
- `deploy` and `destroy` raise `LabError` on failure. The orchestrator must call `destroy()` in a `finally` block.
- `wait_converged` also waits until no router's OSPF routes have changed for 3 s. Full adjacencies alone aren't enough: in testing, SPF was still moving traffic between paths for about 2 s after every adjacency was Full.
- `render()` can be called on a running lab; it never touches the live FRR logs. `deploy()` starts them empty.
- There is also a manual helper: `python -m labctl.topology {render,deploy,destroy,status} [--ospf PROFILE]`.

## 4. Fault primitive API

Module `labctl.faults` (A). It is async, because B's scheduler is asyncio.

```python
from labctl.faults import FaultInjector

inj = FaultInjector(lab, event_log)          # event_log: anything with .write(dict)  (B provides the JSONL writer)

h = await inj.apply("link_quality", "r2-r4", {"delay_ms": 50, "loss_pct": 2},
                    event_id="degrade", ts_planned=t0 + 30.0)
await inj.update(h, {"delay_ms": 80, "loss_pct": 5}, ts_planned=...)   # dynamic models; only for updatable actions
await inj.revert(h, ts_planned=...)          # restores the exact previous state
await inj.revert_all()                       # cleanup on crash / Ctrl+C: reverts every active handle, newest first
```

Contract rules:

- **`apply`** returns once the change is in effect in the kernel or container. It returns a `Handle` (`id`, `event_id`, `action`, `target` in canonical form, `params`, `ts_applied`).
- **`revert`** is idempotent: reverting twice is not an error.
- **Background actions** (`link_flap`): `apply` returns at once, and the flapping runs as a background task until `count` is reached or until `revert` is called.
- **Errors:** an invalid action, target or params raises `FaultError` **before** anything is changed. A command that fails partway rolls back what was already applied, then raises `FaultError`.
- **Logging:** every apply, update and revert writes one line to `event_log` (section 6), whether it succeeds or fails. B's engine doesn't log primitives itself, only its own scheduler events.
- **Concurrency:** two active handles on the same link with the same mechanism (for example two `link_quality` on r2-r4) are rejected with `FaultError`. Combine the parameters in one handle instead.

### Actions

| Action | Target | Params | Mechanism | Revert | update |
|---|---|---|---|---|---|
| `link_down` | link | — | `ip link set <a> down` (the peer loses carrier: a **loud** failure) | `ip link set up` | no |
| `link_quality` | link | `delay_ms`, `jitter_ms`, `loss_pct`, `loss_corr_pct`, `rate_mbit`, `corrupt_pct`, `reorder_pct`, `duplicate_pct`, `ge` (Gilbert-Elliott `{p_pct, r_pct, bad_loss_pct=100, good_loss_pct=0}`: the chance per packet of good→bad and bad→good, and the loss in each state), `direction`: `both`\|`a2b`\|`b2a` (default `both`) | `tc qdisc replace … netem` on egress of each affected end; `update` uses `tc qdisc change` | delete the qdisc | **yes** |
| `link_silent` | link | `direction` (default `both`) | netem `loss 100%`; the interface stays up (a **silent** failure, found only by hello/dead or BFD) | delete the qdisc | no |
| `link_flap` | link | `down_s` (number or `[min, max]`), `up_s` (number or `[min, max]`), `count`, `seed` | loop of `link_down`/up | stop the loop, leave the link up | no |
| `node_freeze` | node | — | `docker pause` (all links stay, everything stops: a **silent** node failure) | `docker unpause` | no |
| `node_reboot` | node | `down_s` (default 5) | all data interfaces down, FRR stopped, wait, FRR started, interfaces up. **Not** `docker restart`, which loses the veth links (verified in `verify.sh`) | — (the action completes by itself) | no |
| `daemon_kill` | node | `daemon`: `ospfd`\|`bfdd`\|`zebra` | kill the daemon: control-plane failure, forwarding continues on stale routes | restart the daemon | no |

**Implemented (walking skeleton):** `link_down`, `link_quality`, `link_silent`. The rest arrive in weeks 4–5 with the same signatures.

Manual use: `python -m labctl.faults ACTION TARGET [key=value ...] [--for SECONDS] [--log FILE]`. For example, `python -m labctl.faults link_quality r1-r2 delay_ms=50 loss_pct=2 --for 30`.

Measured on the 5-router lab, failing r2-r4 while h1 pings h2 every 10 ms:

| OSPF profile | `link_down` (loud) | `link_silent` (silent) |
|---|---|---|
| default (hello 10 / dead 40) | 0.03 s | 31.0 s |
| tuned (hello 1 / dead 3) | 0.04 s | 3.0 s |
| bfd (100 ms × 3) | 0.04 s | 0.26 s |

## 5. Dynamic link models

Module `labctl.models` (A). These are pure, deterministic functions of time; they don't do any I/O.

```python
from labctl.models import build_model

m = build_model({"model": "distance", "from_m": 2000, "to_m": 100, "back_to_m": 2500,
                 "speed_mps": 25}, seed=42)
m.duration                 # seconds until the model finishes (None = endless)
m.params_at(t)             # -> {"delay_ms": ..., "loss_pct": ..., "rate_mbit": ..., "link": "up"|"down"}
```

B's engine samples `params_at(t)` every `update` seconds (from the profile) and calls `inj.update(...)` with the result, or `link_down`/revert when `link` changes. The same seed always gives the same series, which makes runs repeatable. Planned models: `ramp`, `step`, `sine`, `random_walk`, `gilbert_elliott`, `distance`.

## 6. Event log `events.jsonl`

One JSON object per line, appended in the order things happen. Primitives (A) write the `apply`/`update`/`revert` lines; B's engine writes the `scheduler` lines (`trigger`, `skip`, `start`, `end`).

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
| `params` | object | the effective parameters |
| `phase` | `apply` \| `update` \| `revert` \| `trigger` \| `skip` \| `start` \| `end` | |
| `ok`, `error` | bool, string \| null | outcome |
| `exec_ms` | float | how long the commands took |
| `commands` | list[string] | exact commands run (for reproducibility and debugging) |

Lag (`ts_actual − ts_planned`) shows how precise the scheduler is. Report it.

## 7. State and metrics logs

These are owned by B. This section fixes only the format and which FRR commands to poll (A).

**`state.jsonl`** has one line per poll per node:
`{"ts": float, "node": "r1", "kind": "<kind>", "data": <parsed JSON>}`

| kind | Command (`docker exec clab-netlab-<r> vtysh -c …`) | Interval |
|---|---|---|
| `ospf_neighbors` | `show ip ospf neighbor json` | 0.5 s |
| `routes` | `show ip route ospf json` | 0.5 s |
| `bfd_peers` | `show bfd peers json` (only with the `bfd` profile) | 0.5 s |
| `links` | `ip -j -s link` (plain `docker exec`, not vtysh) | 1 s |

FRR also writes its own log, with millisecond timestamps (`log timestamp precision 3`) and every adjacency change (`log-adjacency-changes detail`). On the host it is at `lab.frr_log(node)`, and it survives `destroy`. The orchestrator copies these files into `raw/frr-<node>.log`. **Note:** FRR log timestamps are in **UTC** wall-clock time (`2026/10/20 18:20:46.874`), not Unix epoch; convert them when merging with the other logs.

**Ping gotcha** (found while testing): iputils `ping -w <deadline>` exits early once it receives ICMP errors. During a silent failure, r2 sends "Destination Host Unreachable" after ARP fails, so the samples covering the outage are lost. Instead, run ping without `-w` and stop it with a signal: `timeout -s INT <seconds> ping -D -n -i 0.01 -W 1 <dst>`. Count an outage as the gaps in `icmp_seq` between replies.

**`metrics.jsonl`** *(proposal)* has one line per sample:
`{"ts": float, "source": "ping"|"iperf3", "flow": "h1->h2", "metric": "rtt_ms"|"lost"|"throughput_mbps"|"jitter_ms"|"loss_pct", "value": float}`
For ping, a lost probe is recorded as `metric: "lost", value: 1` at the time the probe was sent.

## 8. Run directory layout

```
runs/<YYYYmmdd-HHMMSS>-<profile-name>/
  meta.json             git commit (+ "dirty" flag), versions fingerprint, seed, ospf profile, host, start/end
  profile.yaml          copy of the event profile
  lab/                  copy of topology.yaml + rendered build/ (frr.conf per router)
  events.jsonl          section 6
  state.jsonl           section 7
  metrics.jsonl         section 7
  raw/                  ping-*.txt, iperf3-*.json, frr-<node>.log
  report/               index.html, plots
```

## 9. Event profile file (sketch)

The schema belongs to B and the failure meaning to A. This is the shape we start from; B finalises it with pydantic.

```yaml
name: skeleton-link-down
seed: 42
ospf_profile: default
duration: 60s
traffic:
  - {type: ping, src: h1, dst: h2, interval: 0.01}
events:
  - id: cut
    at: 20s
    action: link_down
    target: r2-r4
    duration: 20s          # auto-revert at 40s
```

`at`, `duration` and `after` are scheduling (B). `action`, `target`, `params` and `generator` are passed through unchanged to section 4 and section 5 (A).

## 10. Time

- All timestamps are **Unix epoch seconds as a float** (`time.time()`) from the host clock.
- All containers share the host kernel and therefore its clock, so timestamps from traffic, FRR logs and primitives can be compared directly. This is worth stating at the defense.
- Durations in profiles are strings with a unit (`500ms`, `20s`, `2m`); in Python APIs they are float seconds.
