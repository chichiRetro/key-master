# -*- mode: python ; coding: utf-8 -*-
# PyInstaller 設定（Windows / Mac 共通）:  pyinstaller keymaster.spec
import sys
from pathlib import Path
from PyInstaller.utils.hooks import collect_all

datas = [("index.html", ".")]
binaries, hiddenimports = [], []
for pkg in ("yt_dlp", "yt_dlp_ejs", "imageio_ffmpeg"):
    try:
        d, b, h = collect_all(pkg)
        datas += d; binaries += b; hiddenimports += h
    except Exception:
        pass

# 同梱する deno（ワークフローが bin/ に置く）
deno = Path("bin") / ("deno.exe" if sys.platform == "win32" else "deno")
if deno.exists():
    binaries.append((str(deno), "bin"))

a = Analysis(["keymaster.py"], datas=datas, binaries=binaries, hiddenimports=hiddenimports,
             excludes=["tkinter", "matplotlib", "scipy", "pandas", "PIL", "librosa", "numba"])
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="KeyMaster", console=False,
          icon="assets/icon.ico" if sys.platform == "win32" else "assets/icon.icns", upx=False)
coll = COLLECT(exe, a.binaries, a.datas, name="KeyMaster", upx=False)

if sys.platform == "darwin":
    app = BUNDLE(coll, name="KeyMaster.app", icon="assets/icon.icns", bundle_identifier="com.chichiretro.keymaster",
                 info_plist={"CFBundleDisplayName": "KEY MASTER", "CFBundleShortVersionString": "1.1.0",
                             "LSUIElement": True, "NSHighResolutionCapable": True})
