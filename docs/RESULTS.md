# Results

What the experiments in `experiments/` measured, and what it means. Every number here is a
mean ± standard deviation over the repeats of one cell, taken from that experiment's summary
in [`results/`](../results/) (one CSV per experiment: profile, variant, OSPF profile, event,
metric, unit, n, mean, sd, min, max); single runs are never quoted as results. Metric names are
the ones defined in `docs/CONTRACTS.md` §11.

| Experiment | Cells | Repeats | Runs | Data |
|---|---|---|---|---|
| failure-detection | 1 profile × 3 OSPF | 5 | 15 | [`results/failure-detection.csv`](../results/failure-detection.csv) |
| blind-spot | 3 profiles × 2 variants, tuned | 3 | 18 | [`results/blind-spot.csv`](../results/blind-spot.csv) |
| control-priority | 1 profile × 2 variants, tuned | 3 | 6 | [`results/control-priority.csv`](../results/control-priority.csv) |
| tcp-congestion-control | 3 profiles × 2 variants, tuned | 3 | 18 | [`results/tcp-congestion-control.csv`](../results/tcp-congestion-control.csv) |
| realistic-profiles | 9 profiles × 3 OSPF | 3 | 81 | [`results/realistic-profiles.csv`](../results/realistic-profiles.csv) |

All 138 runs finished with status ok. The CSVs are the `matrix.csv` files that
`labctl matrix` wrote; the raw run directories (about 3.4 GB) are not in the repository, and
running the same experiment file again regenerates them.

All runs used the default topology (`lab/topology.yaml`) with the control-plane priority band on,
except where the `control-priority` experiment turns it off. Ping probes every 10 ms set the
resolution of outage metrics; iperf3 reports every 0.5 s set the resolution of UDP and TCP
metrics; routing events are dated to the millisecond from FRR logs.

## 1. Detecting a failure (`failure-detection`)

`profiles/detect-failures.yaml` breaks the primary path r1-r2-r4 four ways, one after another,
under each OSPF setting: default timers (hello 10 s, dead 40 s), tuned (1 s / 3 s) and BFD
(3 × 100 ms, with the tuned timers underneath).

Time until traffic leaves the failed element (`reroute_s`), 5 runs:

| Failure | default | tuned | BFD |
|---|---|---|---|
| Fiber cut (carrier lost) | 34 ± 1 ms | 34 ± 1 ms | 36 ± 1 ms |
| Silent fiber (link up, all frames lost) | 35.0 ± 0.0 s | 2.05 ± 0.00 s | 0.29 ± 0.02 s |
| Router hang (whole box frozen) | 35.3 ± 0.9 s | 2.74 ± 0.23 s | 0.38 ± 0.03 s |
| ospfd hang (forwarding still works) | 40.0 ± 0.0 s | 3.05 ± 0.00 s | 3.05 ± 0.00 s |

What the traffic saw:

| Failure | Metric | default | tuned | BFD |
|---|---|---|---|---|
| Silent fiber | lost pings (`lost_probes`) | 2090 ± 42 | 122 ± 3 | 17 ± 2 |
| Silent fiber | UDP loss over the event | 63.7 % | 3.9 % | 0.7 % |
| Silent fiber | TCP silent after the path is back (`tcp_lag_s`) | 25.0 ± 0.7 s | 1.37 ± 0.01 s | 0 |
| Router hang | lost pings | 2100 ± 42 | 167 ± 17 | 24 ± 3 |
| Router hang | TCP silent after the path is back | 24.3 ± 0.7 s | 0.63 ± 0.23 s | 0 |
| ospfd hang | outage (`outage_max_s`) | none | 40 ms (2 of 5 runs) | 30 ms (1 of 5 runs) |

Findings:

1. **A loud failure costs nothing to detect.** When the carrier drops, the kernel tells ospfd
   at once and the reroute takes 34 ms with every timer setting; timers and BFD only matter for
   failures where the link stays up.
2. **A silent failure lasts as long as the timers.** With default timers the black hole is the
   dead interval minus the time since the last hello: about 35 s here (the hello phase was the
   same in every run; in general anything from 30 to 40 s). Tuned timers cut it to 2–3 s, BFD to
   0.3–0.4 s, a hundredfold improvement for a few lines of configuration.
3. **TCP outlasts the outage.** After a 35 s black hole TCP stays silent for another 25 s
   once the path is back: its retransmission timer has backed off exponentially and the next
   retry is far away. After a 2 s outage the extra silence is about 1 s, after BFD none. The
   application-visible outage is therefore roughly 60 s, not 35 s.
4. **ospfd hang: a false alarm under every setting.** The routing daemon stops, forwarding
   continues, and after the dead interval the neighbours declare r2 dead and move traffic to the
   microwave for no reason (TCP throughput drops by 60 %, from fiber to the slower link). BFD
   does not help here: bfdd is a separate process and keeps answering, so detection falls back
   to the 3 s dead interval.
5. **Failback is slower than failover.** Returning to the fiber after the link comes back
   (`path_back_s`) takes 10 s with default timers (a hello interval) and 1 s with tuned timers;
   after a node hang it takes 15 s and 6 s, because OSPF waits out its 5 s minimum LSA interval
   (RFC 2328 MinLSInterval) before re-originating.

## 2. The blind spot and bandwidth notification (`blind-spot`)

Three degradations of a link that stays up, with tuned timers, each without (`bn-off`) and with
(`bn-on`) bandwidth notification: the OSPF cost follows the link's rate (`notified_cost`,
`docs/MODELS.md` §3.8). 3 runs per cell.

| Scenario (event) | Metric | cost fixed | cost follows rate |
|---|---|---|---|
| Wi-Fi walk away and back (`drive`) | traffic leaves the link (`reroute_s`) | 56.3 ± 0.5 s | 19.1 ± 0.0 s |
| | TCP below half speed on the link (`blind_tcp_s`) | 70.0 ± 2.6 s | 8.8 ± 0.3 s |
| | UDP loss > 5 % on the link (`blind_udp_s`) | 28.5 ± 3.6 s | 0 |
| | lost pings | 1190 ± 190 | 14 ± 2 |
| | UDP loss over the event | 10.3 % | 1.0 % |
| Rain fade on the microwave (`rain`) | traffic leaves the link | 22.7 ± 0.0 s | 6.0 ± 0.0 s |
| | TCP below half speed on the link | 16.5 ± 0.0 s | 0 |
| | lost pings | 64 ± 8 | 7 ± 2 |
| Dirty fiber connector (`dirt`) | traffic leaves the link | 50.0 ± 2.0 s | 48.4 ± 6.2 s |
| | TCP below half speed on the link | 24.5 ± 1.8 s | 22.5 ± 5.9 s |
| | UDP loss > 5 % on the link | 11.3 ± 1.9 s | 9.7 ± 5.6 s |
| | lost pings | 264 ± 85 | 240 ± 250 |

Findings:

1. **Plain OSPF holds on to a dying link.** Without notification traffic leaves the Wi-Fi link
   only when hellos stop getting through, 56 s into the walk; for 70 s before that TCP runs at
   under half its earlier speed, and for 28 s UDP loses more than 5 %. Tuned timers do not help
   here: the link is up and hellos mostly pass.
2. **Notification closes the blind spot when the rate falls.** With the cost tied to the rate,
   traffic leaves the Wi-Fi link 37 s earlier and the microwave 17 s before the rain takes it
   down. Lost pings fall from 1190 to 14 and from 64 to 7; the remaining loss is the moment of
   the switch itself.
3. **It cannot help with loss at a constant rate.** A dirty connector keeps the line rate and
   corrupts frames, so the cost has nothing to follow: both variants stay on the fiber until the
   hellos die at about 50 s, with the same blind time within the spread. Detecting this needs a
   loss-based metric (or BFD tuned to declare a lossy link down), not a rate-based one.
4. The `cut-primary` event in the rain profile (the fiber cut that pushes traffic onto the
   microwave) also shows fewer lost pings with notification (65 → 8); that is not a separate
   effect: the cut's span covers the rain, so it counts the same packets.

## 3. Control-plane priority under overload (`control-priority`)

`profiles/failover-to-lte-congestion.yaml`: the branch loses the microwave (5 s) and the fiber
(10 s) and lives on a loaded LTE cell (`cell_load`, 20 Mbit/s nominal); 60 s into the LTE
period a 30 Mbit/s UDP backup job starts for 30 s, on top of 5 Mbit/s UDP, TCP and pings. With
the control band on (`prio-on`, the default) OSPF hellos bypass the data queue on every link;
with it off (`prio-off`) they wait in the same netem FIFO as the data. Tuned timers, 3 runs.

| Metric (whole LTE period) | prio-on | prio-off |
|---|---|---|
| OSPF adjacency on the LTE link lost | never | 66.2 ± 2.4 s into the period, 6 s after the bulk job starts |
| longest outage (`outage_max_s`) | 0.57 ± 0.13 s | 8.1 ± 1.8 s |
| lost pings | 1570 ± 62 | 1990 ± 300 |
| UDP loss | 25.2 ± 2.9 % | 30.3 ± 3.2 % |
| seconds with UDP loss > 5 % (`udp_bad_s`) | 42.8 ± 1.6 s | 49.5 ± 6.1 s |

Findings:

1. **Without priority, overload kills the routing.** The 35 Mbit/s offered to a ~20 Mbit/s
   cell fills the queue; hellos queue behind the data or are tail-dropped, 3 s pass without
   one getting through, the adjacency drops, and the branch has no route at all for about 8 s until it re-forms.
   Congestion that should only cost bandwidth turns into a complete outage.
2. **With priority the overload costs only bandwidth.** The adjacency survives; loss rises
   during the backup job (that is the link's capacity), but there is no outage beyond the 0.6 s
   failover itself.
3. This is why real routers put OSPF, BFD and ARP in a priority queue, and why the lab does the
   same by default (`docs/MODELS.md` §2): without it, every overload experiment would also be an
   accidental routing-failure experiment.
4. `blind_udp_s` and `blind_tcp_s` are lower with `prio-off` (27 vs 43 s, 88 vs 110 s); this is
   not an improvement: those metrics count only time while the path still crosses the link,
   and with `prio-off` there was no path for part of the period.

## 4. TCP congestion control: CUBIC vs BBR (`tcp-congestion-control`)

The wireless and LTE profiles, with the iperf3 TCP flow using CUBIC (loss-based, the Linux
default) or BBR (model-based). Tuned timers, 3 runs per cell. Goodput in Mbit/s; "before" is
the 5 s before the event.

| Profile (event) | Metric | CUBIC | BBR |
|---|---|---|---|
| Wi-Fi interference (`neighbour`) | goodput before | 134 | 128 |
| | goodput during | 59 ± 1 | 116 ± 5 |
| | drop | 56 % | 9 % |
| | retransmits | 2590 ± 150 | 27 700 ± 2600 |
| | TCP below half speed (`blind_tcp_s`) | 56.7 ± 2.3 s | 5.2 ± 2.9 s |
| Wi-Fi roaming (`roam`) | goodput during | 128 ± 0 | 123 ± 0 |
| | drop | 4 % | 4 % |
| | retransmits | 4690 ± 95 | 1520 ± 28 |
| LTE failover and congestion (`cell`) | goodput during | 7.5 ± 0.4 | 7.2 ± 0.4 |
| | retransmits | 3700 ± 580 | 1040 ± 180 |

Findings:

1. **On random loss, BBR keeps its speed and CUBIC does not.** Interference loses frames in
   bursts that have nothing to do with congestion. CUBIC treats every loss as congestion and
   halves its window, ending at 44 % of its earlier goodput; BBR estimates the bottleneck rate
   and RTT instead and keeps 91 %. The price is retransmissions: BBR keeps sending into the
   loss and retransmits ten times as much.
2. **On short gaps and real congestion they are equal.** Roaming gaps (the longest 0.4 s) cost
   both about 4 %; on the overloaded LTE cell both get about 7 Mbit/s, the capacity left.
   BBR retransmits 3–3.6 times less in both, as expected of a sender that paces at the
   estimated rate instead of probing until a buffer overflows.
3. **TCP outlasts a long outage** (from `failure-detection`, §1): after the 35 s black hole of
   a silent failure with default timers, TCP stays silent for another 25.0 ± 0.7 s because its
   retransmission timer has backed off exponentially; after 2 s (tuned) the extra silence is
   1.4 s, after BFD none. The outage the application sees is the routing outage plus this tail.

## 5. Realistic profiles under three timer settings (`realistic-profiles`)

The nine profiles in `profiles/` (each models a real phenomenon; see its header), each run under
default timers, tuned timers and BFD. 3 runs per cell. Only the cells where the timer setting
changes the outcome are listed; the full table is `results/realistic-profiles.csv`.

| Profile (event) | Metric | default | tuned | BFD |
|---|---|---|---|---|
| Router hang, 10 s (`box-hang`) | longest outage | 10.1 ± 0.0 s | 3.04 ± 0.01 s | 0.34 ± 0.02 s |
| | lost pings | 618 ± 2 | 185 ± 1 | 22 ± 2 |
| | TCP silent after the path is back | 4.6 ± 0.3 s | 0.38 ± 0.01 s | 0 |
| ospfd hang, 15 s (`ospfd-hang`) | traffic rerouted | no | after 2.2 s | after 2.3 s |
| | TCP drop over the event | 0 % | 53 % | 53 % |
| Dirty fiber (`dirt`) | traffic leaves the fiber | 65.0 ± 0.0 s | 52.6 ± 2.8 s | 46.2 ± 1.1 s |
| | longest outage | 8.25 ± 0.40 s | 0.33 ± 0.17 s | 0.09 ± 0.03 s |
| | lost pings | 1140 ± 12 | 405 ± 130 | 135 ± 35 |
| | UDP loss | 15.0 % | 4.2 % | 1.3 % |
| Wi-Fi roaming (`roam`) | Wi-Fi link declared down | never | never | at 12.6 s |
| | TCP drop over the event | 4.1 % | 4.1 % | 22 ± 9 % |
| Wi-Fi interference (`neighbour`) | Wi-Fi link declared down | never | never | at 9.6 ± 4.2 s |
| Loose copper connector (`loose`) | lost pings | 4 ± 0 | 14 ± 2 | 14 ± 2 |
| | back on the copper after the flapping | 37.7 s | 6.0 s | 6.0 s |
| Reboot (`reboot`) | longest outage | 35 ms | 29 ms | 28 ms |
| | back on r2 after the reboot | 20.1 s | 16.1 s | 16.1 s |

Where the timer setting makes no difference: the Wi-Fi walk (traffic leaves the link after
49–57 s whatever the timers; 61–69 s of TCP below half speed), the rain fade (22.7 s), the
shared-duct double cut and the LTE failover (both rerouted in 34–40 ms by carrier loss).

Findings:

1. **Faster detection is not always better.** BFD (3 × 100 ms) declares a link dead after
   300 ms without a packet. A Wi-Fi handover gap lasts up to 400 ms, and an interference burst
   can swallow three BFD packets in a row, so BFD takes the Wi-Fi link down where hellos never
   do: on roaming TCP then loses 22 % of its goodput instead of 4 %. Tuned 1/3 s timers ride
   out both. BFD on radio links needs a longer multiplier, or a detection time above the
   longest expected handover.
2. **Slow timers damp a flapping link.** With default timers an adjacency on the loose copper
   connector needs a hello interval to come back, longer than the link stays up between flaps,
   so traffic stays on the backup until the flapping ends: 4 lost pings against 14 with fast
   detection, which moves traffic back and forth on every flap. The price is 38 s before the
   copper is used again, against 6 s.
3. **Slow timers also hide a short daemon hang.** A 15 s ospfd hang is shorter than the 40 s
   dead interval: with default timers nothing happens, and forwarding continues. With tuned
   timers or BFD the neighbours give up on r2 after 2–3 s and move traffic to the microwave
   for nothing, costing TCP half its goodput. A short hang of the whole box is the opposite
   case: default timers leave the full 10 s as an outage.
4. **A dirty connector is caught by the hellos, eventually.** The bit-error rate rises over
   60 s; tuned timers and BFD lose the adjacency 46–53 s into it, near the worst of it, and keep the
   outage under 0.4 s. With default timers the adjacency survives the whole degradation and
   only drops when the connector starts flapping, 65 s into the event, with an 8 s outage and 15 % UDP loss.
5. **A planned reboot is cheap.** The interfaces go down first, so traffic moves in 62 ms with
   any setting; getting back onto r2 takes 16–20 s (adjacency, then the 5 s minimum LSA
   interval).

## Summary

| Situation | What decides the outcome | Best setting here |
|---|---|---|
| Carrier lost (cut, reboot, falls out) | nothing: 34–62 ms with any timers | any |
| Silent failure, frozen box | the dead interval | BFD (0.3 s vs 35 s) |
| Rate falls (Wi-Fi distance, rain) | whether the cost follows the rate | bandwidth notification |
| Loss at a constant rate (dirty fiber) | when hellos or BFD give up | BFD, tuned |
| Short gaps and bursts on radio | not reacting | tuned timers; BFD false-triggers |
| Flapping connector | not reacting | default timers, or dampening |
| Overload | hellos getting through | control-plane priority |
| TCP on lossy radio | the congestion control | BBR |

No single timer setting wins everywhere: fast detection is right for wired links and frozen
equipment and wrong for radio gaps and flapping links. The routing outage also understates the
user's outage, by up to 25 s, because TCP backs off.
