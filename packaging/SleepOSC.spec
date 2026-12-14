import sys
from pathlib import Path

ROOT = Path(SPECPATH).parent
HERE = Path(SPECPATH)
NAME = "SleepOSC"
VERSION = "0.1"

datas = [(str(HERE / "icon.png"), ".")]
if sys.platform == "win32":
    import openvr
    datas.append((str(Path(openvr.__file__).parent / "libopenvr_api_64.dll"), "openvr"))
a = Analysis(
    [str(ROOT / "server.py")],
    datas=datas,
    excludes=["tkinter"],
)
pyz = PYZ(a.pure)

if sys.platform == "darwin":
    exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name=NAME, console=False, icon=str(HERE / "icon.icns"))
    coll = COLLECT(exe, a.binaries, a.datas, name=NAME)
    app = BUNDLE(
        coll,
        name=f"{NAME}.app",
        icon=str(HERE / "icon.icns"),
        bundle_identifier="dev.m4n.sleeposc.host",
        version=VERSION,
        info_plist={
            "NSHighResolutionCapable": True,
            "NSLocalNetworkUsageDescription": "SleepOSC receives your Apple Watch's data over your Wi-Fi.",
            "NSBonjourServices": ["_sleeposc._tcp"],
            "NSBluetoothAlwaysUsageDescription": "SleepOSC reads your heart rate from a Bluetooth chest strap.",
        },
    )
else:
    exe = EXE(pyz, a.scripts, a.binaries, a.datas, [], name=NAME, console=False, icon=str(HERE / "icon.ico"), upx=False)
