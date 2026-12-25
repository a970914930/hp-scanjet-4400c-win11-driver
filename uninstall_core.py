"""
HP ScanJet 4400c — Zero-PowerShell 1-Click Uninstaller for Windows 10/11 x64.
"""

from __future__ import annotations

import ctypes
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

INSTALL_DIR = Path(r"C:\Program Files\HPScanJet4400c")
TASK_NAME = "HPScanJet4400cDriver"
CERT_SUBJECT = "HP ScanJet 4400c Open Driver"


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def elevate_and_exit() -> None:
    params = f'"{Path(__file__).resolve()}" --elevated'
    rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, params, str(Path(__file__).resolve().parent), 1)
    if rc <= 32:
        print(f"[ERROR] Не удалось запросить права администратора (rc={rc}).")
        input("Нажми Enter для выхода...")
        sys.exit(1)
    sys.exit(0)


def sys32(exe: str) -> str:
    p = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / exe
    return str(p) if p.exists() else exe


def run_quiet(cmd: list[str]) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(cmd, capture_output=True)
    except FileNotFoundError:
        return subprocess.CompletedProcess(cmd, 127, b"", b"")


def main() -> int:
    try:
        ctypes.windll.kernel32.SetConsoleOutputCP(65001)
    except Exception:
        pass

    if not is_admin():
        elevate_and_exit()

    print("Остановка и удаление фоновой службы HP ScanJet 4400c...")
    run_quiet([sys32("schtasks.exe"), "/End", "/TN", TASK_NAME])
    run_quiet([sys32("schtasks.exe"), "/Delete", "/TN", TASK_NAME, "/F"])
    run_quiet([sys32("taskkill.exe"), "/F", "/IM", "pythonw.exe", "/FI", "USERNAME eq NT AUTHORITY\\SYSTEM"])

    print("Удаление правил Брандмауэра Windows...")
    run_quiet([sys32("netsh.exe"), "advfirewall", "firewall", "delete", "rule", "name=HP ScanJet 4400c eSCL Driver"])
    run_quiet([sys32("netsh.exe"), "advfirewall", "firewall", "delete", "rule", "name=HP ScanJet 4400c mDNS"])

    print("Удаление WinUSB пакета драйвера из хранилища Windows...")
    pnp = run_quiet([sys32("pnputil.exe"), "/enum-drivers"]).stdout.decode("utf-8", errors="replace")
    for block in re.split(r"\r?\n\r?\n", pnp):
        if "hp4400c_winusb.inf" in block.lower():
            m = re.search(r"(oem\d+\.inf)", block, re.IGNORECASE)
            if m:
                oem = m.group(1)
                print(f"  Удаление {oem}...")
                run_quiet([sys32("pnputil.exe"), "/delete-driver", oem, "/uninstall", "/force"])

    print("Удаление локального сертификата драйвера...")
    for store in ("TrustedPublisher", "Root", "My"):
        run_quiet([sys32("certutil.exe"), "-delstore", store, CERT_SUBJECT])

    time.sleep(0.5)
    # Remove install dir if we are not currently executing python.exe from inside it
    if INSTALL_DIR.exists():
        try:
            exe_in_install = INSTALL_DIR.resolve() in Path(sys.executable).resolve().parents
        except Exception:
            exe_in_install = False
        if not exe_in_install:
            shutil.rmtree(INSTALL_DIR, ignore_errors=True)
        else:
            # Schedule cleanup after exit via cmd
            subprocess.Popen(
                ["cmd.exe", "/c", f'ping 127.0.0.1 -n 3 >nul & rmdir /s /q "{INSTALL_DIR}"'],
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )

    print("")
    print("Готово! Драйвер HP ScanJet 4400c полностью удалён с этого ПК.")
    return 0


if __name__ == "__main__":
    rc = main()
    if is_admin() and "--no-pause" not in sys.argv:
        print("")
        input("Нажми Enter, чтобы закрыть окно...")
    sys.exit(rc)
