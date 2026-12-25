"""
Direct binary SANE ctypes wrapper for libsane-1.dll (rts8891 backend).

Reads raw pixel frames directly in memory via sane_read() — completely avoiding
MSYS2 scanimage.exe's Windows text-mode stdout/file CRLF (\\n -> \\r\\n) bug!
"""

from __future__ import annotations

import argparse
import ctypes
import os
import struct
import sys
import zlib
from pathlib import Path

SANE_STATUS_GOOD = 0
SANE_STATUS_EOF = 5

SANE_TYPE_BOOL = 0
SANE_TYPE_INT = 1
SANE_TYPE_FIXED = 2
SANE_TYPE_STRING = 3

SANE_ACTION_GET_VALUE = 0
SANE_ACTION_SET_VALUE = 1

SANE_FRAME_GRAY = 0
SANE_FRAME_RGB = 1


class SANE_Device(ctypes.Structure):
    _fields_ = [
        ("name", ctypes.c_char_p),
        ("vendor", ctypes.c_char_p),
        ("model", ctypes.c_char_p),
        ("type", ctypes.c_char_p),
    ]


class SANE_Option_Descriptor(ctypes.Structure):
    _fields_ = [
        ("name", ctypes.c_char_p),
        ("title", ctypes.c_char_p),
        ("desc", ctypes.c_char_p),
        ("type", ctypes.c_int),
        ("unit", ctypes.c_int),
        ("size", ctypes.c_int),
        ("cap", ctypes.c_int),
        ("constraint_type", ctypes.c_int),
        ("constraint_ptr", ctypes.c_void_p),
    ]


class SANE_Parameters(ctypes.Structure):
    _fields_ = [
        ("format", ctypes.c_int),
        ("last_frame", ctypes.c_int),
        ("bytes_per_line", ctypes.c_int),
        ("pixels_per_line", ctypes.c_int),
        ("lines", ctypes.c_int),
        ("depth", ctypes.c_int),
    ]


def _load_sane(sane_dir: Path) -> ctypes.CDLL:
    bin_dir = sane_dir / "bin"
    etc_dir = sane_dir / "etc" / "sane.d"
    os.environ["SANE_CONFIG_DIR"] = str(etc_dir)
    # Prevent MSYS2 sane-1.4.0-4 debug logger crash
    for k in list(os.environ.keys()):
        if k.startswith("SANE_DEBUG"):
            os.environ.pop(k, None)
    if hasattr(os, "add_dll_directory"):
        os.add_dll_directory(str(bin_dir))
    os.environ["PATH"] = str(bin_dir) + os.pathsep + os.environ.get("PATH", "")

    lib = ctypes.CDLL(str(bin_dir / "libsane-1.dll"))
    lib.sane_init.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_void_p]
    lib.sane_init.restype = ctypes.c_int
    lib.sane_exit.argtypes = []
    lib.sane_exit.restype = None
    lib.sane_get_devices.argtypes = [ctypes.POINTER(ctypes.POINTER(ctypes.POINTER(SANE_Device))), ctypes.c_int]
    lib.sane_get_devices.restype = ctypes.c_int
    lib.sane_open.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.c_void_p)]
    lib.sane_open.restype = ctypes.c_int
    lib.sane_close.argtypes = [ctypes.c_void_p]
    lib.sane_close.restype = None
    lib.sane_get_option_descriptor.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.sane_get_option_descriptor.restype = ctypes.POINTER(SANE_Option_Descriptor)
    lib.sane_control_option.argtypes = [
        ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int),
    ]
    lib.sane_control_option.restype = ctypes.c_int
    lib.sane_get_parameters.argtypes = [ctypes.c_void_p, ctypes.POINTER(SANE_Parameters)]
    lib.sane_get_parameters.restype = ctypes.c_int
    lib.sane_start.argtypes = [ctypes.c_void_p]
    lib.sane_start.restype = ctypes.c_int
    lib.sane_read.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
    lib.sane_read.restype = ctypes.c_int
    lib.sane_cancel.argtypes = [ctypes.c_void_p]
    lib.sane_cancel.restype = None
    lib.sane_strstatus.argtypes = [ctypes.c_int]
    lib.sane_strstatus.restype = ctypes.c_char_p
    return lib


def _status_str(lib: ctypes.CDLL, st: int) -> str:
    s = lib.sane_strstatus(st)
    return s.decode("utf-8", errors="replace") if s else f"status={st}"


def _find_options(lib: ctypes.CDLL, handle: ctypes.c_void_p) -> dict[str, tuple[int, SANE_Option_Descriptor]]:
    num_opts = ctypes.c_int(0)
    st = lib.sane_control_option(handle, 0, SANE_ACTION_GET_VALUE, ctypes.byref(num_opts), None)
    if st != SANE_STATUS_GOOD:
        raise RuntimeError(f"Failed to query option count: {_status_str(lib, st)}")
    opts: dict[str, tuple[int, SANE_Option_Descriptor]] = {}
    for i in range(1, num_opts.value):
        p = lib.sane_get_option_descriptor(handle, i)
        if not p:
            continue
        desc = p.contents
        if desc.name:
            opts[desc.name.decode("utf-8", errors="replace")] = (i, desc)
    return opts


def _set_opt(lib: ctypes.CDLL, handle: ctypes.c_void_p, opts: dict, name: str, value) -> None:
    if name not in opts:
        return
    idx, desc = opts[name]
    info = ctypes.c_int(0)
    if desc.type == SANE_TYPE_STRING:
        buf = ctypes.create_string_buffer(str(value).encode("utf-8"), max(desc.size, len(str(value)) + 1))
        st = lib.sane_control_option(handle, idx, SANE_ACTION_SET_VALUE, buf, ctypes.byref(info))
    elif desc.type == SANE_TYPE_INT:
        v = ctypes.c_int(int(round(float(value))))
        st = lib.sane_control_option(handle, idx, SANE_ACTION_SET_VALUE, ctypes.byref(v), ctypes.byref(info))
    elif desc.type == SANE_TYPE_FIXED:
        v = ctypes.c_int(int(round(float(value) * 65536.0)))
        st = lib.sane_control_option(handle, idx, SANE_ACTION_SET_VALUE, ctypes.byref(v), ctypes.byref(info))
    elif desc.type == SANE_TYPE_BOOL:
        v = ctypes.c_int(1 if value else 0)
        st = lib.sane_control_option(handle, idx, SANE_ACTION_SET_VALUE, ctypes.byref(v), ctypes.byref(info))
    else:
        return
    if st != SANE_STATUS_GOOD:
        raise RuntimeError(f"sane_control_option({name}={value!r}) failed: {_status_str(lib, st)}")


def encode_png(width: int, height: int, color_type: int, rows: list[bytes], dpi: int) -> bytes:
    """Encode raw scanlines into a lossless PNG with pHYs DPI metadata."""
    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    raw = b"".join(b"\x00" + row for row in rows)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    ppm = int(round(dpi / 0.0254))  # pixels per meter
    phys = struct.pack(">IIB", ppm, ppm, 1)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"pHYs", phys)
        + chunk(b"IDAT", zlib.compress(raw, level=5))
        + chunk(b"IEND", b"")
    )


def scan_to_png_bytes(
    sane_dir: Path,
    mode: str = "Color",
    dpi: int = 300,
    left_mm: float = 0.0,
    top_mm: float = 0.0,
    width_mm: float = 210.0,
    height_mm: float = 297.0,
    device_name: str | None = None,
) -> bytes:
    lib = _load_sane(sane_dir)
    ver = ctypes.c_int(0)
    st = lib.sane_init(ctypes.byref(ver), None)
    if st != SANE_STATUS_GOOD:
        raise RuntimeError(f"sane_init failed: {_status_str(lib, st)}")

    handle = ctypes.c_void_p(None)
    try:
        target_name: bytes | None = device_name.encode("utf-8") if device_name else None
        if target_name is None:
            dev_list = ctypes.POINTER(ctypes.POINTER(SANE_Device))()
            st = lib.sane_get_devices(ctypes.byref(dev_list), 1)
            if st != SANE_STATUS_GOOD:
                raise RuntimeError(f"sane_get_devices failed: {_status_str(lib, st)}")
            i = 0
            while dev_list and dev_list[i]:
                target_name = dev_list[i].contents.name
                break
            if not target_name:
                raise RuntimeError(
                    "HP ScanJet 4400c not detected by SANE (rts8891). "
                    "Ensure scanner is powered on, USB connected, and WinUSB is installed."
                )

        st = lib.sane_open(target_name, ctypes.byref(handle))
        if st != SANE_STATUS_GOOD:
            raise RuntimeError(f"sane_open({target_name.decode(errors='replace')}) failed: {_status_str(lib, st)}")

        opts = _find_options(lib, handle)
        _set_opt(lib, handle, opts, "mode", mode)
        _set_opt(lib, handle, opts, "resolution", dpi)
        # Re-read options in case mode/resolution updated geometry bounds
        opts = _find_options(lib, handle)
        _set_opt(lib, handle, opts, "tl-x", left_mm)
        _set_opt(lib, handle, opts, "tl-y", top_mm)
        _set_opt(lib, handle, opts, "br-x", left_mm + width_mm)
        _set_opt(lib, handle, opts, "br-y", top_mm + height_mm)

        st = lib.sane_start(handle)
        if st != SANE_STATUS_GOOD:
            raise RuntimeError(f"sane_start failed: {_status_str(lib, st)}")

        params = SANE_Parameters()
        st = lib.sane_get_parameters(handle, ctypes.byref(params))
        if st != SANE_STATUS_GOOD:
            raise RuntimeError(f"sane_get_parameters failed: {_status_str(lib, st)}")

        raw = bytearray()
        chunk_size = 65536
        buf = (ctypes.c_ubyte * chunk_size)()
        read_len = ctypes.c_int(0)
        while True:
            st = lib.sane_read(handle, buf, chunk_size, ctypes.byref(read_len))
            if read_len.value > 0:
                raw.extend(bytes(buf[:read_len.value]))
            if st == SANE_STATUS_EOF:
                break
            if st != SANE_STATUS_GOOD:
                raise RuntimeError(f"sane_read failed: {_status_str(lib, st)}")

        bpl = params.bytes_per_line
        w = params.pixels_per_line
        if bpl <= 0 or w <= 0:
            raise RuntimeError(f"Invalid SANE parameters: w={w}, bpl={bpl}, lines={params.lines}, depth={params.depth}")
        h = len(raw) // bpl
        if h <= 0:
            raise RuntimeError("Scanner returned 0 image lines")

        data = bytes(raw)
        if params.format == SANE_FRAME_RGB and params.depth == 8:
            stride = w * 3
            rows = [data[y * bpl : y * bpl + stride] for y in range(h)]
            return encode_png(w, h, 2, rows, dpi)
        if params.format == SANE_FRAME_GRAY and params.depth == 8:
            rows = [data[y * bpl : y * bpl + w] for y in range(h)]
            return encode_png(w, h, 0, rows, dpi)
        if params.format == SANE_FRAME_GRAY and params.depth == 1:
            rows = []
            for y in range(h):
                packed = data[y * bpl : (y + 1) * bpl]
                line = bytearray(w)
                for x in range(w):
                    bit = (packed[x >> 3] >> (7 - (x & 7))) & 1
                    line[x] = 0 if bit else 255
                rows.append(bytes(line))
            return encode_png(w, h, 0, rows, dpi)
        if params.depth == 16:
            # Downscale 16-bit samples to 8-bit PNG (take high byte, little-endian on x86_64)
            channels = 3 if params.format == SANE_FRAME_RGB else 1
            ctype = 2 if channels == 3 else 0
            rows = []
            for y in range(h):
                row_bytes = data[y * bpl : y * bpl + w * channels * 2]
                rows.append(row_bytes[1::2])
            return encode_png(w, h, ctype, rows, dpi)

        raise RuntimeError(f"Unsupported SANE frame format={params.format}, depth={params.depth}")
    finally:
        if handle.value:
            try:
                lib.sane_cancel(handle)
            except Exception:
                pass
            try:
                lib.sane_close(handle)
            except Exception:
                pass
        lib.sane_exit()


def main() -> int:
    parser = argparse.ArgumentParser(description="Direct binary SANE scan to PNG file")
    parser.add_argument("--sane-dir", required=True)
    parser.add_argument("--mode", default="Color")
    parser.add_argument("--dpi", type=int, default=300)
    parser.add_argument("--left", type=float, default=0.0)
    parser.add_argument("--top", type=float, default=0.0)
    parser.add_argument("--width", type=float, default=210.0)
    parser.add_argument("--height", type=float, default=297.0)
    parser.add_argument("--device", default=None)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()

    png = scan_to_png_bytes(
        sane_dir=Path(args.sane_dir),
        mode=args.mode,
        dpi=args.dpi,
        left_mm=args.left,
        top_mm=args.top,
        width_mm=args.width,
        height_mm=args.height,
        device_name=args.device,
    )
    Path(args.out).write_bytes(png)
    return 0


if __name__ == "__main__":
    sys.exit(main())
