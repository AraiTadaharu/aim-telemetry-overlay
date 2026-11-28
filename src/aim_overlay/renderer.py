"""High-performance RGBA HUD renderer with region-cropped static caching and parallel execution."""

from __future__ import annotations

import concurrent.futures
import math
import multiprocessing
import os
from pathlib import Path
from typing import Iterable, Iterator

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from aim_overlay.config import OverlayConfig
from aim_overlay.lap_timer import TelemetryFrame, format_lap_time

# Color palette (RGBA)
BG_PANEL = (15, 15, 20, 195)
BG_TRACK = (32, 34, 44, 210)
BORDER_SUBTLE = (255, 255, 255, 42)
BORDER_HOLD_NORMAL = (255, 214, 10, 235)
BORDER_HOLD_BEST = (191, 90, 242, 245)

TEXT_PRIMARY = (245, 247, 250, 255)
TEXT_MUTED = (160, 168, 182, 230)
TEXT_DIM = (110, 118, 134, 190)
COLOR_THROTTLE = (0, 230, 118, 255)
COLOR_BRAKE = (255, 59, 48, 255)
COLOR_RPM_NORMAL = (56, 189, 248, 255)
COLOR_RPM_HIGH = (255, 184, 0, 255)
COLOR_RPM_REDLINE = (255, 45, 85, 255)
COLOR_RPM_DIM = (58, 62, 76, 170)
COLOR_WATER_OK = (56, 189, 248, 255)
COLOR_WATER_WARN = (255, 214, 10, 255)
COLOR_WATER_CRIT = (255, 59, 48, 255)
COLOR_BEST = (191, 90, 242, 255)
COLOR_HOLD_BADGE_BEST = (191, 90, 242, 235)
COLOR_HOLD_BADGE_NORM = (255, 214, 10, 235)
COLOR_GEAR_BG = (30, 34, 46, 235)
COLOR_GEAR_REDLINE_BG = (140, 20, 40, 235)

_MAC_MONO_FONT_CANDIDATES: tuple[str, ...] = (
    "/System/Library/Fonts/SFNSMono.ttf",
    "/System/Library/Fonts/Menlo.ttc",
    "/System/Library/Fonts/Supplemental/PTMono.ttc",
    "/System/Library/Fonts/Courier.ttc",
)

_MAC_UI_FONT_CANDIDATES: tuple[str, ...] = (
    "/System/Library/Fonts/Supplemental/DIN Alternate Bold.ttf",
    "/System/Library/Fonts/HelveticaNeue.ttc",
    "/System/Library/Fonts/SFNS.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
)

_WORKER_RENDERER: TelemetryRenderer | None = None


def _resolve_font_path(custom_path: str | None, candidates: tuple[str, ...]) -> str | None:
    if custom_path is not None:
        p = Path(custom_path)
        if not p.exists():
            raise FileNotFoundError(f"Custom font file not found: {p}")
        return str(p)
    for cand in candidates:
        if Path(cand).exists():
            return cand
    return None


def _load_font(path: str | None, size: int, index: int = 0) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    if path is None:
        return ImageFont.load_default()
    try:
        return ImageFont.truetype(path, size=size, index=index)
    except OSError:
        return ImageFont.truetype(path, size=size)


def _compute_arc_segments(
    cx: float,
    cy: float,
    r_inner: float,
    r_outer: float,
    start_deg: float,
    sweep_deg: float,
    num_segments: int,
    gap_deg: float = 1.4,
) -> list[list[tuple[float, float]]]:
    """Precompute polygon vertices for segmented circular tachometer arc."""
    step = sweep_deg / num_segments
    segments: list[list[tuple[float, float]]] = []
    for i in range(num_segments):
        a0 = math.radians(start_deg + i * step + gap_deg * 0.5)
        a1 = math.radians(start_deg + (i + 1) * step - gap_deg * 0.5)
        poly = [
            (cx + r_inner * math.cos(a0), cy + r_inner * math.sin(a0)),
            (cx + r_outer * math.cos(a0), cy + r_outer * math.sin(a0)),
            (cx + r_outer * math.cos(a1), cy + r_outer * math.sin(a1)),
            (cx + r_inner * math.cos(a1), cy + r_inner * math.sin(a1)),
        ]
        segments.append(poly)
    return segments


class TelemetryRenderer:
    """Renders RGBA telemetry frames using region-cropped cached static layers."""

    def __init__(self, config: OverlayConfig) -> None:
        self.config = config
        self.width = config.width
        self.height = config.height
        self.scale = min(self.width / 1920.0, self.height / 1080.0)

        mono_path = _resolve_font_path(config.font_path, _MAC_MONO_FONT_CANDIDATES)
        ui_path = _resolve_font_path(config.font_path, _MAC_UI_FONT_CANDIDATES)

        s = self.scale
        self.font_label = _load_font(ui_path, max(10, int(round(15 * s))))
        self.font_label_sm = _load_font(ui_path, max(9, int(round(13 * s))))
        self.font_badge = _load_font(ui_path, max(10, int(round(16 * s))))
        self.font_lap_header = _load_font(ui_path, max(12, int(round(20 * s))))
        self.font_lap_main = _load_font(mono_path, max(18, int(round(44 * s))))
        self.font_lap_sub = _load_font(mono_path, max(12, int(round(20 * s))))
        self.font_speed = _load_font(mono_path, max(24, int(round(72 * s))))
        self.font_gear = _load_font(mono_path, max(24, int(round(58 * s))))
        self.font_rpm = _load_font(mono_path, max(12, int(round(24 * s))))
        self.font_bar_val = _load_font(mono_path, max(11, int(round(19 * s))))
        self.font_water = _load_font(mono_path, max(14, int(round(30 * s))))

        self._digit_advances: dict[int, float] = {}
        self._punct_advances: dict[int, float] = {}
        for fnt in (
            self.font_lap_main,
            self.font_lap_sub,
            self.font_speed,
            self.font_rpm,
            self.font_bar_val,
            self.font_water,
        ):
            self._register_fixed_advance(fnt)

        # Bottom Dock bounding box (global pixels)
        self.show_g_meter = config.show_g_meter
        base_dock_w = 1180 if self.show_g_meter else 980
        self.dock_w = int(round(base_dock_w * s))
        self.dock_h = int(round(204 * s))
        self.dock_x0 = (self.width - self.dock_w) // 2
        self.dock_y0 = self.height - self.dock_h - int(round(34 * s))

        # Local coordinates inside dock crop
        self.bar_w = int(round(38 * s))
        self.bar_h = int(round(118 * s))
        self.bar_y0 = int(round(44 * s))
        self.brake_x0 = int(round(48 * s))
        self.throttle_x0 = self.dock_w - int(round(48 * s)) - self.bar_w

        self.tach_cx = int(round(258 * s))
        self.tach_cy = int(round(112 * s))
        self.tach_r_inner = 56.0 * s
        self.tach_r_outer = 80.0 * s
        self.tach_start_deg = 140.0
        self.tach_sweep_deg = 260.0
        self.tach_num_segments = 44
        self.tach_segments = _compute_arc_segments(
            self.tach_cx,
            self.tach_cy,
            self.tach_r_inner,
            self.tach_r_outer,
            self.tach_start_deg,
            self.tach_sweep_deg,
            self.tach_num_segments,
            gap_deg=1.5,
        )

        self.speed_cx = int(round(488 * s))
        self.speed_y = int(round(50 * s))
        self.gear_box_w = int(round(96 * s))
        self.gear_box_h = int(round(108 * s))
        self.gear_box_x0 = int(round(612 * s))
        self.gear_box_y0 = int(round(48 * s))

        self.water_cx = int(round(792 * s))
        self.water_y0 = int(round(48 * s))

        self.g_cx = int(round(958 * s))
        self.g_cy = int(round(98 * s))
        self.g_radius = 46.0 * s

        # Lap HUD bounding box (global pixels)
        self.lap_w = int(round(360 * s))
        self.lap_h_multi = int(round(170 * s))
        self.lap_h_single = int(round(118 * s))
        margin_x = int(round(42 * s))
        margin_y = int(round(36 * s))
        if config.lap_hud_position == "top-right":
            self.lap_x0 = self.width - self.lap_w - margin_x
        else:
            self.lap_x0 = margin_x
        self.lap_y0 = margin_y

        # Small pad around boxes so border strokes never clip
        self._pad = max(4, int(round(6 * s)))
        self._dock_static = self._build_dock_static()
        self._lap_static_multi = self._build_lap_static(has_beacons=True)
        self._lap_static_single = self._build_lap_static(has_beacons=False)

        # Reusable full-frame buffer for ultra-fast region compositing
        self._rgba_canvas = np.zeros((self.height, self.width, 4), dtype=np.uint8)
        self._green_canvas = np.zeros((self.height, self.width, 3), dtype=np.uint8)
        self._green_canvas[:, :, 1] = 255

    def _register_fixed_advance(self, font: ImageFont.ImageFont) -> None:
        key = id(font)
        max_w = 0.0
        for ch in "0123456789-":
            bbox = font.getbbox(ch)
            max_w = max(max_w, float(bbox[2] - bbox[0]))
        self._digit_advances[key] = max(max_w * 1.08, 6.0)
        punct_w = 0.0
        for ch in ".:":
            bbox = font.getbbox(ch)
            punct_w = max(punct_w, float(bbox[2] - bbox[0]))
        self._punct_advances[key] = max(punct_w * 1.15, max_w * 0.45)

    def _measure_fixed_text(self, text: str, font: ImageFont.ImageFont) -> float:
        key = id(font)
        d_adv = self._digit_advances.get(key)
        p_adv = self._punct_advances.get(key)
        if d_adv is None or p_adv is None:
            bbox = font.getbbox(text)
            return float(bbox[2] - bbox[0])
        total = 0.0
        for ch in text:
            if ch in ".:":
                total += p_adv
            elif ch == " ":
                total += d_adv * 0.5
            else:
                total += d_adv
        return total

    def _draw_fixed_text(
        self,
        draw: ImageDraw.ImageDraw,
        text: str,
        x: float,
        y: float,
        font: ImageFont.ImageFont,
        fill: tuple[int, int, int, int],
        align: str = "left",
    ) -> None:
        """Draw numeric text with fixed per-character advance to eliminate digit jitter."""
        key = id(font)
        d_adv = self._digit_advances.get(key)
        p_adv = self._punct_advances.get(key)
        if d_adv is None or p_adv is None:
            draw.text((x, y), text, font=font, fill=fill)
            return

        total_w = self._measure_fixed_text(text, font)
        if align == "center":
            cursor = x - total_w * 0.5
        elif align == "right":
            cursor = x - total_w
        else:
            cursor = x

        for ch in text:
            slot_w = p_adv if ch in ".: " else d_adv
            if ch == " ":
                cursor += d_adv * 0.5
                continue
            bbox = font.getbbox(ch)
            glyph_w = float(bbox[2] - bbox[0])
            gx = cursor + (slot_w - glyph_w) * 0.5 - bbox[0]
            draw.text((gx, y), ch, font=font, fill=fill)
            cursor += slot_w

    def _build_dock_static(self) -> Image.Image:
        """Pre-render static Bottom Dock crop at 2x supersampling."""
        ss = 2
        pad = self._pad
        cw = self.dock_w + pad * 2
        ch = self.dock_h + pad * 2
        canvas = Image.new("RGBA", (cw * ss, ch * ss), (0, 0, 0, 0))
        draw = ImageDraw.Draw(canvas)
        s = self.scale * ss

        ox, oy = pad * ss, pad * ss
        dw, dh = self.dock_w * ss, self.dock_h * ss
        draw.rounded_rectangle(
            [ox, oy, ox + dw, oy + dh],
            radius=int(round(20 * s)),
            fill=BG_PANEL,
            outline=BORDER_SUBTLE,
            width=max(1, int(round(2 * s))),
        )

        div_positions = (132, 382, 732, 852, 1064) if self.show_g_meter else (132, 382, 732, 850)
        for div_local_x in div_positions:
            div_x = ox + int(round(div_local_x * s))
            draw.line(
                [(div_x, oy + int(22 * s)), (div_x, oy + dh - int(22 * s))],
                fill=(255, 255, 255, 24),
                width=max(1, int(round(1.5 * s))),
            )

        if self.show_g_meter:
            gcx = ox + self.g_cx * ss
            gcy = oy + self.g_cy * ss
            gr = self.g_radius * ss
            draw.ellipse(
                [gcx - gr, gcy - gr, gcx + gr, gcy + gr],
                fill=BG_TRACK,
                outline=(255, 255, 255, 55),
                width=max(1, int(round(1.5 * s))),
            )
            for ring_frac in (0.333, 0.667):
                rr = gr * ring_frac
                draw.ellipse(
                    [gcx - rr, gcy - rr, gcx + rr, gcy + rr],
                    outline=(255, 255, 255, 28),
                    width=max(1, int(round(1.0 * s))),
                )
            draw.line([(gcx - gr, gcy), (gcx + gr, gcy)], fill=(255, 255, 255, 32), width=max(1, int(round(1.0 * s))))
            draw.line([(gcx, gcy - gr), (gcx, gcy + gr)], fill=(255, 255, 255, 32), width=max(1, int(round(1.0 * s))))

        for bx_local in (self.brake_x0, self.throttle_x0):
            bx0 = ox + bx_local * ss
            by0 = oy + self.bar_y0 * ss
            bw = self.bar_w * ss
            bh = self.bar_h * ss
            draw.rounded_rectangle(
                [bx0, by0, bx0 + bw, by0 + bh],
                radius=int(round(7 * s)),
                fill=BG_TRACK,
                outline=(255, 255, 255, 35),
                width=max(1, int(round(1.5 * s))),
            )
            for frac in (0.25, 0.5, 0.75):
                ty = int(round(by0 + bh * frac))
                draw.line(
                    [(bx0 + int(4 * s), ty), (bx0 + bw - int(4 * s), ty)],
                    fill=(255, 255, 255, 28),
                    width=max(1, int(round(1 * s))),
                )

        tcx = ox + self.tach_cx * ss
        tcy = oy + self.tach_cy * ss
        r_out_ring = (self.tach_r_outer + 6.0 * self.scale) * ss
        start_a = math.radians(self.tach_start_deg)
        end_a = math.radians(self.tach_start_deg + self.tach_sweep_deg)
        pts_outer = [
            (
                tcx + r_out_ring * math.cos(start_a + (end_a - start_a) * k / 64),
                tcy + r_out_ring * math.sin(start_a + (end_a - start_a) * k / 64),
            )
            for k in range(65)
        ]
        draw.line(pts_outer, fill=(255, 255, 255, 35), width=max(1, int(round(2 * s))))

        red_ratio = self.config.rpm_redline / max(1, self.config.rpm_max)
        for idx, poly in enumerate(self.tach_segments):
            ss_poly = [(ox + px * ss, oy + py * ss) for (px, py) in poly]
            frac = (idx + 0.5) / self.tach_num_segments
            seg_fill = (120, 28, 42, 160) if frac >= red_ratio else COLOR_RPM_DIM
            draw.polygon(ss_poly, fill=seg_fill)

        gx0 = ox + self.gear_box_x0 * ss
        gy0 = oy + self.gear_box_y0 * ss
        gw, gh = self.gear_box_w * ss, self.gear_box_h * ss
        draw.rounded_rectangle(
            [gx0, gy0, gx0 + gw, gy0 + gh],
            radius=int(round(14 * s)),
            fill=COLOR_GEAR_BG,
            outline=(255, 255, 255, 48),
            width=max(1, int(round(2 * s))),
        )

        base = canvas.resize((cw, ch), Image.Resampling.LANCZOS)
        d1 = ImageDraw.Draw(base)
        sc = self.scale
        d1.text(
            (pad + self.brake_x0 + self.bar_w * 0.5, pad + int(round(18 * sc))),
            "BRK",
            font=self.font_label,
            fill=TEXT_MUTED,
            anchor="mt",
        )
        d1.text(
            (pad + self.throttle_x0 + self.bar_w * 0.5, pad + int(round(18 * sc))),
            "THR",
            font=self.font_label,
            fill=TEXT_MUTED,
            anchor="mt",
        )
        d1.text(
            (pad + self.tach_cx, pad + self.tach_cy + int(round(36 * sc))),
            "RPM",
            font=self.font_label_sm,
            fill=TEXT_MUTED,
            anchor="mt",
        )
        d1.text(
            (pad + self.speed_cx, pad + int(round(142 * sc))),
            "KM/H",
            font=self.font_label,
            fill=TEXT_MUTED,
            anchor="mt",
        )
        d1.text(
            (pad + self.gear_box_x0 + self.gear_box_w * 0.5, pad + int(round(18 * sc))),
            "GEAR",
            font=self.font_label,
            fill=TEXT_MUTED,
            anchor="mt",
        )
        d1.text(
            (pad + self.water_cx, pad + int(round(18 * sc))),
            "WATER",
            font=self.font_label,
            fill=TEXT_MUTED,
            anchor="mt",
        )
        if self.show_g_meter:
            d1.text(
                (pad + self.g_cx, pad + int(round(18 * sc))),
                f"G ({self.config.g_max:.1f}G)",
                font=self.font_label,
                fill=TEXT_MUTED,
                anchor="mt",
            )
        return base

    def _build_lap_static(self, has_beacons: bool) -> Image.Image:
        """Pre-render static Lap HUD crop at 2x supersampling."""
        ss = 2
        pad = self._pad
        lh = self.lap_h_multi if has_beacons else self.lap_h_single
        cw = self.lap_w + pad * 2
        ch = lh + pad * 2
        canvas = Image.new("RGBA", (cw * ss, ch * ss), (0, 0, 0, 0))
        draw = ImageDraw.Draw(canvas)
        s = self.scale * ss

        ox, oy = pad * ss, pad * ss
        lw_ss = self.lap_w * ss
        lh_ss = lh * ss
        draw.rounded_rectangle(
            [ox, oy, ox + lw_ss, oy + lh_ss],
            radius=int(round(16 * s)),
            fill=BG_PANEL,
            outline=BORDER_SUBTLE,
            width=max(1, int(round(2 * s))),
        )
        if has_beacons:
            sub_y = oy + int(round(118 * s))
            draw.line(
                [(ox + int(18 * s), sub_y), (ox + lw_ss - int(18 * s), sub_y)],
                fill=(255, 255, 255, 28),
                width=max(1, int(round(1.5 * s))),
            )
        return canvas.resize((cw, ch), Image.Resampling.LANCZOS)

    def _render_dock_crop(self, frame: TelemetryFrame) -> Image.Image:
        img = self._dock_static.copy()
        draw = ImageDraw.Draw(img)
        s = self.scale
        p = self._pad

        # 1) Brake & Throttle vertical bars (handle unrecorded None gracefully)
        self._draw_vertical_bar(
            draw,
            x0=p + self.brake_x0,
            y0=p + self.bar_y0,
            w=self.bar_w,
            h=self.bar_h,
            pct=frame.brake,
            color=COLOR_BRAKE,
            val_y=p + self.bar_y0 + self.bar_h + int(round(10 * s)),
        )
        self._draw_vertical_bar(
            draw,
            x0=p + self.throttle_x0,
            y0=p + self.bar_y0,
            w=self.bar_w,
            h=self.bar_h,
            pct=frame.throttle,
            color=COLOR_THROTTLE,
            val_y=p + self.bar_y0 + self.bar_h + int(round(10 * s)),
        )

        # 2) Tachometer Arc & Shift Glow
        rpm_val = max(0.0, frame.rpm) if frame.rpm is not None else 0.0
        rpm_frac = min(1.0, rpm_val / max(1, self.config.rpm_max))
        red_ratio = self.config.rpm_redline / max(1, self.config.rpm_max)
        near_redline = frame.rpm is not None and rpm_val >= self.config.rpm_redline * 0.95
        over_redline = frame.rpm is not None and rpm_val >= self.config.rpm_redline

        if frame.rpm is not None:
            lit_count = int(round(rpm_frac * self.tach_num_segments))
            for idx in range(lit_count):
                seg_frac = (idx + 0.5) / self.tach_num_segments
                if seg_frac >= red_ratio:
                    fill = COLOR_RPM_REDLINE
                elif seg_frac >= red_ratio * 0.82:
                    fill = COLOR_RPM_HIGH
                else:
                    fill = COLOR_RPM_NORMAL
                poly = [(p + px, p + py) for (px, py) in self.tach_segments[idx]]
                draw.polygon(poly, fill=fill)

        if near_redline:
            glow_alpha = 210 if over_redline else 115
            glow_pad = 9.0 * s
            tcx, tcy = p + self.tach_cx, p + self.tach_cy
            draw.arc(
                [
                    tcx - self.tach_r_outer - glow_pad,
                    tcy - self.tach_r_outer - glow_pad,
                    tcx + self.tach_r_outer + glow_pad,
                    tcy + self.tach_r_outer + glow_pad,
                ],
                start=self.tach_start_deg,
                end=self.tach_start_deg + self.tach_sweep_deg,
                fill=(255, 45, 85, glow_alpha),
                width=max(2, int(round(5 * s))),
            )

        rpm_text = f"{int(round(rpm_val)):d}" if frame.rpm is not None else "--"
        rpm_color = COLOR_RPM_REDLINE if over_redline else (TEXT_PRIMARY if frame.rpm is not None else TEXT_DIM)
        self._draw_fixed_text(
            draw,
            rpm_text,
            p + self.tach_cx,
            p + self.tach_cy + int(round(2 * s)),
            font=self.font_rpm,
            fill=rpm_color,
            align="center",
        )

        # 3) Speed digital
        speed_text = f"{int(round(max(0.0, frame.speed))):d}" if frame.speed is not None else "--"
        self._draw_fixed_text(
            draw,
            speed_text,
            p + self.speed_cx,
            p + self.speed_y,
            font=self.font_speed,
            fill=TEXT_PRIMARY if frame.speed is not None else TEXT_DIM,
            align="center",
        )

        # 4) Gear badge
        gx0, gy0 = p + self.gear_box_x0, p + self.gear_box_y0
        if over_redline and frame.gear is not None:
            draw.rounded_rectangle(
                [gx0, gy0, gx0 + self.gear_box_w, gy0 + self.gear_box_h],
                radius=int(round(14 * s)),
                fill=COLOR_GEAR_REDLINE_BG,
                outline=COLOR_RPM_REDLINE,
                width=max(2, int(round(2.5 * s))),
            )
        gear_str = frame.gear if frame.gear is not None else "--"
        gear_col = TEXT_PRIMARY if frame.gear is not None else TEXT_DIM
        draw.text(
            (gx0 + self.gear_box_w * 0.5, gy0 + self.gear_box_h * 0.52),
            gear_str,
            font=self.font_gear,
            fill=gear_col,
            anchor="mm",
        )

        # 5) Water Temp
        if frame.water_temp is None:
            self._draw_fixed_text(
                draw,
                "--",
                p + self.water_cx,
                p + self.water_y0 + int(round(18 * s)),
                font=self.font_water,
                fill=TEXT_DIM,
                align="center",
            )
        else:
            wt = frame.water_temp
            warn = self.config.water_temp_warn
            if wt >= warn + 8.0:
                wt_color = COLOR_WATER_CRIT
                wt_badge = "HIGH!"
            elif wt >= warn:
                wt_color = COLOR_WATER_WARN
                wt_badge = "WARN"
            else:
                wt_color = COLOR_WATER_OK
                wt_badge = "OK"

            self._draw_fixed_text(
                draw,
                f"{int(round(wt))}",
                p + self.water_cx - int(round(10 * s)),
                p + self.water_y0 + int(round(18 * s)),
                font=self.font_water,
                fill=wt_color,
                align="center",
            )
            draw.text(
                (p + self.water_cx + int(round(26 * s)), p + self.water_y0 + int(round(24 * s))),
                "°C",
                font=self.font_label,
                fill=wt_color,
                anchor="lt",
            )
            pill_w = int(round(68 * s))
            pill_h = int(round(24 * s))
            px0 = int(round(p + self.water_cx - pill_w * 0.5))
            py0 = p + self.water_y0 + int(round(72 * s))
            pill_bg = (
                (255, 59, 48, 230)
                if wt >= warn + 8.0
                else (255, 214, 10, 230)
                if wt >= warn
                else (24, 52, 74, 210)
            )
            pill_fg = (15, 15, 20, 255) if wt >= warn else (125, 211, 252, 255)
            draw.rounded_rectangle(
                [px0, py0, px0 + pill_w, py0 + pill_h],
                radius=int(round(8 * s)),
                fill=pill_bg,
            )
            draw.text(
                (p + self.water_cx, py0 + pill_h * 0.52),
                wt_badge,
                font=self.font_label_sm,
                fill=pill_fg,
                anchor="mm",
            )

        # 6) G-Force Acceleration Meter
        if self.show_g_meter:
            self._draw_g_meter(draw, frame, p)

        return img

    def _draw_g_meter(self, draw: ImageDraw.ImageDraw, frame: TelemetryFrame, p: int) -> None:
        s = self.scale
        gcx = p + self.g_cx
        gcy = p + self.g_cy
        gr = self.g_radius
        val_y = p + self.bar_y0 + self.bar_h + int(round(10 * s))

        if frame.lat_acc is None and frame.lon_acc is None:
            draw.text((gcx, gcy), "--", font=self.font_bar_val, fill=TEXT_DIM, anchor="mm")
            self._draw_fixed_text(draw, "--", gcx, val_y, font=self.font_bar_val, fill=TEXT_DIM, align="center")
            return

        lat_g = float(frame.lat_acc or 0.0)
        lon_g = float(frame.lon_acc or 0.0)
        g_max = max(0.1, self.config.g_max)

        # Lateral G along X, Longitudinal G along Y (positive accel up, braking down)
        nx = lat_g / g_max
        ny = -lon_g / g_max
        norm_mag = math.hypot(nx, ny)
        if norm_mag > 1.0:
            nx /= norm_mag
            ny /= norm_mag

        px = gcx + nx * (gr - 4.0 * s)
        py = gcy + ny * (gr - 4.0 * s)

        total_g = math.hypot(lat_g, lon_g)
        ratio = total_g / g_max
        if ratio >= 0.90:
            dot_col = COLOR_RPM_REDLINE
            halo_col = (255, 45, 85, 95)
        elif ratio >= 0.60:
            dot_col = COLOR_RPM_HIGH
            halo_col = (255, 184, 0, 85)
        else:
            dot_col = COLOR_RPM_NORMAL
            halo_col = (56, 189, 248, 80)

        # Vector line from center + glowing halo + solid ball
        draw.line([(gcx, gcy), (px, py)], fill=dot_col, width=max(1, int(round(2.5 * s))))
        halo_r = 9.0 * s
        draw.ellipse([px - halo_r, py - halo_r, px + halo_r, py + halo_r], fill=halo_col)
        dot_r = 5.0 * s
        draw.ellipse(
            [px - dot_r, py - dot_r, px + dot_r, py + dot_r],
            fill=dot_col,
            outline=TEXT_PRIMARY,
            width=max(1, int(round(1.2 * s))),
        )

        # Combined G & component summary below circle
        g_text = f"{total_g:.2f}G"
        self._draw_fixed_text(
            draw,
            g_text,
            gcx,
            val_y,
            font=self.font_bar_val,
            fill=TEXT_PRIMARY,
            align="center",
        )

    def _draw_vertical_bar(
        self,
        draw: ImageDraw.ImageDraw,
        x0: int,
        y0: int,
        w: int,
        h: int,
        pct: float | None,
        color: tuple[int, int, int, int],
        val_y: int,
    ) -> None:
        s = self.scale
        if pct is None:
            self._draw_fixed_text(
                draw,
                "--",
                x0 + w * 0.5,
                val_y,
                font=self.font_bar_val,
                fill=TEXT_DIM,
                align="center",
            )
            return

        clamped = max(0.0, min(100.0, pct))
        fill_h = int(round((clamped / 100.0) * (h - 4 * s)))
        pad = int(round(2 * s))
        if fill_h > 0:
            draw.rounded_rectangle(
                [x0 + pad, y0 + h - pad - fill_h, x0 + w - pad, y0 + h - pad],
                radius=max(2, int(round(5 * s))),
                fill=color,
            )
        pct_text = f"{int(round(clamped))}"
        self._draw_fixed_text(
            draw,
            pct_text,
            x0 + w * 0.5,
            val_y,
            font=self.font_bar_val,
            fill=TEXT_PRIMARY,
            align="center",
        )

    def _render_lap_crop(self, frame: TelemetryFrame) -> Image.Image:
        lap = frame.lap_state
        base = self._lap_static_multi if lap.has_beacons else self._lap_static_single
        img = base.copy()
        draw = ImageDraw.Draw(img)
        s = self.scale
        p = self._pad
        lw = self.lap_w
        lh = self.lap_h_multi if lap.has_beacons else self.lap_h_single

        if lap.is_lap_hold:
            border_col = BORDER_HOLD_BEST if lap.is_new_best else BORDER_HOLD_NORMAL
            accent_col = COLOR_HOLD_BADGE_BEST if lap.is_new_best else COLOR_HOLD_BADGE_NORM
            draw.rounded_rectangle(
                [p, p, p + lw, p + lh],
                radius=int(round(16 * s)),
                outline=border_col,
                width=max(2, int(round(3 * s))),
            )
        else:
            accent_col = COLOR_RPM_NORMAL

        bar_w = int(round(6 * s))
        draw.rounded_rectangle(
            [p + int(round(10 * s)), p + int(round(14 * s)), p + int(round(10 * s)) + bar_w, p + lh - int(round(14 * s))],
            radius=max(2, int(round(3 * s))),
            fill=accent_col,
        )

        content_x = p + int(round(28 * s))
        header_label = lap.lap_label if lap.has_beacons else "SESSION"
        draw.text(
            (content_x, p + int(round(16 * s))),
            header_label,
            font=self.font_lap_header,
            fill=TEXT_PRIMARY,
            anchor="lt",
        )

        if lap.is_lap_hold:
            badge_text = "NEW BEST!" if lap.is_new_best else "LAP TIME"
            badge_bg = COLOR_HOLD_BADGE_BEST if lap.is_new_best else COLOR_HOLD_BADGE_NORM
            badge_fg = TEXT_PRIMARY if lap.is_new_best else (15, 15, 20, 255)
            bw = int(round(108 * s))
            bh = int(round(26 * s))
            bx0 = p + lw - bw - int(round(18 * s))
            by0 = p + int(round(14 * s))
            draw.rounded_rectangle(
                [bx0, by0, bx0 + bw, by0 + bh],
                radius=int(round(8 * s)),
                fill=badge_bg,
            )
            draw.text(
                (bx0 + bw * 0.5, by0 + bh * 0.52),
                badge_text,
                font=self.font_label_sm,
                fill=badge_fg,
                anchor="mm",
            )

        if lap.is_lap_hold and lap.last_lap_time is not None:
            main_time_str = format_lap_time(lap.last_lap_time)
            main_color = COLOR_BEST if lap.is_new_best else BORDER_HOLD_NORMAL
        else:
            main_time_str = format_lap_time(lap.current_lap_time)
            main_color = TEXT_PRIMARY

        self._draw_fixed_text(
            draw,
            main_time_str,
            content_x,
            p + int(round(48 * s)),
            font=self.font_lap_main,
            fill=main_color,
            align="left",
        )

        if lap.has_beacons:
            sub_y = p + int(round(130 * s))
            draw.text(
                (content_x, sub_y + int(round(3 * s))),
                "LAST",
                font=self.font_label_sm,
                fill=TEXT_MUTED,
                anchor="lt",
            )
            self._draw_fixed_text(
                draw,
                format_lap_time(lap.last_lap_time),
                content_x + int(round(48 * s)),
                sub_y,
                font=self.font_lap_sub,
                fill=TEXT_PRIMARY,
                align="left",
            )

            best_label_x = p + int(round(196 * s))
            draw.text(
                (best_label_x, sub_y + int(round(3 * s))),
                "BEST",
                font=self.font_label_sm,
                fill=COLOR_BEST,
                anchor="lt",
            )
            self._draw_fixed_text(
                draw,
                format_lap_time(lap.best_lap_time),
                best_label_x + int(round(48 * s)),
                sub_y,
                font=self.font_lap_sub,
                fill=COLOR_BEST if lap.best_lap_time is not None else TEXT_MUTED,
                align="left",
            )

        return img

    def _composite_crops_to_array(self, frame: TelemetryFrame) -> np.ndarray:
        """Render the two HUD crops and copy them into the reusable RGBA canvas."""
        dock_arr = np.asarray(self._render_dock_crop(frame), dtype=np.uint8)
        lap_arr = np.asarray(self._render_lap_crop(frame), dtype=np.uint8)

        p = self._pad
        dx0 = self.dock_x0 - p
        dy0 = self.dock_y0 - p
        dh, dw = dock_arr.shape[:2]

        lx0 = self.lap_x0 - p
        ly0 = self.lap_y0 - p
        lh, lw = lap_arr.shape[:2]

        canvas = self._rgba_canvas
        canvas[dy0 : dy0 + dh, dx0 : dx0 + dw] = dock_arr
        canvas[ly0 : ly0 + lh, lx0 : lx0 + lw] = lap_arr
        return canvas

    def render_frame_image(self, frame: TelemetryFrame) -> Image.Image:
        """Render a single TelemetryFrame as a full-resolution RGBA PIL Image."""
        arr = self._composite_crops_to_array(frame)
        return Image.fromarray(arr.copy(), mode="RGBA")

    def render_crop_bytes(self, frame: TelemetryFrame, greenscreen: bool = False) -> tuple[bytes, bytes, bool]:
        """Render only the two compact HUD crops to minimize IPC serialization overhead."""
        dock_arr = np.asarray(self._render_dock_crop(frame), dtype=np.uint8)
        lap_arr = np.asarray(self._render_lap_crop(frame), dtype=np.uint8)
        if not greenscreen:
            return dock_arr.tobytes(), lap_arr.tobytes(), frame.lap_state.has_beacons

        def _to_green(patch: np.ndarray) -> bytes:
            h, w = patch.shape[:2]
            alpha = patch[:, :, 3:4].astype(np.float32) / 255.0
            bg = np.zeros((h, w, 3), dtype=np.float32)
            bg[:, :, 1] = 255.0
            rgb = patch[:, :, :3].astype(np.float32) * alpha + bg * (1.0 - alpha)
            return np.clip(rgb, 0.0, 255.0).astype(np.uint8).tobytes()

        return _to_green(dock_arr), _to_green(lap_arr), frame.lap_state.has_beacons

    def render_frame_bytes(self, frame: TelemetryFrame, greenscreen: bool = False) -> bytes:
        """Render frame to raw RGBA bytes (or RGB bytes composited over #00FF00)."""
        arr = self._composite_crops_to_array(frame)
        if not greenscreen:
            return arr.tobytes()

        p = self._pad
        dx0, dy0 = self.dock_x0 - p, self.dock_y0 - p
        dh, dw = self._dock_static.height, self._dock_static.width
        lx0, ly0 = self.lap_x0 - p, self.lap_y0 - p
        lh = (self.lap_h_multi if frame.lap_state.has_beacons else self.lap_h_single) + 2 * p
        lw = self.lap_w + 2 * p

        green = self._green_canvas
        for y0, x0, h, w in ((dy0, dx0, dh, dw), (ly0, lx0, lh, lw)):
            patch = arr[y0 : y0 + h, x0 : x0 + w]
            alpha = patch[:, :, 3:4].astype(np.float32) / 255.0
            bg_patch = np.zeros((h, w, 3), dtype=np.float32)
            bg_patch[:, :, 1] = 255.0
            rgb = patch[:, :, :3].astype(np.float32) * alpha + bg_patch * (1.0 - alpha)
            green[y0 : y0 + h, x0 : x0 + w] = np.clip(rgb, 0.0, 255.0).astype(np.uint8)
        return green.tobytes()


def _init_worker(config_dict: dict[str, object]) -> None:
    global _WORKER_RENDERER
    cfg = OverlayConfig.model_validate(config_dict)
    _WORKER_RENDERER = TelemetryRenderer(cfg)


def _render_worker_task(args: tuple[TelemetryFrame, bool]) -> tuple[bytes, bytes, bool]:
    frame, greenscreen = args
    assert _WORKER_RENDERER is not None
    return _WORKER_RENDERER.render_crop_bytes(frame, greenscreen=greenscreen)


def iter_rendered_frames(
    frames: list[TelemetryFrame],
    config: OverlayConfig,
    greenscreen: bool = False,
) -> Iterator[bytes | memoryview]:
    """Yield raw frame bytes in exact frame order using parallel worker processes."""
    if not frames:
        return

    workers = config.workers or min(os.cpu_count() or 4, 8)
    if workers <= 1 or len(frames) <= 24:
        renderer = TelemetryRenderer(config)
        for frame in frames:
            yield renderer.render_frame_bytes(frame, greenscreen=greenscreen)
        return

    # Main process maintains one reusable full-frame canvas and pastes compact worker crops
    host_renderer = TelemetryRenderer(config)
    p = host_renderer._pad
    dx0, dy0 = host_renderer.dock_x0 - p, host_renderer.dock_y0 - p
    dh, dw = host_renderer._dock_static.height, host_renderer._dock_static.width
    lx0, ly0 = host_renderer.lap_x0 - p, host_renderer.lap_y0 - p
    lw = host_renderer.lap_w + 2 * p
    lh_multi = host_renderer.lap_h_multi + 2 * p
    lh_single = host_renderer.lap_h_single + 2 * p
    channels = 3 if greenscreen else 4
    canvas = host_renderer._green_canvas if greenscreen else host_renderer._rgba_canvas
    canvas_view = memoryview(canvas)

    ctx = multiprocessing.get_context("spawn")
    config_dict = config.model_dump()
    tasks: Iterable[tuple[TelemetryFrame, bool]] = ((f, greenscreen) for f in frames)
    chunksize = max(1, min(64, len(frames) // (workers * 4)))

    with concurrent.futures.ProcessPoolExecutor(
        max_workers=workers,
        mp_context=ctx,
        initializer=_init_worker,
        initargs=(config_dict,),
    ) as executor:
        for dock_bytes, lap_bytes, has_beacons in executor.map(_render_worker_task, tasks, chunksize=chunksize):
            lh = lh_multi if has_beacons else lh_single
            canvas[dy0 : dy0 + dh, dx0 : dx0 + dw] = np.frombuffer(dock_bytes, dtype=np.uint8).reshape((dh, dw, channels))
            canvas[ly0 : ly0 + lh, lx0 : lx0 + lw] = np.frombuffer(lap_bytes, dtype=np.uint8).reshape((lh, lw, channels))
            yield canvas_view
