# -*- mode: python ; coding: utf-8 -*-
# Plan only. This environment did not run PyInstaller or produce a Windows exe.
# scripts/windows/build.ps1 invokes this spec from a local venv when PyInstaller
# is installed there. It does not install anything globally.

a = Analysis(
    ["app/main.py"],
    pathex=["."],
    binaries=[],
    datas=[],
    hiddenimports=["uvicorn.logging", "uvicorn.loops", "uvicorn.loops.auto", "uvicorn.protocols", "uvicorn.protocols.http", "uvicorn.protocols.http.auto", "uvicorn.lifespan", "uvicorn.lifespan.on"],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="spy-0dte-paper",
    console=True,
    disable_windowed_traceback=False,
)
