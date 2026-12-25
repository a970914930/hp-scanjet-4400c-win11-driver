"""
HP ScanJet 4400c (USB 03f0:0705) -> NAPS2 eSCL Bridge Driver for Windows 10/11 x64.

Self-contained user-mode driver bridge:
- Talks to HP ScanJet 4400c via bundled 64-bit SANE rts8891 + libusb-1.0 (WinUSB).
- Exposes dual HTTP + HTTPS eSCL (AirScan) on port 9801 (and HTTPS on 9901),
  so NAPS2 connects whether "HTTPS" is checked or unchecked.
- Advertises _uscan._tcp.local. and _uscans._tcp.local. via mDNS so NAPS2
  discovers "HP ScanJet 4400c" automatically without typing an IP.
"""

from __future__ import annotations

import argparse
import http.server
import os
import re
import socket
import socketserver
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import xml.etree.ElementTree as ET
import zlib
from dataclasses import dataclass, field
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
SANE_DIR = BASE_DIR / "sane"
SANE_BIN = SANE_DIR / "bin"
SANE_ETC = SANE_DIR / "etc" / "sane.d"
CERT_FILE = BASE_DIR / "cert.pem"
KEY_FILE = BASE_DIR / "key.pem"

# HP ScanJet 4400c physical platen: 215.9 mm x 297.0 mm (8.5" x 11.69")
MAX_WIDTH_300 = 2550   # 8.5 in * 300
MAX_HEIGHT_300 = 3508  # 297 mm / 25.4 * 300
MAX_WIDTH_MM = 215.9
MAX_HEIGHT_MM = 297.0

SUPPORTED_DPIS = (75, 150, 300, 600, 1200)
SCANNER_UUID = "4400c000-03f0-0705-8891-000000004400"

SCAN_LOCK = threading.Lock()
LOG_LOCK = threading.Lock()
LOG_PATH: Path | None = None


def init_logging() -> None:
    global LOG_PATH
    try:
        LOG_PATH = BASE_DIR / "driver.log"
        if LOG_PATH.exists() and LOG_PATH.stat().st_size > 2 * 1024 * 1024:
            LOG_PATH.write_text("", encoding="utf-8")
    except OSError:
        LOG_PATH = None


def log(msg: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    with LOG_LOCK:
        if sys.stdout is not None:
            try:
                print(line, flush=True)
            except OSError:
                pass
        if LOG_PATH is not None:
            try:
                with LOG_PATH.open("a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except OSError:
                pass


def sane_env() -> dict[str, str]:
    env = os.environ.copy()
    path_parts = [str(SANE_BIN)]
    if env.get("PATH"):
        path_parts.append(env["PATH"])
    env["PATH"] = os.pathsep.join(path_parts)
    env["SANE_CONFIG_DIR"] = str(SANE_ETC)
    # Strip any SANE_DEBUG_* vars because MSYS2 sane-1.4.0-4 crashes in debug logger
    for k in list(env.keys()):
        if k.startswith("SANE_DEBUG"):
            env.pop(k, None)
    return env


def run_sane_cmd(args: list[str], timeout: int = 180) -> subprocess.CompletedProcess[bytes]:
    exe = SANE_BIN / args[0]
    if not exe.exists():
        raise FileNotFoundError(f"SANE binary not found: {exe}")
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(
        [str(exe), *args[1:]],
        env=sane_env(),
        cwd=str(SANE_DIR),
        capture_output=True,
        timeout=timeout,
        creationflags=creationflags,
    )


def detect_scanner_device() -> str | None:
    """Return SANE device URI (e.g. 'libusb:001:002' or 'rts8891:libusb:001:002') if detected."""
    res = run_sane_cmd(["scanimage.exe", "-f", "%d\n"], timeout=30)
    out = res.stdout.decode("utf-8", errors="replace")
    for line in out.splitlines():
        line = line.strip()
        if line and (":" in line):
            return line
    return None


def make_png(width: int, height: int, color_type: int, rows: list[bytes]) -> bytes:
    """Minimal pure-Python PNG encoder (color_type: 0=Gray8, 2=RGB24)."""
    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    raw = b"".join(b"\x00" + row for row in rows)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw, level=6))
        + chunk(b"IEND", b"")
    )


def generate_mock_png(width_px: int, height_px: int, color_mode: str) -> bytes:
    w = max(64, min(width_px, 1200))
    h = max(64, min(height_px, 1600))
    if color_mode == "RGB24":
        rows = []
        for y in range(h):
            r = (y * 255) // h
            if y < 12 or y >= h - 12:
                row = bytes([40, 90, 180]) * w
            else:
                row = bytes([40, 90, 180]) * 12 + bytes([245, 245 - (r // 6), 235]) * (w - 24) + bytes([40, 90, 180]) * 12
            rows.append(row)
        return make_png(w, h, 2, rows)
    else:
        rows = []
        for y in range(h):
            val = 245 if (y // 20) % 2 == 0 else 220
            if y < 12 or y >= h - 12:
                row = bytes([40]) * w
            else:
                row = bytes([40]) * 12 + bytes([val]) * (w - 24) + bytes([40]) * 12
            rows.append(row)
        return make_png(w, h, 0, rows)


def pnm_to_png(pnm: bytes) -> bytes:
    """Convert binary PNM (P4/P5/P6) from scanimage to PNG without external libraries."""
    idx = 0
    n = len(pnm)

    def next_token() -> bytes:
        nonlocal idx
        while idx < n:
            if pnm[idx:idx + 1] in b" \t\r\n":
                idx += 1
            elif pnm[idx:idx + 1] == b"#":
                while idx < n and pnm[idx:idx + 1] != b"\n":
                    idx += 1
            else:
                break
        start = idx
        while idx < n and pnm[idx:idx + 1] not in b" \t\r\n#":
            idx += 1
        return pnm[start:idx]

    magic = next_token()
    width = int(next_token())
    height = int(next_token())
    if magic in (b"P5", b"P6"):
        maxval = int(next_token())
        if maxval != 255:
            raise ValueError(f"Unsupported PNM maxval: {maxval}")
    if idx < n and pnm[idx:idx + 1] in b" \t\r\n":
        idx += 1
    data = pnm[idx:]

    if magic == b"P6":
        stride = width * 3
        rows = [data[y * stride:(y + 1) * stride] for y in range(height)]
        return make_png(width, height, 2, rows)
    if magic == b"P5":
        stride = width
        rows = [data[y * stride:(y + 1) * stride] for y in range(height)]
        return make_png(width, height, 0, rows)
    if magic == b"P4":
        row_bytes = (width + 7) // 8
        rows = []
        for y in range(height):
            packed = data[y * row_bytes:(y + 1) * row_bytes]
            line = bytearray(width)
            for x in range(width):
                bit = (packed[x >> 3] >> (7 - (x & 7))) & 1
                line[x] = 0 if bit else 255
            rows.append(bytes(line))
        return make_png(width, height, 0, rows)
    raise ValueError(f"Unsupported PNM magic: {magic!r}")


def snap_dpi(requested: int) -> int:
    return min(SUPPORTED_DPIS, key=lambda d: abs(d - requested))


@dataclass
class ScanJob:
    job_id: str
    dpi: int = 300
    color_mode: str = "RGB24"
    doc_format: str = "image/png"
    x_mm: float = 0.0
    y_mm: float = 0.0
    w_mm: float = MAX_WIDTH_MM
    h_mm: float = MAX_HEIGHT_MM
    state: str = "Pending"
    served: bool = False
    created_at: float = field(default_factory=time.time)


class BridgeState:
    def __init__(self, mock: bool = False, device_override: str | None = None):
        self.mock = mock
        self.device_override = device_override
        self.jobs: dict[str, ScanJob] = {}
        self.busy = False
        self.last_error = ""

    def scanner_capabilities_xml(self) -> str:
        res_xml = "\n".join(
            f"            <scan:DiscreteResolution>"
            f"<scan:XResolution>{d}</scan:XResolution>"
            f"<scan:YResolution>{d}</scan:YResolution>"
            f"</scan:DiscreteResolution>"
            for d in SUPPORTED_DPIS
        )
        return f"""<?xml version="1.0" encoding="UTF-8"?>
<scan:ScannerCapabilities xmlns:scan="http://schemas.hp.com/imaging/escl/2011/05/03"
                          xmlns:pwg="http://www.pwg.org/schemas/2010/12/sm">
  <pwg:Version>2.63</pwg:Version>
  <pwg:MakeAndModel>HP ScanJet 4400c</pwg:MakeAndModel>
  <scan:Manufacturer>Hewlett-Packard</scan:Manufacturer>
  <scan:SerialNumber>HP4400C-03F0-0705</scan:SerialNumber>
  <scan:UUID>{SCANNER_UUID}</scan:UUID>
  <scan:AdminURI>http://127.0.0.1:9801/</scan:AdminURI>
  <scan:Platen>
    <scan:PlatenInputCaps>
      <scan:MinWidth>16</scan:MinWidth>
      <scan:MaxWidth>{MAX_WIDTH_300}</scan:MaxWidth>
      <scan:MinHeight>16</scan:MinHeight>
      <scan:MaxHeight>{MAX_HEIGHT_300}</scan:MaxHeight>
      <scan:MaxScanRegions>1</scan:MaxScanRegions>
      <scan:SettingProfiles>
        <scan:SettingProfile>
          <scan:ColorModes>
            <scan:ColorMode>BlackAndWhite1</scan:ColorMode>
            <scan:ColorMode>Grayscale8</scan:ColorMode>
            <scan:ColorMode>RGB24</scan:ColorMode>
          </scan:ColorModes>
          <scan:DocumentFormats>
            <pwg:DocumentFormat>image/png</pwg:DocumentFormat>
            <scan:DocumentFormatExt>image/png</scan:DocumentFormatExt>
          </scan:DocumentFormats>
          <scan:SupportedResolutions>
            <scan:DiscreteResolutions>
{res_xml}
            </scan:DiscreteResolutions>
          </scan:SupportedResolutions>
          <scan:ColorSpaces>
            <scan:ColorSpace>sRGB</scan:ColorSpace>
          </scan:ColorSpaces>
        </scan:SettingProfile>
      </scan:SettingProfiles>
      <scan:SupportedIntents>
        <scan:Intent>Document</scan:Intent>
        <scan:Intent>Photo</scan:Intent>
        <scan:Intent>Preview</scan:Intent>
      </scan:SupportedIntents>
      <scan:MaxOpticalXResolution>1200</scan:MaxOpticalXResolution>
      <scan:MaxOpticalYResolution>1200</scan:MaxOpticalYResolution>
    </scan:PlatenInputCaps>
  </scan:Platen>
</scan:ScannerCapabilities>
"""

    def scanner_status_xml(self) -> str:
        state_str = "Processing" if self.busy else "Idle"
        job_entries = []
        for j in list(self.jobs.values())[-10:]:
            job_entries.append(
                f"    <scan:JobInfo>\n"
                f"      <pwg:JobUri>/eSCL/ScanJobs/{j.job_id}</pwg:JobUri>\n"
                f"      <pwg:JobUuid>{j.job_id}</pwg:JobUuid>\n"
                f"      <scan:Age>{int(time.time() - j.created_at)}</scan:Age>\n"
                f"      <pwg:ImagesCompleted>{1 if j.served else 0}</pwg:ImagesCompleted>\n"
                f"      <pwg:ImagesToTransfer>{0 if j.served else 1}</pwg:ImagesToTransfer>\n"
                f"      <pwg:JobState>{j.state}</pwg:JobState>\n"
                f"    </scan:JobInfo>"
            )
        jobs_xml = "\n".join(job_entries)
        return f"""<?xml version="1.0" encoding="UTF-8"?>
<scan:ScannerStatus xmlns:scan="http://schemas.hp.com/imaging/escl/2011/05/03"
                    xmlns:pwg="http://www.pwg.org/schemas/2010/12/sm">
  <pwg:Version>2.63</pwg:Version>
  <pwg:State>{state_str}</pwg:State>
  <scan:Jobs>
{jobs_xml}
  </scan:Jobs>
</scan:ScannerStatus>
"""

    def execute_scan(self, job: ScanJob) -> tuple[bytes, str]:
        if self.mock:
            w_px = int(round((job.w_mm / 25.4) * job.dpi))
            h_px = int(round((job.h_mm / 25.4) * job.dpi))
            return generate_mock_png(w_px, h_px, job.color_mode), "image/png"

        mode_map = {
            "RGB24": "Color",
            "Grayscale8": "Gray",
            "BlackAndWhite1": "Lineart",
        }
        sane_mode = mode_map.get(job.color_mode, "Color")
        want_jpeg = job.doc_format == "image/jpeg"
        sane_fmt = "jpeg" if want_jpeg else "png"

        left = max(0.0, min(job.x_mm, MAX_WIDTH_MM - 1.0))
        top = max(0.0, min(job.y_mm, MAX_HEIGHT_MM - 1.0))
        width = max(1.0, min(job.w_mm, MAX_WIDTH_MM - left))
        height = max(1.0, min(job.h_mm, MAX_HEIGHT_MM - top))

        with SCAN_LOCK:
            self.busy = True
            tmp_path = None
            try:
                fd, tmp_name = tempfile.mkstemp(prefix="hp4400c_", suffix=".png")
                os.close(fd)
                tmp_path = Path(tmp_name)

                worker = BASE_DIR / "sane_direct.py"
                py_exe = Path(sys.executable)
                if py_exe.name.lower() == "pythonw.exe":
                    cand = py_exe.with_name("python.exe")
                    if cand.exists():
                        py_exe = cand

                cmd = [
                    str(py_exe),
                    str(worker),
                    "--sane-dir", str(SANE_DIR),
                    "--mode", sane_mode,
                    "--dpi", str(job.dpi),
                    "--left", f"{left:.2f}",
                    "--top", f"{top:.2f}",
                    "--width", f"{width:.2f}",
                    "--height", f"{height:.2f}",
                    "--out", str(tmp_path),
                ]
                if self.device_override:
                    cmd.extend(["--device", self.device_override])

                log(f"[scan] Running direct SANE scan: mode={sane_mode} dpi={job.dpi} area=({left:.1f},{top:.1f},{width:.1f}x{height:.1f}mm)")
                creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                res = subprocess.run(cmd, capture_output=True, timeout=240, creationflags=creationflags)
                if res.returncode != 0 or not tmp_path.exists() or tmp_path.stat().st_size == 0:
                    err_txt = (res.stderr or res.stdout).decode("utf-8", errors="replace").strip()
                    self.last_error = err_txt or f"sane_direct exited with code {res.returncode}"
                    raise RuntimeError(self.last_error)

                png_bytes = tmp_path.read_bytes()
                if png_bytes[:8] != b"\x89PNG\r\n\x1a\n":
                    raise RuntimeError("Direct SANE worker produced invalid PNG output")
                self.last_error = ""
                return png_bytes, "image/png"
            finally:
                if tmp_path is not None:
                    try:
                        tmp_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                self.busy = False


def parse_scan_settings(xml_bytes: bytes) -> ScanJob:
    job = ScanJob(job_id=str(uuid.uuid4()))
    if not xml_bytes.strip():
        return job

    root = ET.fromstring(xml_bytes)

    def find_text(local_name: str) -> str | None:
        for elem in root.iter():
            tag = elem.tag.split("}")[-1]
            if tag == local_name and elem.text:
                return elem.text.strip()
        return None

    xres = find_text("XResolution")
    yres = find_text("YResolution")
    if xres and xres.isdigit():
        job.dpi = snap_dpi(int(xres))
    elif yres and yres.isdigit():
        job.dpi = snap_dpi(int(yres))

    cm = find_text("ColorMode")
    if cm in ("RGB24", "Grayscale8", "BlackAndWhite1"):
        job.color_mode = cm

    fmt = find_text("DocumentFormatExt") or find_text("DocumentFormat")
    if fmt in ("image/png", "image/jpeg"):
        job.doc_format = fmt

    xo = find_text("XOffset")
    yo = find_text("YOffset")
    w = find_text("Width")
    h = find_text("Height")
    if xo and xo.isdigit():
        job.x_mm = int(xo) * 25.4 / 300.0
    if yo and yo.isdigit():
        job.y_mm = int(yo) * 25.4 / 300.0
    if w and w.isdigit():
        job.w_mm = int(w) * 25.4 / 300.0
    if h and h.isdigit():
        job.h_mm = int(h) * 25.4 / 300.0

    return job


def make_handler(state: BridgeState):
    class EsclHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args) -> None:
            proto = "https" if isinstance(self.connection, ssl.SSLSocket) else "http"
            log(f"[{proto}] {self.address_string()} - {fmt % args}")

        def send_bytes(self, code: int, body: bytes, content_type: str, extra_headers: dict[str, str] | None = None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            if body:
                self.wfile.write(body)

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0]
            low = path.lower().rstrip("/")

            if low in ("", "/index.html"):
                mode_label = "MOCK MODE" if state.mock else "LIVE USB (rts8891)"
                html = (
                    f"<html><head><meta charset='utf-8'><title>HP ScanJet 4400c eSCL Driver</title></head>"
                    f"<body style='font-family:Segoe UI,sans-serif;max-width:720px;margin:2rem auto;'>"
                    f"<h2>HP ScanJet 4400c — eSCL Driver for NAPS2</h2>"
                    f"<p><b>Mode:</b> {mode_label}</p>"
                    f"<p><b>Status:</b> {'Scanning...' if state.busy else 'Idle'}</p>"
                    f"<p><b>NAPS2 Setup:</b> ESCL Driver &rarr; Choose device &rarr; <b>HP ScanJet 4400c</b> "
                    f"(or Manual IP: <code>127.0.0.1</code> port <code>9801</code>, HTTP or HTTPS)</p>"
                    f"<p><b>Endpoints:</b> <a href='/eSCL/ScannerCapabilities'>/eSCL/ScannerCapabilities</a> | "
                    f"<a href='/eSCL/ScannerStatus'>/eSCL/ScannerStatus</a></p>"
                    f"{('<p style=\"color:red\"><b>Last error:</b> ' + state.last_error + '</p>') if state.last_error else ''}"
                    f"</body></html>"
                ).encode("utf-8")
                self.send_bytes(200, html, "text/html; charset=utf-8")
                return

            if low == "/escl/scannercapabilities":
                self.send_bytes(200, state.scanner_capabilities_xml().encode("utf-8"), "text/xml; charset=utf-8")
                return

            if low == "/escl/scannerstatus":
                self.send_bytes(200, state.scanner_status_xml().encode("utf-8"), "text/xml; charset=utf-8")
                return

            m = re.match(r"^/escl/scanjobs/([^/]+)/nextdocument$", low)
            if m:
                job_id = m.group(1)
                job = state.jobs.get(job_id)
                if job is None or job.served or job.state == "Canceled":
                    self.send_bytes(404, b"", "text/plain")
                    return
                job.state = "Processing"
                try:
                    img_bytes, ctype = state.execute_scan(job)
                except Exception as exc:
                    job.state = "Aborted"
                    job.served = True
                    log(f"[error] Scan failed: {exc}")
                    # Return 500 (not 503!) so NAPS2 fails fast instead of retrying forever
                    self.send_bytes(500, str(exc).encode("utf-8"), "text/plain; charset=utf-8")
                    return
                job.served = True
                job.state = "Completed"
                self.send_bytes(200, img_bytes, ctype)
                return

            self.send_bytes(404, b"Not Found", "text/plain")

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0].lower().rstrip("/")
            if path == "/escl/scanjobs":
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length) if length > 0 else b""
                try:
                    job = parse_scan_settings(body)
                except Exception as exc:
                    log(f"[error] Bad ScanSettings XML: {exc}")
                    self.send_bytes(400, f"Invalid ScanSettings XML: {exc}".encode("utf-8"), "text/plain")
                    return
                state.jobs[job.job_id] = job
                scheme = "https" if isinstance(self.connection, ssl.SSLSocket) else "http"
                host = self.headers.get("Host") or "127.0.0.1:9801"
                location = f"{scheme}://{host}/eSCL/ScanJobs/{job.job_id}"
                log(
                    f"[job] Created {job.job_id}: {job.dpi} DPI, {job.color_mode}, "
                    f"{job.doc_format}, area=({job.x_mm:.1f},{job.y_mm:.1f},{job.w_mm:.1f}x{job.h_mm:.1f} mm)"
                )
                self.send_bytes(201, b"", "text/plain", {"Location": location})
                return

            self.send_bytes(404, b"Not Found", "text/plain")

        def do_DELETE(self) -> None:
            path = self.path.split("?", 1)[0].lower().rstrip("/")
            m = re.match(r"^/escl/scanjobs/([^/]+)$", path)
            if m:
                job_id = m.group(1)
                job = state.jobs.get(job_id)
                if job:
                    job.state = "Canceled"
                    job.served = True
                    self.send_bytes(200, b"", "text/plain")
                    return
            self.send_bytes(404, b"", "text/plain")

    return EsclHandler


class DualProtocolHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    """Handles BOTH plain HTTP and HTTPS (TLS) on the same listening port."""
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address, handler_cls, ssl_context: ssl.SSLContext | None = None):
        self.ssl_context = ssl_context
        super().__init__(server_address, handler_cls)

    def process_request_thread(self, request, client_address) -> None:
        if self.ssl_context is not None:
            try:
                request.settimeout(5.0)
                first_byte = request.recv(1, socket.MSG_PEEK)
                request.settimeout(None)
                if first_byte == b"\x16":  # TLS ClientHello
                    request = self.ssl_context.wrap_socket(request, server_side=True)
            except Exception as exc:
                log(f"[tls] Handshake error from {client_address}: {exc}")
                self.shutdown_request(request)
                return
        super().process_request_thread(request, client_address)


# ---------------------------------------------------------------------------
# Pure-Python mDNS (_uscan._tcp.local. + _uscans._tcp.local.) responder
# ---------------------------------------------------------------------------
MDNS_ADDR = "224.0.0.251"
MDNS_PORT = 5353
SVC_HTTP = "_uscan._tcp.local."
SVC_HTTPS = "_uscans._tcp.local."
INST_HTTP = "HP ScanJet 4400c._uscan._tcp.local."
INST_HTTPS = "HP ScanJet 4400c._uscans._tcp.local."
SERVICE_HOST = "hp-scanjet-4400c.local."
DNSSD_META = "_services._dns-sd._udp.local."


def get_primary_ipv4() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 80))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("0."):
                return ip
    except OSError:
        pass
    try:
        ip = socket.gethostbyname(socket.gethostname())
        if ip and not ip.startswith("0."):
            return ip
    except OSError:
        pass
    return "127.0.0.1"


def _dns_encode_name(name: str) -> bytes:
    out = bytearray()
    for label in name.rstrip(".").split("."):
        b = label.encode("utf-8")
        out.append(len(b))
        out.extend(b)
    out.append(0)
    return bytes(out)


def _dns_decode_name(pkt: bytes, offset: int) -> tuple[str, int]:
    labels: list[str] = []
    jumped = False
    orig_next = offset
    seen: set[int] = set()
    while offset < len(pkt):
        if offset in seen:
            break
        seen.add(offset)
        length = pkt[offset]
        if length == 0:
            offset += 1
            if not jumped:
                orig_next = offset
            break
        if (length & 0xC0) == 0xC0 and offset + 1 < len(pkt):
            ptr = ((length & 0x3F) << 8) | pkt[offset + 1]
            if not jumped:
                orig_next = offset + 2
                jumped = True
            offset = ptr
            continue
        offset += 1
        labels.append(pkt[offset:offset + length].decode("utf-8", errors="replace"))
        offset += length
        if not jumped:
            orig_next = offset
    return ".".join(labels) + ".", orig_next


def _dns_rr(name: str, rtype: int, rclass: int, ttl: int, rdata: bytes) -> bytes:
    return _dns_encode_name(name) + struct.pack(">HHIH", rtype, rclass, ttl, len(rdata)) + rdata


def build_mdns_response(
    http_port: int,
    https_port: int | None,
    ip_addr: str,
    include_meta: bool = False,
    ttl: int = 120,
) -> bytes:
    txt_items = [
        "txtvers=1",
        "vers=2.63",
        "rs=eSCL",
        "ty=HP ScanJet 4400c",
        f"uuid={SCANNER_UUID}",
        "pdl=image/png",
        "cs=color,grayscale,binary",
        "is=platen",
        "duplex=F",
        f"adminurl=http://{ip_addr}:{http_port}/",
    ]
    txt_rdata = b"".join(bytes([len(s.encode("utf-8"))]) + s.encode("utf-8") for s in txt_items)
    a_rdata = socket.inet_aton(ip_addr)

    answers = []
    if include_meta:
        answers.append(_dns_rr(DNSSD_META, 12, 0x0001, ttl, _dns_encode_name(SVC_HTTP)))
        if https_port:
            answers.append(_dns_rr(DNSSD_META, 12, 0x0001, ttl, _dns_encode_name(SVC_HTTPS)))

    # HTTP _uscan._tcp
    srv_http = struct.pack(">HHH", 0, 0, http_port) + _dns_encode_name(SERVICE_HOST)
    answers.append(_dns_rr(SVC_HTTP, 12, 0x0001, ttl, _dns_encode_name(INST_HTTP)))
    answers.append(_dns_rr(INST_HTTP, 33, 0x8001, ttl, srv_http))
    answers.append(_dns_rr(INST_HTTP, 16, 0x8001, ttl, txt_rdata))

    # HTTPS _uscans._tcp
    if https_port:
        srv_https = struct.pack(">HHH", 0, 0, https_port) + _dns_encode_name(SERVICE_HOST)
        answers.append(_dns_rr(SVC_HTTPS, 12, 0x0001, ttl, _dns_encode_name(INST_HTTPS)))
        answers.append(_dns_rr(INST_HTTPS, 33, 0x8001, ttl, srv_https))
        answers.append(_dns_rr(INST_HTTPS, 16, 0x8001, ttl, txt_rdata))

    answers.append(_dns_rr(SERVICE_HOST, 1, 0x8001, ttl, a_rdata))
    header = struct.pack(">HHHHHH", 0, 0x8400, 0, len(answers), 0, 0)
    return header + b"".join(answers)


class MdnsAdvertiser(threading.Thread):
    def __init__(self, http_port: int, https_port: int | None, ip_addr: str):
        super().__init__(daemon=True)
        self.http_port = http_port
        self.https_port = https_port
        self.ip_addr = ip_addr
        self.stop_event = threading.Event()

    def run(self) -> None:
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("", MDNS_PORT))
            # Join multicast on both default interface and active local IPv4
            for iface in ("0.0.0.0", self.ip_addr):
                try:
                    mreq = struct.pack("4s4s", socket.inet_aton(MDNS_ADDR), socket.inet_aton(iface))
                    sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
                except OSError:
                    pass
            try:
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(self.ip_addr))
            except OSError:
                pass
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
            sock.settimeout(1.0)
        except OSError as exc:
            log(f"[mdns] Could not bind mDNS ({exc}); Manual IP 127.0.0.1:{self.http_port} still works.")
            return

        log(f"[mdns] Advertising 'HP ScanJet 4400c' -> {self.ip_addr}:{self.http_port} (HTTPS:{self.https_port})")
        announce_pkt = build_mdns_response(self.http_port, self.https_port, self.ip_addr, include_meta=True)
        for _ in range(3):
            try:
                sock.sendto(announce_pkt, (MDNS_ADDR, MDNS_PORT))
            except OSError:
                pass
            time.sleep(0.3)

        watch = {
            SVC_HTTP.lower(), SVC_HTTPS.lower(),
            INST_HTTP.lower(), INST_HTTPS.lower(),
            SERVICE_HOST.lower(),
        }
        while not self.stop_event.is_set():
            try:
                data, addr = sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break

            if len(data) < 12:
                continue
            _txid, flags, qdcount, _, _, _ = struct.unpack(">HHHHHH", data[:12])
            if (flags & 0x8000) != 0 or qdcount == 0:
                continue

            offset = 12
            want_reply = False
            want_meta = False
            for _ in range(qdcount):
                try:
                    qname, offset = _dns_decode_name(data, offset)
                    if offset + 4 > len(data):
                        break
                    offset += 4
                except Exception:
                    break
                qn = qname.lower()
                if qn in watch:
                    want_reply = True
                elif qn == DNSSD_META.lower():
                    want_reply = True
                    want_meta = True

            if want_reply:
                pkt = build_mdns_response(self.http_port, self.https_port, self.ip_addr, include_meta=want_meta)
                try:
                    sock.sendto(pkt, (MDNS_ADDR, MDNS_PORT))
                except OSError:
                    pass

        try:
            sock.sendto(build_mdns_response(self.http_port, self.https_port, self.ip_addr, ttl=0), (MDNS_ADDR, MDNS_PORT))
        except OSError:
            pass
        sock.close()

    def stop(self) -> None:
        self.stop_event.set()


def run_diagnostics() -> int:
    print("=== HP ScanJet 4400c SANE Diagnostics ===")
    print(f"SANE bin: {SANE_BIN}")
    print(f"SANE etc: {SANE_ETC}")

    print("\n1) Checking SANE version (scanimage.exe --version):")
    try:
        r0 = run_sane_cmd(["scanimage.exe", "--version"], timeout=15)
        print(r0.stdout.decode("utf-8", errors="replace").strip() or "(no stdout)")
    except Exception as exc:
        print(f"ERROR running scanimage.exe: {exc}")

    print("\n2) Checking USB scanners (sane-find-scanner.exe -q):")
    try:
        r1 = run_sane_cmd(["sane-find-scanner.exe", "-q"], timeout=30)
        print(r1.stdout.decode("utf-8", errors="replace").strip() or "(none found)")
        if r1.stderr:
            print("[stderr]", r1.stderr.decode("utf-8", errors="replace").strip())
    except Exception as exc:
        print(f"ERROR running sane-find-scanner.exe: {exc}")

    print("\n3) Checking SANE rts8891 device list (scanimage.exe -L):")
    try:
        r2 = run_sane_cmd(["scanimage.exe", "-L"], timeout=30)
        out = r2.stdout.decode("utf-8", errors="replace").strip()
        print(out or "(no stdout)")
        if r2.stderr:
            print("[stderr]", r2.stderr.decode("utf-8", errors="replace").strip())
        dev = detect_scanner_device()
        if dev:
            print(f"\nSUCCESS! Scanner detected: {dev}")
            print("\n4) Querying scanner options (scanimage.exe -A):")
            r3 = run_sane_cmd(["scanimage.exe", "-d", dev, "-A"], timeout=30)
            print(r3.stdout.decode("utf-8", errors="replace").strip()[:2000])
            return 0
        print("\nScanner NOT yet detected by rts8891.")
        print("Check: 1) Scanner power & USB cable, 2) WinUSB driver installed for 03F0:0705.")
        return 1
    except Exception as exc:
        print(f"ERROR running scanimage.exe: {exc}")
        return 2


def load_ssl_context() -> ssl.SSLContext | None:
    if CERT_FILE.exists() and KEY_FILE.exists():
        try:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(str(CERT_FILE), str(KEY_FILE))
            return ctx
        except Exception as exc:
            log(f"[tls] Failed to load cert.pem/key.pem: {exc}")
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description="HP ScanJet 4400c eSCL Bridge Driver for NAPS2")
    parser.add_argument("--host", default="0.0.0.0", help="Bind address (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=9801, help="Primary HTTP/HTTPS port (default: 9801)")
    parser.add_argument("--https-port", type=int, default=9901, help="Secondary HTTPS/HTTP port (default: 9901, 0 to disable)")
    parser.add_argument("--mock", action="store_true", help="Use synthetic test image instead of USB scanner")
    parser.add_argument("--no-mdns", action="store_true", help="Disable mDNS auto-discovery advertiser")
    parser.add_argument("--device", default=None, help="Explicit SANE device URI")
    parser.add_argument("--test", action="store_true", help="Run SANE/USB scanner detection diagnostics and exit")
    args = parser.parse_args()

    if args.test:
        return run_diagnostics()

    init_logging()
    ssl_ctx = load_ssl_context()
    state = BridgeState(mock=args.mock, device_override=args.device)
    handler_cls = make_handler(state)

    servers: list[DualProtocolHTTPServer] = []
    srv1 = DualProtocolHTTPServer((args.host, args.port), handler_cls, ssl_context=ssl_ctx)
    servers.append(srv1)

    https_port_active: int | None = None
    if args.https_port and args.https_port != args.port and ssl_ctx is not None:
        try:
            srv2 = DualProtocolHTTPServer((args.host, args.https_port), handler_cls, ssl_context=ssl_ctx)
            servers.append(srv2)
            https_port_active = args.https_port
            threading.Thread(target=srv2.serve_forever, daemon=True).start()
        except OSError as exc:
            log(f"[http] Could not bind secondary port {args.https_port}: {exc}")

    adv_ip = "127.0.0.1" if args.host == "127.0.0.1" else get_primary_ipv4()
    mdns = None
    if not args.no_mdns:
        mdns = MdnsAdvertiser(args.port, https_port_active or args.port, adv_ip)
        mdns.start()

    log(f"HP ScanJet 4400c eSCL Driver listening on port {args.port} (HTTP+HTTPS) and {https_port_active or '-'} (HTTPS)")
    log(f"NAPS2: ESCL Driver -> Choose device -> 'HP ScanJet 4400c' OR Manual IP 127.0.0.1:{args.port} (HTTP or HTTPS)")
    try:
        srv1.serve_forever()
    except KeyboardInterrupt:
        log("Stopping driver...")
        if mdns:
            mdns.stop()
        for s in servers:
            s.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
