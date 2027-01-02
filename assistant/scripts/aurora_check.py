#!/usr/bin/env python3
"""Deterministic aurora check for Ålesund using NOAA Kp and MET cloud cover."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import attention  # noqa: E402
from assistant_common import (  # noqa: E402
    STATE_DIR,
    TIMEZONE,
    atomic_write_json,
    http_get_json,
    load_json,
    log,
    parse_datetime,
    utc_now,
)

OBSERVED_URL = "https://services.swpc.noaa.gov/products/noaa-planetary-k-index.json"
FORECAST_URL = (
    "https://services.swpc.noaa.gov/products/noaa-planetary-k-index-forecast.json"
)
MET_URL = "https://api.met.no/weatherapi/locationforecast/2.0/compact"
DEFAULT_LAT = float(os.environ.get("AURORA_LAT", "62.4722"))
DEFAULT_LON = float(os.environ.get("AURORA_LON", "6.1495"))
KP_THRESHOLD = float(os.environ.get("AURORA_KP_THRESHOLD", "4"))
CLOUD_THRESHOLD = float(os.environ.get("AURORA_CLOUD_THRESHOLD", "40"))
COOLDOWN_MINUTES = int(os.environ.get("AURORA_COOLDOWN_MINUTES", "180"))
AURORA_ATTENTION_SOURCE = "aurora"
AURORA_ATTENTION_ID = "aurora-window"


def solar_altitude(latitude: float, longitude: float, when: datetime) -> float:
    """NOAA-style solar elevation in degrees (positive above the horizon)."""
    utc = when.astimezone(timezone.utc)
    day = utc.timetuple().tm_yday
    hour = utc.hour + utc.minute / 60 + utc.second / 3600
    gamma = 2 * math.pi / 365 * (day - 1 + (hour - 12) / 24)
    eqtime = 229.18 * (
        0.000075
        + 0.001868 * math.cos(gamma)
        - 0.032077 * math.sin(gamma)
        - 0.014615 * math.cos(2 * gamma)
        - 0.040849 * math.sin(2 * gamma)
    )
    decl = (
        0.006918
        - 0.399912 * math.cos(gamma)
        + 0.070257 * math.sin(gamma)
        - 0.006758 * math.cos(2 * gamma)
        + 0.000907 * math.sin(2 * gamma)
        - 0.002697 * math.cos(3 * gamma)
        + 0.00148 * math.sin(3 * gamma)
    )
    true_solar_time = hour * 60 + eqtime + 4 * longitude
    hour_angle = (true_solar_time / 4) - 180
    hour_angle = (hour_angle + 180) % 360 - 180
    cos_zenith = math.sin(math.radians(latitude)) * math.sin(decl) + math.cos(
        math.radians(latitude)
    ) * math.cos(decl) * math.cos(math.radians(hour_angle))
    cos_zenith = max(-1.0, min(1.0, cos_zenith))
    return 90 - math.degrees(math.acos(cos_zenith))


def latest_kp(fetch_json=http_get_json) -> tuple[float, str]:
    rows = fetch_json(OBSERVED_URL)
    if not isinstance(rows, list):
        raise RuntimeError("NOAA Kp response is not a list")
    for row in reversed(rows):
        if isinstance(row, dict) and row.get("Kp") is not None:
            return float(row["Kp"]), str(row.get("time_tag") or "")
    raise RuntimeError("NOAA Kp response has no values")


def max_forecast(fetch_json=http_get_json, now: datetime | None = None) -> float:
    current = (now or utc_now()).astimezone(timezone.utc)
    rows = fetch_json(FORECAST_URL)
    if not isinstance(rows, list):
        return 0.0
    values: list[float] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        stamp = parse_datetime(row.get("time_tag"))
        if stamp is None or stamp < current - timedelta(hours=3):
            continue
        if stamp > current + timedelta(hours=12):
            continue
        try:
            values.append(float(row.get("kp")))
        except (TypeError, ValueError):
            continue
    return max(values, default=0.0)


def met_cloud(latitude: float, longitude: float, fetch_json=http_get_json) -> float:
    data = fetch_json(f"{MET_URL}?lat={latitude:.4f}&lon={longitude:.4f}")
    series = data.get("properties", {}).get("timeseries", [])
    if not series:
        raise RuntimeError("MET response has no timeseries")
    first = series[0].get("data", {})
    for container in ("next_1_hours", "next_6_hours", "instant"):
        details = first.get(container, {}).get("details", {})
        if details.get("cloud_area_fraction") is not None:
            return float(details["cloud_area_fraction"])
    raise RuntimeError("MET response has no cloud_area_fraction")


def last_alert() -> datetime | None:
    data = load_json(STATE_DIR / "aurora-last-alert.json", {})
    if isinstance(data, dict):
        return parse_datetime(data.get("at"))
    return None


def evaluate(
    *,
    kp: float,
    cloud: float,
    altitude: float,
    now: datetime,
    previous_alert: datetime | None,
    kp_threshold: float = KP_THRESHOLD,
    cloud_threshold: float = CLOUD_THRESHOLD,
    cooldown_minutes: int = COOLDOWN_MINUTES,
) -> tuple[bool, str]:
    if kp < kp_threshold:
        return False, f"Kp {kp:.1f} below {kp_threshold:g}"
    if cloud > cloud_threshold:
        return False, f"cloud {cloud:.0f}% above {cloud_threshold:g}%"
    if altitude > -6:
        return False, f"not dark (sun {altitude:.1f}°)"
    if previous_alert is not None:
        elapsed = (now - previous_alert).total_seconds() / 60
        if elapsed < cooldown_minutes:
            return False, f"cooldown ({elapsed:.0f}/{cooldown_minutes} min)"
    return True, "aurora conditions met"


def run_once(
    *,
    now: datetime | None = None,
    fetch_json=http_get_json,
    notify_fn=None,
    dry_run: bool = False,
    latitude: float = DEFAULT_LAT,
    longitude: float = DEFAULT_LON,
) -> dict:
    current = now or utc_now()
    if current.tzinfo is None:
        current = current.replace(tzinfo=TIMEZONE)
    state: dict = {
        "checked_at": current.isoformat(),
        "latitude": latitude,
        "longitude": longitude,
        "kp": None,
        "kp_forecast": None,
        "cloud": None,
        "altitude": None,
        "dark": None,
        "alert": False,
        "reason": "",
        "errors": [],
    }
    try:
        state["kp"], state["kp_time"] = latest_kp(fetch_json)
    except Exception as error:
        state["errors"].append(f"Kp: {error}")
    try:
        state["kp_forecast"] = max_forecast(fetch_json, current)
    except Exception as error:
        state["errors"].append(f"forecast: {error}")
    try:
        state["cloud"] = met_cloud(latitude, longitude, fetch_json)
    except Exception as error:
        state["errors"].append(f"cloud: {error}")
    state["altitude"] = round(solar_altitude(latitude, longitude, current), 1)
    state["dark"] = state["altitude"] <= -6

    alert = False
    reason = "missing data"
    if state["kp"] is not None and state["cloud"] is not None:
        alert, reason = evaluate(
            kp=float(state["kp"]),
            cloud=float(state["cloud"]),
            altitude=float(state["altitude"]),
            now=current,
            previous_alert=last_alert(),
        )
    state["alert"] = alert
    state["reason"] = reason
    if alert:
        text = (
            f"**Aurora window** — Kp `{float(state['kp']):.1f}` · "
            f"{float(state['cloud']):.0f}% cloud · dark now."
        )
        if state["kp_forecast"]:
            text += f"\nForecast max `{float(state['kp_forecast']):.1f}` next 12h."
        text += "\n> Look north."
        ttl = max(60, COOLDOWN_MINUTES * 60)
        attention_item = {
            "id": AURORA_ATTENTION_ID,
            "category": "Updates",
            "title": f"Aurora window — Kp {float(state['kp']):.1f}",
            "detail": (
                f"{float(state['cloud']):.0f}% cloud · dark now"
                + (
                    f" · forecast max {float(state['kp_forecast']):.1f} next 12h"
                    if state["kp_forecast"]
                    else ""
                )
            ),
            "url": "",
            "severity": "normal",
            "source": AURORA_ATTENTION_SOURCE,
            "notify": False,
        }
        if dry_run:
            print(f"[dry-run aurora] {text}")
            ok = True
        else:
            store_ok = True
            try:
                attention.upsert_item(
                    attention_item,
                    state_dir=STATE_DIR,
                    now=current,
                    ttl=ttl,
                )
            except Exception as error:
                log(f"aurora attention upsert failed: {error}")
                store_ok = False
            if notify_fn is not None:
                callback_ok = bool(notify_fn(text, priority="urgent"))
                ok = store_ok and callback_ok
            else:
                ok = store_ok
        state["alert"] = bool(ok)
        if ok:
            atomic_write_json(
                STATE_DIR / "aurora-last-alert.json",
                {"at": current.isoformat(), "kp": state["kp"], "cloud": state["cloud"]},
            )
        else:
            state["errors"].append("notification failed")
    else:
        if not dry_run:
            try:
                attention.resolve_item(
                    AURORA_ATTENTION_ID,
                    state_dir=STATE_DIR,
                    now=current,
                )
            except Exception as error:
                log(f"aurora attention resolve failed: {error}")
        log(f"aurora: {reason}")
    atomic_write_json(STATE_DIR / "aurora.json", state)
    return state


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--lat", type=float, default=DEFAULT_LAT)
    parser.add_argument("--lon", type=float, default=DEFAULT_LON)
    args = parser.parse_args(argv)
    state = run_once(dry_run=args.dry_run, latitude=args.lat, longitude=args.lon)
    print(json.dumps(state, indent=2, ensure_ascii=False))
    return 1 if state["errors"] and state["kp"] is None else 0


if __name__ == "__main__":
    raise SystemExit(main())
