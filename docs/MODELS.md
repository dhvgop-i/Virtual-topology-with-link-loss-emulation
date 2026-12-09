# Link media and physical models

This file records the numbers behind the emulated links: the link media and their baselines, the CPU calibration, and every physical model's formulas, parameters and sources. It is also the input for the defense's "accuracy limitations" part.

## 1. Link media

Defined in `lab/topology.yaml` and applied by `Lab.deploy()` as a netem baseline on both ends of every link (CONTRACTS §2).

| Medium | Rate | Delay | Jitter | Buffer | Stands for | Used on |
|---|---|---|---|---|---|---|
| `fiber` | 1000 Mbit/s | 0.2 ms | — | 50 ms | metro fiber between routers | r1-r2, r2-r4 (primary) |
| `copper` | 100 Mbit/s | 0.1 ms | — | 50 ms | 100BASE-TX patch link | r2-r3 (cross) |
| `microwave` | 400 Mbit/s | 0.2 ms | — | 50 ms | point-to-point radio with adaptive modulation | r1-r3, r3-r4 (backup) |
| `wifi` | 150 Mbit/s | 2 ms | 1 ms | 100 ms | 802.11 link between two nodes | via `medium_overrides` |
| `lte` | 20 Mbit/s | 30 ms | 5 ms | 300 ms | cellular backup uplink | r1-r5, r5-r4 (last resort) |
| `lan` | unlimited | — | — | — | host access LAN | h1, h2 |

**Where the values come from** (sources: section 4):

| Value | Basis | Status |
|---|---|---|
| fiber 1000 Mbit/s | 1000BASE-X line rate [IEEE 802.3] | sourced |
| fiber 0.2 ms | propagation in glass, about 4.9 µs/km (group index about 1.47): 0.2 ms ≈ 40 km of metro fiber | derived |
| copper 100 Mbit/s | 100BASE-TX line rate [IEEE 802.3] | sourced |
| microwave 400 Mbit/s | spectral-efficiency class 7 (1024QAM) on a 56 MHz channel: minimum payload 392 Mbit/s [ETSI EN 302 217-2-2, Table E.8b] | sourced |
| wifi 150 Mbit/s | 802.11n, 1 spatial stream, 40 MHz, MCS 7, short guard interval: PHY rate 150 Mbit/s [IEEE 802.11 HT]. The MAC delivers less (headers, contention, ACKs): a limitation | sourced |
| lte 20 Mbit/s, 30 ms | between the median (9.2 Mbit/s) and 95th percentile (24.2 Mbit/s) LTE TCP downlink throughput; median handshake RTT 70 ms ≈ 2 × 30 ms + the server side [Huang 2013, Table 1] | sourced |
| copper 0.1 ms, microwave 0.2 ms, wifi 2 ms ± 1, lte jitter 5 ms, every buffer | typical orders of magnitude | **nominal**: replace or cite before the final report |

How the baseline becomes netem (`labctl/topology/netem.py`):
- `rate` = the medium's rate; `delay` and `jitter` as given.
- `limit` (netem's queue, in packets) = rate × (delay + jitter + buffer) ÷ (8 × 1500 B). netem's limit covers the packets in its delay line as well as the queue, so delay and jitter are included.
- `corrupt 0%`, `reorder 0%` and (for unlimited media) `rate 0bit` are always written explicitly. `tc qdisc replace` / `change` on an existing netem **keep** corrupt, reorder and rate when they are not mentioned (verified on kernel 6.16), so without this a reverted fault could leave corruption behind.

## 2. CPU calibration

**Question:** is the emulated link the bottleneck, or the host's CPU? If the CPU, every rate measurement would show the laptop, not the network.

Measured 2026-12-09 on the reference machine: AMD Ryzen 7 7735HS (8 cores, 16 threads), Debian 13, kernel 6.16, iperf3 3.21 in netshoot. Traffic h1 → h2 across 3 router hops, single runs.

**Without any rate limit (plain veth):**

| Traffic | Result |
|---|---|
| TCP, 1 stream | 11.4 Gbit/s |
| TCP, 4 streams | 40.9 Gbit/s |
| UDP at 3 Gbit/s | 3.0 Gbit/s, 0.02 % loss |

**With the media baselines** (UDP offered at about twice the link rate; TCP 1 stream, CUBIC):

| Path | Bottleneck medium | UDP delivered (receiver) | TCP goodput | TCP mean RTT under load | Idle RTT (ping) |
|---|---|---|---|---|---|
| r1-r2-r4 | fiber 1000 | 910 Mbit/s | 993 Mbit/s, 0 retransmissions | 26.7 ms | 1.05 ms |
| r1-r3-r4 | microwave 400 | 419 Mbit/s | 397 Mbit/s, 0 retransmissions | 67.1 ms | 1.03 ms |
| r1-r5-r4 | lte 20 | 19.6 Mbit/s | 19 Mbit/s, 0 retransmissions | 478.5 ms | 121 ms |

**Conclusions:**
- The fastest medium (1 Gbit/s) is below 10 % of what the CPU forwards (11.4 Gbit/s single-stream TCP), so **no scaling is needed** on this machine. Every machine that runs experiments must be checked the same way; the rule is that the fastest medium stays at most half of the CPU's maximum.
- TCP fills each link to its nominal rate. Its RTT under load grows from about 1 ms to 27–67 ms (and 478 ms on LTE) because the buffers fill: realistic bufferbloat, and visible in the metrics.
- The idle RTT on the last-resort path is 121 ms because it crosses **two** LTE links (r1-r5 and r5-r4), each 30 ms one way. *(Open question)* A real LTE backup has one radio hop; making r5-r4 fiber (r5 = the provider's LTE gateway) would be more realistic.
- **UDP throughput must be read at the receiver** (`end.sum_received` or the server's per-interval output). The client-side `end.sum` reports the *sending* rate, and its loss count is over a longer window than the sender's, because the buffers keep delivering after the sender stops. Computing "sent × (1 − loss)" gave 27 Mbit/s on a 20 Mbit/s link; the receiver measured 19.6 Mbit/s.

## 3. Physical models

Code: `labctl/models/`; interface: CONTRACTS §5; tests: `tests/test_models.py` (53 tests, no lab needed).

Every model is a chain **cause → physical quantity → link parameters**. Its inputs are of two kinds:
- **physical constants** (path-loss coefficients, sensitivity tables, rain coefficients, protocol timers). Their defaults come from the sources in section 4. Change them only with another source.
- **scenario choices** (distances, timing, storm strength, burst probabilities). They describe *what happens* in a profile, so they have no defaults and need no source. The profile's header comment explains them.

All models are deterministic: the same spec, seed and baseline give the same output. Random models generate their sequence in time order from the seed, so the order of sampling doesn't matter.

### 3.1 Generic generators: `ramp`, `step`, `sine`, `random_walk`

For any `link_quality` field, when no physical model fits. `ramp`: linear from `from` to `to` over `over_s`, then holds. `step`: the baseline until the first `[t, value]`, then each value. `sine`: mean + amplitude · sin(2πt/period). `random_walk`: every `every_s` the value moves by a uniform amount in ±`step`, reflected back into [min, max]. All values are clamped to the field's valid range. All parameters are scenario choices.

### 3.2 `wifi_distance`: two Wi-Fi nodes moving apart and back

**Chain:** distance over time → path loss → mean received power → for each MCS, the packet error rate under fading → rate adaptation picks the MCS → MAC retransmissions add delay and jitter and leave some loss → out of range: beacons lost → link down → back in range → reconnect.

1. **Distance** d(t): linear between the `waypoints` [[t, d], …]; holds the last one.
2. **Path loss** (ITU-R P.1238-13, eq. 1, site-general indoor model): L = 10·α·log10(d) + β + 10·γ·log10(f_GHz) dB. Coefficients from its Table 2 (`environment`, default office NLoS: α 2.39, β 30.13, γ 2.40; shadowing σ 5.01 dB, valid 4–30 m). At 5.2 GHz and 10 m: 71.2 dB.
3. **Received power:** P_rx = `tx_dbm` − L − (`noise_dbm` − (−88)). Default `tx_dbm` 20 dBm: below the 200 mW (23 dBm) mean EIRP limit of the 5150–5350 MHz band [ETSI EN 301 893]. `noise_dbm` −88 dBm = kTB over 40 MHz (−98 dBm) + a 10 dB noise figure. Only its difference from −88 matters: raising it (interference, a noisy site) raises every threshold by as much. With the default, the thresholds are exactly the standard's sensitivity levels.
4. **Per-MCS packet error under Rayleigh fading:** a packet is lost when the instantaneous SNR falls below what its MCS needs. The threshold is the 802.11n minimum sensitivity for that MCS (10 % PER, 4096-octet PSDU) [IEEE 802.11 HT]: 40 MHz MCS 0–7 = −79, −76, −74, −71, −67, −63, −62, −61 dBm (20 MHz: 3 dB lower). With Rayleigh fading (indoor NLoS), the received power is exponentially distributed around its mean, so PER_i = 1 − exp(−10^(−m_i/10)), where m_i = P_rx − sensitivity_i (dB) [Goldsmith 2005, outage probability under Rayleigh fading].
5. **Rate adaptation** picks the MCS with the highest expected throughput, rate_i · (1 − PER_i): the objective of Linux's Minstrel rate control. PHY rates (1 stream, short guard interval) for 40 MHz: 15, 30, 45, 60, 90, 120, 135, 150 Mbit/s.
6. **Capacity:** baseline rate × rate_MCS · (1 − PER) / rate_MCS7: a frame takes 1/(1 − PER) attempts on average.
7. **MAC retries** (802.11 DCF, OFDM PHY): slot 9 µs, SIFS 16 µs, DIFS 34 µs, CWmin 15, CWmax 1023; HT-mixed preamble 36 µs, ACK 28 µs; at most `retry_limit` + 1 attempts (dot11ShortRetryLimit, default 7). Attempt k waits DIFS + a uniform backoff in [0, CW_k] slots, with CW doubling from 15 up to 1023. From this distribution the model computes the exact mean and standard deviation of a delivered packet's service time. **Extra delay** = the mean minus the mean at PER 0; **jitter** = the standard deviation, combined with the baseline jitter as √(a² + b²). **Leftover loss** = PER^(retry_limit+1).
8. **Link down:** beacons go out at 6 Mbit/s non-HT, sensitivity −82 dBm. Mean power below that = out of range. Linux mac80211 then waits 7 beacon intervals (7 × 102.4 ms) and sends up to 5 probes 500 ms apart before disconnecting: **3.2 s** out of range → `link: down`. Meanwhile the link is up but loses most packets (a silent phase). Back in range for `reconnect_s` (default 0.4 s: the largest average handoff latency in [Mishra 2003], mostly scanning) → `link: up`.

Example (defaults, walking 5 m → 250 m over 60 s): 147 Mbit/s at 5 m; MCS 3 and 40 Mbit/s at 46 m; 3.6 Mbit/s and 11 % loss at 168 m; link down at t = 49.5 s (about 200 m).

**Limitations:**
- Beyond 30 m the path loss is extrapolated outside P.1238's measured range. Shadowing (σ 5 dB) is not modelled: the median loss is used.
- Retries are assumed independent (fast fading). With slow fading, losses come in bursts: use `interference` for that.
- netem applies one loss rate to all packet sizes. Small frames (ACKs, OSPF hellos) really fail less often than 1500-byte frames.
- The model gives the *link* capacity; contention with other stations is not included.
- WPA key exchange after reconnecting is not included.

### 3.3 `interference`: another transmitter on the channel

**Chain:** a second transmitter (a neighbouring network, a microwave oven, a radar-like source) occupies the channel at times → packets sent during its activity are lost in bursts → stations defer while the channel is busy, so access delay varies.

- **Burst loss:** a Gilbert–Elliott two-state model (netem `loss gemodel`): per packet, good → bad with probability p and bad → good with probability r; loss `bad_loss_pct` in the bad state and `good_loss_pct` in the good one. Average loss = (p·bad + r·good)/(p + r); mean burst length = 1/r packets [Gilbert 1960; Elliott 1963].
- **Contention jitter:** `contention_jitter_ms` added to the baseline jitter (as √(a² + b²)). It needs a medium with a delay.
- **Periodic:** with `on_s` / `off_s` the interferer switches on and off, starting on.

All parameters are scenario choices. To set p and r from a burst duration in time: r = 1/(burst duration × packet rate). **Limitation:** netem's state changes per packet, not per unit of time, so the burst length in time depends on the traffic rate.

### 3.4 `handover`: roaming between access points

**Chain:** a moving station re-associates with another AP → it scans (probes), authenticates and reassociates → nothing gets through meanwhile → back to normal. The routers' interfaces stay up (no carrier loss), so the model returns **loss 100 %** during the outage, not `link: down`.

- Outage length: `outage_ms`, default **[30, 400] ms**: averages measured with different card/AP combinations ranged from about 30 ms to 399.8 ms, and probing was more than 90 % of it [Mishra 2003].
- Interval between handovers: `every_s` (scenario choice: how fast the station moves past APs).

**Limitation:** an outage this short falls between the engine's 1 s samples; the engine must also sample at `next_change()` (CONTRACTS §5).

### 3.5 `rain_fade`: a storm over a microwave hop

**Chain:** rain rate R(t) builds, holds and decays → specific attenuation γ_R = k·R^α → path attenuation A = γ_R · d · r → the received signal level falls → adaptive modulation steps down class by class, cutting capacity → below the lowest class, bit errors climb → at BER 1e-3 the link drops → the same in reverse as the rain passes.

1. **Rain curve:** a raised-cosine rise over `build_s` to `peak_mm_h`, `hold_s` at the peak, a raised-cosine fall over `decay_s` (scenario choices).
2. **Specific attenuation** (ITU-R P.838-3): k and α from its regression formulas (eqs. 2–5, coefficient Tables 1–4) for any frequency from 1 to 1000 GHz, and horizontal, vertical or circular polarization. Checked against its Table 5: at 23 GHz, kH = 0.1286, αH = 1.0214, kV = 0.1284, αV = 0.9630 (tested at 18, 23 and 38 GHz).
3. **Effective path length** (ITU-R P.530-19, eq. 32): r = 1 / (0.477·d^0.633·R^(0.073·α)·f^0.123 − 10.579·(1 − e^(−0.024·d))), with its limits f ≥ 6 GHz, d ≤ 30 km and R ≥ 3 mm/h. A = γ_R·d·r (eq. 33). Example: 23 GHz, 5 km, 32 mm/h, horizontal → 16.8 dB.
4. **Adaptive modulation** (ETSI EN 302 217-2-2, 23 GHz band, 56 MHz channel): each spectral-efficiency class has a minimum payload and a receiver-level threshold for BER ≤ 1e-6 (Tables E.8a/E.8b; modulations from Table 0):

   | Class | 2 | 3 | 4L | 4H | 5L | 5H | 6L | 6H | 7 |
   |---|---|---|---|---|---|---|---|---|---|
   | Modulation | 4QAM | 8PSK | 16QAM | 32QAM | 64QAM | 128QAM | 256QAM | 512QAM | 1024QAM |
   | Payload (Mbit/s) | 64 | 96 | 128 | 196 | 235 | 274 | 313 | 352 | 392 |
   | RSL for BER ≤ 1e-6 (dBm) | −77 | −72 | −70 | −67 | −64 | −61 | −58 | −55 | −51.5 |

   The output rate = baseline × payload / 392. The modem shifts down as soon as the level drops below the class threshold, and up once it is above the next class's threshold + `hysteresis_db` (never above the clear-sky level). The standard gives no hysteresis value, so the default is 0.
5. **Link design** (default when `margin_db` isn't given): clear-sky level = the lowest class's threshold + max(A_0.01 for `design_mm_h`, 25.5 dB). That puts the top modulation in clear sky and keeps the lowest class up through the design rain rate. The default design rate is 32 mm/h: R_0.01 of rain zone H in ITU-R P.837-1 (a superseded zone table; P.837-8 gives location-specific maps).
6. **Errors:** adaptive modulation switches before errors appear, so loss arises only in the lowest class. There, BER = 1e-6 at its threshold and rises 0.75 decades per dB below it: the standard says the BER 1e-3 level is 4 dB below the 1e-6 level and that this "may be used for deriving a typical RSL versus BER curve" (EN 302 217-2-2, Table A.6 note 1). Packet loss = 1 − (1 − BER)^(8·1500). **Link down** at BER ≥ 1e-3 (4 dB below the lowest threshold); up again at BER ≤ 1e-6.

Example (23 GHz, 5 km, peak 60 mm/h, defaults): 400 → 280 Mbit/s at 15 mm/h, 131 Mbit/s at 30 mm/h, 65 Mbit/s (4QAM) at 45 mm/h, 32 % loss at 56 mm/h, 99.96 % loss at the peak (link still up). A peak of 80 mm/h takes the link down.

**Limitations:**
- P.530's distance factor r was fitted for R_0.01 statistics; applying it to the instantaneous rain rate is an approximation.
- Rain is uniform in time along the path; a real cell moves across it.
- The threshold table is the 23 GHz, 56 MHz column; other bands in E.8 differ by up to about 1.5 dB per class.
- Real equipment is usually better than the standard's upper bounds.
- Tx power control and wet-snow attenuation are not modelled.

### 3.6 `fiber_degradation`: a dirty or bent connector

**Chain:** contamination or a tightening bend adds insertion loss, growing steadily (linear in dB over `over_s`) → received optical power falls → for a thermal-noise-limited receiver the Q factor is proportional to received power → BER = ½·erfc(Q/√2) rises → frames with bit errors fail the Ethernet FCS and are dropped → past the loss-of-sync BER the link goes down. Holds the last state.

- `ber_from` default 1e-12: the IEEE 802.3 BER objective (Q ≈ 7.03). `ber_to` and `over_s` are scenario choices.
- Frame loss = 1 − (1 − BER)^(8 × `packet_bytes`), default 1518 bytes (a full Ethernet frame with FCS). The model returns this as `loss_pct`, not `corrupt_pct`: a frame with a bad FCS never reaches IP, while netem `corrupt` would deliver it.
- **Link down** at `los_ber`, default 4e-4. 10GBASE-R declares high BER at 16 bad sync headers within 125 µs. That window holds 19 531 66-bit blocks at 10.3125 GBd, and a header is bad if either of its 2 bits flips, so the threshold is 16 / 19 531 / 2 ≈ 4e-4 [IEEE 802.3 clause 49]. The crossing time is solved exactly, so the engine gets it from `next_change()`.

**Limitations:**
- netem's loss is the same for all packet sizes; really a 64-byte frame fails 24 times less often than a 1518-byte one, so OSPF hellos survive longer than this model lets them.
- The 1 Gbit/s fiber is 1000BASE-X, whose sync loss uses a different code; the 10GBASE-R threshold is used as the order of magnitude.
- The flapping near the threshold that a real connector shows can be added with `link_flap` in the profile.

### 3.7 `cell_load`: an LTE cell's load changing

**Chain:** other users come and go → the cell's load ρ (0–1) wanders → this link's share of capacity falls and scheduling delay grows with load.

- ρ is a bounded random walk: every `every_s` it moves by a uniform amount in ±`step`, reflected into [0, 1] (scenario choices: default 1 s, 0.1, starting at 0.5).
- rate = `rate_max` − (`rate_max` − `rate_min`)·ρ; delay = `delay_min_ms` + (`delay_max_ms` − `delay_min_ms`)·ρ.
- Defaults from a commercial LTE network [Huang 2013, Table 1]: rate 0.569 to 24.229 Mbit/s (5th to 95th percentile TCP downlink); one-way delay 15 to 35 ms (half of the 5th and 50th percentile handshake RTT, 30 and 70 ms). The RTT tail (95th percentile 467 ms) is queueing, which the `lte` medium's netem queue produces by itself under load; the paper notes queueing can raise a large flow's RTT to a few times its normal value.

**Limitation:** the load's time behaviour (step, interval) isn't taken from a measurement; the paper gives distributions, not dynamics.

### 3.8 Bandwidth notification: `cost_for_rate`

cost = 10 000 Mbit/s ÷ rate, clamped to 1–65535 (the OSPF cost formula with a reference bandwidth [RFC 2328 leaves the cost to the operator; Cisco and FRR use reference ÷ bandwidth]). The 10 Gbit/s reference gives the 1 Gbit/s fiber its configured cost of 10. *(Open question)* The other configured costs (microwave 20, copper 15, LTE 50) aren't reference ÷ rate (that would be 25, 100 and 500), so the first notification on a microwave link at full rate would already change its cost from 20 to 25. Either derive all costs from the rates, or scale each link's own cost.

## 4. Sources

- **[IEEE 802.11 HT]** IEEE Std 802.11 (HT PHY, clause 19 of 802.11-2020, from 802.11n-2009): MCS rates and minimum input sensitivity (10 % PER, 4096-octet PSDU). Table values as reproduced in test-equipment application notes, e.g. Rohde & Schwarz 1MA179 (https://www.microwavejournal.com/ext/resources/Vendor_Views/Rohde_Schwarz/1MA179_9E.pdf). OFDM timing (slot 9 µs, SIFS 16 µs, CWmin 15, CWmax 1023): the same standard's OFDM PHY characteristics, also in FreeBSD `sys/net80211/ieee80211_phy.h`. dot11ShortRetryLimit default 7: Microsoft Native 802.11 docs, OID_DOT11_SHORT_RETRY_LIMIT (https://learn.microsoft.com/en-us/previous-versions/windows/hardware/wireless/oid-dot11-short-retry-limit).
- **[ITU-R P.1238-13]** Propagation data and prediction methods for the planning of indoor radiocommunication systems…, 09/2025, eq. (1) and Table 2. https://www.itu.int/rec/R-REC-P.1238-13-202509-I/en
- **[ITU-R P.838-3]** Specific attenuation model for rain for use in prediction methods, 03/2005, eqs. (1)–(5), Tables 1–5. https://www.itu.int/rec/R-REC-P.838-3-200503-I/en
- **[ITU-R P.530-19]** Propagation data and prediction methods required for the design of terrestrial line-of-sight systems, 09/2025, § 2.4.1, eqs. (32)–(33). https://www.itu.int/rec/R-REC-P.530-19-202509-I/en
- **[ITU-R P.837-1]** Characteristics of precipitation for propagation modelling, 1994 (superseded), rain zone table: zone H R_0.01 = 32 mm/h. https://www.itu.int/rec/R-REC-P.837-1-199408-S/en
- **[ETSI EN 302 217-2-2]** V2.2.1 (2014-04), Fixed radio systems…: Table 0 (spectral efficiency classes), § 4.3.2 and Annex E Tables E.8a/E.8b (RSL for BER ≤ 1e-6), Table A.6 note 1 (BER 1e-3 RSL 4 dB below 1e-6), Annex I (mixed-mode = adaptive modulation). https://www.etsi.org/deliver/etsi_en/302200_302299/3022170202/02.02.01_60/en_3022170202v020201p.pdf
- **[ETSI EN 301 893]** 5 GHz RLAN harmonised standard; 200 mW mean EIRP in 5150–5350 MHz (also ECC Decision (04)08). https://www.etsi.org/deliver/etsi_en/301800_301899/301893/
- **[IEEE 802.3]** Ethernet: 1000BASE-X, 100BASE-TX line rates; BER objective 1e-12; clause 49 (10GBASE-R) hi_ber = 16 invalid sync headers in 125 µs (as described in e.g. Intel's 10GBASE-R PHY user guides).
- **[Linux mac80211]** `net/mac80211/mlme.c`: `beacon_loss_count = 7`, `max_probe_tries = 5`, `probe_wait_ms = 500`. https://github.com/torvalds/linux/blob/master/net/mac80211/mlme.c
- **[Mishra 2003]** A. Mishra, M. Shin, W. Arbaugh, "An Empirical Analysis of the IEEE 802.11 MAC Layer Handoff Process", ACM SIGCOMM CCR 33(2), 2003.
- **[Huang 2013]** J. Huang et al., "An In-depth Study of LTE: Effect of Network Protocol and Application Behavior on Performance", ACM SIGCOMM 2013, Table 1.
- **[Goldsmith 2005]** A. Goldsmith, *Wireless Communications*, Cambridge University Press, 2005: outage probability under Rayleigh fading.
- **[Gilbert 1960; Elliott 1963]** E. N. Gilbert, "Capacity of a burst-noise channel", Bell Syst. Tech. J. 39, 1960; E. O. Elliott, "Estimates of error rates for codes on burst-noise channels", Bell Syst. Tech. J. 42, 1963.
