import pytest

from custom_components.better_weather.nice import nice_score, rain_penalty, score_components
from custom_components.better_weather.const import DEFAULTS

from .conftest import fixture_json

GOLDEN = fixture_json("golden_nice_scores.json")["cases"]


@pytest.mark.parametrize("c", [c for c in GOLDEN if not c["precipitation_intensity"]])
def test_golden_scores(c):
    assert (
        nice_score(
            c["feels_like"],
            c["dew_point"],
            c["wind_speed"],
            c["wind_gust"],
            c["irradiance"],
            c["precipitation_intensity"],
            c["sun_elevation"],
        )
        == c["expected_score"]
    )


@pytest.mark.parametrize("c", [c for c in GOLDEN if c["precipitation_intensity"]])
def test_golden_wet_hours_scale_by_intensity(c):
    """Golden wet cases were captured under the old flat cap of 10 (v0.3.x); since v0.4.0 a wet hour keeps
    its dry score times (1 - penalty), so recompute from the same inputs scored dry."""
    args = [c[k] for k in ("feels_like", "dew_point", "wind_speed", "wind_gust", "irradiance")]
    dry = 100 * sum(r["points"] for r in score_components(*args, 0, c["sun_elevation"])[1]["breakdown"]) / 100
    expected = dry * (1 - rain_penalty(c["precipitation_intensity"], DEFAULTS))
    assert nice_score(*args, c["precipitation_intensity"], c["sun_elevation"]) == pytest.approx(expected, abs=1)


def test_rain_scales_with_intensity():
    """Heavier rain in the same hour never scores higher; drizzle keeps most of a nice hour."""
    hour = (65, 40, 2, 5, 800)
    dry = nice_score(*hour, 0, 45)
    drizzle, half, heavy, pour = (nice_score(*hour, r, 45) for r in (0.01, 0.05, 0.1, 1.0))
    assert dry > drizzle > half > heavy == pour
    assert drizzle == round(dry * 0.70) and heavy == round(dry * 0.05)
    assert rain_penalty(0.055, DEFAULTS) == pytest.approx(0.625)
    assert all(rain_penalty(a / 100, DEFAULTS) <= rain_penalty(b / 100, DEFAULTS) for a, b in zip(range(1, 50), range(2, 51)))


def test_rain_and_night():
    assert nice_score(65, 40, 2, 5, 800, 0.01, 45) == 70
    score, attrs = score_components(60, 40, 2, 5, 0, 0, 0)
    assert score == 100
    assert attrs["s_sun"] is None
    assert nice_score(60, 40, 2, 5, 1000, 0, 0) == score


def test_forecast_trace_precip_is_not_rain():
    """A 0.1 mm member-mean trace must not cap a forecast hour; >= 0.25 mm must."""
    from datetime import UTC, datetime

    from custom_components.better_weather.nice import forecast_score

    row = dict(
        time=datetime(2026, 5, 12, 16, tzinfo=UTC),
        apparent_temperature=21,
        dew_point_2m=3,
        wind_speed_10m=6,
        wind_gusts_10m=15,
        score_irradiance=700,
    )
    assert forecast_score(dict(row, precipitation=0.0), 39.94, -75.18)[0] == 100
    assert forecast_score(dict(row, precipitation=0.1), 39.94, -75.18)[0] == 100
    # 0.3 mm/h ≈ 0.012 in/h: a drizzle, just over the 30% light penalty
    assert forecast_score(dict(row, precipitation=0.3), 39.94, -75.18)[0] == 68
    assert forecast_score(dict(row, precipitation=5), 39.94, -75.18)[0] == 5  # ~0.2 in/h: heavy


def test_breakdown_and_why():
    score, attrs = score_components(57, 40, 4, 7, 300, 0, 19)
    rows = {r["factor"]: r for r in attrs["breakdown"]}
    assert set(rows) == {"temp", "dew", "wind", "sun"}
    assert rows["dew"]["lost"] == 0 and rows["wind"]["lost"] == 0
    assert sum(r["points"] for r in rows.values()) == pytest.approx(score, abs=0.6)
    assert attrs["why"].startswith(attrs["breakdown"][0]["label"])
    _, calm = score_components(66, 40, 2, 5, 0, 0, 0)
    assert calm["why"] == "Nothing holding it back"
    _, wet = score_components(66, 40, 2, 5, 800, 0.05, 45)
    assert wet["why"].startswith("Raining 0.05 in/h")


def test_clear_sky_curve_changes_only_sun():
    from custom_components.better_weather.nice import clear_sky_fraction

    curve = [[12.5, 0.4], [32.5, 0.65], [52.5, 0.75]]
    cfg = {"clear_sky_curve": curve}
    assert clear_sky_fraction({"clear_sky_frac": 0.75, **cfg}, 5) == 0.4
    assert clear_sky_fraction({"clear_sky_frac": 0.75, **cfg}, 22.5) == pytest.approx(0.525)
    assert clear_sky_fraction({"clear_sky_frac": 0.75, **cfg}, 70) == 0.75
    # Low sun, clear sky reading 45% of theory: flat 0.75 punishes it, the curve doesn't.
    import math

    sz = math.sin(math.radians(15))
    irr = 0.45 * 1098 * sz * math.exp(-0.057 / sz)
    flat = score_components(66, 40, 2, 5, irr, 0, 15)[1]
    learned = score_components(66, 40, 2, 5, irr, 0, 15, cfg)[1]
    assert flat["s_sun"] < 0.7 and learned["s_sun"] == 1
    assert flat["s_temp"] == learned["s_temp"] and flat["s_dew"] == learned["s_dew"]


def test_learn_clear_sky_curve_from_real_station():
    from zoneinfo import ZoneInfo

    from custom_components.better_weather.correction import learn_clear_sky_curve

    stats = fixture_json("station_statistics.json")["sensor.league_irradiance"]
    curve = learn_clear_sky_curve(stats, ZoneInfo("America/New_York"), 39.94, -75.18)
    assert len(curve) >= 3
    low = [f for e, f in curve if e < 20]
    high = [f for e, f in curve if e >= 30]
    # This station sees less of a clear sky at low sun than at midday (horizon/tilt).
    assert low and high and max(low) < min(high)
    assert learn_clear_sky_curve(stats[:20], ZoneInfo("America/New_York"), 39.94, -75.18) == []


def test_rain_costs_only_its_own_hours():
    """A sprinkle before 9 on a gorgeous day stays good; an all-day soaker sinks; rain is never gorgeous."""
    from datetime import UTC, datetime, timedelta
    from zoneinfo import ZoneInfo

    from custom_components.better_weather.nice import day_score

    tz = ZoneInfo("America/New_York")
    start = datetime(2026, 5, 14, 12, tzinfo=UTC)  # 08:00 local
    nice = dict(apparent_temperature=18, dew_point_2m=3, wind_speed_10m=6, wind_gusts_10m=15,
                score_irradiance=0)
    def day(wet_hours, cfg=None):
        rows = [dict(nice, time=start + timedelta(hours=i), precipitation=1.0 if i < wet_hours else 0)
                for i in range(12)]
        return day_score(rows, start.astimezone(tz).date(), tz, 39.94, -75.18, cfg)
    dry, _ = day(0)
    sprinkle, s_attrs = day(1)
    washout, _ = day(12)
    dry_hours = [h["score"] for h in day(0)[1]["hourly"]]
    wet_hours = [h["score"] for h in day(12)[1]["hourly"]]  # 1 mm/h ≈ 0.04 in/h: moderate rain
    assert all(w < d for w, d in zip(wet_hours, dry_hours))
    assert sprinkle == round((wet_hours[0] + sum(dry_hours[1:])) / 12, 1)  # only the wet hour pays
    assert washout < day(4)[0] < sprinkle < dry
    assert day(0, {"day_rain_cap": 85})[0] == dry  # ceiling only applies to days with rain
    assert s_attrs["rain_hours"] == 1 and s_attrs["why"].startswith("Rain 1 of 12 hours")


def test_forecast_hours_carry_rescorable_inputs():
    """day_score's forecast hours expose the imperial inputs; rescoring them reproduces the hour score."""
    from datetime import UTC, datetime, timedelta
    from zoneinfo import ZoneInfo

    from custom_components.better_weather.nice import day_score

    tz = ZoneInfo("America/New_York")
    start = datetime(2026, 5, 14, 12, tzinfo=UTC)
    rows = [dict(time=start + timedelta(hours=i), apparent_temperature=14 + i, dew_point_2m=8,
                 wind_speed_10m=10, wind_gusts_10m=25, score_irradiance=300 + 20 * i,
                 precipitation=0.6 if i == 3 else 0) for i in range(12)]
    _, attrs = day_score(rows, start.astimezone(tz).date(), tz, 39.94, -75.18)
    for h in attrs["hourly"]:
        x = h["inputs"]
        again = score_components(x["f"], x["d"], x["w"], x["g"], x["i"], x["r"], x["e"])[0]
        assert abs(again - h["score"]) <= 1
    assert attrs["hourly"][3]["inputs"]["r"] > 0
