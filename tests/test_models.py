"""Unit tests for labctl.models. No lab needed: `python -m pytest tests/test_models.py`."""
from __future__ import annotations

import math

import pytest

from labctl.models import MODELS, REFERENCE_MBIT, build_model, cost_for_rate
from labctl.models.base import FIELDS
from labctl.models.fiber import ber_from_q, q_from_ber
from labctl.models.microwave import ACM_CLASSES, distance_factor, rain_attenuation_db, specific_attenuation
from labctl.models.wifi import DETECT_S, mac_delay_us, path_loss_db, rayleigh_per

WIFI = {"rate_mbit": 150, "delay_ms": 2, "jitter_ms": 1, "buffer_ms": 100}
MICROWAVE = {"rate_mbit": 400, "delay_ms": 0.2, "buffer_ms": 50}
LTE = {"rate_mbit": 20, "delay_ms": 30, "jitter_ms": 5, "buffer_ms": 300}
FIBER = {"rate_mbit": 1000, "delay_ms": 0.2, "buffer_ms": 50}

# One valid spec per model, with the baseline of the medium it is meant for.
EXAMPLES = {
    "ramp": ({"name": "ramp", "field": "delay_ms", "from": 2, "to": 50, "over_s": 30}, WIFI),
    "step": ({"name": "step", "field": "loss_pct", "steps": [[5, 1], [10, 5], [20, 0]]}, WIFI),
    "sine": ({"name": "sine", "field": "rate_mbit", "mean": 100, "amplitude": 50, "period_s": 20}, WIFI),
    "random_walk": ({"name": "random_walk", "field": "rate_mbit", "start": 100, "step": 10,
                     "min": 20, "max": 150, "every_s": 1}, WIFI),
    "wifi_distance": ({"name": "wifi_distance", "waypoints": [[0, 5], [60, 250], [90, 250], [150, 5]]}, WIFI),
    "interference": ({"name": "interference", "p_pct": 2, "r_pct": 30, "contention_jitter_ms": 3,
                      "on_s": 10, "off_s": 20}, WIFI),
    "handover": ({"name": "handover", "every_s": [5, 10]}, WIFI),
    "rain_fade": ({"name": "rain_fade", "frequency_ghz": 23, "length_km": 5, "peak_mm_h": 60,
                   "build_s": 60, "hold_s": 30, "decay_s": 90}, MICROWAVE),
    "fiber_degradation": ({"name": "fiber_degradation", "ber_to": 1e-3, "over_s": 120}, FIBER),
    "cell_load": ({"name": "cell_load"}, LTE),
}
TIMES = [0, 0.5, 1, 2.5, 5, 9.9, 10, 17, 30, 45, 49.6, 60, 75, 90, 104.1, 120, 150, 179, 200]


def build(name, seed=1, **over):
    spec, base = EXAMPLES[name]
    return build_model({**spec, **over}, seed, base)


# --- registry and contract -----------------------------------------------------------------
def test_every_model_has_an_example():
    assert set(EXAMPLES) == set(MODELS)


def test_unknown_and_invalid_specs_raise_value_error():
    for bad in ({"name": "nope"}, {"field": "x"}, "rain",
                {"name": "ramp", "field": "nope", "from": 1, "to": 2, "over_s": 1},
                {"name": "rain_fade", "frequency_ghz": 23},
                {"name": "cell_load", "surprise": 1},
                {"name": "interference", "p_pct": 1, "r_pct": 10, "contention_jitter_ms": 1, "on_s": 5}):
        with pytest.raises(ValueError):
            build_model(bad, 0, WIFI)


@pytest.mark.parametrize("name", sorted(EXAMPLES))
def test_output_contract(name):
    m = build(name)
    for t in TIMES:
        out = m.params_at(t)
        assert out["link"] in ("up", "down")
        for k, v in out.items():
            if k in ("link", "ge") or v is None:
                continue
            lo, hi = FIELDS[k]
            assert v >= lo and (hi is None or v <= hi), (name, t, k, v)
        nxt = m.next_change(t)
        assert nxt is None or nxt > t


@pytest.mark.parametrize("name", sorted(EXAMPLES))
def test_deterministic_whatever_the_query_order(name):
    a, b = build(name, seed=7), build(name, seed=7)
    forward = [a.params_at(t) for t in TIMES]
    backward = [b.params_at(t) for t in reversed(TIMES)][::-1]
    assert forward == backward


@pytest.mark.parametrize("name", ["random_walk", "handover", "cell_load"])
def test_seed_changes_random_models(name):
    assert [build(name, 1).params_at(t) for t in TIMES] != [build(name, 2).params_at(t) for t in TIMES]


# --- generic ---------------------------------------------------------------------------------
def test_ramp_and_step():
    r = build("ramp")
    assert r.params_at(0)["delay_ms"] == 2 and r.params_at(15)["delay_ms"] == 26 and r.params_at(99)["delay_ms"] == 50
    s = build("step")
    assert s.params_at(4)["loss_pct"] is None            # before the first step: baseline
    assert s.params_at(5)["loss_pct"] == 1 and s.params_at(25)["loss_pct"] == 0
    assert s.next_change(5) == 10 and s.next_change(20) is None


def test_sine_and_random_walk_bounds():
    s = build("sine")
    assert s.params_at(5)["rate_mbit"] == pytest.approx(150) and s.params_at(15)["rate_mbit"] == pytest.approx(50)
    w = build("random_walk")
    values = [w.params_at(t)["rate_mbit"] for t in range(300)]
    assert all(20 <= v <= 150 for v in values) and len(set(values)) > 50
    assert w.next_change(3.2) == 4


# --- wifi -------------------------------------------------------------------------------------
def test_p1238_office_nlos_path_loss():
    # L = 10 * 2.39 * log10(10) + 30.13 + 10 * 2.40 * log10(5.2)
    assert path_loss_db(10, 5.2, 2.39, 30.13, 2.40) == pytest.approx(23.9 + 30.13 + 24.0 * math.log10(5.2))


def test_rayleigh_and_mac_delay():
    assert rayleigh_per(0) == pytest.approx(1 - math.exp(-1))
    assert rayleigh_per(30) < 1e-2 < rayleigh_per(10)
    clean, clean_std = mac_delay_us(0.0, 150, 1500, 7)
    busy, busy_std = mac_delay_us(0.6, 15, 1500, 7)
    assert clean < 300 and busy > 3000 and busy_std > clean_std


def test_wifi_degrades_with_distance_and_reconnects():
    m = build("wifi_distance")
    near, far = m.params_at(0), m.params_at(45)
    assert near["rate_mbit"] > 0.95 * WIFI["rate_mbit"] and near["loss_pct"] < 0.01
    assert far["rate_mbit"] < near["rate_mbit"] / 20 and far["loss_pct"] > 10 and far["delay_ms"] > near["delay_ms"]
    rates = [m.params_at(t)["rate_mbit"] for t in range(0, 61, 2)]
    assert rates == sorted(rates, reverse=True)            # walking away: never faster
    down, up = m.next_change(0), m.next_change(60)
    # Down only after the beacon-loss detection time out of range, up after reconnect_s back in range.
    first_out = next(t / 100 for t in range(0, 6000) if m.out_of_range(t / 100))
    assert down == pytest.approx(first_out + DETECT_S, abs=0.02)
    back_in = next(t / 100 for t in range(9000, 15000) if not m.out_of_range(t / 100))
    assert up == pytest.approx(back_in + 0.4, abs=0.02)
    assert m.params_at(down)["link"] == "down" and m.params_at(up)["link"] == "up"


def test_wifi_needs_a_rated_medium():
    with pytest.raises(ValueError):
        build_model(EXAMPLES["wifi_distance"][0], 0, {"delay_ms": 0})


def test_interference_periodic():
    m = build("interference")
    assert m.params_at(5)["ge"]["p_pct"] == 2 and m.params_at(15)["ge"] is None
    assert m.params_at(15)["jitter_ms"] == WIFI["jitter_ms"]
    assert m.next_change(5) == 10 and m.next_change(15) == 30
    with pytest.raises(ValueError):                         # jitter needs a delay to work on
        build_model(EXAMPLES["interference"][0], 0, {"rate_mbit": 100})


def test_handover_outages():
    m = build("handover")
    t, outages, start = 0.0, [], None
    while t < 200:
        lost = m.params_at(t)["loss_pct"] == 100
        if lost and start is None:
            start = t
        if not lost and start is not None:
            outages.append((start, t))
            start = None
        assert m.params_at(t)["link"] == "up"               # roaming never drops carrier
        t = m.next_change(t)
    assert len(outages) >= 15
    assert all(0.030 - 1e-9 <= b - a <= 0.400 + 1e-9 for a, b in outages)


# --- microwave --------------------------------------------------------------------------------
@pytest.mark.parametrize("f,kh,ah,kv,av", [(18, 0.07078, 1.0818, 0.07708, 1.0025),
                                           (23, 0.1286, 1.0214, 0.1284, 0.9630),
                                           (38, 0.4001, 0.8816, 0.3844, 0.8552)])
def test_p838_matches_its_table_5(f, kh, ah, kv, av):
    _, k, a = specific_attenuation(f, 1, "h")
    assert k == pytest.approx(kh, rel=2e-3) and a == pytest.approx(ah, rel=1e-3)
    _, k, a = specific_attenuation(f, 1, "v")
    assert k == pytest.approx(kv, rel=2e-3) and a == pytest.approx(av, rel=1e-3)


def test_p530_rain_attenuation():
    gamma, _, alpha = specific_attenuation(23, 32, "h")
    r = distance_factor(5, 32, 23, alpha)
    assert rain_attenuation_db(23, 5, 32) == pytest.approx(gamma * 5 * r)
    assert 0 < r < 1 and distance_factor(20, 32, 23, alpha) < r      # longer path, less uniform rain
    assert rain_attenuation_db(23, 5, 0) == 0
    assert rain_attenuation_db(23, 5, 10) < rain_attenuation_db(23, 5, 40) < rain_attenuation_db(38, 5, 40)


def test_rain_fade_steps_down_drops_and_recovers():
    m = build("rain_fade")
    assert m.duration == 180
    assert m.margin_db == pytest.approx(ACM_CLASSES[-1][3] - ACM_CLASSES[0][3])   # 25.5 dB > A(32 mm/h)
    clear = m.params_at(0)
    assert clear == {"rate_mbit": 400, "loss_pct": 0.0, "link": "up"}
    building = [m.params_at(t)["rate_mbit"] for t in range(0, 61, 2)]
    assert building == sorted(building, reverse=True) and len(set(building)) >= 6   # class by class
    capacities = {round(400 * c[2] / 392, 3) for c in ACM_CLASSES}
    assert set(building) <= capacities
    heavy = build("rain_fade", peak_mm_h=80)
    assert heavy.params_at(75)["link"] == "down" and heavy.params_at(75)["loss_pct"] > 99
    assert m.params_at(180) == clear and heavy.params_at(180) == clear


def test_rain_fade_hysteresis_delays_upshift():
    plain, sticky = build("rain_fade"), build("rain_fade", hysteresis_db=2)
    target = round(400 * 313 / 392, 3)                      # back to class 6L (256QAM)

    def back(m):
        return next(t / 10 for t in range(900, 1801) if m.params_at(t / 10)["rate_mbit"] >= target)

    assert back(sticky) > back(plain)
    assert plain.params_at(180)["rate_mbit"] == sticky.params_at(180)["rate_mbit"] == 400   # clear sky: top class


# --- fiber ------------------------------------------------------------------------------------
def test_q_ber_inverse():
    assert q_from_ber(1e-12) == pytest.approx(7.03, abs=0.01)     # the well-known Q for 1e-12
    for ber in (1e-12, 1e-9, 1e-6, 1e-3):
        assert ber_from_q(q_from_ber(ber)) == pytest.approx(ber, rel=1e-6)


def test_fiber_degrades_then_loses_sync():
    m = build("fiber_degradation")
    assert m.ber_at(0) == pytest.approx(1e-12, rel=1e-6) and m.ber_at(120) == pytest.approx(1e-3, rel=1e-6)
    losses = [m.params_at(t)["loss_pct"] for t in range(0, 121, 5)]
    assert losses == sorted(losses) and losses[0] == 0
    t_los = m.next_change(0)
    assert m.ber_at(t_los) == pytest.approx(4e-4, rel=1e-3)
    assert m.params_at(t_los - 0.01)["link"] == "up" and m.params_at(t_los)["link"] == "down"
    mild = build("fiber_degradation", ber_to=1e-6)
    assert mild.next_change(0) is None and mild.params_at(500)["link"] == "up"


# --- cellular ---------------------------------------------------------------------------------
def test_cell_load_bounds():
    m = build("cell_load")
    out = [m.params_at(t) for t in range(600)]
    assert all(0.569 <= o["rate_mbit"] <= 24.229 and 15 <= o["delay_ms"] <= 35 for o in out)
    assert len({o["rate_mbit"] for o in out}) > 100


# --- bandwidth notification -------------------------------------------------------------------
def test_cost_for_rate():
    assert REFERENCE_MBIT == 10_000
    assert [cost_for_rate(r) for r in (1000, 400, 100, 20)] == [10, 25, 100, 500]
    assert cost_for_rate(0) == 65535 and cost_for_rate(1e-6) == 65535 and cost_for_rate(1e9) == 1


# --- fits the fault injector -------------------------------------------------------------------
@pytest.mark.parametrize("name", sorted(EXAMPLES))
def test_outputs_are_valid_link_quality_params(name):
    """Every sample (without "link") is accepted by link_quality on the model's medium."""
    from labctl.faults.actions import LinkQualityParams
    m = build(name)
    base = EXAMPLES[name][1]
    for t in TIMES:
        fields = {k: v for k, v in m.params_at(t).items() if k != "link"}
        LinkQualityParams.model_validate(fields).effective(base)
