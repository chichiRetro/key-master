# KEY MASTER

ライブ音源が原曲から **何半音ずれているか（+2 / −1 / ±0 …）** を自動で判定するツールです。1 曲だけのキー分析（例: `Bb major`、平行調 `Gm`）もできます。
YouTube のリンクでも音源ファイルでも使えて、複数曲をまとめて並列で処理します。原曲キーとライブのキー（例: `C → Bb`）も表示します。

## ダウンロード（Windows / Mac）

**[Releases](https://github.com/chichiRetro/key-master/releases/latest)** から、お使いの PC に合うファイルをダウンロードしてください。

| PC | ファイル |
|---|---|
| Windows | `KeyMaster-Windows.zip` |
| Mac（M1〜M4 など Apple シリコン） | `KeyMaster-Mac-AppleSilicon.zip` |
| Mac（Intel） | `KeyMaster-Mac-Intel.zip` |

解凍して **KeyMaster.exe**（Mac は **KeyMaster.app**）を開くと、ブラウザに画面が出ます。インストールや Python は不要です。

> 初回に警告が出た場合
> - **Windows**:「Windows によって PC が保護されました」→「詳細情報」→「実行」
> - **Mac**:「開けません」と出たら、システム設定 → プライバシーとセキュリティ →「このまま開く」
>
> 詳しくは同梱の「はじめにお読みください.txt」を見てください。

## ブラウザ版（インストール不要・音源ファイルのみ）

https://chichiretro.github.io/key-master/ を開けば、音源ファイル同士の判定はブラウザだけでできます（音声はどこにも送信されません）。YouTube リンクを使うには、上のアプリ版をお使いください。

## 使い方

1. **01 ライブ**: 音源をドロップするか、YouTube リンクを貼ります（ファイル名順に並びます）。
2. **02 原曲**: 同じ順で音源をドロップするか、YouTube リンクを貼ります。
   - 原曲が 1 曲だけなら、ライブ全部と比べます。
   - ライブが YouTube リンクなら空欄でも構いません。原曲を自動で探し、「自動」と表示します。
3. **CHECK** を押します。右の数字が答えで、`-2` は原曲より 2 つ下げ、`+1` は 1 つ上げです。

- 上の切り替えで **単曲のキー** を選ぶと、入れた曲それぞれのキー・平行調・チューニングのずれを表示します（比較モードで原曲が空の行も自動でキー表示）。
- 画面右上の **EN / JP** で英語と日本語を切り替えられます。
- 各行の枠には、ファイルのドロップや、YouTube リンクのドラッグ・貼り付けもできます。
- **要確認** が付いた曲は判定に自信がないので、耳で確かめてください。
- 結果は **CSV保存** で保存できます。
- 右上の **終了** を押すか、タブを閉じれば 1 分ほどで自動終了します。

## しくみ

1. yt-dlp で YouTube の音声を取得し、ffmpeg でモノラル 11.025kHz に変換します（ファイルの場合も同様）。
2. 曲全体のスペクトルのピークから、チューニングのずれ（A=440Hz からのセント差）を推定します。
3. 12 音のクロマ（各音名の強さの分布）を作ります。MC や無音など音量の小さい区間は除外します。
4. 原曲のクロマを 0〜11 半音ずらして、ライブと最もよく一致する量を「キー差」とします。
5. 原曲キーは Krumhansl–Kessler のキープロファイルで推定します。

**注意**
- `±6` は上げたのか下げたのか区別できません。
- 原曲キーの推定では平行調（C と Am など）を取り違えることがあります。キー差はこの影響を受けません。
- メドレー、大幅なアレンジ違い、転調の多い曲は精度が下がります。

## ソースから動かす（開発者向け）

Python 3.10 以上が必要です。

```bash
# Windows: start_windows.bat ／ Mac: start_mac.command
pip install -r requirements.txt
python keymaster.py                      # 画面を起動
python keymaster.py batch list.txt -o result.csv -j 4   # コマンドラインで一括処理
```

`batch` の入力形式（1 行 = 1 グループ）は次のとおりです。

```
原曲 > ライブ ライブ ...     原曲とライブを指定（URL かファイルパス）
原曲 ライブ ...              先頭が原曲、残りがライブ
ライブURL                    原曲を自動検索
```

### ビルド

`v*` のタグを push すると、GitHub Actions が Windows / Mac（Apple シリコン・Intel）版をビルドして Releases に置きます（`.github/workflows/build.yml`）。
手元でビルドする場合は `pip install pyinstaller` のあと `pyinstaller keymaster.spec` を実行します。

## ファイル構成

```
index.html        画面（HTML / CSS / JS。フォント埋め込み済み）
keymaster.py      エンジン（取得 / 解析 / ローカルサーバ / CLI）
keymaster.spec    PyInstaller 設定
assets/           アイコン
docs/             配布物に同梱する説明書
.github/workflows ビルド用ワークフロー
```

同梱フォント: Chakra Petch / Saira Condensed / Rajdhani / JetBrains Mono（SIL Open Font License 1.1）
