"""AiM RaceStudio 3 CSV and native XRK/XRZ parser and channel mapper."""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from aim_overlay.config import (
    ALL_CHANNELS,
    DEFAULT_CHANNEL_CANDIDATES,
    REQUIRED_CHANNELS,
    OverlayConfig,
)


@dataclass(slots=True)
class ParsedAimData:
    """Structured representation of a parsed AiM telemetry log (CSV or XRK/XRZ)."""

    metadata: dict[str, str]
    columns: list[str]
    units: dict[str, str]
    sample_rate_hz: float | None
    beacon_markers: list[float]
    df: pd.DataFrame
    time_column: str
    mapped_channels: dict[str, str]


def _decode_csv_bytes(raw_bytes: bytes) -> str:
    """Decode CSV bytes trying common AiM encodings."""
    for encoding in ("utf-8-sig", "utf-8", "cp932", "cp1252", "latin-1"):
        try:
            return raw_bytes.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("utf-8", errors="replace")


def _parse_time_token(token: str) -> float | None:
    """Parse either a decimal seconds string or M:SS.ss / H:MM:SS.ss into seconds."""
    text = token.strip()
    if not text:
        return None
    if ":" in text:
        parts = text.split(":")
        try:
            if len(parts) == 2:
                return int(parts[0]) * 60.0 + float(parts[1])
            if len(parts) == 3:
                return int(parts[0]) * 3600.0 + int(parts[1]) * 60.0 + float(parts[2])
        except ValueError:
            return None
        return None
    try:
        val = float(text)
        return val if np.isfinite(val) else None
    except ValueError:
        return None


def parse_beacon_markers(cells: list[str]) -> list[float]:
    """Parse Beacon Markers from one or more CSV cells into sorted unique timestamps (s)."""
    tokens: list[str] = []
    for cell in cells:
        stripped = cell.strip()
        if not stripped:
            continue
        for part in re.split(r"[,;\s]+", stripped):
            part = part.strip()
            if part:
                tokens.append(part)

    markers: list[float] = []
    for tok in tokens:
        val = _parse_time_token(tok)
        if val is not None and val >= 0.0:
            markers.append(val)

    markers.sort()
    deduped: list[float] = []
    for m in markers:
        if not deduped or abs(m - deduped[-1]) > 1e-6:
            deduped.append(m)
    return deduped


def _normalize_name(name: str) -> str:
    return re.sub(r"[^a-z0-9\u3040-\u30ff\u4e00-\u9fff]+", "", name.strip().lower())


def _has_signal(df: pd.DataFrame | None, col: str) -> bool:
    if df is None or col not in df.columns:
        return True
    s = df[col]
    if pd.api.types.is_numeric_dtype(s):
        valid = s.dropna()
        if valid.empty:
            return False
        return bool(float(valid.max()) != float(valid.min()) or float(valid.abs().max()) > 0.0)
    return bool(s.astype(str).str.strip().ne("").any())


def resolve_channels(
    columns: list[str],
    config: OverlayConfig,
    df: pd.DataFrame | None = None,
    allow_missing: bool = False,
) -> dict[str, str]:
    """Map telemetry parameters to CSV/XRK column names, preferring active non-zero channels."""
    col_by_exact_lower = {c.strip().lower(): c for c in columns}
    col_by_norm = {_normalize_name(c): c for c in columns}

    overrides = config.channels.as_dict()
    mapped: dict[str, str] = {}
    missing: list[str] = []

    for key in ALL_CHANNELS:
        override = overrides.get(key)
        if override is not None:
            if override in columns:
                mapped[key] = override
                continue
            low = override.strip().lower()
            if low in col_by_exact_lower:
                mapped[key] = col_by_exact_lower[low]
                continue
            raise ValueError(
                f"Configured column '{override}' for '{key}' was not found. "
                f"Available columns: {columns}"
            )

        candidates = DEFAULT_CHANNEL_CANDIDATES[key]
        matched_candidates: list[str] = []
        for cand in candidates:
            low = cand.strip().lower()
            if low in col_by_exact_lower:
                col_name = col_by_exact_lower[low]
                if col_name not in matched_candidates:
                    matched_candidates.append(col_name)
                continue
            norm = _normalize_name(cand)
            if norm in col_by_norm:
                col_name = col_by_norm[norm]
                if col_name not in matched_candidates:
                    matched_candidates.append(col_name)

        found: str | None = None
        if matched_candidates:
            # Prefer the first candidate that actually has non-zero/non-constant signal
            for mc in matched_candidates:
                if _has_signal(df, mc):
                    found = mc
                    break
            if found is None:
                found = matched_candidates[0]

        if found is None:
            if key in REQUIRED_CHANNELS:
                missing.append(key)
        else:
            mapped[key] = found

    if missing and not allow_missing:
        raise ValueError(
            f"Could not auto-detect required channel(s): {', '.join(missing)}. "
            f"Run with --inspect to see available columns and specify them in config.json. "
            f"Available columns: {columns}"
        )

    return mapped


def normalize_brake(values: np.ndarray, brake_max: float) -> np.ndarray:
    """Normalize raw brake readings (% or bar/psi) to 0..100% using brake_max."""
    if brake_max <= 0:
        raise ValueError("brake_max must be positive.")
    arr = np.asarray(values, dtype=np.float64)
    arr = np.where(np.isfinite(arr), arr, 0.0)
    normalized = (arr / float(brake_max)) * 100.0
    return np.clip(normalized, 0.0, 100.0)


def normalize_throttle(
    values: np.ndarray,
    throttle_min: float = 0.0,
    throttle_max: float = 100.0,
) -> np.ndarray:
    """Normalize raw throttle/pedal readings to 0..100%."""
    span = float(throttle_max - throttle_min)
    if span <= 0.0:
        raise ValueError("throttle_max must be greater than throttle_min.")
    arr = np.asarray(values, dtype=np.float64)
    arr = np.where(np.isfinite(arr), arr, float(throttle_min))
    normalized = ((arr - float(throttle_min)) / span) * 100.0
    return np.clip(normalized, 0.0, 100.0)


def format_gear_value(raw_val: object) -> str:
    """Format a raw gear sample (numeric or string) into clean display string."""
    if raw_val is None:
        return "N"
    if isinstance(raw_val, (float, np.floating)):
        if not np.isfinite(raw_val):
            return "N"
        iv = int(round(float(raw_val)))
        if iv == 0:
            return "N"
        if iv < 0:
            return "R"
        return str(iv)
    if isinstance(raw_val, (int, np.integer)):
        iv = int(raw_val)
        if iv == 0:
            return "N"
        if iv < 0:
            return "R"
        return str(iv)

    text = str(raw_val).strip()
    if not text or text.lower() in {"nan", "none", "n", "neutral", "0", "0.0"}:
        return "N"
    if text.upper() == "R":
        return "R"
    try:
        fval = float(text)
        if np.isfinite(fval):
            iv = int(round(fval))
            if iv == 0:
                return "N"
            if iv < 0:
                return "R"
            return str(iv)
    except ValueError:
        pass
    return text.upper()


def _is_time_header_row(row: list[str]) -> bool:
    """Detect whether a CSV row is the column header row containing a Time column."""
    if not row:
        return False
    cleaned = [cell.strip().lower() for cell in row]
    if len(cleaned) < 2:
        return False
    return any(c in {"time", "time (s)", "time(s)", "time [s]"} for c in cleaned)


def _looks_like_units_row(row: list[str], num_cols: int) -> bool:
    """Heuristic check for RaceStudio 3 units row directly following the header."""
    if not row:
        return False
    first = row[0].strip().lower()
    if first in {"s", "sec", "second", "seconds", "ms"}:
        return True
    numeric_count = 0
    non_empty = 0
    for cell in row[:num_cols]:
        s = cell.strip()
        if not s:
            continue
        non_empty += 1
        try:
            float(s)
            numeric_count += 1
        except ValueError:
            pass
    return non_empty > 0 and numeric_count == 0


def parse_aim_csv(
    csv_path: str | Path,
    config: OverlayConfig | None = None,
    require_all_channels: bool = True,
) -> ParsedAimData:
    """Parse an AiM RaceStudio 3 CSV file with variable metadata headers."""
    cfg = config or OverlayConfig()
    path = Path(csv_path)
    if not path.exists():
        raise FileNotFoundError(f"CSV file not found: {path}")

    text = _decode_csv_bytes(path.read_bytes())
    rows = list(csv.reader(io.StringIO(text)))

    header_idx: int | None = None
    for idx, row in enumerate(rows):
        if _is_time_header_row(row):
            header_idx = idx
            break

    if header_idx is None:
        raise ValueError(
            f"Could not locate column header row containing 'Time' in CSV: {path}"
        )

    metadata: dict[str, str] = {}
    csv_beacons: list[float] = []
    for row in rows[:header_idx]:
        if not row or all(not c.strip() for c in row):
            continue
        key = row[0].strip()
        if not key:
            continue
        rest = [c.strip() for c in row[1:] if c.strip()]
        if key.lower() == "beacon markers":
            csv_beacons = parse_beacon_markers(row[1:])
            metadata[key] = ", ".join(f"{b:.3f}" for b in csv_beacons)
        else:
            metadata[key] = ", ".join(rest) if len(rest) > 1 else (rest[0] if rest else "")

    raw_columns = [c.strip() for c in rows[header_idx]]
    while raw_columns and raw_columns[-1] == "":
        raw_columns.pop()
    if not raw_columns:
        raise ValueError(f"Empty header row in CSV: {path}")

    columns: list[str] = []
    seen_counts: dict[str, int] = {}
    for col in raw_columns:
        if col in seen_counts:
            seen_counts[col] += 1
            columns.append(f"{col}_{seen_counts[col]}")
        else:
            seen_counts[col] = 0
            columns.append(col)

    data_start_idx = header_idx + 1
    units: dict[str, str] = {c: "" for c in columns}
    if data_start_idx < len(rows) and _looks_like_units_row(rows[data_start_idx], len(columns)):
        unit_row = rows[data_start_idx]
        for i, col in enumerate(columns):
            if i < len(unit_row):
                units[col] = unit_row[i].strip()
        data_start_idx += 1

    data_rows: list[list[str]] = []
    num_cols = len(columns)
    for row in rows[data_start_idx:]:
        if not row or all(not c.strip() for c in row):
            continue
        padded = row[:num_cols] + [""] * max(0, num_cols - len(row))
        data_rows.append(padded)

    if not data_rows:
        raise ValueError(f"No telemetry data rows found in CSV: {path}")

    df = pd.DataFrame(data_rows, columns=columns)

    time_col = next(
        c for c in columns if c.strip().lower() in {"time", "time (s)", "time(s)", "time [s]"}
    )
    df[time_col] = pd.to_numeric(df[time_col], errors="coerce")
    df = df.dropna(subset=[time_col]).copy()
    df = df.sort_values(time_col, kind="mergesort").reset_index(drop=True)

    if df.empty:
        raise ValueError(f"No valid numeric Time rows found in CSV: {path}")

    for col in columns:
        if col == time_col:
            continue
        converted = pd.to_numeric(df[col], errors="coerce")
        non_empty_count = int((df[col].astype(str).str.strip() != "").sum())
        if non_empty_count > 0 and converted.notna().sum() >= 0.5 * non_empty_count:
            df[col] = converted

    sample_rate_hz: float | None = None
    for k, v in metadata.items():
        if k.lower() in {"sample rate", "samplerate", "frequency"} and v:
            match = re.search(r"([0-9]+(?:\.[0-9]+)?)", v)
            if match:
                sample_rate_hz = float(match.group(1))
                break
    if sample_rate_hz is None and len(df) > 1:
        diffs = np.diff(df[time_col].to_numpy(dtype=np.float64))
        pos_diffs = diffs[diffs > 1e-6]
        if len(pos_diffs) > 0:
            median_dt = float(np.median(pos_diffs))
            if median_dt > 0:
                sample_rate_hz = round(1.0 / median_dt, 2)

    allow_missing = (not require_all_channels) or cfg.allow_missing_channels
    mapped_channels = resolve_channels(
        columns,
        cfg,
        df=df,
        allow_missing=allow_missing,
    )

    effective_beacons = (
        sorted(set(float(b) for b in cfg.beacon_markers))
        if cfg.beacon_markers is not None
        else csv_beacons
    )

    return ParsedAimData(
        metadata=metadata,
        columns=columns,
        units=units,
        sample_rate_hz=sample_rate_hz,
        beacon_markers=effective_beacons,
        df=df,
        time_column=time_col,
        mapped_channels=mapped_channels,
    )


def parse_aim_xrk(
    xrk_path: str | Path,
    config: OverlayConfig | None = None,
    require_all_channels: bool = True,
) -> ParsedAimData:
    """Parse an AiM native .xrk / .xrz binary log using libxrk."""
    import libxrk

    cfg = config or OverlayConfig()
    path = Path(xrk_path)
    if not path.exists():
        raise FileNotFoundError(f"XRK file not found: {path}")

    log = libxrk.aim_xrk(str(path))
    metadata: dict[str, str] = {}
    for k, v in (log.metadata or {}).items():
        if v is None or v == "":
            continue
        if isinstance(v, (str, int, float)):
            metadata[str(k)] = str(v)

    units: dict[str, str] = {"Time": "s"}
    raw_channel_names = list(log.channels.keys())

    # Determine full time bounds (in ms) across all channels and laps
    t_min_ms = float("inf")
    t_max_ms = float("-inf")
    for ch_name, ch_table in log.channels.items():
        tc = ch_table.column("timecodes").to_numpy()
        if len(tc) > 0:
            t_min_ms = min(t_min_ms, float(tc[0]))
            t_max_ms = max(t_max_ms, float(tc[-1]))
        meta = libxrk.ChannelMetadata.from_field(ch_table.schema.field(ch_name))
        units[ch_name] = str(meta.units or "")

    laps_df = log.laps.to_pandas() if log.laps is not None else pd.DataFrame()
    xrk_beacons: list[float] = []
    if not laps_df.empty:
        t_min_ms = min(t_min_ms, float(laps_df["start_time"].min()))
        t_max_ms = max(t_max_ms, float(laps_df["end_time"].max()))
        for _, row in laps_df.iterrows():
            lap_num = int(row["num"])
            if lap_num >= 1:
                xrk_beacons.append(round(float(row["start_time"]) / 1000.0, 6))
        xrk_beacons = sorted(set(xrk_beacons))
        if xrk_beacons:
            metadata["Beacon Markers"] = ", ".join(f"{b:.3f}" for b in xrk_beacons)

    if not np.isfinite(t_min_ms) or not np.isfinite(t_max_ms):
        raise ValueError(f"No telemetry samples found in XRK file: {path}")

    # Build a uniform 60 Hz grid for inspection & resampling
    target_hz = 60.0
    t_sec = np.arange(t_min_ms / 1000.0, t_max_ms / 1000.0 + 1e-6, 1.0 / target_hz, dtype=np.float64)
    t_ms_grid = t_sec * 1000.0

    # Inspect-friendly summary DF or resampled channels DF
    # Resample only channels needed (or all numeric channels cleanly via np.interp)
    df_dict: dict[str, np.ndarray] = {"Time": t_sec}
    for ch_name in raw_channel_names:
        ch_table = log.channels[ch_name]
        tc = ch_table.column("timecodes").to_numpy().astype(np.float64)
        vals = ch_table.column(ch_name).to_numpy().astype(np.float64)
        if len(tc) == 0:
            df_dict[ch_name] = np.zeros_like(t_ms_grid)
            continue
        # Convert m/s GPS Speed to km/h if GPS Speed is selected in m/s
        if ch_name == "GPS Speed" and units.get(ch_name, "").strip().lower() == "m/s":
            vals = vals * 3.6
            units[ch_name] = "km/h"
        df_dict[ch_name] = np.interp(t_ms_grid, tc, vals)

    df = pd.DataFrame(df_dict)
    columns = ["Time", *raw_channel_names]

    allow_missing = (not require_all_channels) or cfg.allow_missing_channels or True
    mapped_channels = resolve_channels(
        columns,
        cfg,
        df=df,
        allow_missing=allow_missing,
    )

    effective_beacons = (
        sorted(set(float(b) for b in cfg.beacon_markers))
        if cfg.beacon_markers is not None
        else xrk_beacons
    )

    return ParsedAimData(
        metadata=metadata,
        columns=columns,
        units=units,
        sample_rate_hz=target_hz,
        beacon_markers=effective_beacons,
        df=df,
        time_column="Time",
        mapped_channels=mapped_channels,
    )


def parse_aim_file(
    file_path: str | Path,
    config: OverlayConfig | None = None,
    require_all_channels: bool = True,
) -> ParsedAimData:
    """Parse either RaceStudio 3 CSV or native AiM XRK/XRZ file."""
    path = Path(file_path)
    if path.suffix.lower() in {".xrk", ".xrz"}:
        return parse_aim_xrk(path, config=config, require_all_channels=require_all_channels)
    return parse_aim_csv(path, config=config, require_all_channels=require_all_channels)
