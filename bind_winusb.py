"""
Force-bind HP ScanJet 4400c (USB\\VID_03F0&PID_0705) to our staged
hp4400c_winusb.inf (which loads Microsoft's signed inbox winusb.sys
and sets DeviceInterfaceGUIDs for libusb/SANE).

Must be run as Administrator after hp4400c_winusb.cat is signed and trusted.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import sys
from pathlib import Path

HWID = r"USB\VID_03F0&PID_0705"
INSTALLFLAG_FORCE = 0x00000001

newdev = ctypes.WinDLL("newdev", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)

newdev.UpdateDriverForPlugAndPlayDevicesW.argtypes = [
    wintypes.HWND,
    wintypes.LPCWSTR,
    wintypes.LPCWSTR,
    wintypes.DWORD,
    ctypes.POINTER(wintypes.BOOL),
]
newdev.UpdateDriverForPlugAndPlayDevicesW.restype = wintypes.BOOL


def main() -> int:
    if not shell32.IsUserAnAdmin():
        print("ERROR: bind_winusb.py must be run as Administrator.")
        return 2

    inf_path = Path(sys.argv[1]) if len(sys.argv) > 1 else (Path(__file__).resolve().parent / "winusb_pkg" / "hp4400c_winusb.inf")
    if not inf_path.exists():
        print(f"ERROR: INF file not found: {inf_path}")
        return 3

    reboot = wintypes.BOOL(0)
    print(f"Binding {HWID} -> {inf_path} (INSTALLFLAG_FORCE)...")
    ok = newdev.UpdateDriverForPlugAndPlayDevicesW(
        None, HWID, str(inf_path), INSTALLFLAG_FORCE, ctypes.byref(reboot)
    )
    if not ok:
        err = ctypes.get_last_error()
        # ERROR_NO_SUCH_DEVINST (0xE000020B) means scanner is not currently plugged in;
        # the INF is still staged in Driver Store and will auto-bind when plugged in!
        if (err & 0xFFFFFFFF) == 0xE000020B:
            print("  [note] Scanner not currently plugged in — INF is staged and will auto-bind on plug-in.")
            return 0
        print(f"  ERROR: UpdateDriverForPlugAndPlayDevicesW failed (err={err}, hex={hex(err & 0xFFFFFFFF)})")
        return 10

    print("  [ok] HP ScanJet 4400c successfully bound to Microsoft WinUSB!")
    if reboot.value:
        print("  [note] Windows requested a reboot or USB replug.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
