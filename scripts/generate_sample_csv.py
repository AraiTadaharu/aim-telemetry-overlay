#!/usr/bin/env python3
"""Generate a realistic multi-lap AiM RaceStudio 3 CSV log for testing and demos."""

from __future__ import annotations

import argparse
import csv
import math
from pathlib import Path

import numpy as np


def _simulate_lap_profile(
    t_rel: np.ndarray,
    lap_duration: float,
    pace_factor: float,
    base_water_temp: float,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Synthesize circuit telemetry curves (speed, rpm, water, throttle, brake, gear)."""
    phase = np.clip(t_rel / max(lap_duration, 1e-6), 0.0, 1.0)

    # 3-corner / straight circuit speed profile (km/h)
    base_speed = (
        135.0
        + 55.0 * np.sin(2.0 * math.pi * phase + 0.3)
        + 25.0 * np.cos(4.0 * math.pi * phase - 0.5)
        - 28.0 * np.sin(6.0 * math.pi * phase)
    ) * pace_factor
    speed = np.clip(base_speed, 52.0, 212.0)

    # Gear selection derived from speed with hysteresis-like thresholds
    gear = np.ones_like(speed, dtype=int)
    gear = np.where(speed >= 72.0, 2, gear)
    gear = np.where(speed >= 106.0, 3, gear)
    gear = np.where(speed >= 142.0, 4, gear)
    gear = np.where(speed >= 178.0, 5, gear)

    # Gear ratios mapped to realistic RPM (3500..7800 rpm)
    ratio_map = {1: 68.0, 2: 50.0, 3: 39.5, 4: 32.0, 5: 26.8}
    rpm = np.array(
        [speed[i] * ratio_map[int(gear[i])] + 1200.0 for i in range(len(speed))],
        dtype=np.float64,
    )
    rpm = np.clip(rpm, 2200.0, 7850.0)

    # Longitudinal G from speed derivative (1g = 9.81 m/s^2) and synthetic cornering Lateral G
    dspeed = np.gradient(speed, t_rel, edge_order=1) if len(t_rel) > 1 else np.zeros_like(speed)
    lon_acc = np.clip((dspeed / 3.6) / 9.81, -1.35, 0.75)
    lat_acc = np.clip(
        1.15 * pace_factor * np.sin(4.0 * math.pi * phase + 0.4) * np.cos(2.0 * math.pi * phase),
        -1.45,
        1.45,
    )
    throttle = np.where(dspeed >= -2.5, np.clip(62.0 + dspeed * 2.2, 15.0, 100.0), 0.0)
    brake = np.where(dspeed < -3.0, np.clip((-dspeed - 3.0) * 4.5, 0.0, 100.0), 0.0)

    # Gently rising water temperature across laps
    water_temp = base_water_temp + 2.5 * phase + 0.8 * np.sin(4.0 * math.pi * phase)
    return speed, rpm, water_temp, throttle, brake, gear, lat_acc, lon_acc


def generate_sample_csv(output_path: Path, sample_rate_hz: float = 20.0) -> Path:
    """Create a realistic RaceStudio 3 CSV with Outlap + 3 completed flying laps + cooldown."""
    # Outlap: 0..38.40s
    # Lap 1 : 38.40..101.86s (63.46s)
    # Lap 2 : 101.86..163.31s (61.45s -> NEW BEST!)
    # Lap 3 : 163.31..226.13s (62.82s)
    # Cool  : 226.13..238.00s
    beacons = [38.40, 101.86, 163.31, 226.13]
    total_duration = 238.00
    dt = 1.0 / sample_rate_hz
    times = np.arange(0.0, total_duration + dt * 0.5, dt)

    speed = np.zeros_like(times)
    rpm = np.zeros_like(times)
    water = np.zeros_like(times)
    throttle = np.zeros_like(times)
    brake = np.zeros_like(times)
    gear = np.ones_like(times, dtype=int)
    lat_acc = np.zeros_like(times)
    lon_acc = np.zeros_like(times)

    segments = [
        (0.0, beacons[0], 0.90, 82.0, True),       # Outlap
        (beacons[0], beacons[1], 1.00, 88.5, False),  # Lap 1: 63.46s
        (beacons[1], beacons[2], 1.045, 93.0, False), # Lap 2: 61.45s (Best, touches warn temp!)
        (beacons[2], beacons[3], 1.015, 98.5, False), # Lap 3: 62.82s (Hits >=100°C warn demo)
        (beacons[3], total_duration + 1.0, 0.72, 95.0, False),  # Cooldown
    ]

    for seg_idx, (s_t, e_t, pace, base_wt, is_outlap) in enumerate(segments):
        mask = (times >= s_t) & (times < e_t)
        if not np.any(mask):
            continue
        t_seg = times[mask] - s_t
        dur = max(e_t - s_t, 1.0)
        sp, rp, wt, th, br, gr, la, lo = _simulate_lap_profile(t_seg, dur, pace, base_wt)
        if is_outlap:
            # Pit exit launch from 0 km/h and Neutral -> 1st gear
            ramp = np.clip(t_seg / 4.0, 0.0, 1.0)
            sp = sp * ramp
            rp = np.where(t_seg < 0.8, 1300.0 + 1800.0 * t_seg, rp * (0.45 + 0.55 * ramp))
            gr = np.where(t_seg < 0.6, 0, gr)
            th = np.where(t_seg < 0.6, 12.0, th)
            la = la * ramp
            lo = lo * ramp
        speed[mask] = sp
        rpm[mask] = rp
        water[mask] = wt
        throttle[mask] = th
        brake[mask] = br
        gear[mask] = gr
        lat_acc[mask] = la
        lon_acc[mask] = lo

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f, quoting=csv.QUOTE_ALL)
        writer.writerow(["Format", "AiM CSV File"])
        writer.writerow(["Session", "Tsukuba Circuit Practice"])
        writer.writerow(["Vehicle", "GR86 Cup Car"])
        writer.writerow(["Racer", "Demo Driver"])
        writer.writerow(["Championship", "Time Attack"])
        writer.writerow(["Sample Rate", f"{sample_rate_hz:g}"])
        writer.writerow(["Duration", f"{total_duration:.2f}"])
        writer.writerow(["Beacon Markers", ", ".join(f"{b:.2f}" for b in beacons)])
        writer.writerow([])
        writer.writerow(["Time", "GPS Speed", "RPM", "Water Temp", "Throttle Pos", "Brake Press", "Gear", "LatAcc", "LonAcc"])
        writer.writerow(["s", "km/h", "rpm", "°C", "%", "%", "", "g", "g"])

        for i in range(len(times)):
            writer.writerow(
                [
                    f"{times[i]:.3f}",
                    f"{speed[i]:.2f}",
                    f"{rpm[i]:.0f}",
                    f"{water[i]:.1f}",
                    f"{throttle[i]:.1f}",
                    f"{brake[i]:.1f}",
                    str(int(gear[i])),
                    f"{lat_acc[i]:.3f}",
                    f"{lon_acc[i]:.3f}",
                ]
            )

    return output_path


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate realistic sample AiM RaceStudio 3 CSV.")
    parser.add_argument(
        "-o",
        "--output",
        default="samples/sample_tsukuba_aim.csv",
        help="Output CSV path (default: samples/sample_tsukuba_aim.csv).",
    )
    parser.add_argument(
        "--rate",
        type=float,
        default=20.0,
        help="Sampling rate in Hz (default: 20.0).",
    )
    args = parser.parse_args()
    out = generate_sample_csv(Path(args.output), sample_rate_hz=args.rate)
    print(f"Generated sample AiM CSV: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
