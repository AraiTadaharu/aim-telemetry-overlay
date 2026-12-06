"""Unit tests for 2-state Kalman filter smoothing and selective channel smoothing."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from aim_overlay.config import OverlayConfig
from aim_overlay.lap_timer import build_lap_timeline, resample_telemetry
from aim_overlay.parser import parse_aim_csv
from aim_overlay.smoothing import kalman_filter_1d


def test_kalman_filter_reduces_jitter_and_preserves_steady_mean() -> None:
    rng = np.random.default_rng(42)
    t = np.linspace(0.0, 10.0, 600)
    noisy = 85.0 + rng.normal(0.0, 2.5, size=len(t))

    filtered = kalman_filter_1d(t, noisy, process_noise=1.0, measurement_noise=6.0)
    assert filtered.shape == noisy.shape
    assert np.std(np.diff(filtered)) < np.std(np.diff(noisy)) * 0.3
    assert float(np.mean(filtered[100:])) == pytest.approx(85.0, abs=0.5)


def test_kalman_filter_handles_non_finite_and_duplicate_timestamps() -> None:
    t = np.array([0.0, 0.1, 0.1, 0.2, 0.3])
    z = np.array([10.0, np.nan, 10.2, 10.4, 10.6])
    out = kalman_filter_1d(t, z, process_noise=50.0, measurement_noise=1.0)
    assert np.all(np.isfinite(out))
    assert out[0] == pytest.approx(10.0)


def test_selective_kalman_applies_only_to_throttle_brake_water(tmp_path: Path) -> None:
    csv_file = tmp_path / "selective_kalman.csv"
    t = np.arange(0.0, 4.0, 0.05)
    # Inject +/- alternation on all analog channels
    osc = np.where((np.arange(len(t)) % 2) == 0, 1.0, -1.0)
    lines = [
        '"Time","GPS Speed","RPM","Water Temp","Throttle Pos","Brake Press","Gear"',
        '"s","km/h","rpm","C","%","%",""',
    ]
    for i, ts in enumerate(t):
        spd = 100.0 + 5.0 * osc[i]
        rpm = 5000.0 + 200.0 * osc[i]
        wt = 90.0 + 1.0 * osc[i]
        thr = 50.0 + 10.0 * osc[i]
        brk = 20.0 + 8.0 * osc[i]
        lines.append(f"{ts:.3f},{spd:.2f},{rpm:.1f},{wt:.2f},{thr:.2f},{brk:.2f},3")
    csv_file.write_text("\n".join(lines), encoding="utf-8")

    cfg = OverlayConfig(fps=20.0)
    data = parse_aim_csv(csv_file, config=cfg)
    timeline = build_lap_timeline(0.0, float(t[-1]), data.beacon_markers)
    frames = resample_telemetry(data, cfg, timeline, 0.0, float(t[-1]))

    speed_std = float(np.std([f.speed for f in frames if f.speed is not None]))
    rpm_std = float(np.std([f.rpm for f in frames if f.rpm is not None]))
    water_std = float(np.std([f.water_temp for f in frames if f.water_temp is not None]))
    thr_std = float(np.std([f.throttle for f in frames if f.throttle is not None]))
    brk_std = float(np.std([f.brake for f in frames if f.brake is not None]))

    # Speed and RPM remain unfiltered (retaining original oscillation amplitude)
    assert speed_std > 4.0
    assert rpm_std > 160.0

    # Water temp, throttle, and brake are strongly smoothed by Kalman filter
    assert water_std < 0.25
    assert thr_std < 4.5
    assert brk_std < 3.6
