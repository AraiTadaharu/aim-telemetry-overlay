# AiM Telemetry Overlay CLI (`aim-overlay`)

AiM社製データロガー（RaceStudio 3からエクスポートしたCSVファイル）を入力とし、DaVinci Resolve等の動画編集ソフトで車載映像に重ねて使用できる**透過背景（アルファチャンネル付き）テレメトリ・オーバーレイ動画**を生成するmacOS向けCLIツールです。

中間PNGファイルをディスクに大量生成せず、メモリ上で描画したRGBAフレームを `ffmpeg` の標準入力（`pipe:0`）へ並列パイプ転送することで高速にエンコードします。

---

## ディレクトリ構成

```text
aim-telemetry-overlay/
├── pyproject.toml
├── config.example.json
├── README.md
├── scripts/
│   └── generate_sample_csv.py   # 複数ラップ・Beacon Markers付きダミーCSV生成スクリプト
├── src/
│   └── aim_overlay/
│       ├── config.py            # Pydantic設定バリデーション・チャンネル候補定義
│       ├── parser.py            # RaceStudio 3 CSVパーサー・Beacon解析・自動マッピング
│       ├── lap_timer.py         # ラップ状態算出（OUT/LAP N, Hold, Best）＆リサンプリング補間
│       ├── renderer.py          # Pillow RGBA HUD描画・静的背景キャッシュ・並列フレーム生成
│       ├── encoder.py           # ffmpeg subprocess パイプ連携 (prores / webm / greenscreen)
│       └── cli.py               # CLIエントリポイント
└── tests/                       # pytest ユニットテスト
```

---

## 動作要件・インストール手順

### 1. システム要件
- macOS（Apple Silicon / Intel）
- Python 3.11 以上
- `ffmpeg`

### 2. `ffmpeg` のインストール
Homebrew を使ってインストールしてください（`prores_ks`, `libvpx-vp9`, `libx264` が含まれます）。

```bash
brew install ffmpeg
```

### 3. Python 環境のセットアップ（`uv` または `venv`）

#### `venv` を使用する場合
```bash
cd aim-telemetry-overlay
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

#### `uv` を使用する場合
```bash
cd aim-telemetry-overlay
uv venv
source .venv/bin/activate
uv pip install -e ".[dev]"
```

---

## 使い方（推奨ワークフロー）

### Step 1: `--inspect` でCSVのカラム・ラップ一覧を確認する
まず入力CSVの構造、サンプリングレート、自動マッピングされたチャンネル、検出されたラップ一覧を確認します。

```bash
aim-overlay path/to/session.csv --inspect
```

出力例：
- `Mapped Required Channels`: `speed`, `rpm`, `water_temp`, `throttle`, `brake`, `gear` の対応関係
- `Columns & Statistics`: 全カラムの単位・最小/最大値
- `Detected Laps`: 各ラップの開始/終了時刻、ラップタイム、`BEST LAP` 判定

### Step 2: 必要に応じて `config.json` を作成する
`config.example.json` をコピーし、カラム名やブレーキ最大値（油圧センサーの `bar` / `psi` 等）、レブリミット等を調整します。

```json
{
  "channels": {
    "speed": "GPS Speed",
    "rpm": "RPM",
    "water_temp": "Water Temp",
    "throttle": "Throttle Pos",
    "brake": "Brake Press",
    "gear": "Gear"
  },
  "beacon_markers": null,
  "brake_max": 80.0,
  "rpm_max": 8500,
  "rpm_redline": 7500,
  "water_temp_warn": 100.0,
  "min_valid_lap_sec": 30.0,
  "lap_hold_sec": 5.0,
  "fps": 59.94,
  "width": 1920,
  "height": 1080,
  "lap_hud_position": "top-left",
  "font_path": null
}
```

- **ブレーキ正規化 (`brake_max`)**: 例えばブレーキ油圧が `0〜80 bar` で記録されている場合、`"brake_max": 80.0` と指定すると 0〜100% に自動正規化されます。
- **手動ビーコン (`beacon_markers`)**: CSVに `Beacon Markers` がない／上書きしたい場合は `[38.40, 101.86, 163.31]` のように累積秒数リストを指定できます。

### Step 3: `--preview` で1フレームだけ事前確認する
動画全体のエンコード前に、任意の時刻（秒）のPNGを即座に出力してレイアウトを確認できます。

```bash
# 完全透過PNGとして出力
aim-overlay session.csv -c config.json --preview 164.5 -o preview_hold.png

# 視認性確認用にチェッカーボード背景合成で出力する場合
aim-overlay session.csv -c config.json --preview 164.5 --preview-bg checkerboard -o preview_check.png
```

### Step 4: WebUI で対話的に操作する場合（オプション）

ブラウザからファイルアップロード・チャンネル設定・タイムラインシークによるライブプレビュー・動画書き出しを行えます。

```bash
aim-overlay --web
# または
aim-overlay-web --port 8765
```
起動後、ブラウザで `http://127.0.0.1:8765` を開いてください。

---

### Step 5: オーバーレイ動画を生成する

> `.csv` だけでなく、AiM ネイティブの `.xrk` / `.xrz` ファイルも直接入力できます。また Apple Silicon / macOS ではデフォルトで Apple VideoToolbox ハードウェアエンコーダー（`prores_videotoolbox` / `h264_videotoolbox`）を使用します（ソフトウェアエンコードに切り替えたい場合は `--sw` を指定してください）。

```bash
# 1. デフォルト: Apple ProRes 4444 透過動画 (.mov / VideoToolbox ハードウェア) - DaVinci Resolve 推奨
aim-overlay session.csv -c config.json -o overlay_prores.mov

# .xrk 入力例（ハードウェアエンコード標準有効）
aim-overlay session.xrk -c config.json -o overlay_prores.mov

# ソフトウェアエンコード（prores_ks / libx264）を使いたい場合
aim-overlay session.csv -c config.json --sw -o overlay_prores_sw.mov

# 2. 特定のラップだけを切り出して生成（ラップ履歴・直前/ベストタイム・通過後ホールドは維持）
aim-overlay session.csv -c config.json --lap 2 -o lap2_overlay.mov

# 3. 開始〜終了秒数とフレームレート・4K解像度を指定
aim-overlay session.csv -c config.json --start 101.86 --end 104.86 --fps 60 --resolution 3840x2160 -o clip_4k.mov

# 4. 軽量な VP9 透過 WebM (.webm)
aim-overlay session.csv -f webm -o overlay.webm

# 5. クロマキー用グリーンバック MP4 (.mp4, #00FF00)
aim-overlay session.csv -f greenscreen -o overlay_green.mp4
```

---

## サンプルデータ生成 & テスト実行

```bash
# ダミーCSVの生成
python scripts/generate_sample_csv.py -o samples/sample_tsukuba_aim.csv

# ユニットテストの実行
pytest -v
```
