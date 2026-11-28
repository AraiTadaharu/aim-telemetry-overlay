"""Unit tests for ffmpeg command generation across hardware and software profiles."""

from __future__ import annotations

from pathlib import Path

from aim_overlay.encoder import build_ffmpeg_command


def test_build_ffmpeg_command_hardware_defaults() -> None:
    prores_hw = build_ffmpeg_command(
        output_path=Path("out.mov"),
        width=1920,
        height=1080,
        fps=59.94,
        output_format="prores",
    )
    assert "prores_videotoolbox" in prores_hw
    assert "4444" in prores_hw
    assert "bgra" in prores_hw
    assert "60000/1001" in prores_hw

    green_hw = build_ffmpeg_command(
        output_path=Path("out.mp4"),
        width=1920,
        height=1080,
        fps=29.97,
        output_format="greenscreen",
    )
    assert "h264_videotoolbox" in green_hw
    assert "yuv420p" in green_hw
    assert "rgb24" in green_hw
    assert "30000/1001" in green_hw


def test_build_ffmpeg_command_software_profiles() -> None:
    prores_sw = build_ffmpeg_command(
        output_path=Path("out.mov"),
        width=1920,
        height=1080,
        fps=59.94,
        output_format="prores",
        use_hw=False,
    )
    assert "prores_ks" in prores_sw
    assert "yuva444p10le" in prores_sw

    webm_cmd = build_ffmpeg_command(
        output_path=Path("out.webm"),
        width=1920,
        height=1080,
        fps=30.0,
        output_format="webm",
    )
    assert "libvpx-vp9" in webm_cmd
    assert "yuva420p" in webm_cmd

    green_sw = build_ffmpeg_command(
        output_path=Path("out.mp4"),
        width=1920,
        height=1080,
        fps=29.97,
        output_format="greenscreen",
        use_hw=False,
    )
    assert "libx264" in green_sw
    assert "yuv420p" in green_sw
