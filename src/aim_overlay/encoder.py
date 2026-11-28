"""FFmpeg subprocess pipe encoder for transparent and chromakey overlay videos."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Callable, Iterable, Literal

from tqdm import tqdm

from aim_overlay.lap_timer import resolve_fps

OutputFormat = Literal["prores", "webm", "greenscreen"]

FORMAT_EXTENSIONS: dict[OutputFormat, str] = {
    "prores": ".mov",
    "webm": ".webm",
    "greenscreen": ".mp4",
}


def build_ffmpeg_command(
    output_path: Path,
    width: int,
    height: int,
    fps: float,
    output_format: OutputFormat,
    ffmpeg_bin: str = "ffmpeg",
    use_hw: bool = True,
) -> list[str]:
    """Construct ffmpeg command line accepting raw RGBA or RGB24 frames via stdin pipe."""
    _, fps_str = resolve_fps(fps)
    pixel_fmt_in = "rgb24" if output_format == "greenscreen" else "rgba"

    base_cmd = [
        ffmpeg_bin,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "rawvideo",
        "-pixel_format",
        pixel_fmt_in,
        "-video_size",
        f"{width}x{height}",
        "-framerate",
        fps_str,
        "-i",
        "pipe:0",
        "-an",
    ]

    if output_format == "prores":
        if use_hw:
            codec_args = [
                "-c:v",
                "prores_videotoolbox",
                "-profile:v",
                "4444",
                "-pix_fmt",
                "bgra",
                "-alpha_bits",
                "16",
            ]
        else:
            codec_args = [
                "-c:v",
                "prores_ks",
                "-profile:v",
                "4444",
                "-pix_fmt",
                "yuva444p10le",
                "-vendor",
                "apl0",
            ]
    elif output_format == "webm":
        codec_args = [
            "-c:v",
            "libvpx-vp9",
            "-pix_fmt",
            "yuva420p",
            "-b:v",
            "0",
            "-crf",
            "30",
            "-auto-alt-ref",
            "0",
        ]
    elif output_format == "greenscreen":
        if use_hw:
            codec_args = [
                "-c:v",
                "h264_videotoolbox",
                "-pix_fmt",
                "yuv420p",
                "-q:v",
                "65",
            ]
        else:
            codec_args = [
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-crf",
                "18",
                "-preset",
                "medium",
            ]
    else:
        raise ValueError(f"Unsupported output format: {output_format}")

    return [*base_cmd, *codec_args, str(output_path)]


def encode_frames_to_video(
    frame_bytes_iter: Iterable[bytes | memoryview],
    total_frames: int,
    output_path: str | Path,
    width: int,
    height: int,
    fps: float,
    output_format: OutputFormat = "prores",
    show_progress: bool = True,
    use_hw: bool = True,
    progress_callback: Callable[[int, int], None] | None = None,
) -> Path:
    """Stream raw RGBA/RGB24 frames directly into ffmpeg stdin pipe."""
    ffmpeg_bin = shutil.which("ffmpeg")
    if ffmpeg_bin is None:
        raise RuntimeError(
            "ffmpeg executable was not found in PATH. Install it with: brew install ffmpeg"
        )

    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    cmd = build_ffmpeg_command(
        output_path=out,
        width=width,
        height=height,
        fps=fps,
        output_format=output_format,
        ffmpeg_bin=ffmpeg_bin,
        use_hw=use_hw,
    )

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    broken_pipe_exc: BaseException | None = None
    try:
        assert proc.stdin is not None
        iterator = (
            tqdm(frame_bytes_iter, total=total_frames, desc=f"Encoding ({output_format})", unit="frame")
            if show_progress
            else frame_bytes_iter
        )
        for idx, chunk in enumerate(iterator, start=1):
            proc.stdin.write(chunk)
            if progress_callback is not None:
                progress_callback(idx, total_frames)
        proc.stdin.close()
    except BrokenPipeError as exc:
        broken_pipe_exc = exc
    finally:
        if proc.stdin is not None and not proc.stdin.closed:
            try:
                proc.stdin.close()
            except OSError:
                pass

    stderr_bytes = proc.stderr.read() if proc.stderr is not None else b""
    return_code = proc.wait()
    if return_code != 0 or broken_pipe_exc is not None:
        stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()
        raise RuntimeError(
            f"ffmpeg failed (exit={return_code}): {stderr_text or broken_pipe_exc}"
        )

    return out
