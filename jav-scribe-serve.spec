# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the headless serve exe（无 GUI）。

Build（仓库根目录）:
    pyinstaller --noconfirm --clean jav-scribe-serve.spec
Output:
    Windows: dist/JavScribeCore.exe（单文件、无控制台）
    Linux:   dist/jav-scribe-core（单文件）

单体版：本地核心只包含 provider 链路与字幕处理（无本地模型推理）。
"""
import sys

IS_WIN = sys.platform == "win32"

a = Analysis(
    ["serve_launcher.py"],
    pathex=["src"],
    hiddenimports=[
        "jav_scribe",
        # 处理链路按运行期懒加载，显式列出来保证打包后被收集
        "jav_scribe.core.providers",
        "jav_scribe.core.moss",
        "jav_scribe.core.moss.pipeline",
        "jav_scribe.core.moss.asr",
        "jav_scribe.core.moss.cache",
        "jav_scribe.core.moss.chunking",
        "jav_scribe.core.moss.planner",
        "jav_scribe.core.moss.srt",
        "jav_scribe.core.moss.translate",
        "jav_scribe.core.moss.vocalisation",
        "jav_scribe.core.moss.errors",
    ],
    hookspath=[],
    runtime_hooks=[],
    excludes=["PySide6"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="JavScribeCore" if IS_WIN else "jav-scribe-core",
    debug=False,
    bootloader_ignore_signals=False,
    strip=not IS_WIN,
    upx=False,
    runtime_tmpdir=None,
    console=not IS_WIN,
    disable_windowed_traceback=False,
    icon=None,
)
