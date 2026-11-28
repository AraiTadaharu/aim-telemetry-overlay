"""Command-line interface for AiM telemetry overlay generator."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np
import pandas as pd
from PIL import Image

from aim_overlay.config import OverlayConfig, load_config
from aim_overlay.encoder import (
    FORMAT_EXTENSIONS,
    OutputFormat,
    encode_frames_to_video,
)
from aim_overlay.lap_timer import (
    LapTimeline,
    build_lap_timeline,
    format_lap_time,
    resample_telemetry,
    resolve_time_range,
)
from aim_overlay.parser import ParsedAimData, parse_aim_file
from aim_overlay.renderer import TelemetryRenderer, iter_rendered_frames


def _parse_resolution(res_str: str) -> tuple[int, int]:
    parts = res_str.lower().split("x")
    if len(parts) != 2:
        raise ValueError(f"Invalid resolution '{res_str}'. Expected WxH (e.g., 1920x1080).")
    w, h = int(parts[0]), int(parts[1])
    if w < 320 or h < 240:
        raise ValueError(f"Resolution too small: {w}x{h}. Minimum is 320x240.")
    return w, h


def _print_inspect_report(data: ParsedAimData, timeline: LapTimeline) -> None:
    df = data.df
    t_series = df[data.time_column]
    t_min = float(t_series.min())
    t_max = float(t_series.max())
    duration = max(0.0, t_max - t_min)

    print("=== AiM Telemetry Inspect ===")
    print(f"Rows           : {len(df)}")
    print(f"Time Range     : {t_min:.3f}s .. {t_max:.3f}s (Total: {duration:.2f}s / {format_lap_time(duration)})")
    print(f"Sample Rate    : {data.sample_rate_hz:.2f} Hz" if data.sample_rate_hz else "Sample Rate    : Unknown")
    print(f"Beacon Markers : {data.beacon_markers if data.beacon_markers else 'None (Single-lap fallback)'}")

    if data.metadata:
        print("\n--- Metadata ---")
        for k, v in data.metadata.items():
            print(f"  {k:<18}: {v}")

    print("\n--- Mapped Telemetry Channels ---")
    rev_map = {csv_col: key for key, csv_col in data.mapped_channels.items()}
    for key in ("speed", "rpm", "water_temp", "throttle", "brake", "gear", "lat_acc", "lon_acc"):
        mapped = data.mapped_channels.get(key)
        status = mapped if mapped else "<UNRECORDED / -->"
        print(f"  {key:<12} -> {status}")

    print("\n--- Columns & Statistics ---")
    print(f"{'Column':<24} {'Unit':<8} {'Min':>12} {'Max':>12}  {'Mapped As'}")
    print("-" * 74)
    for col in data.columns:
        unit = data.units.get(col, "")
        series = df[col]
        if pd.api.types.is_numeric_dtype(series):
            valid = series.dropna()
            min_s = f"{float(valid.min()):.2f}" if not valid.empty else "-"
            max_s = f"{float(valid.max()):.2f}" if not valid.empty else "-"
        else:
            unique_vals = [str(v).strip() for v in series.dropna().unique()[:6]]
            min_s = unique_vals[0] if unique_vals else "-"
            max_s = f"({series.nunique()} uniq)"
        mapped_as = rev_map.get(col, "")
        print(f"{col:<24} {unit:<8} {min_s:>12} {max_s:>12}  {mapped_as}")

    print("\n--- Detected Laps ---")
    print(f"{'Lap':<8} {'Start (s)':>10} {'End (s)':>10} {'Time':>10}  {'Status'}")
    print("-" * 60)
    for lap in timeline.laps:
        if not timeline.has_beacons:
            status = "Single-lap fallback (no beacons)"
        elif lap.lap_number == 0:
            status = "Outlap (excluded from best)"
        elif not lap.completed:
            status = "Incomplete / In-lap"
        elif lap.is_best:
            status = "BEST LAP"
        elif not lap.is_valid:
            status = f"Invalid (< {timeline.min_valid_lap_sec:.1f}s)"
        else:
            status = "Valid"
        print(
            f"{lap.label:<8} {lap.start_time:>10.3f} {lap.end_time:>10.3f} "
            f"{format_lap_time(lap.duration):>10}  {status}"
        )


def _apply_preview_background(img: Image.Image, mode: str) -> Image.Image:
    """Optionally composite transparent preview PNG onto checkerboard or dark road background."""
    if mode == "transparent":
        return img
    w, h = img.size
    if mode == "checkerboard":
        tile = 24
        yy, xx = np.mgrid[0:h, 0:w]
        checker = ((xx // tile) + (yy // tile)) % 2
        bg_arr = np.where(checker[:, :, None] == 0, 52, 74).astype(np.uint8)
        rgb = np.repeat(bg_arr, 3, axis=2)
        bg = Image.fromarray(rgb, mode="RGB").convert("RGBA")
    elif mode == "dark":
        bg = Image.new("RGBA", (w, h), (22, 26, 32, 255))
    else:
        bg_img = Image.open(mode).convert("RGBA").resize((w, h), Image.Resampling.LANCZOS)
        bg = bg_img
    return Image.alpha_composite(bg, img)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="aim-overlay",
        description="Generate transparent-background telemetry overlay videos from AiM CSV or XRK/XRZ files.",
    )
    parser.add_argument(
        "input_file",
        nargs="?",
        default=None,
        help="Path to input AiM CSV or XRK/XRZ file (omit when using --web).",
    )
    parser.add_argument(
        "-c",
        "--config",
        default=None,
        help="Path to JSON configuration file (optional).",
    )
    parser.add_argument(
        "-o",
        "--output",
        default=None,
        help="Output file path (video or preview PNG).",
    )
    parser.add_argument(
        "-f",
        "--format",
        choices=("prores", "webm", "greenscreen"),
        default="prores",
        help="Output video format profile (default: prores).",
    )
    parser.add_argument(
        "--hw",
        action="store_true",
        help="Use Apple VideoToolbox hardware encoder (enabled by default).",
    )
    parser.add_argument(
        "--sw",
        action="store_true",
        help="Force software encoder (prores_ks / libx264) instead of Apple VideoToolbox hardware encoder.",
    )
    parser.add_argument(
        "--fps",
        type=float,
        default=None,
        help="Output video framerate (e.g. 59.94, 29.97, 30, 60).",
    )
    parser.add_argument(
        "--resolution",
        default=None,
        help="Output resolution WxH (e.g. 1920x1080, 3840x2160).",
    )
    parser.add_argument(
        "--start",
        type=float,
        default=None,
        help="Clip start timestamp in seconds.",
    )
    parser.add_argument(
        "--end",
        type=float,
        default=None,
        help="Clip end timestamp in seconds.",
    )
    parser.add_argument(
        "--lap",
        type=int,
        default=None,
        help="Extract a specific lap number (0 for OUT, 1..N for laps).",
    )
    parser.add_argument(
        "--preview",
        type=float,
        default=None,
        metavar="SEC",
        help="Render a single PNG frame at timestamp SEC and exit.",
    )
    parser.add_argument(
        "--preview-bg",
        default="transparent",
        help="Preview background: 'transparent' (default), 'checkerboard', 'dark', or image path.",
    )
    parser.add_argument(
        "--inspect",
        action="store_true",
        help="Inspect telemetry columns, units, sample rate, and detected laps, then exit.",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=None,
        help="Number of parallel rendering worker processes.",
    )
    parser.add_argument(
        "--no-progress",
        action="store_true",
        help="Disable tqdm progress bar.",
    )
    parser.add_argument(
        "--web",
        action="store_true",
        help="Launch the interactive Web UI server.",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Web UI bind host (default: 127.0.0.1).",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8765,
        help="Web UI port (default: 8765).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.web:
        from aim_overlay.web import run_server

        run_server(host=args.host, port=args.port)
        return 0

    if not args.input_file:
        parser.error("input_file is required unless --web is specified.")

    try:
        config: OverlayConfig = load_config(args.config)
        updates: dict[str, object] = {}
        if args.fps is not None:
            updates["fps"] = args.fps
        if args.resolution is not None:
            w, h = _parse_resolution(args.resolution)
            updates["width"] = w
            updates["height"] = h
        if args.workers is not None:
            updates["workers"] = args.workers
        if updates:
            config = config.model_copy(update=updates)

        data = parse_aim_file(
            args.input_file,
            config=config,
            require_all_channels=not args.inspect,
        )
        t_series = data.df[data.time_column]
        log_start = float(t_series.min())
        log_end = float(t_series.max())

        timeline = build_lap_timeline(
            log_start=log_start,
            log_end=log_end,
            beacon_markers=data.beacon_markers,
            min_valid_lap_sec=config.min_valid_lap_sec,
        )

        if args.inspect:
            _print_inspect_report(data, timeline)
            return 0

        input_path = Path(args.input_file)

        if args.preview is not None:
            ts = max(log_start, min(log_end, float(args.preview)))
            frames = resample_telemetry(
                data=data,
                config=config,
                timeline=timeline,
                start_time=log_start,
                end_time=log_end,
                single_timestamp=ts,
            )
            renderer = TelemetryRenderer(config)
            img = renderer.render_frame_image(frames[0])
            img = _apply_preview_background(img, args.preview_bg)
            out_path = (
                Path(args.output)
                if args.output
                else input_path.with_name(f"{input_path.stem}_preview_{ts:.2f}s.png")
            )
            out_path.parent.mkdir(parents=True, exist_ok=True)
            img.save(out_path, format="PNG")
            print(f"Preview saved: {out_path} (t={ts:.3f}s, {frames[0].lap_state.lap_label}, hold={frames[0].lap_state.is_lap_hold})")
            return 0

        start_t, end_t = resolve_time_range(
            timeline=timeline,
            start_sec=args.start,
            end_sec=args.end,
            lap_number=args.lap,
        )

        frames = resample_telemetry(
            data=data,
            config=config,
            timeline=timeline,
            start_time=start_t,
            end_time=end_t,
        )

        out_format: OutputFormat = args.format
        ext = FORMAT_EXTENSIONS[out_format]
        if args.output:
            out_path = Path(args.output)
        else:
            suffix = f"_lap{args.lap}" if args.lap is not None else "_overlay"
            out_path = input_path.with_name(f"{input_path.stem}{suffix}{ext}")

        is_greenscreen = out_format == "greenscreen"
        frame_iter = iter_rendered_frames(
            frames=frames,
            config=config,
            greenscreen=is_greenscreen,
        )
        encode_frames_to_video(
            frame_bytes_iter=frame_iter,
            total_frames=len(frames),
            output_path=out_path,
            width=config.width,
            height=config.height,
            fps=config.fps,
            output_format=out_format,
            show_progress=not args.no_progress,
            use_hw=(not args.sw),
        )
        print(
            f"Generated {out_format} overlay: {out_path} "
            f"({len(frames)} frames, {config.width}x{config.height} @ {config.fps:g} fps, "
            f"range {start_t:.2f}s..{end_t:.2f}s)"
        )
        return 0
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
