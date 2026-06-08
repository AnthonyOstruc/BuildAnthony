# -*- mode: python ; coding: utf-8 -*-
# Build:  pyinstaller anthony_intra.spec --noconfirm
from PyInstaller.utils.hooks import collect_all

datas, binaries, hiddenimports = [], [], []

# Tricky packages with native libs / data / plugins.
for pkg in ("ifcopenshell", "webview", "pptx"):
    d, b, h = collect_all(pkg)
    datas += d
    binaries += b
    hiddenimports += h

# Local modules imported lazily inside app.py (PyInstaller can miss these).
hiddenimports += [
    "app", "viewer_web", "layers_profiles_desktop", "annotate_ifc", "truss",
    "profile_catalog", "ifc_to_scia_saf", "export_ifc",
    "ifcopenshell.geom", "ifcopenshell.util.element", "ifcopenshell.util.placement",
    "clr",  # pythonnet, used by pywebview's EdgeChromium backend on Windows
]

# App resources served by Flask.
datas += [
    ("templates", "templates"),
    ("static", "static"),
    ("notes_images", "notes_images"),
    # Default SAF load model (groups / cases / combinations) read at export
    # time by ifc_to_scia_saf.write_saf. Bundled at the root so editing this
    # Excel updates the defaults; a baked-in fallback covers its absence.
    ("templateSCIA.xlsx", "."),
]

a = Analysis(
    ["anthony_intra.py"],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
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
    [],
    exclude_binaries=True,
    name="AnthonyIntra",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,           # keep a console for this verification build
    disable_windowed_traceback=False,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="AnthonyIntra",
)
