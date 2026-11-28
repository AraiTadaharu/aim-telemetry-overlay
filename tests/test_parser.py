"""Unit tests for AiM CSV parser, Beacon Markers, channel mapping, and brake normalization."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from aim_overlay.config import ChannelMapping, OverlayConfig
from aim_overlay.parser import (
    format_gear_value,
    normalize_brake,
    parse_aim_csv,
    parse_beacon_markers,
)


def test_parse_variable_metadata_headers_and_single_cell_beacons(tmp_path: Path) -> None:
    csv_file = tmp_path / "var_header.csv"
    csv_file.write_text(
        '"Format","AiM CSV File"\n'
        '"Session","Suzuka"\n'
        '"Extra1","Foo"\n'
        '"Extra2","Bar"\n'
        '"Extra3","Baz"\n'
        '"Beacon Markers","12.50, 75.25, 136.00"\n'
        "\n"
        '"Time","GPS Speed","RPM","Water Temp","Throttle Pos","Brake Press","Gear"\n'
        '"s","km/h","rpm","C","%","bar",""\n'
        "\n"
        "0.0,0.0,1200,75.0,0.0,0.0,0\n"
        "1.0,55.5,4200,76.0,65.0,0.0,2\n"
        "2.0,92.0,6100,77.0,100.0,40.0,3\n",
        encoding="utf-8",
    )

    data = parse_aim_csv(csv_file)
    assert data.beacon_markers == [12.5, 75.25, 136.0]
    assert data.mapped_channels == {
        "speed": "GPS Speed",
        "rpm": "RPM",
        "water_temp": "Water Temp",
        "throttle": "Throttle Pos",
        "brake": "Brake Press",
        "gear": "Gear",
    }
    assert data.units["Brake Press"] == "bar"
    assert len(data.df) == 3


def test_parse_multi_cell_beacons_and_mmss_format() -> None:
    beacons = parse_beacon_markers(["45.10", "1:48.50", "108.50", "3:02.00"])
    assert beacons == pytest.approx([45.1, 108.5, 182.0])


def test_missing_beacons_fallback_and_config_override(tmp_path: Path) -> None:
    csv_file = tmp_path / "no_beacon.csv"
    csv_file.write_text(
        '"Format","AiM CSV File"\n'
        "\n"
        '"Time","Speed","Engine RPM","Coolant","TPS","Brake","GearPos"\n'
        '"s","km/h","rpm","C","%","%",""\n'
        "0.0,100,5000,85,80,0,3\n"
        "1.0,110,5500,86,90,0,3\n",
        encoding="utf-8",
    )

    data = parse_aim_csv(csv_file)
    assert data.beacon_markers == []

    cfg = OverlayConfig(beacon_markers=[30.0, 95.5])
    data_override = parse_aim_csv(csv_file, config=cfg)
    assert data_override.beacon_markers == [30.0, 95.5]


def test_explicit_channel_mapping_override(tmp_path: Path) -> None:
    csv_file = tmp_path / "custom_cols.csv"
    csv_file.write_text(
        '"Time","Custom_V","Custom_N","Custom_T","Custom_A","Custom_B","Custom_G"\n'
        '"s","km/h","rpm","C","%","psi",""\n'
        "0.0,80,4000,85,50,100,2\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="Could not auto-detect"):
        parse_aim_csv(csv_file)

    cfg = OverlayConfig(
        channels=ChannelMapping(
            speed="Custom_V",
            rpm="Custom_N",
            water_temp="Custom_T",
            throttle="Custom_A",
            brake="Custom_B",
            gear="Custom_G",
        )
    )
    data = parse_aim_csv(csv_file, config=cfg)
    assert data.mapped_channels["brake"] == "Custom_B"


def test_normalize_brake_with_brake_max() -> None:
    raw = np.array([-5.0, 0.0, 40.0, 80.0, 100.0])
    norm = normalize_brake(raw, brake_max=80.0)
    assert np.allclose(norm, [0.0, 0.0, 50.0, 100.0, 100.0])


def test_format_gear_value() -> None:
    assert format_gear_value(0) == "N"
    assert format_gear_value(0.0) == "N"
    assert format_gear_value(-1) == "R"
    assert format_gear_value(3.0) == "3"
    assert format_gear_value("n") == "N"
    assert format_gear_value("4") == "4"
