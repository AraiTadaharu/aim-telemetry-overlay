"""Configuration schema and loading for AiM telemetry overlay."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, model_validator

REQUIRED_CHANNELS: tuple[str, ...] = (
    "speed",
    "rpm",
    "water_temp",
    "throttle",
    "brake",
    "gear",
)

OPTIONAL_CHANNELS: tuple[str, ...] = (
    "lat_acc",
    "lon_acc",
)

ALL_CHANNELS: tuple[str, ...] = REQUIRED_CHANNELS + OPTIONAL_CHANNELS

DEFAULT_CHANNEL_CANDIDATES: dict[str, tuple[str, ...]] = {
    "speed": (
        "GPS Speed",
        "GPS_Speed",
        "OBDII_SPD",
        "Speed",
        "Vehicle Speed",
        "VehSpeed",
        "V_VEH",
        "Wheel Speed",
        "車速",
    ),
    "rpm": (
        "RPM",
        "OBDII_RPM",
        "Engine RPM",
        "EngineSpeed",
        "Engine_Speed",
        "ENG_RPM",
        "ECU_RPM",
        "Tachometer",
        "回転数",
    ),
    "water_temp": (
        "Water Temp",
        "WaterTemp",
        "Water_Temp",
        "OBDII_ECT",
        "ECT",
        "Coolant Temp",
        "CoolantTemp",
        "Coolant",
        "Engine Temp",
        "TEMP_H2O",
        "水温",
    ),
    "throttle": (
        "Throttle Pos",
        "ThrottlePos",
        "Throttle_Pos",
        "OBDII_PPS",
        "OBDII_TPS",
        "Throttle",
        "TPS",
        "APS",
        "Accel",
        "Accelerator",
        "Pedal Pos",
        "アクセル",
    ),
    "brake": (
        "Brake Press",
        "BrakePress",
        "Brake_Press",
        "Brake Pressure",
        "BrakePos",
        "Brake Pos",
        "Brake",
        "BPS",
        "Front Brake",
        "ブレーキ",
    ),
    "gear": (
        "Gear",
        "GearPos",
        "Gear_Pos",
        "Gear Position",
        "Current Gear",
        "ギア",
    ),
    "lat_acc": (
        "LateralAcc",
        "LatAcc",
        "Lateral Acc",
        "Lat Acc",
        "G_Lat",
        "Lat G",
        "GPS_LateralAcc",
        "横G",
    ),
    "lon_acc": (
        "InlineAcc",
        "LonAcc",
        "LongAcc",
        "Longitudinal Acc",
        "Lon Acc",
        "G_Lon",
        "Lon G",
        "GPS_InlineAcc",
        "前後G",
    ),
}


class ChannelMapping(BaseModel):
    """Explicit CSV/XRK column name overrides for telemetry channels."""

    speed: str | None = None
    rpm: str | None = None
    water_temp: str | None = None
    throttle: str | None = None
    brake: str | None = None
    gear: str | None = None
    lat_acc: str | None = None
    lon_acc: str | None = None

    def as_dict(self) -> dict[str, str | None]:
        return {
            "speed": self.speed,
            "rpm": self.rpm,
            "water_temp": self.water_temp,
            "throttle": self.throttle,
            "brake": self.brake,
            "gear": self.gear,
            "lat_acc": self.lat_acc,
            "lon_acc": self.lon_acc,
        }


class KalmanChannelConfig(BaseModel):
    """Kalman filter parameters for an individual telemetry channel."""

    enabled: bool = True
    process_noise: float = Field(default=500.0, gt=0.0)
    measurement_noise: float = Field(default=4.0, gt=0.0)


class SmoothingConfig(BaseModel):
    """Per-channel Kalman smoothing configuration (throttle, brake, water_temp)."""

    throttle: KalmanChannelConfig = Field(
        default_factory=lambda: KalmanChannelConfig(
            enabled=True, process_noise=500.0, measurement_noise=4.0
        )
    )
    brake: KalmanChannelConfig = Field(
        default_factory=lambda: KalmanChannelConfig(
            enabled=True, process_noise=500.0, measurement_noise=4.0
        )
    )
    water_temp: KalmanChannelConfig = Field(
        default_factory=lambda: KalmanChannelConfig(
            enabled=True, process_noise=0.05, measurement_noise=2.0
        )
    )


class OverlayConfig(BaseModel):
    """Validated runtime configuration for overlay generation."""

    channels: ChannelMapping = Field(default_factory=ChannelMapping)
    beacon_markers: list[float] | None = None
    throttle_min: float = 0.0
    throttle_max: float = 100.0
    brake_max: float = Field(default=100.0, gt=0.0)
    rpm_max: int = Field(default=8500, gt=0)
    rpm_redline: int = Field(default=7500, gt=0)
    water_temp_warn: float = 100.0
    g_max: float = Field(default=1.5, gt=0.0)
    invert_lat_acc: bool = False
    invert_lon_acc: bool = False
    show_g_meter: bool = True
    smoothing: SmoothingConfig = Field(default_factory=SmoothingConfig)
    min_valid_lap_sec: float = Field(default=30.0, ge=0.0)
    lap_hold_sec: float = Field(default=5.0, ge=0.0)
    fps: float = Field(default=59.94, gt=0.0)
    width: int = Field(default=1920, ge=320)
    height: int = Field(default=1080, ge=240)
    lap_hud_position: Literal["top-left", "top-right"] = "top-left"
    font_path: str | None = None
    workers: int | None = Field(default=None, ge=1)
    allow_missing_channels: bool = False

    @model_validator(mode="after")
    def validate_thresholds(self) -> OverlayConfig:
        if self.rpm_redline > self.rpm_max:
            raise ValueError(
                f"rpm_redline ({self.rpm_redline}) must not exceed rpm_max ({self.rpm_max})."
            )
        if self.throttle_max <= self.throttle_min:
            raise ValueError(
                f"throttle_max ({self.throttle_max}) must exceed throttle_min ({self.throttle_min})."
            )
        return self


def load_config(path: str | Path | None) -> OverlayConfig:
    """Load and validate configuration from a JSON file, or return defaults."""
    if path is None:
        return OverlayConfig()
    config_path = Path(path)
    if not config_path.exists():
        raise FileNotFoundError(f"Config file not found: {config_path}")
    raw = json.loads(config_path.read_text(encoding="utf-8"))
    return OverlayConfig.model_validate(raw)
