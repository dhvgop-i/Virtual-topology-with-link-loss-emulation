"""Wi-Fi models: wifi_distance, interference, handover.

Formulas, parameter values and their sources: docs/MODELS.md, section 3.
"""
from __future__ import annotations

import bisect
import math
import random
from typing import Literal

from pydantic import Field, field_validator, model_validator

from .base import Hold, Model, Spec, Timeline, check_hold, sample

# --- radio constants (sources in docs/MODELS.md) -----------------------------------------
# ITU-R P.1238-13, Table 2, site-general model L = 10 a log10(d) + b + 10 g log10(f_GHz):
# (alpha, beta, gamma, sigma_dB, validity range in m)
P1238 = {
    "office_los": (1.47, 34.17, 2.08, 3.68, (2, 27)),
    "office_nlos": (2.39, 30.13, 2.40, 5.01, (4, 30)),
    "corridor_los": (1.57, 29.46, 2.24, 3.77, (2, 160)),
    "corridor_nlos": (2.78, 28.62, 2.54, 7.58, (3, 94)),
    "industrial_los": (2.27, 24.79, 2.10, 2.62, (2, 102)),
    "industrial_nlos": (2.80, 23.55, 2.16, 5.70, (3, 110)),
}
# IEEE 802.11 HT (802.11n), 1 spatial stream, MCS 0-7: minimum input sensitivity (dBm, 10 % PER
# with a 4096-octet PSDU) and PHY rate (Mbit/s, 400 ns short guard interval).
HT_SENSITIVITY = {20: (-82, -79, -77, -74, -70, -66, -65, -64),
                  40: (-79, -76, -74, -71, -67, -63, -62, -61)}
HT_RATE = {20: (7.2, 14.4, 21.7, 28.9, 43.3, 57.8, 65.0, 72.2),
           40: (15.0, 30.0, 45.0, 60.0, 90.0, 120.0, 135.0, 150.0)}
BEACON_SENSITIVITY = -82         # beacons go at 6 Mbit/s non-HT (OFDM), sensitivity -82 dBm
NOISE_REF_DBM = -88.0            # kTB over 40 MHz (-98 dBm) + 10 dB noise figure; see MODELS.md
# OFDM MAC timing (5 GHz): slot, SIFS, DIFS = SIFS + 2 slots, contention window bounds.
SLOT_US, SIFS_US, CW_MIN, CW_MAX = 9.0, 16.0, 15, 1023
DIFS_US = SIFS_US + 2 * SLOT_US
PREAMBLE_US = 36.0               # HT-mixed: L-STF 8 + L-LTF 8 + L-SIG 4 + HT-SIG 8 + HT-STF 4 + HT-LTF 4
ACK_US = 28.0                    # non-HT ACK at 24 Mbit/s: 20 us preamble + 2 OFDM symbols
MAC_OVERHEAD_BYTES = 38          # QoS data header 26 + LLC/SNAP 8 + FCS 4
# Linux mac80211 defaults: beacon_loss_count = 7 beacon intervals (100 TU = 102.4 ms), then
# max_probe_tries = 5 probes, probe_wait_ms = 500 each, before disconnecting.
DETECT_S = 7 * 0.1024 + 5 * 0.5
SCAN_STEP_S = 0.01               # resolution of the link up/down timeline


def path_loss_db(d_m: float, f_ghz: float, alpha: float, beta: float, gamma: float) -> float:
    return 10 * alpha * math.log10(max(d_m, 1.0)) + beta + 10 * gamma * math.log10(f_ghz)


def rayleigh_per(margin_db: float) -> float:
    """Chance that a packet's instantaneous SNR falls below its threshold under Rayleigh
    fading, given the mean SNR's margin over that threshold: 1 - exp(-threshold/mean)."""
    return 1.0 - math.exp(-(10 ** (-margin_db / 10)))


def mac_delay_us(per: float, phy_mbit: float, packet_bytes: int, retry_limit: int) -> tuple[float, float]:
    """Mean and standard deviation of the 802.11 DCF service time of a packet that gets
    through, with per-attempt failure probability `per` and binary exponential backoff."""
    frame_us = PREAMBLE_US + 8 * (packet_bytes + MAC_OVERHEAD_BYTES) / phy_mbit + SIFS_US + ACK_US
    attempts = retry_limit + 1
    ok = 1 - per ** attempts
    mean = second = 0.0
    fixed = b_mean = b_var = 0.0
    for k in range(attempts):                       # success on attempt k (0-based)
        cw = min((CW_MIN + 1) * 2 ** k - 1, CW_MAX)
        fixed += DIFS_US + frame_us
        b_mean += cw / 2 * SLOT_US
        b_var += ((cw + 1) ** 2 - 1) / 12 * SLOT_US ** 2
        pk = per ** k * (1 - per) / ok if ok > 0 else 0.0
        m = fixed + b_mean
        mean += pk * m
        second += pk * (b_var + m * m)
    return mean, math.sqrt(max(second - mean * mean, 0.0))


# --- wifi_distance --------------------------------------------------------------------------
class WifiDistanceSpec(Spec):
    waypoints: list[tuple[float, float]] = Field(min_length=1, description="[[t_s, distance_m], ...]")
    tx_dbm: float = 20.0
    frequency_ghz: float = Field(5.2, gt=0)
    width_mhz: Literal[20, 40] = 40
    environment: Literal[tuple(P1238)] = "office_nlos"
    path_loss_exp: float | None = Field(None, gt=0, description="overrides the environment's alpha")
    noise_dbm: float = NOISE_REF_DBM
    reconnect_s: float = Field(0.4, ge=0)
    retry_limit: int = Field(7, ge=0, le=31)
    packet_bytes: int = Field(1500, ge=64, le=2304)

    @field_validator("waypoints")
    @classmethod
    def _waypoints(cls, v):
        times = [t for t, _ in v]
        if times != sorted(times) or times[0] < 0 or any(d <= 0 for _, d in v):
            raise ValueError("waypoints must be [[t_s, distance_m], ...], t_s >= 0 increasing, distance > 0")
        return v


class WifiDistance(Model):
    """Distance -> path loss -> mean SNR -> per-MCS packet error under Rayleigh fading ->
    rate adaptation -> MAC retries (delay, jitter, leftover loss) -> beacon loss -> link down,
    back in range -> reconnect."""

    name = "wifi_distance"
    spec_class = WifiDistanceSpec

    def __init__(self, spec, seed, baseline):
        super().__init__(spec, seed, baseline)
        if not baseline.get("rate_mbit"):
            raise ValueError("wifi_distance needs a medium with a rate (e.g. wifi)")
        a, b, g, _, _ = P1238[spec.environment]
        self._pl = (spec.path_loss_exp or a, b, g)
        self._sens = HT_SENSITIVITY[spec.width_mhz]
        self._rates = HT_RATE[spec.width_mhz]
        self._t_end = spec.waypoints[-1][0]
        self._timeline, self._states = self._link_timeline()

    def distance(self, t: float) -> float:
        wp = self.spec.waypoints
        if t <= wp[0][0]:
            return wp[0][1]
        for (t0, d0), (t1, d1) in zip(wp, wp[1:]):
            if t <= t1:
                return d0 + (d1 - d0) * (t - t0) / (t1 - t0) if t1 > t0 else d1
        return wp[-1][1]

    def rx_dbm(self, t: float) -> float:
        s = self.spec
        # Extra noise or interference above the reference raises every threshold by as much.
        return s.tx_dbm - path_loss_db(self.distance(t), s.frequency_ghz, *self._pl) - (s.noise_dbm - NOISE_REF_DBM)

    def out_of_range(self, t: float) -> bool:
        """Mean signal below the beacon rate's sensitivity: beacons are mostly lost."""
        return self.rx_dbm(t) < BEACON_SENSITIVITY

    def _link_timeline(self):
        """Scan once: down after DETECT_S out of range, up after reconnect_s back in range."""
        times, states = [0.0], ["up"]
        state, since = "up", None
        t, end = 0.0, self._t_end + DETECT_S + self.spec.reconnect_s + 2 * SCAN_STEP_S
        while t <= end:
            bad = self.out_of_range(t)
            if (state == "up") == bad:                 # condition for a change holds
                since = t if since is None else since
                wait = DETECT_S if state == "up" else self.spec.reconnect_s
                if t - since >= wait - 1e-9:
                    state = "down" if state == "up" else "up"
                    times.append(round(t, 6))
                    states.append(state)
                    since = None
            else:
                since = None
            t = round(t + SCAN_STEP_S, 6)
        return Timeline(times[1:]), (times, states)

    def link_at(self, t: float) -> str:
        times, states = self._states
        return states[bisect.bisect_right(times, t) - 1]

    def radio(self, t: float) -> dict:
        """Rate adaptation and MAC effects at time t (whether or not the link is up)."""
        s = self.spec
        rx = self.rx_dbm(t)
        best = max(range(8), key=lambda i: self._rates[i] * (1 - rayleigh_per(rx - self._sens[i])))
        per = rayleigh_per(rx - self._sens[best])
        mean_us, std_us = mac_delay_us(per, self._rates[best], s.packet_bytes, s.retry_limit)
        clean_us, _ = mac_delay_us(0.0, self._rates[best], s.packet_bytes, s.retry_limit)
        return {"rx_dbm": rx, "mcs": best, "per": per,
                "goodput_frac": self._rates[best] * (1 - per) / self._rates[-1],
                "loss_frac": per ** (s.retry_limit + 1),
                "extra_delay_ms": (mean_us - clean_us) / 1000, "jitter_ms": std_us / 1000}

    def params_at(self, t: float) -> dict:
        r = self.radio(t)
        base_delay = self.base("delay_ms") or 0.0
        base_jitter = self.base("jitter_ms") or 0.0
        return {"rate_mbit": max(0.01, round(self.base("rate_mbit") * r["goodput_frac"], 3)),
                "loss_pct": round(min(100.0, 100 * r["loss_frac"]), 4),
                "delay_ms": round(base_delay + r["extra_delay_ms"], 3),
                "jitter_ms": round(math.hypot(base_jitter, r["jitter_ms"]), 3),
                "link": self.link_at(t)}

    def next_change(self, t: float) -> float | None:
        return self._timeline.next_after(t)


# --- interference ---------------------------------------------------------------------------
class InterferenceSpec(Spec):
    p_pct: float = Field(gt=0, le=100, description="P(good -> bad) per packet, %")
    r_pct: float = Field(gt=0, le=100, description="P(bad -> good) per packet, %")
    bad_loss_pct: float = Field(100, ge=0, le=100)
    good_loss_pct: float = Field(0, ge=0, le=100)
    contention_jitter_ms: float = Field(ge=0)
    on_s: float | None = Field(None, gt=0)
    off_s: float | None = Field(None, gt=0)

    @model_validator(mode="after")
    def _period(self):
        if (self.on_s is None) != (self.off_s is None):
            raise ValueError("give both on_s and off_s (periodic interference) or neither")
        return self


class Interference(Model):
    """Another transmitter on the channel: bursty loss (Gilbert-Elliott) and contention
    jitter, optionally switching on and off periodically (starting on)."""

    name = "interference"
    spec_class = InterferenceSpec

    def __init__(self, spec, seed, baseline):
        super().__init__(spec, seed, baseline)
        if spec.contention_jitter_ms and not baseline.get("delay_ms"):
            raise ValueError("interference adds jitter, which needs a medium with delay_ms > 0 (e.g. wifi)")

    def active(self, t: float) -> bool:
        s = self.spec
        return s.on_s is None or (t % (s.on_s + s.off_s)) < s.on_s

    def params_at(self, t: float) -> dict:
        s = self.spec
        if not self.active(t):
            return {"ge": None, "jitter_ms": self.base("jitter_ms"), "link": "up"}
        return {"ge": {"p_pct": s.p_pct, "r_pct": s.r_pct, "bad_loss_pct": s.bad_loss_pct,
                       "good_loss_pct": s.good_loss_pct},
                "jitter_ms": round(math.hypot(self.base("jitter_ms") or 0.0, s.contention_jitter_ms), 3),
                "link": "up"}

    def next_change(self, t: float) -> float | None:
        s = self.spec
        if s.on_s is None:
            return None
        period = s.on_s + s.off_s
        k, phase = divmod(t, period)
        return k * period + (s.on_s if phase < s.on_s else period)


# --- handover -------------------------------------------------------------------------------
class HandoverSpec(Spec):
    every_s: Hold
    outage_ms: Hold = Field(default_factory=lambda: [30.0, 400.0])

    @field_validator("every_s", "outage_ms")
    @classmethod
    def _hold(cls, v, info):
        return check_hold(v, info.field_name)


class Handover(Model):
    """A roaming station re-associates with another access point: all traffic is lost for
    the outage (mostly scanning), while the routers' interfaces stay up (no carrier loss)."""

    name = "handover"
    spec_class = HandoverSpec

    def __init__(self, spec, seed, baseline):
        super().__init__(spec, seed, baseline)
        self._rng = random.Random(seed)
        self._outages: list[tuple[float, float]] = []      # (start, end), generated in order

    def _extend(self, t: float) -> None:
        s = self.spec
        while not self._outages or self._outages[-1][0] <= t:
            last_end = self._outages[-1][1] if self._outages else 0.0
            start = last_end + sample(self._rng, s.every_s)
            self._outages.append((start, start + sample(self._rng, s.outage_ms) / 1000))

    def params_at(self, t: float) -> dict:
        self._extend(t)
        lost = any(a <= t < b for a, b in self._outages)
        return {"loss_pct": 100.0 if lost else (self.base("loss_pct") or 0.0), "link": "up"}

    def next_change(self, t: float) -> float | None:
        self._extend(t)
        return min(x for a, b in self._outages for x in (a, b) if x > t)
