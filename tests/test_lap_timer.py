"""Unit tests for lap timeline, lap hold state, best lap exclusion, and resampling."""

from __future__ import annotations

from pathlib import Path

import pytest

from aim_overlay.config import KalmanChannelConfig, OverlayConfig, SmoothingConfig
from aim_overlay.lap_timer import (
    build_lap_timeline,
    evaluate_lap_state,
    format_lap_time,
    resample_telemetry,
    resolve_time_range,
)
from aim_overlay.parser import parse_aim_csv


def test_format_lap_time_no_60s_rollover() -> None:
    assert format_lap_time(None) == "--:--.--"
    assert format_lap_time(0.0) == "0:00.00"
    assert format_lap_time(65.432) == "1:05.43"
    assert format_lap_time(119.999) == "2:00.00"


def test_lap_timeline_best_excludes_outlap_and_short_laps() -> None:
    # Outlap: 0..15 (15s - excluded even if > min_valid? always excluded as outlap)
    # Lap 1: 15..35 (20s < min_valid_lap_sec=30 -> invalid, excluded from best)
    # Lap 2: 35..100 (65s -> valid, best)
    # Lap 3: 100..162 (62s -> valid, new best)
    # Lap 4: 162..226 (64s -> valid, not best)
    timeline = build_lap_timeline(
        log_start=0.0,
        log_end=240.0,
        beacon_markers=[15.0, 35.0, 100.0, 162.0, 226.0],
        min_valid_lap_sec=30.0,
    )
    assert timeline.has_beacons is True
    assert timeline.best_lap_number == 3

    # During OUT lap
    st_out = evaluate_lap_state(10.0, timeline, lap_hold_sec=5.0)
    assert st_out.lap_number == 0
    assert st_out.lap_label == "OUT"
    assert st_out.last_lap_time is None
    assert st_out.best_lap_time is None
    assert st_out.is_lap_hold is False

    # Just crossed beacon 0 into LAP 1 (outlap does not trigger hold or best)
    st_l1 = evaluate_lap_state(16.0, timeline, lap_hold_sec=5.0)
    assert st_l1.lap_number == 1
    assert st_l1.current_lap_time == pytest.approx(1.0)
    assert st_l1.last_lap_time is None
    assert st_l1.best_lap_time is None
    assert st_l1.is_lap_hold is False

    # Crossed beacon 1 into LAP 2 -> Lap 1 was 20s (<30s), so last=20s, best=None, hold=True, new_best=False
    st_l2_hold = evaluate_lap_state(37.0, timeline, lap_hold_sec=5.0)
    assert st_l2_hold.lap_number == 2
    assert st_l2_hold.last_lap_time == pytest.approx(20.0)
    assert st_l2_hold.best_lap_time is None
    assert st_l2_hold.is_lap_hold is True
    assert st_l2_hold.is_new_best is False

    # Crossed beacon 2 into LAP 3 -> Lap 2 (65s) is first valid best!
    st_l3_hold = evaluate_lap_state(102.0, timeline, lap_hold_sec=5.0)
    assert st_l3_hold.lap_number == 3
    assert st_l3_hold.last_lap_time == pytest.approx(65.0)
    assert st_l3_hold.best_lap_time == pytest.approx(65.0)
    assert st_l3_hold.is_lap_hold is True
    assert st_l3_hold.is_new_best is True

    # After 5.0s hold expires
    st_l3_live = evaluate_lap_state(105.0, timeline, lap_hold_sec=5.0)
    assert st_l3_live.is_lap_hold is False
    assert st_l3_live.is_new_best is False
    assert st_l3_live.current_lap_time == pytest.approx(5.0)

    # Crossed beacon 3 into LAP 4 -> Lap 3 (62s) is NEW BEST!
    st_l4_hold = evaluate_lap_state(163.5, timeline, lap_hold_sec=5.0)
    assert st_l4_hold.lap_number == 4
    assert st_l4_hold.last_lap_time == pytest.approx(62.0)
    assert st_l4_hold.best_lap_time == pytest.approx(62.0)
    assert st_l4_hold.is_lap_hold is True
    assert st_l4_hold.is_new_best is True

    # Crossed beacon 4 into LAP 5 -> Lap 4 (64s) is slower than 62s -> hold=True, new_best=False
    st_l5_hold = evaluate_lap_state(227.0, timeline, lap_hold_sec=5.0)
    assert st_l5_hold.lap_number == 5
    assert st_l5_hold.last_lap_time == pytest.approx(64.0)
    assert st_l5_hold.best_lap_time == pytest.approx(62.0)
    assert st_l5_hold.is_lap_hold is True
    assert st_l5_hold.is_new_best is False


def test_single_lap_fallback_when_no_beacons() -> None:
    timeline = build_lap_timeline(log_start=0.0, log_end=50.0, beacon_markers=[])
    assert timeline.has_beacons is False
    st = evaluate_lap_state(12.34, timeline)
    assert st.has_beacons is False
    assert st.lap_number == 1
    assert st.current_lap_time == pytest.approx(12.34)
    assert st.last_lap_time is None
    assert st.best_lap_time is None
    assert st.is_lap_hold is False


def test_resample_interpolation_and_step_gear_with_lap_slice(tmp_path: Path) -> None:
    csv_file = tmp_path / "interp.csv"
    csv_file.write_text(
        '"Beacon Markers","10.0, 50.0"\n'
        "\n"
        '"Time","GPS Speed","RPM","Water Temp","Throttle Pos","Brake Press","Gear"\n'
        '"s","km/h","rpm","C","%","bar",""\n'
        "0.0,0.0,1000,80.0,0.0,0.0,1\n"
        "10.0,100.0,5000,85.0,100.0,0.0,1\n"
        "50.0,200.0,7000,95.0,50.0,40.0,3\n"
        "60.0,100.0,4000,92.0,0.0,80.0,2\n",
        encoding="utf-8",
    )

    no_smooth = SmoothingConfig(
        throttle=KalmanChannelConfig(enabled=False),
        brake=KalmanChannelConfig(enabled=False),
        water_temp=KalmanChannelConfig(enabled=False),
    )
    cfg = OverlayConfig(
        brake_max=80.0,
        fps=10.0,
        min_valid_lap_sec=20.0,
        lap_hold_sec=5.0,
        smoothing=no_smooth,
    )
    data = parse_aim_csv(csv_file, config=cfg)
    timeline = build_lap_timeline(0.0, 60.0, data.beacon_markers, cfg.min_valid_lap_sec)

    # Slice just around beacon 50.0s (49.5s to 52.0s) and verify history + interpolation
    start_t, end_t = resolve_time_range(timeline, start_sec=49.5, end_sec=52.0)
    frames = resample_telemetry(data, cfg, timeline, start_t, end_t)
    assert len(frames) == 25

    # At t=49.5s (still in LAP 1, gear held from t=10.0 -> "1", not interpolated!)
    f0 = frames[0]
    assert f0.timestamp == pytest.approx(49.5)
    assert f0.gear == "1"
    assert f0.lap_state.lap_number == 1
    assert f0.lap_state.is_lap_hold is False

    # At t=50.0s (frame index 5): entered LAP 2, gear jumps cleanly to "3", brake=50% (40/80)
    f5 = frames[5]
    assert f5.timestamp == pytest.approx(50.0)
    assert f5.gear == "3"
    assert f5.speed == pytest.approx(200.0)
    assert f5.brake == pytest.approx(50.0)
    assert f5.lap_state.lap_number == 2
    assert f5.lap_state.last_lap_time == pytest.approx(40.0)
    assert f5.lap_state.best_lap_time == pytest.approx(40.0)
    assert f5.lap_state.is_lap_hold is True
    assert f5.lap_state.is_new_best is True

    # Linear interpolation at t=51.0s (10% between 50.0 and 60.0)
    f15 = frames[15]
    assert f15.timestamp == pytest.approx(51.0)
    assert f15.speed == pytest.approx(190.0)
    assert f15.rpm == pytest.approx(6700.0)
    assert f15.brake == pytest.approx(55.0)  # 44 bar / 80 bar = 55%
    assert f15.gear == "3"  # still held at 3 until t=60.0
