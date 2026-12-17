#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
KEY MASTER — ライブ音源が原曲から何半音ずれているかを自動判定

  KeyMaster（アプリ） / python keymaster.py          → ブラウザで画面が開きます
  python keymaster.py batch list.txt -o result.csv   → コマンドラインで一括処理

batch 用の入力（1行 = 1グループ。# はコメント）:
  原曲 > ライブ [ライブ ...]     原曲とライブを指定（URL かファイルパス）
  原曲 ライブ [ライブ ...]       先頭が原曲、残りがライブ
  ライブURL                      原曲は YouTube から自動検索
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.request
import uuid
import webbrowser
import zipfile
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlencode, urlparse, urlunparse

import numpy as np

APP_NAME = "KeyMaster"
VERSION = "1.3.1"
FROZEN = getattr(sys, "frozen", False)
RES_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
EXE_DIR = Path(sys.executable).resolve().parent if FROZEN else Path(__file__).resolve().parent


def _writable(d: Path) -> bool:
    try:
        d.mkdir(parents=True, exist_ok=True)
        t = d / ".write_test"
        t.write_text("ok")
        t.unlink()
        return True
    except Exception:
        return False


def _app_dir() -> Path:
    """アプリと同じ場所（Mac の .app は、その .app が入っているフォルダ）"""
    if FROZEN and sys.platform == "darwin" and EXE_DIR.parent.name == "Contents":
        return EXE_DIR.parents[2]
    return EXE_DIR


def _user_dir() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / APP_NAME


# 一時ファイルはアプリのフォルダの temp/、判定結果のログは logs/ に置く（書けない場所ならユーザーフォルダ）
BASE_DIR = _app_dir() if _writable(_app_dir() / "temp") else _user_dir()
TEMP = BASE_DIR / "temp"
LOGS = BASE_DIR / "logs"
DATA = TEMP
RAW, AUDIO, FEAT, UPLOAD = (TEMP / n for n in ("raw", "audio", "features", "uploads"))
for _d in (RAW, AUDIO, FEAT, UPLOAD, LOGS):
    _d.mkdir(parents=True, exist_ok=True)

SR = 11025          # 解析用サンプルレート
MAX_SEC = 600       # 解析する最大秒数
NOTES = ["C", "Db", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B"]
ANALYSIS_VERSION = 5

# ───────────── 一時ファイルの掃除（音源は判定後に残さない） ─────────────
SETTINGS = TEMP / "settings.json"


def keep_audio() -> bool:
    try:
        return bool(json.loads(SETTINGS.read_text(encoding="utf-8")).get("keep_audio"))
    except Exception:
        return False


def set_keep_audio(v: bool) -> None:
    try:
        SETTINGS.write_text(json.dumps({"keep_audio": bool(v)}), encoding="utf-8")
    except Exception:
        pass


def write_log(items: list[dict], mode: str) -> Path | None:
    """判定結果を logs/ に CSV で残す（音源そのものは残さない）"""
    try:
        p = LOGS / time.strftime(f"keymaster_%Y%m%d_%H%M%S_{'key' if mode == 'key' else 'shift'}.csv")
        with open(p, "w", newline="", encoding="utf-8-sig") as f:
            csv.writer(f).writerows(csv_rows(items))
        return p
    except Exception:
        return None


def purge_cache() -> int:
    """ダウンロード・取り込んだ音源、変換した wav、解析データを全部消す（設定ファイルとログは残す）"""
    n = 0
    for d in (RAW, AUDIO, FEAT, UPLOAD):
        for p in list(d.iterdir()) if d.exists() else []:
            try:
                if p.is_dir():
                    shutil.rmtree(p, ignore_errors=True)
                else:
                    p.unlink()
                n += 1
            except Exception:
                pass
    UPLOAD_NAMES.clear() if "UPLOAD_NAMES" in globals() else None
    return n


# GUI 起動（コンソールなし）のときは標準出力をログファイルへ
if sys.stdout is None or sys.stderr is None:
    _log = open(LOGS / "keymaster.log", "a", encoding="utf-8", buffering=1)
    sys.stdout = sys.stdout or _log
    sys.stderr = sys.stderr or _log

# 同梱の deno（YouTube の署名解読に yt-dlp が使う）を PATH に追加
for _cand in (EXE_DIR, RES_DIR, EXE_DIR / "bin", RES_DIR / "bin"):
    if (_cand / ("deno.exe" if os.name == "nt" else "deno")).exists():
        os.environ["PATH"] = str(_cand) + os.pathsep + os.environ.get("PATH", "")
        break

# Windows でコンソール窓を出さずに子プロセスを起動
_NO_WINDOW = {"creationflags": 0x08000000} if os.name == "nt" else {}


# ───────────────────────────── ffmpeg ─────────────────────────────

def ffmpeg_bin() -> str:
    for c in (EXE_DIR, RES_DIR, EXE_DIR / "bin", RES_DIR / "bin"):
        p = c / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
        if p.exists():
            return str(p)
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        raise RuntimeError("ffmpeg が見つかりません")


def run_ffmpeg(args: list[str]) -> None:
    p = subprocess.run([ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-y", *args],
                       capture_output=True, text=True, errors="replace", **_NO_WINDOW)
    if p.returncode != 0:
        raise RuntimeError("音声を読めません: " + (p.stderr.strip()[-200:] or "ffmpeg error"))


def load_wav(path: Path) -> np.ndarray:
    data = path.read_bytes()
    i = data.find(b"data")
    return np.frombuffer(data[i + 8:], dtype="<i2").astype(np.float32) / 32768.0


def to_wav(src: str, dst: Path) -> None:
    run_ffmpeg(["-i", src, "-vn", "-ac", "1", "-ar", str(SR), "-t", str(MAX_SEC), "-f", "wav", "-acodec", "pcm_s16le", str(dst)])


# ───────────────────────────── yt-dlp ─────────────────────────────

def is_url(s: str) -> bool:
    return bool(re.match(r"https?://", s or ""))


def _ydl(extra: dict | None = None):
    import yt_dlp

    opts = {"quiet": True, "no_warnings": True, "noplaylist": True, "format": "bestaudio/best",
            "outtmpl": str(RAW / "%(id)s.%(ext)s"), "retries": 5, "socket_timeout": 30, "noprogress": True}
    try:
        opts["ffmpeg_location"] = ffmpeg_bin()
    except Exception:
        pass
    if extra:
        opts.update(extra)
    return yt_dlp.YoutubeDL(opts)


def is_playlist_url(u: str) -> bool:
    q = parse_qs(urlparse(u).query)
    return "list" in q and "v" not in q and "youtu.be" not in u


def expand_playlist(u: str) -> list[str]:
    with _ydl({"extract_flat": "in_playlist", "noplaylist": False}) as y:
        info = y.extract_info(u, download=False)
    return [f"https://www.youtube.com/watch?v={e['id']}" for e in (info.get("entries") or []) if e and e.get("id")]


_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock(key: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(key, threading.Lock())


UPLOAD_NAMES: dict[str, str] = {}
AUDIO_EXT = {".mp3", ".m4a", ".aac", ".wav", ".flac", ".ogg", ".oga", ".opus", ".webm", ".mp4", ".m4v", ".mov", ".mkv",
             ".aif", ".aiff", ".wma"}


def natural_key(s: str):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]


# ───────────────────────────── Dropbox ─────────────────────────────

def is_dropbox(u: str) -> bool:
    return bool(re.match(r"https?://(www\.)?dropbox\.com/", u or ""))


def is_dropbox_folder(u: str) -> bool:
    return is_dropbox(u) and bool(re.search(r"/(scl/fo|sh)/", u))


def dropbox_direct(u: str) -> str:
    """共有リンクを直接ダウンロード用（dl=1）に変換"""
    p = urlparse(u)
    q = {k: v[0] for k, v in parse_qs(p.query).items()}
    q["dl"] = "1"
    return urlunparse(p._replace(query=urlencode(q)))


def http_download(url: str, dest: Path) -> tuple[Path, str]:
    """URL を dest に保存し、(保存先, 元のファイル名) を返す"""
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 KeyMaster"})
    with urllib.request.urlopen(req, timeout=120) as r:
        cd = r.headers.get("Content-Disposition", "")
        m = re.search(r"filename\*=UTF-8''([^;]+)", cd) or re.search(r'filename="?([^";]+)"?', cd)
        name = unquote(m.group(1)) if m else unquote(Path(urlparse(r.geturl()).path).name or "audio")
        with open(dest, "wb") as f:
            shutil.copyfileobj(r, f, 1 << 20)
    return dest, name


def fetch_dropbox_folder(direct_url: str, key: str) -> list[str]:
    """フォルダの共有リンク（zip で届く）を展開し、中の音源をファイル名順で返す"""
    folder = UPLOAD / f"dbx_{key}"
    if not folder.exists():
        tmp, _ = http_download(direct_url, RAW / f"dbx_{key}.zip")
        if not zipfile.is_zipfile(tmp):
            raise RuntimeError("Dropbox のフォルダを開けませんでした")
        folder.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(tmp) as z:
            for info in z.infolist():
                name = Path(info.filename).name  # パスは捨ててファイル名だけ（zip slip 対策）
                if info.is_dir() or not name or name.startswith(".") or "__MACOSX" in info.filename:
                    continue
                if Path(name).suffix.lower() in AUDIO_EXT:
                    with z.open(info) as src, open(folder / name, "wb") as dst:
                        shutil.copyfileobj(src, dst)
        tmp.unlink(missing_ok=True)
    files = sorted((f for f in folder.iterdir() if f.is_file()), key=lambda f: natural_key(f.name))
    if not files:
        raise RuntimeError("Dropbox のフォルダに音源がありません")
    for f in files:
        UPLOAD_NAMES[str(f)] = f.stem
    return [str(f) for f in files]


def expand_dropbox(u: str) -> list[str]:
    return fetch_dropbox_folder(dropbox_direct(u), hashlib.sha1(u.encode()).hexdigest()[:12])


def fetch_dropbox_file(u: str, direct_url: str | None = None) -> dict:
    key = "d_" + hashlib.sha1(u.encode()).hexdigest()[:16]
    wav, meta = AUDIO / f"{key}.wav", AUDIO / f"{key}.json"
    with _lock(key):
        if not wav.exists():
            raw, name = http_download(direct_url or dropbox_direct(u), RAW / key)
            if zipfile.is_zipfile(raw):
                raw.unlink(missing_ok=True)
                raise RuntimeError("フォルダのリンクです（そのまま貼れば一括で判定できます）")
            to_wav(str(raw), wav)
            raw.unlink(missing_ok=True)
            meta.write_text(json.dumps({"title": Path(name).stem}, ensure_ascii=False), encoding="utf-8")
    title = json.loads(meta.read_text(encoding="utf-8")).get("title") if meta.exists() else "Dropbox"
    return {"key": key, "title": title, "url": u, "wav": str(wav), "duration": None, "artist": None, "track": None,
            "channel": "Dropbox"}


def fetch_audio(src: str) -> dict:
    """URL かファイルから解析用 wav を用意（キャッシュあり）"""
    if not is_url(src):
        p = Path(src).expanduser()
        if not p.exists():
            raise RuntimeError(f"ファイルが見つかりません: {p.name}")
        st = p.stat()
        key = "f_" + hashlib.sha1(f"{p.resolve()}|{st.st_mtime}|{st.st_size}".encode()).hexdigest()[:16]
        wav = AUDIO / f"{key}.wav"
        with _lock(key):
            if not wav.exists():
                to_wav(str(p), wav)
        return {"key": key, "title": UPLOAD_NAMES.get(str(p), p.stem), "url": "", "wav": str(wav), "duration": None,
                "artist": None, "track": None, "channel": ""}

    if is_dropbox(src):
        return fetch_dropbox_file(src)

    with _ydl() as y:
        info = y.extract_info(src, download=False)
        if info.get("_type") == "playlist":
            ents = [e for e in (info.get("entries") or []) if e]
            if not ents:
                raise RuntimeError("動画が見つかりません")
            info = ents[0]
        vid = str(info.get("id"))
        key = "y_" + re.sub(r"[^A-Za-z0-9_-]", "_", vid)
        meta = {"key": key, "title": info.get("title") or vid, "url": info.get("webpage_url") or src,
                "duration": info.get("duration"), "artist": info.get("artist") or info.get("creator"),
                "track": info.get("track"), "channel": info.get("channel") or info.get("uploader") or ""}
        wav = AUDIO / f"{key}.wav"
        with _lock(key):
            if not wav.exists():
                for old in RAW.glob(f"{vid}.*"):
                    old.unlink(missing_ok=True)
                y.process_info(info)
                raws = [f for f in RAW.glob(f"{vid}.*") if not f.name.endswith(".part")]
                if not raws:
                    raise RuntimeError("ダウンロードに失敗しました")
                to_wav(str(raws[0]), wav)
                for f in raws:
                    f.unlink(missing_ok=True)
    meta["wav"] = str(wav)
    return meta


# ───────────────────── 原曲の自動検索（ライブがURLで原曲が空のとき） ─────────────────────

LIVE_PAT = re.compile(
    r"(live|ライブ|concert|tour|ツアー|公演|武道館|ドーム|dome|arena|アリーナ|stadium|fes\b|festival|フェス|"
    r"unplugged|acoustic|アコースティック|session|セッション|弾き語り|cover|カバー|歌ってみた|reaction|karaoke|"
    r"カラオケ|instrumental|inst\b|off vocal|remix|rehearsal|リハ|\bat\b|from\s|@|tv\b|紅白|生放送|first take|"
    r"sped up|slowed|nightcore)", re.I)
NOISE_PAT = re.compile(r"(official|music\s*video|\bmv\b|\bpv\b|lyric(s)?\s*video|video|full|4k|hd|hq|公式|歌詞付き?)", re.I)


def clean_title(title: str) -> str:
    t = title
    for o, c in ["【】", "[]", "()", "（）", "「」", "『』", "〈〉", "《》"]:
        t = re.sub(re.escape(o) + r"[^" + re.escape(c) + r"]*" + re.escape(c),
                   lambda m: " " if LIVE_PAT.search(m.group(0)) or NOISE_PAT.search(m.group(0)) else " " + m.group(0)[1:-1] + " ", t)
    parts = re.split(r"\s+[-–—/|｜／]\s+", t)
    keep = [p for p in parts if not LIVE_PAT.search(p)]
    t = " ".join(keep) if keep else parts[0]
    t = NOISE_PAT.sub(" ", LIVE_PAT.sub(" ", t))
    t = re.sub(r"\b(19|20)\d{2}\b", " ", re.sub(r"[\"'“”‘’#＃]", " ", t))
    return re.sub(r"\s+", " ", t).strip()


def search_original(live: dict) -> str:
    if live.get("track"):
        q = f"{live.get('artist') or ''} {clean_title(live['track'])}".strip()
    else:
        q = clean_title(live["title"])
        ch = (live.get("channel") or "").replace(" - Topic", "")
        if ch and ch.lower() not in q.lower() and len(q) < 40:
            q = f"{ch} {q}"
    if not q:
        raise RuntimeError("原曲を探せませんでした。原曲を指定してください")
    with _ydl({"extract_flat": True, "noplaylist": False}) as y:
        res = y.extract_info(f"ytsearch10:{q}", download=False)
    best, best_s, dur = None, -1e9, live.get("duration") or 0
    for rank, e in enumerate(res.get("entries") or []):
        if not e or "y_" + str(e.get("id")) == live["key"]:
            continue
        title, ch, d = e.get("title") or "", e.get("channel") or e.get("uploader") or "", e.get("duration") or 0
        s = -10 if LIVE_PAT.search(title) else 0
        s += 6 if ch.endswith("- Topic") else 0
        s += 3 if re.search(r"official|公式|\bmv\b|music video|audio", title, re.I) else 0
        s -= 5 if d and (d < 60 or d > 900) else 0
        s -= abs(d - dur) / 120 if (d and dur) else 0
        s -= rank * 0.4
        if s > best_s:
            best, best_s = e, s
    if not best:
        raise RuntimeError("原曲が見つかりませんでした")
    return f"https://www.youtube.com/watch?v={best['id']}"


# ───────────────────────────── 解析（numpy のみ） ─────────────────────────────

KK_MAJ = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88])
KK_MIN = np.array([6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17])


def _z(v):
    v = np.asarray(v, dtype=float)
    return (v - v.mean()) / (v.std() + 1e-12)


def estimate_key(profile) -> dict:
    p = _z(profile)
    best = (-9.0, 0, "major")
    for mode, prof in (("major", KK_MAJ), ("minor", KK_MIN)):
        b = _z(prof)
        for t in range(12):
            s = float(np.dot(p, np.roll(b, t)) / 12)
            if s > best[0]:
                best = (s, t, mode)
    return {"tonic": best[1], "mode": best[2], "name": f"{NOTES[best[1]]} {best[2]}"}


def analyze_signal(x: np.ndarray) -> dict:
    """スペクトルのピーク → チューニング推定 → 12音クロマ（音量の小さい区間は除外）"""
    N, HOP = 8192, 2048
    if x.size < SR * 5:
        raise RuntimeError("音声が短すぎます")
    win = np.hanning(N).astype(np.float32)
    kmin, kmax = int(55 * N / SR), int(np.ceil(2100 * N / SR))
    n_frames = 1 + (x.size - N) // HOP
    all_m, all_w, all_f, rms = [], [], [], np.zeros(n_frames)
    for s in range(0, n_frames, 256):
        idx = np.arange(s, min(s + 256, n_frames))
        fr = np.lib.stride_tricks.sliding_window_view(x, N)[idx * HOP]
        rms[idx] = np.sqrt((fr.astype(np.float64) ** 2).mean(axis=1))
        mag = np.abs(np.fft.rfft(fr * win, axis=1))[:, kmin - 1:kmax + 2]
        a, b, c = mag[:, :-2], mag[:, 1:-1], mag[:, 2:]
        thr = mag.max(axis=1, keepdims=True) * 0.03
        pk = (b > thr) & (b > a) & (b >= c)
        fi, ki = np.nonzero(pk)
        A, B, C = a[fi, ki], b[fi, ki], c[fi, ki]
        d = A - 2 * B + C
        p = np.where(d != 0, 0.5 * (A - C) / np.where(d != 0, d, 1), 0)
        freq = (ki + kmin + p) * SR / N
        all_m.append(69 + 12 * np.log2(freq / 440.0))
        all_w.append(B)
        all_f.append(idx[fi])
    m, w, f = np.concatenate(all_m), np.concatenate(all_w), np.concatenate(all_f)
    dev = m - np.round(m)
    tuning = float(np.arctan2((w * np.sin(2 * np.pi * dev)).sum(), (w * np.cos(2 * np.pi * dev)).sum()) / (2 * np.pi))
    thr = np.sort(rms)[int(len(rms) * 0.3)]
    pc = np.mod(np.round(m - tuning).astype(int), 12)
    chroma = np.zeros((n_frames, 12))
    np.add.at(chroma, (f, pc), w)
    mx = chroma.max(axis=1, keepdims=True)
    ok = (rms > thr) & (mx[:, 0] > 0)
    prof = (chroma[ok] / mx[ok] * rms[ok, None]).sum(axis=0)
    prof = prof / (prof.max() or 1)
    chn = np.where(mx > 0, chroma / np.where(mx > 0, mx, 1), 0)
    return {"v": ANALYSIS_VERSION, "profile": [round(float(v), 5) for v in prof], "tuning": round(tuning, 4),
            "key": estimate_key(prof), "seconds": round(x.size / SR, 1),
            "ch": np.round(chn, 3).tolist(), "rms": np.round(rms, 5).tolist(), "thr": float(thr), "hop": HOP / SR}


def seg_keys(f: dict):
    """繋がった音源・転調の検出：前後30秒のクロマの変化点で区切り、キーが変わる箇所だけ返す"""
    ch, rms, thr, hop = np.asarray(f["ch"]), np.asarray(f["rms"]), f["thr"], f["hop"]
    n = len(rms)
    if n * hop < 150:
        return None
    w = np.where(rms > thr, rms, 0)[:, None] * ch
    cum = np.vstack([np.zeros(12), np.cumsum(w, axis=0)])
    prof = lambda a, b: cum[min(n, max(0, b))] - cum[min(n, max(0, a))]
    W, S, gap = round(30 / hop), max(1, round(2 / hop)), round(45 / hop)
    nov = [(fr, 1 - float(np.dot(_z(prof(fr - W, fr)), _z(prof(fr, fr + W))) / 12)) for fr in range(W, n - W + 1, S)]
    peaks = [nov[i] for i in range(len(nov)) if nov[i][1] > 0.12 and (i == 0 or nov[i][1] >= nov[i - 1][1])
             and (i == len(nov) - 1 or nov[i][1] >= nov[i + 1][1])]
    cut = []
    for fr, d in sorted(peaks, key=lambda x: -x[1]):
        if all(abs(c - fr) >= gap for c in cut):
            cut.append(fr)
    bounds = [0, *sorted(cut), n]
    segs = []
    for a, b in zip(bounds, bounds[1:]):
        k = estimate_key(prof(a, b))
        if segs and segs[-1]["key"]["tonic"] == k["tonic"] and segs[-1]["key"]["mode"] == k["mode"]:
            segs[-1]["e"] = b
            segs[-1]["key"] = estimate_key(prof(segs[-1]["s"], b))
        else:
            segs.append({"s": a, "e": b, "key": k})
    if len(segs) < 2:
        return None
    return [{"t": round(g["s"] * hop, 1), "key": g["key"]} for g in segs]


_TRI = []
for _r in range(12):
    for _q in ((0, 4, 7), (0, 3, 7)):
        _v = np.full(12, -0.25)
        _v[[(_r + i) % 12 for i in _q]] = 1
        _v = _v - _v.mean()
        _TRI.append(_v / np.linalg.norm(_v))
_TRI = np.array(_TRI)


def _seq(f: dict, k: int) -> np.ndarray:
    ch, rms, thr = np.asarray(f["ch"]), np.asarray(f["rms"]), f["thr"]
    n = len(rms)
    G = max(4, -(-n // 600))
    out = []
    for s0 in range(0, n - G + 1, G):
        q = rms[s0:s0 + G]
        m = q > thr
        if not m.any():
            continue
        v = np.roll((ch[s0:s0 + G][m] * q[m, None]).sum(axis=0), k)
        v = v - v.mean()
        out.append(v / (np.linalg.norm(v) or 1))
    return np.array(out)


def _trans(seq: np.ndarray) -> np.ndarray:
    lab = (seq @ _TRI.T).argmax(axis=1)
    sm = [np.bincount(lab[max(0, i - 2):i + 3]).argmax() for i in range(len(lab))]
    runs = [x for i, x in enumerate(sm) if i == 0 or x != sm[i - 1]]
    v = np.zeros(24 * 24)
    for a, b in zip(runs, runs[1:]):
        v[a * 24 + b] += 1
    return v


def same_song(o: dict, l: dict, shift: int):
    """コード遷移（C→G→Am…）の頻度を比べて、同じ曲らしさ（0〜1）を返す"""
    a, b = _seq(o, shift % 12), _seq(l, 0)
    if len(a) < 10 or len(b) < 10:
        return None
    va, vb = _trans(a), _trans(b)
    na, nb = np.linalg.norm(va), np.linalg.norm(vb)
    return float(va @ vb / (na * nb)) if na and nb else 0.0


def compare(o: dict, l: dict) -> dict:
    """原曲→ライブの移調量（半音）。ライブ = 原曲を k 半音上げたもの"""
    po, pl = _z(o["profile"]), _z(l["profile"])
    sc = [float(np.dot(np.roll(po, k), pl) / 12) for k in range(12)]
    order = sorted(range(12), key=lambda k: -sc[k])
    k, best, second = order[0], sc[order[0]], sc[order[1]]
    total = ((k + l["tuning"] - o["tuning"] + 6) % 12) - 6
    semis = int(round(total))
    semis = 6 if semis == -6 else semis
    conf = "HIGH" if best > 0.85 and best - second > 0.12 else ("MID" if best > 0.65 and best - second > 0.05 else "LOW")
    return {"shift": semis, "cents": int(round((total - round(total)) * 100)), "score": round(best, 3), "conf": conf,
            "label": "±0" if semis == 0 else ("±6" if abs(semis) == 6 else f"{semis:+d}")}


# ───────────────────────────── バッチ実行 ─────────────────────────────

class Engine:
    def __init__(self, workers: int = 3):
        self.pool = ThreadPoolExecutor(max_workers=max(1, workers))
        self.feat: dict[str, object] = {}
        self.feat_lock = threading.Lock()
        self.batches: dict[str, dict] = {}

    def features(self, meta: dict) -> dict:
        fp = FEAT / f"{meta['key']}.json"
        if fp.exists():
            d = json.loads(fp.read_text(encoding="utf-8"))
            if d.get("v") == ANALYSIS_VERSION:
                return d
        with self.feat_lock:
            ev = self.feat.get(meta["key"])
            owner = ev is None
            if owner:
                ev = self.feat[meta["key"]] = {"e": threading.Event(), "r": None, "x": None}
        if owner:
            try:
                ev["r"] = analyze_signal(load_wav(Path(meta["wav"])))
                fp.write_text(json.dumps(ev["r"]), encoding="utf-8")
            except Exception as e:
                ev["x"] = e
            finally:
                ev["e"].set()
                with self.feat_lock:
                    self.feat.pop(meta["key"], None)
        ev["e"].wait()
        if ev["x"]:
            raise ev["x"]
        return ev["r"]

    def submit(self, pairs: list[dict], auto: bool = True, on_done=None, mode: str = "cmp") -> str:
        bid = uuid.uuid4().hex[:10]
        items = [{"idx": i + 1, "live_src": p["live"], "orig_src": p.get("orig"), "status": "queued", "stage": "待機中",
                  "orig": None, "live": None, "result": None, "error": None, "pair": p.get("pair", i), "sub": p.get("sub", 0),
                  "pre_error": p.get("error")} for i, p in enumerate(pairs)]
        b = self.batches[bid] = {"id": bid, "items": items, "state": "running"}

        def run():
            futs = [self.pool.submit(self._item, it, auto, on_done, mode) for it in items]
            for f in futs:
                f.result()
            write_log(items, mode)
            b["state"] = "done"
            if not keep_audio() and not any(x["state"] == "running" for x in self.batches.values()):
                purge_cache()

        threading.Thread(target=run, daemon=True).start()
        return bid

    def _item(self, it: dict, auto: bool, on_done, mode: str = "cmp"):
        try:
            if it.get("pre_error"):
                raise RuntimeError(it["pre_error"])
            it["status"], it["stage"] = "running", "取得中"
            lm = fetch_audio(it["live_src"])
            it["live"] = {k: lm[k] for k in ("title", "url")}
            src = it["orig_src"]
            if mode == "key" or (not src and not (auto and is_url(it["live_src"]))):
                # 単曲のキー分析
                it["stage"] = "解析中"
                lf = self.features(lm)
                it["live"]["key"] = lf["key"]
                it["single"] = {"key": lf["key"], "tuning": int(round(lf["tuning"] * 100)), "segs": seg_keys(lf),
                                "dur": round(len(lf["rms"]) * lf["hop"], 1)}
                it["status"], it["stage"] = "done", "完了"
                if on_done:
                    on_done(it)
                return
            if not src:
                it["stage"] = "原曲を検索中"
                src = search_original(lm)
                it["orig_auto"] = True
            it["stage"] = "取得中"
            om = fetch_audio(src)
            it["orig"] = {"title": om["title"], "url": om["url"], "auto": bool(it.get("orig_auto"))}
            it["stage"] = "解析中"
            of, lf = self.features(om), self.features(lm)
            it["orig"]["key"], it["live"]["key"] = of["key"], lf["key"]
            it["result"] = compare(of, lf)
            ss = same_song(of, lf, it["result"]["shift"])
            it["result"]["match"] = None if ss is None else ("diff" if ss < 0.5 else ("maybe" if ss < 0.65 else "ok"))
            it["status"], it["stage"] = "done", "完了"
        except Exception as e:
            msg = str(e).splitlines()[0] if str(e) else e.__class__.__name__
            msg = re.sub(r"^ERROR:\s*(\[[^\]]+\]\s*)?[\w-]+:\s*", "", msg)
            if re.search(r"proxy|connect|getaddrinfo|timed out|Unable to download|HTTP Error 5", msg, re.I):
                msg = "YouTube に接続できませんでした（ネット接続を確認）"
            elif re.search(r"Sign in|confirm your age|age-restricted|Private video|unavailable|removed|copyright", msg, re.I):
                msg = "この動画は取得できません（非公開・年齢制限など）"
            it["error"] = msg[:300]
            it["status"], it["stage"] = "error", "エラー"
            it["trace"] = traceback.format_exc()[-1200:]
        if on_done:
            on_done(it)


def csv_rows(items: list[dict]) -> list[list]:
    rows = [["#", "ライブ", "ライブURL", "原曲", "原曲URL", "自動検索", "キー差(半音)", "原曲キー", "ライブのキー", "判定", "キーの変化", "エラー"]]
    for it in items:
        o, l, r = it.get("orig") or {}, it.get("live") or {}, it.get("result") or {}
        if it.get("single"):
            k = it["single"]["key"]
            rows.append([it["idx"], l.get("title", ""), l.get("url") or (it["live_src"] if is_url(it["live_src"]) else ""),
                         "", "", "", "", "", k["name"], "",
                         " → ".join(f"{int(g['t'] // 60)}:{int(g['t'] % 60):02d} {g['key']['name']}" for g in (it["single"].get("segs") or [])),
                         it.get("error") or ""])
            continue
        ok = o.get("key")
        lk = f"{NOTES[(ok['tonic'] + r['shift']) % 12]} {ok['mode']}" if ok and r else ""
        rows.append([it["idx"], l.get("title", ""), l.get("url") or (it["live_src"] if is_url(it["live_src"]) else ""),
                     o.get("title", ""), o.get("url", ""), "yes" if o.get("auto") else "", r.get("label", ""),
                     ok["name"] if ok else "", lk,
                     "別の曲かも" if r.get("match") == "diff" else ("要確認" if r.get("conf") == "LOW" or r.get("match") == "maybe" else ""),
                     "", it.get("error") or ""])
    return rows


# ───────────────────────────── ローカルサーバ ─────────────────────────────

ENGINE: Engine | None = None
LAST_PING = [0.0]
STARTED = time.time()


class Handler(BaseHTTPRequestHandler):
    server_version = f"KeyMaster/{VERSION}"

    def log_message(self, *a):
        pass

    def _send(self, code, body: bytes, ctype, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def do_GET(self):
        u = urlparse(self.path)
        try:
            if u.path in ("/", "/index.html"):
                return self._send(200, (RES_DIR / "index.html").read_bytes(), "text/html; charset=utf-8")
            if u.path == "/api/health":
                return self._json({"app": APP_NAME, "version": VERSION, "keep": keep_audio()})
            if u.path == "/api/ping":
                LAST_PING[0] = time.time()
                return self._json({"ok": True})
            if u.path.startswith("/api/batch/"):
                parts = u.path.split("/")
                b = ENGINE.batches.get(parts[3])
                if not b:
                    return self._json({"error": "not found"}, 404)
                if len(parts) > 4 and parts[4] == "csv":
                    buf = io.StringIO()
                    csv.writer(buf).writerows(csv_rows(b["items"]))
                    return self._send(200, buf.getvalue().encode("utf-8-sig"), "text/csv; charset=utf-8",
                                      {"Content-Disposition": 'attachment; filename="keymaster_result.csv"'})
                return self._json({"state": b["state"], "items": [{k: v for k, v in i.items() if k != "trace"} for i in b["items"]]})
            self._json({"error": "not found"}, 404)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            self._json({"error": str(e)}, 500)

    def do_POST(self):
        u = urlparse(self.path)
        try:
            if u.path == "/api/upload":
                name = parse_qs(u.query).get("name", ["audio"])[0]
                ext = re.sub(r"[^a-z0-9]", "", Path(name).suffix.lower())[:6] or "bin"
                left, h = int(self.headers.get("Content-Length") or 0), hashlib.sha1()
                tmp = UPLOAD / f"tmp_{uuid.uuid4().hex}"
                with open(tmp, "wb") as f:
                    while left > 0:
                        chunk = self.rfile.read(min(1 << 20, left))
                        if not chunk:
                            break
                        h.update(chunk)
                        f.write(chunk)
                        left -= len(chunk)
                dst = UPLOAD / f"{h.hexdigest()[:16]}.{ext}"
                tmp.unlink() if dst.exists() else tmp.replace(dst)
                UPLOAD_NAMES[str(dst)] = Path(name).stem
                return self._json({"path": str(dst)})
            data = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            if u.path == "/api/run":
                pairs = []
                for pi, p in enumerate(data.get("pairs", [])):
                    live = (p.get("live") or "").strip()
                    if not live:
                        continue
                    orig = (p.get("orig") or "").strip() or None
                    try:
                        if is_url(live) and is_playlist_url(live):
                            exp = [{"live": v, "orig": orig} for v in expand_playlist(live)]
                        elif is_dropbox_folder(live):
                            lives = expand_dropbox(live)
                            origs = expand_dropbox(orig) if orig and is_dropbox_folder(orig) else None
                            exp = [{"live": v, "orig": (origs[i] if origs and i < len(origs) else (None if origs else orig))}
                                   for i, v in enumerate(lives)]
                        else:
                            exp = [{"live": live, "orig": orig}]
                    except Exception as e:  # 展開に失敗した行はエラーとして返す
                        exp = [{"live": live, "orig": orig, "error": str(e).splitlines()[0][:200]}]
                    pairs += [dict(x, pair=pi, sub=j) for j, x in enumerate(exp)]
                if not pairs:
                    return self._json({"error": "ライブがありません"}, 400)
                if "keep" in data:
                    set_keep_audio(bool(data.get("keep")))
                mode = "key" if data.get("mode") == "key" else "cmp"
                return self._json({"id": ENGINE.submit(pairs, bool(data.get("auto", True)), mode=mode)})
            if u.path == "/api/quit":
                self._json({"ok": True})
                threading.Timer(0.3, shutdown).start()
                return
            if u.path == "/api/purge":
                busy = any(b["state"] == "running" for b in ENGINE.batches.values())
                return self._json({"ok": not busy, "removed": 0 if busy else purge_cache()})
            self._json({"error": "not found"}, 404)
        except Exception as e:
            self._json({"error": str(e)}, 500)


def shutdown():
    """終了時：音源を残す設定でなければ一時ファイルを消してから終了"""
    if not keep_audio():
        purge_cache()
    os._exit(0)


def _watchdog():
    """ブラウザのタブが閉じられたら（ping が途絶えたら）終了"""
    while True:
        time.sleep(5)
        busy = any(b["state"] == "running" for b in ENGINE.batches.values())
        if LAST_PING[0] and time.time() - LAST_PING[0] > 60 and not busy:
            shutdown()
        if not LAST_PING[0] and time.time() - STARTED > 600:
            shutdown()


def _existing(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=1) as r:
            return json.load(r).get("app") == APP_NAME
    except Exception:
        return False


def serve(port: int = 8765, workers: int = 3, open_browser: bool = True):
    global ENGINE
    if _existing(port):  # すでに起動中ならブラウザを開くだけ
        webbrowser.open(f"http://127.0.0.1:{port}/")
        return
    ENGINE = Engine(workers)
    if not keep_audio():
        purge_cache()  # 前回の残り（強制終了など）を掃除
    old = _user_dir()  # 旧バージョンの保存場所に残った音源も掃除
    if old != BASE_DIR:
        for n in ("raw", "audio", "features", "uploads"):
            shutil.rmtree(old / n, ignore_errors=True)
    try:
        httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError:
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = f"http://127.0.0.1:{port}/"
    print(f"KEY MASTER {VERSION}  →  {url}\n（ブラウザのタブを閉じると自動で終了します）", flush=True)
    threading.Thread(target=_watchdog, daemon=True).start()
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        shutdown()


# ───────────────────────────── CLI ─────────────────────────────

def parse_batch(text: str) -> list[dict]:
    pairs = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        toks = lambda s: [a or b for a, b in re.findall(r'"([^"]+)"|(\S+)', s)]
        if re.search(r"=>|>|＞", line):
            left, right = re.split(r"\s*(?:=>|>|＞)\s*", line, maxsplit=1)
            o = toks(left)
            pairs += [{"live": l, "orig": o[0] if o else None} for l in toks(right)]
        else:
            t = toks(line)
            pairs += [{"live": t[0], "orig": None}] if len(t) == 1 else [{"live": l, "orig": t[0]} for l in t[1:]]
    out = []
    for p in pairs:
        if is_url(p["live"]) and is_playlist_url(p["live"]):
            out += [{"live": v, "orig": p["orig"]} for v in expand_playlist(p["live"])]
        elif is_dropbox_folder(p["live"]):
            out += [{"live": v, "orig": p["orig"]} for v in expand_dropbox(p["live"])]
        else:
            out.append(p)
    return out


def cli_batch(path: str, out: str, workers: int, auto: bool, keep: bool = False):
    global ENGINE
    ENGINE = Engine(workers)

    def done(it):
        if it["status"] == "done" and it.get("single"):
            print(f"[{it['idx']:>3}] KEY  {it['single']['key']['name']:<9} {it['live']['title'][:60]}")
        elif it["status"] == "done":
            r, o = it["result"], it["orig"]
            print(f"[{it['idx']:>3}] {r['label']:>3}  {o['key']['name']:<9} {it['live']['title'][:60]}")
        else:
            print(f"[{it['idx']:>3}] ERROR {it['live_src']}  {it['error']}")

    bid = ENGINE.submit(parse_batch(Path(path).read_text(encoding="utf-8-sig")), auto, done)
    while ENGINE.batches[bid]["state"] == "running":
        time.sleep(0.3)
    with open(out, "w", newline="", encoding="utf-8-sig") as f:
        csv.writer(f).writerows(csv_rows(ENGINE.batches[bid]["items"]))
    print(f"→ {out}")
    if not keep:
        purge_cache()


def main():
    if os.name == "nt":
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
    ap = argparse.ArgumentParser(prog="keymaster", description="KEY MASTER")
    sub = ap.add_subparsers(dest="cmd")
    s = sub.add_parser("serve")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("-j", "--workers", type=int, default=3)
    s.add_argument("--no-browser", action="store_true")
    b = sub.add_parser("batch")
    b.add_argument("input")
    b.add_argument("-o", "--out", default="keymaster_result.csv")
    b.add_argument("-j", "--workers", type=int, default=3)
    b.add_argument("--no-auto", action="store_true")
    b.add_argument("--keep", action="store_true", help="ダウンロードした音源を残す（既定では終了時に削除）")
    a = ap.parse_args()
    if a.cmd == "batch":
        cli_batch(a.input, a.out, a.workers, not a.no_auto, a.keep)
    else:
        serve(getattr(a, "port", 8765), getattr(a, "workers", 3), not getattr(a, "no_browser", False))


if __name__ == "__main__":
    main()
