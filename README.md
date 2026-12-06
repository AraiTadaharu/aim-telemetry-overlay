# AiM Telemetry Overlay (`aim-overlay`)

[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![macOS Apple Silicon](https://img.shields.io/badge/macOS-Apple%20Silicon-000000.svg?logo=apple)](https://support.apple.com/mac)
[![FFmpeg](https://img.shields.io/badge/ffmpeg-VideoToolbox%20%7C%20ProRes%204444-green.svg)](https://ffmpeg.org/)
[![Tests](https://img.shields.io/badge/tests-pytest-brightgreen.svg)](#development--testing)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

[English](#english) | [日本語](#日本語)

<p align="center">
  <img src="samples/preview_gmeter_csv.png" alt="AiM Telemetry Overlay HUD Preview (CSV with New Best Hold & G-Meter)" width="49%" />
  <img src="samples/preview_gmeter_xrk.png" alt="AiM Telemetry Overlay HUD Preview (XRK Suzuka)" width="49%" />
</p>

---

<a id="english"></a>

## English

**AiM Telemetry Overlay** is a macOS CLI & WebUI application that converts **AiM data logger files** (RaceStudio 3 `.csv` exports as well as native `.xrk` / `.xrz` logs via `libxrk`) into **transparent-background (alpha channel) telemetry overlay videos** ready for compositing over onboard racing footage in **DaVinci Resolve**, Final Cut Pro, or Premiere Pro.

Instead of writing thousands of intermediate PNG files to disk, RGBA HUD frames are rendered in parallel across CPU cores and piped directly into `ffmpeg` stdin (`pipe:0`), using Apple VideoToolbox hardware acceleration by default.

### Key Features

- **Dual Input Support (`.csv` & `.xrk` / `.xrz`)**:
  - Auto-detects RaceStudio 3 CSV headers (variable metadata rows, units row, `Beacon Markers` parsing, and fallback to single-lap mode when beacons are absent).
  - Reads native AiM `.xrk` / `.xrz` binary logs directly via `libxrk`, including lap markers and multi-rate channels.
- **Full-Session Lap Logic Before Slicing**:
  - Evaluates `OUT` / `LAP N`, `CURRENT`, `LAST`, `BEST` (excluding outlaps and laps shorter than `min_valid_lap_sec`), and configurable post-finish **Lap Hold** (`lap_hold_sec`, `NEW BEST!` highlight) across the entire log before slicing `--lap` or `--start` / `--end`.
- **Resampling & Interpolation**:
  - Frame-accurate resampling (`59.94` as `60000/1001`, `29.97` as `30000/1001`, `30`, `60`, etc.).
  - Linear interpolation for analog channels (`Speed`, `RPM`, `Water Temp`, `Throttle`, `Brake`, `LatAcc`, `LonAcc`); step / previous-value hold for `Gear` (no decimal artifacts).
  - Built-in 2-state **Kalman filter smoothing** for `Throttle`, `Brake`, and `Water Temp` (configurable per channel via `smoothing` in `config.json` and WebUI) to suppress sensor jitter and `1°C` flicker.
  - Missing/unrecorded channels (e.g., `Brake` or `Gear` in OBDII-only `.xrk` logs) gracefully render as `--`.
- **Motorsport Telemetry HUD**:
  - Arc tachometer with redline glow, large digital Speed & Gear indicator, symmetric Brake & Throttle bars, Water Temp warning badge, circular **G-Force Friction Circle** (`G-Meter`), and top-corner Lap Timer card.
  - Fixed-width numeric glyph rendering prevents digit jitter; static HUD elements are 2x-supersampled and cached once.
- **Hardware-Accelerated Video Output (`ffmpeg` Pipe)**:
  - `prores` (default): Apple ProRes 4444 `.mov` with alpha (`prores_videotoolbox` by default, or `prores_ks` via `--sw`).
  - `webm`: Lightweight VP9 `.webm` with alpha (`libvpx-vp9`, `yuva420p`).
  - `greenscreen`: `#00FF00` chromakey `.mp4` (`h264_videotoolbox` by default, or `libx264` via `--sw`).
- **Interactive WebUI & CLI Inspection**:
  - Built-in FastAPI WebUI (`aim-overlay --web` / `aim-overlay-web`) with drag-and-drop upload, channel mapping, live timeline preview scrubbing, clickable laps table, and background render progress tracking.

### Requirements

- **macOS** (Apple Silicon recommended; Intel supported)
- **Python 3.11+**
- **FFmpeg** (with VideoToolbox, `prores_ks`, `libvpx-vp9`, `libx264`)

```bash
brew install ffmpeg
```

### Installation

#### Using `venv`
```bash
git clone https://github.com/AraiTadaharu/aim-telemetry-overlay.git
cd aim-telemetry-overlay
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

#### Using `uv`
```bash
git clone https://github.com/AraiTadaharu/aim-telemetry-overlay.git
cd aim-telemetry-overlay
uv venv
source .venv/bin/activate
uv pip install -e ".[dev]"
```

### Quick Start

#### 1. Inspect Telemetry Columns & Laps (`--inspect`)
```bash
aim-overlay path/to/session.csv --inspect
# Native .xrk / .xrz files are also supported directly:
aim-overlay path/to/session.xrk --inspect
```

#### 2. Preview a Single Frame (`--preview`)
```bash
# Transparent PNG
aim-overlay samples/sample_tsukuba_aim.csv --preview 165.0 -o preview.png

# Dark or checkerboard background for quick visual verification
aim-overlay samples/sample_tsukuba_aim.csv --preview 165.0 --preview-bg dark -o preview_dark.png
```

#### 3. Launch the WebUI (`--web`)
```bash
aim-overlay --web
# or
aim-overlay-web --port 8765
```
Open `http://127.0.0.1:8765` in your browser to upload logs, map channels, scrub previews, and export videos.

#### 4. Render Overlay Video
```bash
# Default: Apple ProRes 4444 (.mov) using VideoToolbox hardware encoder
aim-overlay session.csv -c config.json -o overlay.mov

# Native .xrk input
aim-overlay session.xrk -c config.json -o overlay.mov

# Export only Lap 2 (preserving prior lap/best history and hold highlight)
aim-overlay session.csv -c config.json --lap 2 -o lap2.mov

# Custom time slice, 4K resolution, 60 fps
aim-overlay session.csv -c config.json --start 101.86 --end 104.86 --fps 60 --resolution 3840x2160 -o clip_4k.mov

# Lightweight transparent WebM (.webm)
aim-overlay session.csv -f webm -o overlay.webm

# Chromakey greenscreen MP4 (.mp4, #00FF00)
aim-overlay session.csv -f greenscreen -o overlay_green.mp4

# Force software encoding (prores_ks / libx264) instead of VideoToolbox
aim-overlay session.csv -c config.json --sw -o overlay_sw.mov
```

### Configuration (`config.json`)

Copy `config.example.json` to `config.json` and customize as needed:

```json
{
  "channels": {
    "speed": "GPS Speed",
    "rpm": "RPM",
    "water_temp": "Water Temp",
    "throttle": "Throttle Pos",
    "brake": "Brake Press",
    "gear": "Gear",
    "lat_acc": "LatAcc",
    "lon_acc": "LonAcc"
  },
  "beacon_markers": null,
  "throttle_min": 0.0,
  "throttle_max": 100.0,
  "brake_max": 80.0,
  "rpm_max": 8500,
  "rpm_redline": 7500,
  "water_temp_warn": 100.0,
  "g_max": 1.5,
  "invert_lat_acc": false,
  "invert_lon_acc": false,
  "show_g_meter": true,
  "min_valid_lap_sec": 30.0,
  "lap_hold_sec": 5.0,
  "fps": 59.94,
  "width": 1920,
  "height": 1080,
  "lap_hud_position": "top-left",
  "font_path": null,
  "workers": null,
  "allow_missing_channels": false
}
```

- `brake_max`: Normalizes hydraulic brake sensors (e.g. `0–80 bar` or `0–1000 psi`) to `0–100%`.
- `throttle_min` / `throttle_max`: Normalizes pedal/throttle sensors with non-standard ranges (e.g., OBDII `OBDII_PPS` `8–144%`) to `0–100%`.
- `beacon_markers`: Optional list of cumulative timestamps in seconds (e.g. `[38.40, 101.86, 163.31]`) to override CSV/XRK beacons.

### Project Structure

```text
aim-telemetry-overlay/
├── pyproject.toml
├── config.example.json
├── README.md
├── scripts/
│   └── generate_sample_csv.py   # Sample multi-lap RaceStudio 3 CSV generator
├── src/
│   └── aim_overlay/
│       ├── config.py            # Pydantic config schema & channel candidates
│       ├── parser.py            # CSV & XRK/XRZ parser, beacon extraction, normalization
│       ├── lap_timer.py         # Lap state machine, hold logic & resampling
│       ├── renderer.py          # 2x-SS cached RGBA HUD & parallel crop rendering
│       ├── encoder.py           # FFmpeg stdin pipe encoder (VideoToolbox / SW)
│       ├── web.py               # FastAPI WebUI backend & job manager
│       ├── static/index.html    # WebUI frontend
│       └── cli.py               # CLI entrypoint
└── tests/                       # pytest unit tests
```

<a id="development--testing"></a>

### Development & Testing

```bash
# Generate sample multi-lap AiM CSV
python scripts/generate_sample_csv.py -o samples/sample_tsukuba_aim.csv

# Run unit tests
pytest -v
```

### License

This project is licensed under the [MIT License](LICENSE).

---

<a id="日本語"></a>

## 日本語

**AiM Telemetry Overlay** は、AiM社製データロガーのログ（RaceStudio 3 からエクスポートした `.csv`、および `libxrk` によるネイティブ `.xrk` / `.xrz` ファイル）を入力とし、**DaVinci Resolve** や Final Cut Pro 等で車載映像にそのまま重ねられる**透過背景（アルファチャンネル付き）テレメトリ・オーバーレイ動画**を生成する macOS 向け CLI & WebUI アプリケーションです。

中間 PNG ファイルをディスクに大量生成せず、複数 CPU コアで並列描画した RGBA フレームを `ffmpeg` の標準入力（`pipe:0`）へ直接パイプ転送し、デフォルトで Apple VideoToolbox ハードウェアエンコードにより高速に動画を書き出します。

### 主な機能

- **`.csv`・`.xrk` / `.xrz` 両対応のパーサー**:
  - RaceStudio 3 標準 CSV のメタデータ行・単位行・`Time` ヘッダー行・`Beacon Markers` を自動検出し、ビーコン不在時は単一ラップ表示へフォールバックします。
  - `libxrk` により AiM ネイティブ `.xrk` / `.xrz` バイナリログとラップトリガーを直接読み込み可能です。
- **区間切り出し前の全データ・ラップ計算**:
  - `--lap` や `--start` / `--end` で切り出す前にログ全体から `OUT` / `LAP N`、`CURRENT`、`LAST`、`BEST`（アウトラップおよび `min_valid_lap_sec` 未満の異常ラップを除外）、ラップ通過直後の**ホールド演出**（`lap_hold_sec`、`NEW BEST!` ハイライト）を算出します。
- **リサンプリング & 補間ルール**:
  - 出力 FPS（`59.94` = `60000/1001`、`29.97` = `30000/1001`、`30`、`60` 等）に合わせてフレーム単位でリサンプリング。
  - アナログ値（速度・RPM・水温・アクセル・ブレーキ・横G・前後G）は線形補間、ギアは直前値保持（Step）で小数点表示を防止します。
  - **アクセル・ブレーキ・水温** には 2状態 **カルマンフィルタ平滑化**（`config.json` の `smoothing` および WebUI から調整・ON/OFF可能）を標準適用し、ペダルノイズや `1℃` 刻みのチラつきを抑えます。
  - 未収録チャンネル（OBDII のみ収録の `.xrk` におけるブレーキ・ギア等）は `--` として安全に表示します。
- **モータースポーツ仕様の透過 HUD**:
  - レブリミット発光付き円弧タコメーター、大型デジタル速度＆ギア表示、対称ブレーキ＆アクセルバー、警告表示付き水温、円形 **加速度メーター（G-Force 摩擦円）**、ラップタイマー HUD を搭載。
  - 固定幅文字配置による桁揺れ防止と、2倍スーパーサンプリング済み静的レイヤーのキャッシュによる高速描画を実現。
- **ハードウェアエンコード対応の `ffmpeg` パイプ出力**:
  - `prores`（デフォルト）: アルファチャンネル付き Apple ProRes 4444 `.mov`（標準で `prores_videotoolbox`、`--sw` で `prores_ks`）。
  - `webm`: 軽量な VP9 透過 `.webm`（`libvpx-vp9`、`yuva420p`）。
  - `greenscreen`: `#00FF00` クロマキー用 `.mp4`（標準で `h264_videotoolbox`、`--sw` で `libx264`）。
- **対話型 WebUI & CLI 検証機能**:
  - `aim-overlay --web`（または `aim-overlay-web`）でブラウザ UI を起動し、ドラッグ＆ドロップ読込、チャンネルマッピング、タイムラインシークによるライブプレビュー、バックグラウンド動画書き出しを行えます。

### 動作要件

- **macOS**（Apple Silicon 推奨 / Intel 対応）
- **Python 3.11 以上**
- **FFmpeg**（VideoToolbox、`prores_ks`、`libvpx-vp9`、`libx264` 対応）

```bash
brew install ffmpeg
```

### インストール手順

#### `venv` を使用する場合
```bash
git clone https://github.com/AraiTadaharu/aim-telemetry-overlay.git
cd aim-telemetry-overlay
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

#### `uv` を使用する場合
```bash
git clone https://github.com/AraiTadaharu/aim-telemetry-overlay.git
cd aim-telemetry-overlay
uv venv
source .venv/bin/activate
uv pip install -e ".[dev]"
```

### クイックスタート

#### 1. カラム・ラップ一覧の確認（`--inspect`）
```bash
aim-overlay path/to/session.csv --inspect
# .xrk / .xrz ファイルもそのまま指定できます
aim-overlay path/to/session.xrk --inspect
```

#### 2. 1フレームの事前プレビュー（`--preview`）
```bash
# 完全透過PNGとして出力
aim-overlay samples/sample_tsukuba_aim.csv --preview 165.0 -o preview.png

# 視認性確認用にダーク背景（または checkerboard）合成で出力
aim-overlay samples/sample_tsukuba_aim.csv --preview 165.0 --preview-bg dark -o preview_dark.png
```

#### 3. WebUI の起動（`--web`）
```bash
aim-overlay --web
# または
aim-overlay-web --port 8765
```
起動後、ブラウザで `http://127.0.0.1:8765` を開いてファイル読込・設定調整・ライブプレビュー・動画出力を行えます。

#### 4. オーバーレイ動画の生成
```bash
# デフォルト: Apple ProRes 4444 透過動画 (.mov / VideoToolbox ハードウェアエンコード)
aim-overlay session.csv -c config.json -o overlay.mov

# .xrk ファイルからの直接出力
aim-overlay session.xrk -c config.json -o overlay.mov

# 特定ラップのみ切り出し（直前・ベストラップ履歴と通過後ホールドを維持）
aim-overlay session.csv -c config.json --lap 2 -o lap2.mov

# 秒数区間・4K解像度・60fps 指定
aim-overlay session.csv -c config.json --start 101.86 --end 104.86 --fps 60 --resolution 3840x2160 -o clip_4k.mov

# 軽量な VP9 透過 WebM (.webm)
aim-overlay session.csv -f webm -o overlay.webm

# クロマキー用グリーンバック MP4 (.mp4, #00FF00)
aim-overlay session.csv -f greenscreen -o overlay_green.mp4

# ソフトウェアエンコード（prores_ks / libx264）を明示的に使用する場合
aim-overlay session.csv -c config.json --sw -o overlay_sw.mov
```

### 設定ファイル（`config.json`）

`config.example.json` をコピーして必要に応じて編集してください。

```json
{
  "channels": {
    "speed": "GPS Speed",
    "rpm": "RPM",
    "water_temp": "Water Temp",
    "throttle": "Throttle Pos",
    "brake": "Brake Press",
    "gear": "Gear",
    "lat_acc": "LatAcc",
    "lon_acc": "LonAcc"
  },
  "beacon_markers": null,
  "throttle_min": 0.0,
  "throttle_max": 100.0,
  "brake_max": 80.0,
  "rpm_max": 8500,
  "rpm_redline": 7500,
  "water_temp_warn": 100.0,
  "g_max": 1.5,
  "invert_lat_acc": false,
  "invert_lon_acc": false,
  "show_g_meter": true,
  "min_valid_lap_sec": 30.0,
  "lap_hold_sec": 5.0,
  "fps": 59.94,
  "width": 1920,
  "height": 1080,
  "lap_hud_position": "top-left",
  "font_path": null,
  "workers": null,
  "allow_missing_channels": false
}
```

- `brake_max`: ブレーキ油圧センサー（例: `0〜80 bar` や `0〜1000 psi`）の値を `0〜100%` に正規化します。
- `throttle_min` / `throttle_max`: アクセルセンサーの最小・最大値（例: OBDII `OBDII_PPS` の `8〜144%`）を `0〜100%` に正規化します。
- `beacon_markers`: CSV/XRK のビーコン時刻を上書きする場合に累積秒数の配列（例: `[38.40, 101.86, 163.31]`）を指定します。

### ディレクトリ構成

```text
aim-telemetry-overlay/
├── pyproject.toml
├── config.example.json
├── README.md
├── scripts/
│   └── generate_sample_csv.py   # 複数ラップ・Beacon Markers付きダミーCSV生成スクリプト
├── src/
│   └── aim_overlay/
│       ├── config.py            # Pydantic設定モデル・チャンネル候補定義
│       ├── parser.py            # CSV & XRK/XRZパーサー・Beacon解析・正規化
│       ├── lap_timer.py         # ラップ状態機械・ホールド制御・リサンプリング
│       ├── renderer.py          # 2xSSキャッシュRGBA HUD描画・並列クロップ生成
│       ├── encoder.py           # FFmpeg標準入力パイプ出力 (VideoToolbox / SW)
│       ├── web.py               # FastAPI WebUIバックエンド・ジョブ管理
│       ├── static/index.html    # WebUIフロントエンド
│       └── cli.py               # CLIエントリポイント
└── tests/                       # pytest ユニットテスト
```

### 開発・テスト

```bash
# サンプル用AiM CSVの生成
python scripts/generate_sample_csv.py -o samples/sample_tsukuba_aim.csv

# ユニットテストの実行
pytest -v
```

### ライセンス

このプロジェクトは [MIT License](LICENSE) のもとで公開されています。
