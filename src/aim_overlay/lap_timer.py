"""Lap timeline calculation, lap hold state machine, and frame-accurate resampling."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from aim_overlay.config import KalmanChannelConfig, OverlayConfig
from aim_overlay.parser import (
    ParsedAimData,
    format_gear_value,
    normalize_brake,
    normalize_throttle,
)
from aim_overlay.smoothing import kalman_filter_1d


@dataclass(frozen=True, slots=True)
class LapInfo:
    """Summary of one lap segment within the full telemetry log."""

    lap_number: int
    label: str
    start_time: float
    end_time: float
    duration: float
    completed: bool
    is_valid: bool
    is_best: bool


@dataclass(frozen=True, slots=True)
class LapState:
    """Lap state evaluated at a specific timestamp."""

    has_beacons: bool
    lap_number: int
    lap_label: str
    current_lap_time: float
    last_lap_time: float | None
    best_lap_time: float | None
    is_lap_hold: bool
    is_new_best: bool


@dataclass(frozen=True, slots=True)
class LapTimeline:
    """Full-session lap breakdown used to evaluate state at any slice timestamp."""

    has_beacons: bool
    log_start: float
    log_end: float
    laps: list[LapInfo]
    best_lap_number: int | None
    min_valid_lap_sec: float


@dataclass(frozen=True, slots=True)
class TelemetryFrame:
    """Single resampled telemetry frame ready for rendering."""

    frame_index: int
    timestamp: float
    speed: float | None
    rpm: float | None
    water_temp: float | None
    throttle: float | None
    brake: float | None
    gear: str | None
    lap_state: LapState
    lat_acc: float | None = None
    lon_acc: float | None = None


def format_lap_time(seconds: float | None) -> str:
    """Format seconds as M:SS.ss (1/100s) without 60-second rollover artifacts."""
    if seconds is None or not np.isfinite(seconds):
        return "--:--.--"
    total_centis = int(round(max(0.0, float(seconds)) * 100.0))
    mins = total_centis // 6000
    secs = (total_centis % 6000) // 100
    centis = total_centis % 100
    return f"{mins}:{secs:02d}.{centis:02d}"


def resolve_fps(fps: float) -> tuple[float, str]:
    """Return exact numeric FPS and ffmpeg framerate string."""
    if abs(fps - 59.94) < 0.01:
        return 60000.0 / 1001.0, "60000/1001"
    if abs(fps - 29.97) < 0.01:
        return 30000.0 / 1001.0, "30000/1001"
    return float(fps), f"{fps:g}"


def build_lap_timeline(
    log_start: float,
    log_end: float,
    beacon_markers: list[float],
    min_valid_lap_sec: float = 30.0,
) -> LapTimeline:
    """Build full-session lap timeline from raw log bounds and beacon markers."""
    if log_end < log_start:
        raise ValueError(f"log_end ({log_end}) must be >= log_start ({log_start}).")

    cleaned = sorted(
        {
            float(b)
            for b in beacon_markers
            if log_start - 1e-6 <= float(b) <= log_end + 1e-6
        }
    )

    if not cleaned:
        single_lap = LapInfo(
            lap_number=1,
            label="LAP 1",
            start_time=log_start,
            end_time=log_end,
            duration=max(0.0, log_end - log_start),
            completed=False,
            is_valid=False,
            is_best=False,
        )
        return LapTimeline(
            has_beacons=False,
            log_start=log_start,
            log_end=log_end,
            laps=[single_lap],
            best_lap_number=None,
            min_valid_lap_sec=min_valid_lap_sec,
        )

    raw_segments: list[tuple[int, str, float, float, bool]] = []
    if cleaned[0] > log_start + 1e-6:
        raw_segments.append((0, "OUT", log_start, cleaned[0], True))
        start_lap_num = 1
        lap_starts = cleaned
    else:
        start_lap_num = 1
        lap_starts = cleaned

    for idx, b_start in enumerate(lap_starts):
        lap_num = start_lap_num + idx
        if idx + 1 < len(lap_starts):
            b_end = lap_starts[idx + 1]
            raw_segments.append((lap_num, f"LAP {lap_num}", b_start, b_end, True))
        else:
            if log_end > b_start + 1e-6:
                raw_segments.append((lap_num, f"LAP {lap_num}", b_start, log_end, False))

    best_duration: float | None = None
    best_lap_num: int | None = None
    for lap_num, _label, s, e, completed in raw_segments:
        dur = max(0.0, e - s)
        if completed and lap_num >= 1 and dur >= min_valid_lap_sec:
            if best_duration is None or dur < best_duration:
                best_duration = dur
                best_lap_num = lap_num

    laps: list[LapInfo] = []
    for lap_num, label, s, e, completed in raw_segments:
        dur = max(0.0, e - s)
        is_valid = bool(completed and lap_num >= 1 and dur >= min_valid_lap_sec)
        is_best = bool(is_valid and best_lap_num is not None and lap_num == best_lap_num)
        laps.append(
            LapInfo(
                lap_number=lap_num,
                label=label,
                start_time=s,
                end_time=e,
                duration=dur,
                completed=completed,
                is_valid=is_valid,
                is_best=is_best,
            )
        )

    return LapTimeline(
        has_beacons=True,
        log_start=log_start,
        log_end=log_end,
        laps=laps,
        best_lap_number=best_lap_num,
        min_valid_lap_sec=min_valid_lap_sec,
    )


def evaluate_lap_state(
    timestamp: float,
    timeline: LapTimeline,
    lap_hold_sec: float = 5.0,
) -> LapState:
    """Evaluate lap number, current/last/best times, and hold flags at timestamp."""
    if not timeline.has_beacons:
        lap = timeline.laps[0]
        return LapState(
            has_beacons=False,
            lap_number=1,
            lap_label="LAP 1",
            current_lap_time=max(0.0, timestamp - lap.start_time),
            last_lap_time=None,
            best_lap_time=None,
            is_lap_hold=False,
            is_new_best=False,
        )

    laps = timeline.laps
    active_idx = len(laps) - 1
    for i, lap in enumerate(laps):
        if i == len(laps) - 1:
            active_idx = i
            break
        if timestamp < lap.end_time - 1e-9:
            active_idx = i
            break

    active_lap = laps[active_idx]
    current_lap_time = max(0.0, timestamp - active_lap.start_time)

    last_lap_time: float | None = None
    best_lap_time: float | None = None
    last_completed_flying: LapInfo | None = None
    last_was_new_best = False

    for i in range(active_idx):
        prev = laps[i]
        if prev.completed and prev.lap_number >= 1:
            last_lap_time = prev.duration
            last_completed_flying = prev
            if prev.is_valid:
                if best_lap_time is None or prev.duration < best_lap_time:
                    best_lap_time = prev.duration
                    last_was_new_best = True
                else:
                    last_was_new_best = False
            else:
                last_was_new_best = False

    is_lap_hold = False
    is_new_best = False
    if last_completed_flying is not None and lap_hold_sec > 0.0:
        elapsed_since_cross = timestamp - last_completed_flying.end_time
        if -1e-9 <= elapsed_since_cross < lap_hold_sec - 1e-9:
            is_lap_hold = True
            is_new_best = last_was_new_best

    return LapState(
        has_beacons=True,
        lap_number=active_lap.lap_number,
        lap_label=active_lap.label,
        current_lap_time=current_lap_time,
        last_lap_time=last_lap_time,
        best_lap_time=best_lap_time,
        is_lap_hold=is_lap_hold,
        is_new_best=is_new_best,
    )


def resolve_time_range(
    timeline: LapTimeline,
    start_sec: float | None = None,
    end_sec: float | None = None,
    lap_number: int | None = None,
) -> tuple[float, float]:
    """Resolve slice [start, end] from --start/--end or --lap against full timeline."""
    if lap_number is not None and (start_sec is not None or end_sec is not None):
        raise ValueError("Cannot combine --lap with --start or --end.")

    if lap_number is not None:
        matches = [lap for lap in timeline.laps if lap.lap_number == lap_number]
        if not matches:
            available = [lap.lap_number for lap in timeline.laps]
            raise ValueError(
                f"Lap {lap_number} not found. Available laps: {available}"
            )
        target = matches[0]
        return target.start_time, target.end_time

    s = timeline.log_start if start_sec is None else max(timeline.log_start, float(start_sec))
    e = timeline.log_end if end_sec is None else min(timeline.log_end, float(end_sec))
    if e <= s:
        raise ValueError(
            f"Resolved time range is empty or inverted: start={s:.3f}s, end={e:.3f}s "
            f"(log range: {timeline.log_start:.3f}s .. {timeline.log_end:.3f}s)"
        )
    return s, e


def _extract_numeric_series(values: np.ndarray) -> np.ndarray:
    arr = np.asarray(values, dtype=np.float64)
    if np.all(np.isfinite(arr)):
        return arr
    idx = np.arange(len(arr))
    finite_mask = np.isfinite(arr)
    if not np.any(finite_mask):
        return np.zeros_like(arr)
    return np.interp(idx, idx[finite_mask], arr[finite_mask])


def _maybe_kalman(
    raw_t: np.ndarray,
    raw_values: np.ndarray,
    kalman_cfg: KalmanChannelConfig,
) -> np.ndarray:
    """Apply 2-state Kalman smoothing over the full timeline when enabled."""
    if not kalman_cfg.enabled:
        return raw_values
    return kalman_filter_1d(
        raw_t,
        raw_values,
        process_noise=kalman_cfg.process_noise,
        measurement_noise=kalman_cfg.measurement_noise,
    )


def resample_telemetry(
    data: ParsedAimData,
    config: OverlayConfig,
    timeline: LapTimeline,
    start_time: float,
    end_time: float,
    single_timestamp: float | None = None,
) -> list[TelemetryFrame]:
    """Resample telemetry to output FPS with linear interp for analog and step hold for gear."""
    df = data.df
    raw_t = df[data.time_column].to_numpy(dtype=np.float64)
    ch = data.mapped_channels

    if single_timestamp is not None:
        t_frames = np.array([float(single_timestamp)], dtype=np.float64)
    else:
        exact_fps, _ = resolve_fps(config.fps)
        duration = max(0.0, end_time - start_time)
        num_frames = max(1, int(round(duration * exact_fps)))
        t_frames = start_time + np.arange(num_frames, dtype=np.float64) / exact_fps

    speed_i = (
        np.interp(t_frames, raw_t, _extract_numeric_series(df[ch["speed"]].to_numpy(dtype=np.float64)))
        if "speed" in ch
        else None
    )
    rpm_i = (
        np.interp(t_frames, raw_t, _extract_numeric_series(df[ch["rpm"]].to_numpy(dtype=np.float64)))
        if "rpm" in ch
        else None
    )
    if "water_temp" in ch:
        raw_water = _maybe_kalman(
            raw_t,
            _extract_numeric_series(df[ch["water_temp"]].to_numpy(dtype=np.float64)),
            config.smoothing.water_temp,
        )
        water_i = np.interp(t_frames, raw_t, raw_water)
    else:
        water_i = None

    if "throttle" in ch:
        raw_throttle = normalize_throttle(
            _extract_numeric_series(df[ch["throttle"]].to_numpy(dtype=np.float64)),
            throttle_min=config.throttle_min,
            throttle_max=config.throttle_max,
        )
        raw_throttle = np.clip(
            _maybe_kalman(raw_t, raw_throttle, config.smoothing.throttle),
            0.0,
            100.0,
        )
        throttle_i = np.clip(np.interp(t_frames, raw_t, raw_throttle), 0.0, 100.0)
    else:
        throttle_i = None

    if "brake" in ch:
        raw_brake = normalize_brake(
            _extract_numeric_series(df[ch["brake"]].to_numpy(dtype=np.float64)),
            brake_max=config.brake_max,
        )
        raw_brake = np.clip(
            _maybe_kalman(raw_t, raw_brake, config.smoothing.brake),
            0.0,
            100.0,
        )
        brake_i = np.clip(np.interp(t_frames, raw_t, raw_brake), 0.0, 100.0)
    else:
        brake_i = None

    if "gear" in ch:
        raw_gear = [format_gear_value(v) for v in df[ch["gear"]].tolist()]
        gear_indices = np.searchsorted(raw_t, t_frames, side="right") - 1
        gear_indices = np.clip(gear_indices, 0, len(raw_gear) - 1)
    else:
        raw_gear = []
        gear_indices = None

    if "lat_acc" in ch:
        lat_sign = -1.0 if config.invert_lat_acc else 1.0
        lat_i = (
            np.interp(t_frames, raw_t, _extract_numeric_series(df[ch["lat_acc"]].to_numpy(dtype=np.float64)))
            * lat_sign
        )
    else:
        lat_i = None

    if "lon_acc" in ch:
        lon_sign = -1.0 if config.invert_lon_acc else 1.0
        lon_i = (
            np.interp(t_frames, raw_t, _extract_numeric_series(df[ch["lon_acc"]].to_numpy(dtype=np.float64)))
            * lon_sign
        )
    else:
        lon_i = None

    frames: list[TelemetryFrame] = []
    for idx in range(len(t_frames)):
        ts = float(t_frames[idx])
        lap_state = evaluate_lap_state(ts, timeline, lap_hold_sec=config.lap_hold_sec)
        frames.append(
            TelemetryFrame(
                frame_index=idx,
                timestamp=ts,
                speed=float(speed_i[idx]) if speed_i is not None else None,
                rpm=float(rpm_i[idx]) if rpm_i is not None else None,
                water_temp=float(water_i[idx]) if water_i is not None else None,
                throttle=float(throttle_i[idx]) if throttle_i is not None else None,
                brake=float(brake_i[idx]) if brake_i is not None else None,
                gear=raw_gear[int(gear_indices[idx])] if gear_indices is not None else None,
                lap_state=lap_state,
                lat_acc=float(lat_i[idx]) if lat_i is not None else None,
                lon_acc=float(lon_i[idx]) if lon_i is not None else None,
            )
        )

    return frames
