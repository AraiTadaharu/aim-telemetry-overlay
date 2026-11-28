"""Unit tests for FastAPI WebUI endpoints."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from aim_overlay.web import create_app


def test_webui_health_inspect_and_preview(tmp_path: Path) -> None:
    csv_file = tmp_path / "web_test.csv"
    csv_file.write_text(
        '"Format","AiM CSV File"\n'
        '"Beacon Markers","35.0, 75.0"\n'
        "\n"
        '"Time","GPS Speed","RPM","Water Temp","Throttle Pos","Brake Press","Gear","LatAcc","LonAcc"\n'
        '"s","km/h","rpm","C","%","%","","g","g"\n'
        "0.0,0,1200,80,10,0,N,0.0,0.0\n"
        "35.0,150,6200,90,100,0,4,0.2,0.4\n"
        "75.0,180,6800,94,90,0,5,-0.9,-0.6\n"
        "90.0,110,4500,92,40,30,3,0.7,-0.8\n",
        encoding="utf-8",
    )

    app = create_app()
    client = TestClient(app)

    res_root = client.get("/")
    assert res_root.status_code == 200
    assert "AiM Telemetry Overlay Studio" in res_root.text

    res_health = client.get("/api/health")
    assert res_health.status_code == 200
    assert res_health.json() == {"status": "ok"}

    res_inspect = client.post(
        "/api/inspect",
        json={"file_path": str(csv_file), "config": {}},
    )
    assert res_inspect.status_code == 200
    body = res_inspect.json()
    assert body["mapped_channels"]["lat_acc"] == "LatAcc"
    assert body["mapped_channels"]["lon_acc"] == "LonAcc"
    assert len(body["laps"]) == 3

    res_preview = client.post(
        "/api/preview",
        json={
            "file_path": str(csv_file),
            "timestamp": 76.5,
            "preview_bg": "dark",
            "config": {"show_g_meter": True, "g_max": 1.5},
        },
    )
    assert res_preview.status_code == 200
    assert res_preview.headers["content-type"] == "image/png"
    assert res_preview.content[:8] == b"\x89PNG\r\n\x1a\n"

    # Regression: inspecting a new file with stale channel overrides from a previous file succeeds
    second_csv = tmp_path / "second.csv"
    second_csv.write_text(
        '"Time","OBDII_SPD","OBDII_RPM","OBDII_ECT","OBDII_PPS"\n'
        '"s","km/h","rpm","C","%"\n'
        "0.0,0,900,80,8\n"
        "10.0,120,5200,90,140\n",
        encoding="utf-8",
    )
    res_second = client.post(
        "/api/inspect",
        json={"file_path": str(second_csv), "config": {"channels": body["mapped_channels"]}},
    )
    assert res_second.status_code == 200
    second_body = res_second.json()
    assert second_body["mapped_channels"]["speed"] == "OBDII_SPD"
    assert second_body["mapped_channels"]["brake"] is None
    assert second_body["mapped_channels"]["gear"] is None
