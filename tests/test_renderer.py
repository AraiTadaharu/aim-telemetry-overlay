"""Unit tests for RGBA HUD renderer and greenscreen compositing."""

from __future__ import annotations

import numpy as np

from aim_overlay.config import OverlayConfig
from aim_overlay.lap_timer import LapState, TelemetryFrame
from aim_overlay.renderer import TelemetryRenderer


def _make_frame(
    has_beacons: bool = True,
    is_hold: bool = False,
    is_new_best: bool = False,
    rpm: float = 6800.0,
    water_temp: float = 92.0,
    lat_acc: float | None = 0.95,
    lon_acc: float | None = -0.72,
) -> TelemetryFrame:
    return TelemetryFrame(
        frame_index=0,
        timestamp=104.2,
        speed=178.4,
        rpm=rpm,
        water_temp=water_temp,
        throttle=85.0,
        brake=12.0,
        gear="4",
        lat_acc=lat_acc,
        lon_acc=lon_acc,
        lap_state=LapState(
            has_beacons=has_beacons,
            lap_number=2,
            lap_label="LAP 2",
            current_lap_time=2.34,
            last_lap_time=61.45 if has_beacons else None,
            best_lap_time=61.45 if has_beacons else None,
            is_lap_hold=is_hold,
            is_new_best=is_new_best,
        ),
    )


def test_renderer_rgba_transparency_and_hold_state() -> None:
    cfg = OverlayConfig(width=1920, height=1080)
    renderer = TelemetryRenderer(cfg)

    img_normal = renderer.render_frame_image(_make_frame(is_hold=False))
    assert img_normal.mode == "RGBA"
    assert img_normal.size == (1920, 1080)

    arr = np.asarray(img_normal)
    # Top-right & center sky areas must remain completely transparent (alpha == 0)
    assert int(arr[10, 1910, 3]) == 0
    assert int(arr[540, 960, 3]) == 0
    # Bottom dock center should have semi-transparent/opaque HUD pixels
    assert int(arr[950, 960, 3]) > 150

    img_hold = renderer.render_frame_image(_make_frame(is_hold=True, is_new_best=True, rpm=7700.0, water_temp=104.0))
    assert img_hold.size == (1920, 1080)
    # Verify hold highlight changes pixels around lap card
    diff = np.abs(np.asarray(img_hold, dtype=np.int16) - np.asarray(img_normal, dtype=np.int16)).sum()
    assert diff > 0


def test_renderer_single_lap_and_greenscreen_bytes() -> None:
    cfg = OverlayConfig(width=1280, height=720)
    renderer = TelemetryRenderer(cfg)
    frame = _make_frame(has_beacons=False)

    rgba_bytes = renderer.render_frame_bytes(frame, greenscreen=False)
    assert len(rgba_bytes) == 1280 * 720 * 4

    rgb_green_bytes = renderer.render_frame_bytes(frame, greenscreen=True)
    assert len(rgb_green_bytes) == 1280 * 720 * 3
    arr = np.frombuffer(rgb_green_bytes, dtype=np.uint8).reshape((720, 1280, 3))
    # Transparent top-right corner must be exact #00FF00
    assert tuple(arr[5, 1270]) == (0, 255, 0)


def test_renderer_g_meter_toggle_and_missing_values() -> None:
    cfg_on = OverlayConfig(show_g_meter=True)
    cfg_off = OverlayConfig(show_g_meter=False)
    r_on = TelemetryRenderer(cfg_on)
    r_off = TelemetryRenderer(cfg_off)
    assert r_on.dock_w > r_off.dock_w

    img_active = r_on.render_frame_image(_make_frame(lat_acc=1.2, lon_acc=-0.8))
    img_none = r_on.render_frame_image(_make_frame(lat_acc=None, lon_acc=None))
    diff = np.abs(np.asarray(img_active, dtype=np.int16) - np.asarray(img_none, dtype=np.int16)).sum()
    assert diff > 0
