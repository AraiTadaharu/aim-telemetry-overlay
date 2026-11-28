"""FastAPI WebUI backend for interactive inspection, preview, and overlay video export."""

from __future__ import annotations

import argparse
import io
import math
import shutil
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import pandas as pd
import uvicorn
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, Response
from pydantic import BaseModel

from aim_overlay.cli import _apply_preview_background
from aim_overlay.config import ALL_CHANNELS, OverlayConfig
from aim_overlay.encoder import (
    FORMAT_EXTENSIONS,
    OutputFormat,
    encode_frames_to_video,
)
from aim_overlay.lap_timer import (
    build_lap_timeline,
    format_lap_time,
    resample_telemetry,
    resolve_time_range,
)
from aim_overlay.parser import ParsedAimData, _has_signal, parse_aim_file, resolve_channels
from aim_overlay.renderer import TelemetryRenderer, iter_rendered_frames

STATIC_DIR = Path(__file__).parent / "static"
UPLOAD_DIR = Path.cwd() / ".aim_overlay_uploads"


class InspectRequest(BaseModel):
    file_path: str
    config: dict[str, Any] = {}


class PreviewRequest(BaseModel):
    file_path: str
    timestamp: float = 0.0
    preview_bg: str = "dark"
    config: dict[str, Any] = {}


class RenderRequest(BaseModel):
    file_path: str
    output_path: str | None = None
    format: OutputFormat = "prores"
    use_hw: bool = True
    start_sec: float | None = None
    end_sec: float | None = None
    lap_number: int | None = None
    config: dict[str, Any] = {}


@dataclass
class RenderJob:
    job_id: str
    status: Literal["queued", "running", "completed", "failed"] = "queued"
    completed_frames: int = 0
    total_frames: int = 0
    fps: float = 0.0
    eta_sec: float | None = None
    output_path: str = ""
    error: str | None = None
    started_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        pct = (
            round((self.completed_frames / self.total_frames) * 100.0, 1)
            if self.total_frames > 0
            else 0.0
        )
        return {
            "job_id": self.job_id,
            "status": self.status,
            "completed_frames": self.completed_frames,
            "total_frames": self.total_frames,
            "percent": pct,
            "fps": round(self.fps, 1),
            "eta_sec": round(self.eta_sec, 1) if self.eta_sec is not None else None,
            "output_path": self.output_path,
            "error": self.error,
        }


class _DataCache:
    """Thread-safe cache for parsed CSV/XRK files to keep preview scrubbing instant."""

    def __init__(self, max_entries: int = 4) -> None:
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, float, int], ParsedAimData] = {}
        self._order: list[tuple[str, float, int]] = []
        self._max_entries = max_entries

    def get_parsed(
        self,
        file_path: str,
        config: OverlayConfig,
        drop_stale_channels: bool = False,
    ) -> ParsedAimData:
        p = Path(file_path).expanduser().resolve()
        if not p.exists():
            raise FileNotFoundError(f"Input file not found: {p}")
        st = p.stat()
        key = (str(p), st.st_mtime, st.st_size)
        with self._lock:
            cached = self._entries.get(key)
        if cached is None:
            parsed = parse_aim_file(p, config=OverlayConfig(allow_missing_channels=True), require_all_channels=False)
            with self._lock:
                self._entries[key] = parsed
                self._order.append(key)
                while len(self._order) > self._max_entries:
                    old_key = self._order.pop(0)
                    self._entries.pop(old_key, None)
            cached = parsed

        effective_cfg = config
        if drop_stale_channels:
            col_by_lower = {c.strip().lower(): c for c in cached.columns}
            ch_dict = config.channels.as_dict()
            cleaned_ch = {}
            for k, v in ch_dict.items():
                if v is not None:
                    matched_col = col_by_lower.get(v.strip().lower())
                    if matched_col is not None and _has_signal(cached.df, matched_col):
                        cleaned_ch[k] = matched_col
                        continue
                cleaned_ch[k] = None
            effective_cfg = config.model_copy(
                update={"channels": config.channels.model_validate(cleaned_ch)}
            )

        # Re-resolve channels & beacons dynamically for current config without re-parsing file
        allow_missing = effective_cfg.allow_missing_channels or (p.suffix.lower() in {".xrk", ".xrz"}) or True
        mapped = resolve_channels(cached.columns, effective_cfg, df=cached.df, allow_missing=allow_missing)
        beacons = (
            sorted(set(float(b) for b in effective_cfg.beacon_markers))
            if effective_cfg.beacon_markers is not None
            else cached.beacon_markers
        )
        return ParsedAimData(
            metadata=cached.metadata,
            columns=cached.columns,
            units=cached.units,
            sample_rate_hz=cached.sample_rate_hz,
            beacon_markers=beacons,
            df=cached.df,
            time_column=cached.time_column,
            mapped_channels=mapped,
        )


_CACHE = _DataCache()
_JOBS: dict[str, RenderJob] = {}
_JOBS_LOCK = threading.Lock()


def _parse_config_payload(raw_cfg: dict[str, Any]) -> OverlayConfig:
    cleaned = dict(raw_cfg)
    cleaned.setdefault("allow_missing_channels", True)
    return OverlayConfig.model_validate(cleaned)


def create_app() -> FastAPI:
    app = FastAPI(title="AiM Telemetry Overlay Studio", version="0.2.0")

    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        html_path = STATIC_DIR / "index.html"
        return HTMLResponse(content=html_path.read_text(encoding="utf-8"))

    @app.get("/api/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/api/upload")
    async def upload_file(file: UploadFile = File(...)) -> dict[str, str]:
        if not file.filename:
            raise HTTPException(status_code=400, detail="No filename provided.")
        suffix = Path(file.filename).suffix.lower()
        if suffix not in {".csv", ".xrk", ".xrz"}:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported file extension '{suffix}'. Expected .csv, .xrk, or .xrz.",
            )
        UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        safe_name = Path(file.filename).name
        dest = (UPLOAD_DIR / safe_name).resolve()
        with dest.open("wb") as out:
            shutil.copyfileobj(file.file, out)
        return {"file_path": str(dest), "filename": safe_name}

    @app.post("/api/inspect")
    def inspect_telemetry(req: InspectRequest) -> dict[str, Any]:
        try:
            cfg = _parse_config_payload(req.config)
            data = _CACHE.get_parsed(req.file_path, cfg, drop_stale_channels=True)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        t_series = data.df[data.time_column]
        t_min = float(t_series.min())
        t_max = float(t_series.max())
        timeline = build_lap_timeline(
            log_start=t_min,
            log_end=t_max,
            beacon_markers=data.beacon_markers,
            min_valid_lap_sec=cfg.min_valid_lap_sec,
        )

        col_stats: list[dict[str, Any]] = []
        for col in data.columns:
            if col == data.time_column:
                continue
            s = data.df[col]
            is_num = bool(pd.api.types.is_numeric_dtype(s))
            if is_num:
                valid = s.dropna()
                raw_min = float(valid.min()) if not valid.empty else None
                raw_max = float(valid.max()) if not valid.empty else None
                c_min = round(raw_min, 3) if (raw_min is not None and math.isfinite(raw_min)) else None
                c_max = round(raw_max, 3) if (raw_max is not None and math.isfinite(raw_max)) else None
            else:
                c_min = None
                c_max = None
            col_stats.append(
                {
                    "name": col,
                    "unit": data.units.get(col, ""),
                    "min": c_min,
                    "max": c_max,
                }
            )

        laps_out = [
            {
                "lap_number": lap.lap_number,
                "label": lap.label,
                "start_time": round(lap.start_time, 3),
                "end_time": round(lap.end_time, 3),
                "duration": round(lap.duration, 3),
                "formatted_time": format_lap_time(lap.duration),
                "completed": lap.completed,
                "is_valid": lap.is_valid,
                "is_best": lap.is_best,
            }
            for lap in timeline.laps
        ]

        full_mapping = {key: data.mapped_channels.get(key) for key in ALL_CHANNELS}

        return {
            "file_path": str(Path(req.file_path).expanduser().resolve()),
            "rows": len(data.df),
            "time_min": round(t_min, 3),
            "time_max": round(t_max, 3),
            "duration": round(max(0.0, t_max - t_min), 3),
            "sample_rate_hz": data.sample_rate_hz,
            "has_beacons": timeline.has_beacons,
            "beacon_markers": data.beacon_markers,
            "metadata": data.metadata,
            "columns": col_stats,
            "mapped_channels": full_mapping,
            "laps": laps_out,
        }

    @app.post("/api/preview")
    def render_preview(req: PreviewRequest) -> Response:
        try:
            cfg = _parse_config_payload(req.config)
            data = _CACHE.get_parsed(req.file_path, cfg)
            t_series = data.df[data.time_column]
            log_start = float(t_series.min())
            log_end = float(t_series.max())
            timeline = build_lap_timeline(
                log_start=log_start,
                log_end=log_end,
                beacon_markers=data.beacon_markers,
                min_valid_lap_sec=cfg.min_valid_lap_sec,
            )
            ts = max(log_start, min(log_end, float(req.timestamp)))
            frames = resample_telemetry(
                data=data,
                config=cfg,
                timeline=timeline,
                start_time=log_start,
                end_time=log_end,
                single_timestamp=ts,
            )
            renderer = TelemetryRenderer(cfg)
            img = renderer.render_frame_image(frames[0])
            img = _apply_preview_background(img, req.preview_bg)
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            return Response(content=buf.getvalue(), media_type="image/png")
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/render")
    def start_render_job(req: RenderRequest) -> dict[str, Any]:
        try:
            cfg = _parse_config_payload(req.config)
            data = _CACHE.get_parsed(req.file_path, cfg)
            t_series = data.df[data.time_column]
            log_start = float(t_series.min())
            log_end = float(t_series.max())
            timeline = build_lap_timeline(
                log_start=log_start,
                log_end=log_end,
                beacon_markers=data.beacon_markers,
                min_valid_lap_sec=cfg.min_valid_lap_sec,
            )
            start_t, end_t = resolve_time_range(
                timeline=timeline,
                start_sec=req.start_sec,
                end_sec=req.end_sec,
                lap_number=req.lap_number,
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        in_path = Path(req.file_path).expanduser().resolve()
        ext = FORMAT_EXTENSIONS[req.format]
        if req.output_path and req.output_path.strip():
            out_path = Path(req.output_path.strip()).expanduser().resolve()
        else:
            suffix = f"_lap{req.lap_number}" if req.lap_number is not None else "_overlay"
            out_path = in_path.with_name(f"{in_path.stem}{suffix}{ext}")

        job_id = uuid.uuid4().hex[:10]
        job = RenderJob(job_id=job_id, status="queued", output_path=str(out_path))
        with _JOBS_LOCK:
            _JOBS[job_id] = job

        def _worker() -> None:
            t0 = time.time()
            try:
                job.status = "running"
                job.started_at = t0
                frames = resample_telemetry(
                    data=data,
                    config=cfg,
                    timeline=timeline,
                    start_time=start_t,
                    end_time=end_t,
                )
                job.total_frames = len(frames)

                def _on_progress(done: int, total: int) -> None:
                    job.completed_frames = done
                    elapsed = max(1e-3, time.time() - t0)
                    job.fps = done / elapsed
                    if done > 0 and job.fps > 0:
                        job.eta_sec = max(0.0, (total - done) / job.fps)

                frame_iter = iter_rendered_frames(
                    frames=frames,
                    config=cfg,
                    greenscreen=(req.format == "greenscreen"),
                )
                encode_frames_to_video(
                    frame_bytes_iter=frame_iter,
                    total_frames=len(frames),
                    output_path=out_path,
                    width=cfg.width,
                    height=cfg.height,
                    fps=cfg.fps,
                    output_format=req.format,
                    show_progress=False,
                    use_hw=req.use_hw,
                    progress_callback=_on_progress,
                )
                job.completed_frames = job.total_frames
                job.eta_sec = 0.0
                job.status = "completed"
            except Exception as exc:
                job.status = "failed"
                job.error = str(exc)

        thread = threading.Thread(target=_worker, daemon=True)
        thread.start()
        return job.to_dict()

    @app.get("/api/jobs/{job_id}")
    def get_job_status(job_id: str) -> dict[str, Any]:
        with _JOBS_LOCK:
            job = _JOBS.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Job not found.")
        return job.to_dict()

    @app.get("/api/download/{job_id}")
    def download_output(job_id: str) -> FileResponse:
        with _JOBS_LOCK:
            job = _JOBS.get(job_id)
        if job is None or job.status != "completed":
            raise HTTPException(status_code=404, detail="Completed output not available.")
        p = Path(job.output_path)
        if not p.exists():
            raise HTTPException(status_code=404, detail="Output file missing on disk.")
        return FileResponse(p, filename=p.name)

    return app


app = create_app()


def run_server(host: str = "127.0.0.1", port: int = 8765) -> None:
    print(f"Starting AiM Telemetry Overlay WebUI at http://{host}:{port}")
    uvicorn.run(app, host=host, port=port, log_level="info")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run AiM Telemetry Overlay WebUI server.")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1).")
    parser.add_argument("--port", type=int, default=8765, help="Bind port (default: 8765).")
    args = parser.parse_args(argv)
    run_server(host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
