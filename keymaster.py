#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
KEY MASTER  —  ライブ音源キー差 自動判定ツール（並列バッチ対応）

  python keymaster.py                 → Web UI を起動（ブラウザが自動で開きます）
  python keymaster.py serve --port 8765
  python keymaster.py batch list.txt -o result.csv -j 4

入力の書き方（1行 = 1グループ）:
  原曲URL > ライブURL [ライブURL ...]     原曲とライブを明示
  原曲URL ライブURL [ライブURL ...]       先頭が原曲、残りがライブ
  ライブURL                               原曲は YouTube から自動検索
  ※ URL の代わりにローカルの音声/動画ファイルパスも可。ライブ側にプレイリストURLも可。
  ※ # から始まる行はコメント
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
import subprocess
import sys
import threading
import time
import traceback
import uuid
import webbrowser
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

BASE = Path(__file__).resolve().parent
CACHE = BASE / "cache"
RAW = CACHE / "raw"
AUDIO = CACHE / "audio"
FEAT = CACHE / "features"
PREV = CACHE / "preview"
UPLOAD = CACHE / "uploads"
for _d in (RAW, AUDIO, FEAT, PREV, UPLOAD):
    _d.mkdir(parents=True, exist_ok=True)

SR = 22050
NOTES = ["C", "Db", "D", "Eb", "E", "F", "F#", "G", "Ab", "A", "Bb", "B"]  # 表記は実用寄り
NOTES_FLAT = ["C", "Db", "D", "Eb", "E", "F", "Gb", "G", "Ab", "A", "Bb", "B"]
ANALYSIS_VERSION = 3

# ───────────────────────────── ffmpeg ─────────────────────────────

def ffmpeg_bin() -> str:
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg  # pip 同梱版 ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        raise RuntimeError("ffmpeg が見つかりません。ffmpeg を入れるか `pip install imageio-ffmpeg` を実行してください。")


def run_ffmpeg(args: list[str]) -> None:
    cmd = [ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-y", *args]
    p = subprocess.run(cmd, capture_output=True, text=True, errors="replace")
    if p.returncode != 0:
        raise RuntimeError("ffmpeg 失敗: " + (p.stderr.strip()[-400:] or "unknown"))


# ───────────────────────────── 入力解析 ─────────────────────────────

URL_RE = re.compile(r"https?://\S+")


def is_url(s: str) -> bool:
    return bool(URL_RE.match(s))


def split_tokens(text: str) -> list[str]:
    # URL はそのまま、ファイルパスは "..." で囲めばスペース込みでもOK
    toks = re.findall(r'"([^"]+)"|(\S+)', text)
    out = []
    for a, b in toks:
        t = (a or b).strip().strip(",;|")
        if t:
            out.append(t)
    return out


def parse_batch(text: str) -> list[dict]:
    """戻り値: [{"orig": src|None, "lives": [src, ...]}]"""
    groups = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if re.search(r"=>|>|＞", line):
            left, right = re.split(r"\s*(?:=>|>|＞)\s*", line, maxsplit=1)
            ol = split_tokens(left)
            lv = split_tokens(right)
            if ol and lv:
                groups.append({"orig": ol[0], "lives": lv})
                continue
        toks = split_tokens(line)
        if not toks:
            continue
        if len(toks) == 1:
            groups.append({"orig": None, "lives": toks})
        else:
            groups.append({"orig": toks[0], "lives": toks[1:]})
    return groups


# ───────────────────────────── yt-dlp ─────────────────────────────

def _ydl(extra: dict | None = None):
    import yt_dlp

    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "format": "bestaudio/best",
        "outtmpl": str(RAW / "%(id)s.%(ext)s"),
        "retries": 5,
        "socket_timeout": 30,
    }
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
    urls = []
    for e in info.get("entries") or []:
        if not e:
            continue
        vid = e.get("id")
        urls.append(e.get("url") if (e.get("url") or "").startswith("http") else f"https://www.youtube.com/watch?v={vid}")
    return urls


_key_locks: dict[str, threading.Lock] = {}
_key_locks_guard = threading.Lock()


def _lock_for(key: str) -> threading.Lock:
    with _key_locks_guard:
        return _key_locks.setdefault(key, threading.Lock())


UPLOAD_NAMES: dict[str, str] = {}


def fetch_audio(src: str, max_sec: int) -> dict:
    """URL かローカルファイルから mono 22.05kHz wav を作る（キャッシュあり）"""
    if not is_url(src):
        p = Path(src).expanduser()
        if not p.exists():
            raise RuntimeError(f"ファイルが見つかりません: {src}")
        st = p.stat()
        key = "file_" + hashlib.sha1(f"{p.resolve()}|{st.st_mtime}|{st.st_size}".encode()).hexdigest()[:14]
        meta = {"key": key, "title": UPLOAD_NAMES.get(str(p), p.stem), "url": "", "src": str(p), "duration": None,
                "artist": None, "track": None, "channel": "local file"}
        with _lock_for(key):
            wav = AUDIO / f"{key}.wav"
            if not wav.exists():
                run_ffmpeg(["-i", str(p), "-vn", "-ac", "1", "-ar", str(SR), "-t", str(max_sec), str(wav)])
        meta["wav"] = str(wav)
        return meta

    with _ydl() as y:
        info = y.extract_info(src, download=False)
        if info.get("_type") == "playlist":
            ents = [e for e in (info.get("entries") or []) if e]
            if not ents:
                raise RuntimeError("動画が見つかりません")
            info = ents[0]
        key = "yt_" + re.sub(r"[^A-Za-z0-9_-]", "_", str(info.get("id")))
        meta = {
            "key": key,
            "title": info.get("title") or key,
            "url": info.get("webpage_url") or src,
            "src": src,
            "duration": info.get("duration"),
            "artist": info.get("artist") or info.get("creator"),
            "track": info.get("track"),
            "channel": info.get("channel") or info.get("uploader"),
        }
        with _lock_for(key):
            wav = AUDIO / f"{key}.wav"
            if not wav.exists():
                for old in RAW.glob(f"{info.get('id')}.*"):
                    old.unlink(missing_ok=True)
                y.process_info(info)
                raws = [f for f in RAW.glob(f"{info.get('id')}.*") if not f.name.endswith(".part")]
                if not raws:
                    raise RuntimeError("ダウンロードに失敗しました")
                run_ffmpeg(["-i", str(raws[0]), "-vn", "-ac", "1", "-ar", str(SR), "-t", str(max_sec), str(wav)])
                for f in raws:
                    f.unlink(missing_ok=True)
    meta["wav"] = str(wav)
    (AUDIO / f"{key}.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return meta


# ───────────────────── 原曲の自動検索（ライブURLのみの時） ─────────────────────

LIVE_PAT = re.compile(
    r"(live|ライブ|らいぶ|concert|tour|ツアー|公演|武道館|ドーム|dome|arena|アリーナ|stadium|"
    r"fes\b|festival|フェス|unplugged|acoustic|アコースティック|session|セッション|弾き語り|cover|カバー|"
    r"歌ってみた|reaction|リアクション|karaoke|カラオケ|instrumental|inst\b|off vocal|remix|"
    r"rehearsal|リハ|\bat\b|from\s|@|tv\b|テレビ|紅白|生放送|first take|ファーストテイク|sped up|slowed|nightcore)",
    re.I,
)
NOISE_PAT = re.compile(r"(official|music\s*video|\bmv\b|\bpv\b|lyric(s)?\s*video|video|full|4k|hd|hq|公式|歌詞付き?)", re.I)


def clean_title(title: str) -> str:
    t = title
    # 括弧類の中にライブ系語が入っていたら丸ごと削除
    for o, c in ["【】", "[]", "()", "（）", "「」", "『』", "〈〉", "《》"]:
        t = re.sub(re.escape(o) + r"[^" + re.escape(c) + r"]*" + re.escape(c),
                   lambda m: " " if LIVE_PAT.search(m.group(0)) or NOISE_PAT.search(m.group(0)) else " " + m.group(0)[1:-1] + " ", t)
    # "曲名 - Live at XXX" / "曲名 / from XXX" の後半を落とす
    parts = re.split(r"\s+[-–—/|｜／]\s+", t)
    keep = [p for p in parts if not LIVE_PAT.search(p)]
    t = " ".join(keep) if keep else parts[0]
    t = LIVE_PAT.sub(" ", t)
    t = NOISE_PAT.sub(" ", t)
    t = re.sub(r"[\"'“”‘’#＃]", " ", t)
    t = re.sub(r"\b(19|20)\d{2}\b", " ", t)  # ツアー年号など
    return re.sub(r"\s+", " ", t).strip()


def search_original(live_meta: dict) -> str:
    if live_meta.get("track"):
        q = f"{live_meta.get('artist') or ''} {clean_title(live_meta['track'])}".strip()
    else:
        q = clean_title(live_meta["title"])
        ch = (live_meta.get("channel") or "").replace(" - Topic", "")
        if ch and ch.lower() not in q.lower() and len(q) < 40:
            q = f"{ch} {q}"
    if not q:
        raise RuntimeError("原曲の検索語を作れませんでした。原曲URLを指定してください。")
    with _ydl({"extract_flat": True, "noplaylist": False}) as y:
        res = y.extract_info(f"ytsearch10:{q}", download=False)
    best, best_s = None, -1e9
    live_dur = live_meta.get("duration") or 0
    for rank, e in enumerate(res.get("entries") or []):
        if not e or e.get("id") == live_meta["key"].replace("yt_", ""):
            continue
        title = e.get("title") or ""
        ch = e.get("channel") or e.get("uploader") or ""
        d = e.get("duration") or 0
        s = 0.0
        if LIVE_PAT.search(title):
            s -= 10
        if ch.endswith("- Topic"):
            s += 6  # YouTube Music の自動生成 = スタジオ音源
        if re.search(r"official|公式|\bmv\b|music video|audio", title, re.I):
            s += 3
        if d and (d < 60 or d > 900):
            s -= 5
        if live_dur and d:
            s -= abs(d - live_dur) / 120
        s -= rank * 0.4  # 検索上位ほど少し優遇
        if s > best_s:
            best, best_s = e, s
    if not best:
        raise RuntimeError(f"原曲が見つかりません（検索語: {q}）")
    return f"https://www.youtube.com/watch?v={best['id']}"


# ───────────────────────────── 解析 ─────────────────────────────

# Krumhansl–Kessler キープロファイル
KK_MAJ = [6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88]
KK_MIN = [6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17]


def _z(v):
    import numpy as np

    v = np.asarray(v, dtype=float)
    return (v - v.mean()) / (v.std() + 1e-12)


def estimate_key(profile) -> dict:
    import numpy as np

    p = _z(profile)
    scores = []
    for mode, prof in (("major", KK_MAJ), ("minor", KK_MIN)):
        base = _z(prof)
        for t in range(12):
            scores.append((float(np.dot(p, np.roll(base, t)) / 12), t, mode))
    scores.sort(reverse=True)
    s, t, mode = scores[0]
    return {"tonic": t, "mode": mode, "name": f"{NOTES[t]} {mode}", "name_jp": key_jp(t, mode),
            "score": round(s, 3), "margin": round(s - scores[1][0], 3)}


def key_jp(t: int, mode: str) -> str:
    jp = ["ハ", "嬰ハ", "ニ", "変ホ", "ホ", "ヘ", "嬰ヘ", "ト", "変イ", "イ", "変ロ", "ロ"]
    return f"{jp[t]}{'長調' if mode == 'major' else '短調'}"


def analyze_wav(wav_path: str, use_hpss: bool = True) -> dict:
    """別プロセスで実行。12次元クロマ平均 + チューニング(半音の端数)"""
    import numpy as np
    import librosa

    y, sr = librosa.load(wav_path, sr=SR, mono=True)
    if y.size < sr * 5:
        raise RuntimeError("音声が短すぎます（5秒未満）")
    if use_hpss:
        y = librosa.effects.harmonic(y, margin=2.0)
    tuning = float(librosa.estimate_tuning(y=y, sr=sr, bins_per_octave=12))
    hop = 2048
    chroma = librosa.feature.chroma_cqt(y=y, sr=sr, hop_length=hop, tuning=tuning, n_octaves=6,
                                        fmin=librosa.note_to_hz("C2"))
    rms = librosa.feature.rms(y=y, frame_length=hop * 2, hop_length=hop)[0]
    n = min(chroma.shape[1], rms.shape[0])
    chroma, rms = chroma[:, :n], rms[:n]
    thr = np.percentile(rms, 30)  # MC・無音・歓声の小さい部分を除外
    w = np.where(rms > thr, rms, 0.0)
    prof = (chroma * w).sum(axis=1) / (w.sum() + 1e-12)
    prof = prof / (prof.max() + 1e-12)
    return {"v": ANALYSIS_VERSION, "profile": [round(float(x), 5) for x in prof], "tuning": round(tuning, 4),
            "key": estimate_key(prof), "seconds": round(len(y) / sr, 1)}


def compare(orig: dict, live: dict) -> dict:
    """原曲→ライブの移調量(半音)を推定。ライブ = 原曲を k 半音上げたもの"""
    import numpy as np

    po, pl = _z(orig["profile"]), _z(live["profile"])
    scores = [float(np.dot(np.roll(po, k), pl) / 12) for k in range(12)]
    order = sorted(range(12), key=lambda k: -scores[k])
    k = order[0]
    best, second = scores[k], scores[order[1]]
    total = k + (live["tuning"] - orig["tuning"])  # 半音(小数)
    total = ((total + 6) % 12) - 6                  # → [-6, 6)
    semis = int(round(total))
    if semis == -6:
        semis = 6
    cents = int(round((total - round(total)) * 100))
    margin = best - second
    if best > 0.85 and margin > 0.12:
        conf = "HIGH"
    elif best > 0.65 and margin > 0.05:
        conf = "MID"
    else:
        conf = "LOW"
    # 原曲キーをずらした場合のライブ側キー（参考表示）
    ok = orig["key"]
    shifted_t = (ok["tonic"] + semis) % 12
    return {
        "shift": semis,
        "shift_label": ("±6" if abs(semis) == 6 else (f"+{semis}" if semis > 0 else str(semis) if semis < 0 else "±0")),
        "cents": cents,
        "total": round(total, 2),
        "score": round(best, 3),
        "margin": round(margin, 3),
        "conf": conf,
        "scores": [round(s, 3) for s in scores],
        "tuning_diff_cents": int(round((live["tuning"] - orig["tuning"]) * 100)),
        "live_key_by_shift": f"{NOTES[shifted_t]} {ok['mode']}",
        "live_key_by_shift_jp": key_jp(shifted_t, ok["mode"]),
    }


# ───────────────────────────── バッチ実行エンジン ─────────────────────────────

class Engine:
    def __init__(self, workers: int = 3):
        self.workers = max(1, workers)
        self.dl_pool = ThreadPoolExecutor(max_workers=self.workers, thread_name_prefix="job")
        self.cpu_pool = ProcessPoolExecutor(max_workers=max(1, min(self.workers, os.cpu_count() or 2)))
        self.feat_futs: dict[str, object] = {}
        self.feat_lock = threading.Lock()
        self.batches: dict[str, dict] = {}

    # 解析は同じ音源を1回だけ（キャッシュ+重複排除）
    def features(self, meta: dict, use_hpss: bool) -> dict:
        tag = f"{meta['key']}_{'h' if use_hpss else 'n'}"
        fp = FEAT / f"{tag}.json"
        if fp.exists():
            d = json.loads(fp.read_text(encoding="utf-8"))
            if d.get("v") == ANALYSIS_VERSION:
                return d
        with self.feat_lock:
            fut = self.feat_futs.get(tag)
            if fut is None:
                fut = self.cpu_pool.submit(analyze_wav, meta["wav"], use_hpss)
                self.feat_futs[tag] = fut
        d = fut.result()
        fp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        return d

    def submit_batch(self, text: str, opts: dict, on_update=None) -> str:
        bid = uuid.uuid4().hex[:10]
        batch = {"id": bid, "created": time.time(), "items": [], "state": "parsing", "opts": opts, "log": []}
        self.batches[bid] = batch
        threading.Thread(target=self._run_batch, args=(batch, text, on_update), daemon=True).start()
        return bid

    def _run_batch(self, batch: dict, text: str, on_update):
        opts = batch["opts"]
        try:
            groups = parse_batch(text)
            if not groups:
                raise RuntimeError("入力に URL / ファイルがありません")
            items = []
            for gi, g in enumerate(groups):
                lives = []
                for s in g["lives"]:
                    if is_url(s) and is_playlist_url(s):
                        try:
                            lives += expand_playlist(s)
                        except Exception as e:
                            batch["log"].append(f"プレイリスト展開失敗: {s} ({e})")
                    else:
                        lives.append(s)
                for s in lives:
                    items.append({
                        "idx": len(items) + 1, "group": gi + 1, "orig_src": g["orig"], "live_src": s,
                        "status": "queued", "stage": "待機中", "orig": None, "live": None, "result": None, "error": None,
                    })
            batch["items"] = items
            batch["state"] = "running"
            futs = [self.dl_pool.submit(self._run_item, it, opts, on_update) for it in items]
            for f in futs:
                f.result()
            batch["state"] = "done"
        except Exception as e:
            batch["state"] = "error"
            batch["log"].append(str(e))
        if on_update:
            on_update(batch, None)

    def _run_item(self, it: dict, opts: dict, on_update):
        max_sec = int(opts.get("max_sec") or 900)
        use_hpss = bool(opts.get("hpss", True))

        def stage(s):
            it["stage"] = s
            if on_update:
                on_update(None, it)

        try:
            it["status"] = "running"
            stage("ライブ音源 取得中")
            lm = fetch_audio(it["live_src"], max_sec)
            it["live"] = {k: lm[k] for k in ("key", "title", "url", "duration", "channel")}
            osrc = it["orig_src"]
            if not osrc:
                if not opts.get("auto", True):
                    raise RuntimeError("原曲が指定されていません（自動検索OFF）")
                stage("原曲を自動検索中")
                osrc = search_original(lm)
                it["orig_auto"] = True
            stage("原曲 取得中")
            om = fetch_audio(osrc, max_sec)
            it["orig"] = {k: om[k] for k in ("key", "title", "url", "duration", "channel")}
            it["orig"]["auto"] = bool(it.get("orig_auto"))
            stage("解析中（クロマ/キー）")
            of = self.features(om, use_hpss)
            lf = self.features(lm, use_hpss)
            it["orig"]["keyinfo"] = of["key"]
            it["live"]["keyinfo"] = lf["key"]
            it["orig"]["tuning_cents"] = int(round(of["tuning"] * 100))
            it["live"]["tuning_cents"] = int(round(lf["tuning"] * 100))
            it["result"] = compare(of, lf)
            it["status"] = "done"
            stage("完了")
        except Exception as e:
            it["status"] = "error"
            msg = str(e).splitlines()[0] if str(e) else e.__class__.__name__
            msg = re.sub(r"^ERROR:\s*(\[[^\]]+\]\s*)?[\w-]+:\s*", "", msg)
            it["error"] = msg[:300]
            it["trace"] = traceback.format_exc()[-1500:]
            stage("エラー")

    def shutdown(self):
        self.dl_pool.shutdown(wait=False, cancel_futures=True)
        self.cpu_pool.shutdown(wait=False, cancel_futures=True)


def rows_for_csv(items: list[dict]) -> list[list]:
    head = ["#", "グループ", "原曲タイトル", "原曲URL", "原曲キー", "原曲(自動検索)", "ライブタイトル", "ライブURL",
            "ライブ推定キー", "キー差(半音)", "セント", "信頼度", "一致スコア", "チューニング差(セント)", "状態", "エラー"]
    rows = [head]
    for it in items:
        o, l, r = it.get("orig") or {}, it.get("live") or {}, it.get("result") or {}
        rows.append([
            it["idx"], it["group"], o.get("title", ""), o.get("url", "") or it.get("orig_src") or "",
            (o.get("keyinfo") or {}).get("name", ""), "yes" if o.get("auto") else "",
            l.get("title", ""), l.get("url", "") or it["live_src"],
            r.get("live_key_by_shift", (l.get("keyinfo") or {}).get("name", "")),
            r.get("shift_label", ""), r.get("cents", ""), r.get("conf", ""), r.get("score", ""),
            r.get("tuning_diff_cents", ""), it["status"], it.get("error") or "",
        ])
    return rows


# ───────────────────────────── プレビュー（原曲をライブのキーに移調） ─────────────────────────────

def make_preview(key: str, semis: float, start: float = 0.0, length: float = 90.0) -> Path:
    wav = AUDIO / f"{key}.wav"
    if not wav.exists():
        raise FileNotFoundError(key)
    out = PREV / f"{key}_{semis:+.2f}_{int(start)}.mp3"
    if out.exists():
        return out
    r = 2 ** (semis / 12.0)
    af = f"asetrate={SR * r:.3f},aresample={SR},atempo={1 / r:.6f}" if abs(semis) > 1e-3 else "anull"
    run_ffmpeg(["-ss", str(start), "-t", str(length), "-i", str(wav), "-af", af, "-ac", "1", "-b:a", "128k", str(out)])
    return out


# ───────────────────────────── Web サーバ ─────────────────────────────

ENGINE: Engine | None = None
SAFE_KEY = re.compile(r"^[A-Za-z0-9_-]{3,64}$")


class Handler(BaseHTTPRequestHandler):
    server_version = "KeyMaster/1.0"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _file(self, path: Path, ctype: str):
        size = path.stat().st_size
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            a, _, b = rng[6:].partition("-")
            start = int(a) if a else 0
            end = min(int(b) if b else size - 1, size - 1)
            with open(path, "rb") as f:
                f.seek(start)
                data = f.read(end - start + 1)
            self.send_response(206)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        else:
            self._send(200, path.read_bytes(), ctype, {"Accept-Ranges": "bytes"})

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        try:
            if u.path in ("/", "/index.html"):
                return self._send(200, (BASE / "index.html").read_bytes(), "text/html; charset=utf-8")
            if u.path.startswith("/api/batch/"):
                parts = u.path.split("/")
                b = ENGINE.batches.get(parts[3])
                if not b:
                    return self._json({"error": "not found"}, 404)
                if len(parts) > 4 and parts[4] == "csv":
                    buf = io.StringIO()
                    csv.writer(buf).writerows(rows_for_csv(b["items"]))
                    return self._send(200, buf.getvalue().encode("utf-8-sig"), "text/csv; charset=utf-8",
                                      {"Content-Disposition": f'attachment; filename="keymaster_{b["id"]}.csv"'})
                items = [{k: v for k, v in it.items() if k != "trace"} for it in b["items"]]
                return self._json({"id": b["id"], "state": b["state"], "items": items, "log": b["log"]})
            if u.path.startswith("/audio/"):
                key = u.path.split("/")[2].removesuffix(".wav")
                if not SAFE_KEY.match(key) or not (AUDIO / f"{key}.wav").exists():
                    return self._json({"error": "not found"}, 404)
                return self._file(AUDIO / f"{key}.wav", "audio/wav")
            if u.path == "/api/preview":
                key = q.get("key", [""])[0]
                if not SAFE_KEY.match(key):
                    return self._json({"error": "bad key"}, 400)
                semis = max(-12.0, min(12.0, float(q.get("semis", ["0"])[0])))
                start = max(0.0, float(q.get("start", ["0"])[0]))
                p = make_preview(key, semis, start)
                return self._file(p, "audio/mpeg")
            if u.path == "/api/health":
                return self._json({"ok": True, "ffmpeg": ffmpeg_bin(), "workers": ENGINE.workers})
            self._json({"error": "not found"}, 404)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:
            self._json({"error": str(e)}, 500)

    def do_POST(self):
        u = urlparse(self.path)
        if u.path == "/api/upload":
            return self._upload(u)
        try:
            n = int(self.headers.get("Content-Length") or 0)
            data = json.loads(self.rfile.read(n) or b"{}")
            if u.path == "/api/run":
                opts = {"auto": bool(data.get("auto", True)), "hpss": bool(data.get("hpss", True)),
                        "max_sec": int(data.get("max_sec") or 900)}
                bid = ENGINE.submit_batch(data.get("text", ""), opts)
                return self._json({"id": bid})
            self._json({"error": "not found"}, 404)
        except Exception as e:
            self._json({"error": str(e)}, 500)


    def _upload(self, u):
        """ブラウザからドロップされた音源を受け取って cache/uploads に保存"""
        try:
            name = parse_qs(u.query).get("name", ["audio"])[0]
            ext = re.sub(r"[^a-z0-9]", "", Path(name).suffix.lower())[:6] or "bin"
            n = int(self.headers.get("Content-Length") or 0)
            h = hashlib.sha1()
            tmp = UPLOAD / f"tmp_{uuid.uuid4().hex}"
            with open(tmp, "wb") as f:
                left = n
                while left > 0:
                    chunk = self.rfile.read(min(1 << 20, left))
                    if not chunk:
                        break
                    h.update(chunk)
                    f.write(chunk)
                    left -= len(chunk)
            dst = UPLOAD / f"{h.hexdigest()[:16]}.{ext}"
            if dst.exists():
                tmp.unlink()
            else:
                tmp.replace(dst)
            UPLOAD_NAMES[str(dst)] = Path(name).stem
            self._json({"path": str(dst), "name": name})
        except Exception as e:
            self._json({"error": str(e)}, 500)


def serve(port: int, workers: int, open_browser: bool):
    global ENGINE
    ENGINE = Engine(workers)
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = f"http://127.0.0.1:{port}/"
    print(f"\033[93m\n  ██ KEY MASTER 起動  →  {url}   (並列 {workers})\n  Ctrl+C で終了\033[0m\n")
    if open_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        ENGINE.shutdown()


# ───────────────────────────── CLI ─────────────────────────────

def cli_batch(path: str, out: str, workers: int, auto: bool, hpss: bool, max_sec: int):
    eng = Engine(workers)
    text = Path(path).read_text(encoding="utf-8-sig")
    Y, R, G, D, X = "\033[93m", "\033[91m", "\033[96m", "\033[90m", "\033[0m"

    def upd(batch, it):
        if it and it["status"] in ("done", "error"):
            if it["status"] == "done":
                r, o, l = it["result"], it["orig"], it["live"]
                print(f"{Y}[{it['idx']:>3}] {r['shift_label']:>3} 半音{X} {D}({r['cents']:+d}¢ {r['conf']}){X}  "
                      f"{G}{o['keyinfo']['name']}{X} → {G}{r['live_key_by_shift']}{X}  {l['title'][:60]}")
            else:
                print(f"{R}[{it['idx']:>3}] ERROR{X} {it['live_src']}  {it['error']}")

    bid = eng.submit_batch(text, {"auto": auto, "hpss": hpss, "max_sec": max_sec}, on_update=upd)
    b = eng.batches[bid]
    while b["state"] in ("parsing", "running"):
        time.sleep(0.3)
    for m in b["log"]:
        print(f"{R}{m}{X}")
    with open(out, "w", newline="", encoding="utf-8-sig") as f:
        csv.writer(f).writerows(rows_for_csv(b["items"]))
    print(f"\n{Y}→ {out} に保存しました（{len(b['items'])} 件）{X}")
    eng.shutdown()


def main():
    if os.name == "nt":
        os.system("")  # Windows で ANSI カラーを有効化
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
    ap = argparse.ArgumentParser(description="KEY MASTER ライブ音源キー差判定")
    sub = ap.add_subparsers(dest="cmd")
    s = sub.add_parser("serve", help="Web UI を起動")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("-j", "--workers", type=int, default=3)
    s.add_argument("--no-browser", action="store_true")
    b = sub.add_parser("batch", help="テキストファイルから一括処理して CSV 出力")
    b.add_argument("input")
    b.add_argument("-o", "--out", default="keymaster_result.csv")
    b.add_argument("-j", "--workers", type=int, default=3)
    b.add_argument("--no-auto", action="store_true", help="原曲の自動検索をしない")
    b.add_argument("--no-hpss", action="store_true", help="打楽器除去をしない（速いが精度↓）")
    b.add_argument("--max-sec", type=int, default=900, help="解析する最大秒数")
    a = ap.parse_args()
    if a.cmd == "batch":
        cli_batch(a.input, a.out, a.workers, not a.no_auto, not a.no_hpss, a.max_sec)
    else:
        serve(getattr(a, "port", 8765), getattr(a, "workers", 3), not getattr(a, "no_browser", False))


if __name__ == "__main__":
    main()
