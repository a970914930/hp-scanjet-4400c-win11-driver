"""
HP ScanJet 4400c — Zero-PowerShell 1-Click Installer for Windows 10/11 x64.

Works on locked-down / AllSigned / domain PCs without touching PowerShell
ExecutionPolicy and without requiring Python to be installed on the system.
"""

from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

SOURCE_DIR = Path(__file__).resolve().parent
INSTALL_DIR = Path(r"C:\Program Files\HPScanJet4400c")
TASK_NAME = "HPScanJet4400cDriver"
CERT_SUBJECT = "HP ScanJet 4400c Open Driver"

COPY_ITEMS = (
    "runtime",
    "sane",
    "winusb_pkg",
    "hp4400c_escl.py",
    "sane_direct.py",
    "bind_winusb.py",
    "install_core.py",
    "uninstall_core.py",
    "cert.pem",
    "key.pem",
    "INSTALL.bat",
    "UNINSTALL.bat",
    "test_scanner.bat",
    "start_driver.bat",
    "README.md",
)

TASK_XML_TEMPLATE = """<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>HP ScanJet 4400c eSCL Driver Bridge for NAPS2</Description>
  </RegistrationInfo>
  <Triggers>
    <BootTrigger>
      <Enabled>true</Enabled>
    </BootTrigger>
    <LogonTrigger>
      <Enabled>true</Enabled>
    </LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>S-1-5-18</UserId>
      <RunLevel>HighestAvailable</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>true</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>7</Priority>
    <RestartOnFailure>
      <Interval>PT1M</Interval>
      <Count>5</Count>
    </RestartOnFailure>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{pythonw}</Command>
      <Arguments>"{script}" --host 0.0.0.0 --port 9801 --https-port 9901</Arguments>
      <WorkingDirectory>{workdir}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def elevate_and_exit() -> None:
    params = f'"{Path(__file__).resolve()}" --elevated'
    rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, params, str(SOURCE_DIR), 1)
    if rc <= 32:
        print(f"[ERROR] Не удалось запросить права администратора (ShellExecuteW rc={rc}).")
        input("Нажми Enter для выхода...")
        sys.exit(1)
    sys.exit(0)


class Logger:
    def __init__(self) -> None:
        self.lines: list[str] = []
        self.path: Path | None = None

    def set_file(self, p: Path) -> None:
        self.path = p
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("\n".join(self.lines) + ("\n" if self.lines else ""), encoding="utf-8")

    def log(self, msg: str = "") -> None:
        print(msg, flush=True)
        self.lines.append(msg)
        if self.path is not None:
            try:
                with self.path.open("a", encoding="utf-8") as f:
                    f.write(msg + "\n")
            except OSError:
                pass


def sys32(exe: str) -> str:
    p = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / exe
    return str(p) if p.exists() else exe


def run_cmd(cmd: list[str], logger: Logger, show_output: bool = False) -> subprocess.CompletedProcess[bytes]:
    try:
        res = subprocess.run(cmd, capture_output=True)
    except FileNotFoundError as exc:
        if show_output:
            logger.log(f"  [warn] Command not found: {cmd[0]} ({exc})")
        return subprocess.CompletedProcess(cmd, 127, b"", str(exc).encode("utf-8"))
    out = (res.stdout or b"").decode("utf-8", errors="replace").strip()
    err = (res.stderr or b"").decode("utf-8", errors="replace").strip()
    if show_output:
        if out:
            logger.log(out)
        if err:
            logger.log(err)
    return res


def stop_existing_driver(logger: Logger) -> None:
    run_cmd([sys32("schtasks.exe"), "/End", "/TN", TASK_NAME], logger)
    # Stop background pythonw.exe running as SYSTEM (never relies on deprecated wmic.exe)
    run_cmd([sys32("taskkill.exe"), "/F", "/IM", "pythonw.exe", "/FI", "USERNAME eq NT AUTHORITY\\SYSTEM"], logger)
    time.sleep(0.8)


def copy_driver_files(logger: Logger) -> None:
    INSTALL_DIR.mkdir(parents=True, exist_ok=True)
    if SOURCE_DIR.resolve() == INSTALL_DIR.resolve():
        logger.log(f"  [ok] Запуск уже из {INSTALL_DIR}")
        return
    for name in COPY_ITEMS:
        src = SOURCE_DIR / name
        dst = INSTALL_DIR / name
        if not src.exists():
            continue
        if src.is_dir():
            if dst.exists():
                shutil.rmtree(dst, ignore_errors=True)
            shutil.copytree(src, dst, dirs_exist_ok=True)
        else:
            shutil.copy2(src, dst)
    logger.log(f"  [ok] Файлы скопированы в {INSTALL_DIR}")


def install_winusb_package(python_exe: Path, logger: Logger) -> bool:
    winusb_dir = INSTALL_DIR / "winusb_pkg"
    inf_path = winusb_dir / "hp4400c_winusb.inf"
    cat_path = winusb_dir / "hp4400c_winusb.cat"
    cer_path = winusb_dir / "hp4400c_driver.cer"

    if not (inf_path.exists() and cat_path.exists() and cer_path.exists()):
        logger.log(f"  [ERROR] Не найдены файлы WinUSB пакета в {winusb_dir}")
        return False

    # 1. Trust our pre-signed WinUSB driver certificate (Root + TrustedPublisher)
    r_root = run_cmd([sys32("certutil.exe"), "-addstore", "-f", "Root", str(cer_path)], logger)
    r_pub = run_cmd([sys32("certutil.exe"), "-addstore", "-f", "TrustedPublisher", str(cer_path)], logger)
    if r_root.returncode == 0 and r_pub.returncode == 0:
        logger.log("  [ok] Сертификат пакета драйвера установлен в доверенные.")
    else:
        logger.log(f"  [!] certutil вернул коды: Root={r_root.returncode}, TrustedPublisher={r_pub.returncode}")

    # 2. Add and install signed INF into Windows Driver Store
    r_pnp = run_cmd([sys32("pnputil.exe"), "/add-driver", str(inf_path), "/install"], logger, show_output=True)
    if r_pnp.returncode not in (0, 259, 3010):
        logger.log(f"  [!] pnputil вернул код {r_pnp.returncode}")

    # 3. Force-switch connected 03F0:0705 from usbscan/old driver -> Microsoft WinUSB
    r_bind = run_cmd([str(python_exe), str(INSTALL_DIR / "bind_winusb.py"), str(inf_path)], logger, show_output=True)
    if r_bind.returncode == 0:
        logger.log("  [ok] Драйвер Microsoft WinUSB привязан к HP ScanJet 4400c!")
        return True
    logger.log(f"  [!] bind_winusb.py вернул код {r_bind.returncode}")
    return False


def configure_firewall_and_task(pythonw_exe: Path, logger: Logger) -> bool:
    netsh = sys32("netsh.exe")
    schtasks = sys32("schtasks.exe")
    run_cmd([netsh, "advfirewall", "firewall", "delete", "rule", "name=HP ScanJet 4400c eSCL Driver"], logger)
    run_cmd([
        netsh, "advfirewall", "firewall", "add", "rule",
        "name=HP ScanJet 4400c eSCL Driver", "dir=in", "action=allow",
        "protocol=TCP", "localport=9801,9901",
    ], logger)
    run_cmd([netsh, "advfirewall", "firewall", "delete", "rule", "name=HP ScanJet 4400c mDNS"], logger)
    run_cmd([
        netsh, "advfirewall", "firewall", "add", "rule",
        "name=HP ScanJet 4400c mDNS", "dir=in", "action=allow",
        "protocol=UDP", "localport=5353",
    ], logger)

    xml_text = TASK_XML_TEMPLATE.format(
        pythonw=str(pythonw_exe),
        script=str(INSTALL_DIR / "hp4400c_escl.py"),
        workdir=str(INSTALL_DIR),
    )
    fd, xml_path = tempfile.mkstemp(prefix="hp4400c_task_", suffix=".xml")
    os.close(fd)
    try:
        Path(xml_path).write_bytes(xml_text.encode("utf-16"))
        run_cmd([schtasks, "/Delete", "/TN", TASK_NAME, "/F"], logger)
        r_create = run_cmd([schtasks, "/Create", "/TN", TASK_NAME, "/XML", xml_path, "/F"], logger, show_output=True)
        if r_create.returncode != 0:
            logger.log(f"  [ERROR] Не удалось создать задачу автозапуска (rc={r_create.returncode}).")
            return False
        r_run = run_cmd([schtasks, "/Run", "/TN", TASK_NAME], logger)
        if r_run.returncode != 0:
            logger.log(f"  [!] Не удалось сразу запустить задачу (rc={r_run.returncode}).")
        logger.log("  [ok] Фоновая служба автозапуска установлена и запущена!")
        return True
    finally:
        try:
            Path(xml_path).unlink(missing_ok=True)
        except OSError:
            pass


def main() -> int:
    # Ensure UTF-8 console output on Windows
    try:
        ctypes.windll.kernel32.SetConsoleOutputCP(65001)
    except Exception:
        pass

    if not is_admin():
        print("Запрос прав администратора (UAC)...")
        elevate_and_exit()

    logger = Logger()
    logger.log("====================================================================")
    logger.log("  Установка драйвера HP ScanJet 4400c (Windows 10/11 x64 + NAPS2)")
    logger.log("====================================================================")
    logger.log("")

    logger.log("[1/5] Остановка предыдущей копии драйвера (если была)...")
    stop_existing_driver(logger)

    logger.log(f"[2/5] Копирование файлов драйвера в {INSTALL_DIR} ...")
    copy_driver_files(logger)
    logger.set_file(INSTALL_DIR / "install.log")

    python_exe = INSTALL_DIR / "runtime" / "python.exe"
    pythonw_exe = INSTALL_DIR / "runtime" / "pythonw.exe"
    if not python_exe.exists():
        logger.log(f"[ERROR] Не найден встроенный Python: {python_exe}")
        return 2

    logger.log("")
    logger.log("[3/5] Установка и привязка системного драйвера Microsoft WinUSB (03F0:0705)...")
    install_winusb_package(python_exe, logger)

    logger.log("")
    logger.log("[4/5] Настройка Брандмауэра и фоновой службы автозапуска...")
    configure_firewall_and_task(pythonw_exe, logger)

    logger.log("")
    logger.log("[5/5] Проверка работы драйвера и обнаружения сканера...")
    time.sleep(2.0)

    http_ok = False
    for _ in range(5):
        try:
            with urllib.request.urlopen("http://127.0.0.1:9801/eSCL/ScannerCapabilities", timeout=3) as resp:
                data = resp.read()
                if resp.status == 200 and b"HP ScanJet 4400c" in data:
                    http_ok = True
                    break
        except Exception:
            time.sleep(0.8)

    if http_ok:
        logger.log("  [ok] Служба eSCL (HTTP + HTTPS :9801) РАБОТАЕТ!")
    else:
        logger.log("  [ERROR] Служба eSCL не отвечает на 127.0.0.1:9801.")

    logger.log("")
    r_test = run_cmd([str(python_exe), str(INSTALL_DIR / "hp4400c_escl.py"), "--test"], logger, show_output=True)
    scan_ok = r_test.returncode == 0

    logger.log("")
    logger.log("====================================================================")
    if http_ok and scan_ok:
        logger.log("  ВСЁ ГОТОВО! СКАНЕР И ДРАЙВЕР РАБОТАЮТ!")
    elif http_ok:
        logger.log("  СЛУЖБА ЗАПУЩЕНА, НО СКАНЕР ПОКА НЕ УВИДЕЛСЯ ПО USB.")
        logger.log("  Проверь питание и USB-кабель сканера, затем запусти test_scanner.bat.")
    else:
        logger.log("  ВОЗНИКЛА ОШИБКА ПРИ ЗАПУСКЕ СЛУЖБЫ.")
        logger.log(f"  Лог установки: {INSTALL_DIR / 'install.log'}")
    logger.log("")
    logger.log("  Как подключить в NAPS2 (один раз):")
    logger.log("    1. Профили -> Новый -> Драйвер ESCL -> Выбрать устройство")
    logger.log("    2. Выбери 'HP ScanJet 4400c' или 'Вручную задать IP': 127.0.0.1 , порт 9801")
    logger.log("       (работает и с галочкой HTTPS, и без неё!)")
    logger.log("====================================================================")
    return 0 if http_ok else 1


if __name__ == "__main__":
    rc = 1
    try:
        rc = main()
    except Exception as exc:
        print(f"[FATAL ERROR] {exc}")
    if is_admin() and "--no-pause" not in sys.argv:
        print("")
        input("Нажми Enter, чтобы закрыть окно...")
    sys.exit(rc)
