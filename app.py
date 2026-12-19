import rumps
import psutil
import urllib.request
import json
import struct as _struct
import threading
import time
import os
import io
import ctypes
import ctypes.util
import functools
import traceback
import objc
from collections import deque
from PIL import Image, ImageDraw, ImageFont

from AppKit import (
    NSImage, NSSize,
    NSAttributedString,
    NSForegroundColorAttributeName, NSFontAttributeName,
    NSFont, NSMenuItem,
    NSData,
)
from Foundation import NSRunLoop, NSRunLoopCommonModes, NSTimer

from llamacpp_monitor import LlamaCppMonitor

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
FRAMES_DIR = os.path.join(BASE_DIR, "frames")
FRAME_PATHS = [os.path.abspath(os.path.join(FRAMES_DIR, f"frame_{i}.png")) for i in range(5)]

OLLAMA_API  = "http://localhost:11434"
HISTORY_LEN = 60

GRAPH_W, GRAPH_H = 260, 52
CPU_COLOR = (59, 153, 252)   # 파랑
GPU_COLOR = (50, 215, 115)   # 초록
GRAPH_BG  = (128, 128, 128, 40)  # 라이트/다크 메뉴 모두에서 보이는 회색 반투명

try: _GRAPH_FONT = ImageFont.truetype("/System/Library/Fonts/Helvetica.ttc", 20)
except Exception: _GRAPH_FONT = ImageFont.load_default()

# ── IOKit GPU Stats Setup ──────────────────────────────────────────
iokit_path = ctypes.util.find_library("IOKit")
iokit = ctypes.CDLL(iokit_path)
cf_path = ctypes.util.find_library("CoreFoundation")
cf = ctypes.CDLL(cf_path)

iokit.IOServiceMatching.restype = ctypes.c_void_p
iokit.IOServiceMatching.argtypes = [ctypes.c_char_p]
iokit.IOServiceGetMatchingServices.restype = ctypes.c_int
iokit.IOServiceGetMatchingServices.argtypes = [ctypes.c_uint, ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint)]
iokit.IOIteratorNext.restype = ctypes.c_uint
iokit.IOIteratorNext.argtypes = [ctypes.c_uint]
iokit.IORegistryEntryCreateCFProperty.restype = ctypes.c_void_p
iokit.IORegistryEntryCreateCFProperty.argtypes = [ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint]
iokit.IOObjectRelease.restype = ctypes.c_int
iokit.IOObjectRelease.argtypes = [ctypes.c_uint]
cf.CFStringCreateWithCString.restype = ctypes.c_void_p
cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint]
cf.CFRelease.restype = None
cf.CFRelease.argtypes = [ctypes.c_void_p]

_key_perf_stats = cf.CFStringCreateWithCString(None, b"PerformanceStatistics", 0)

iokit.IOPSCopyExternalPowerAdapterDetails.restype = ctypes.c_void_p
iokit.IOPSCopyExternalPowerAdapterDetails.argtypes = []

# ── SMC Fan Stats Setup ────────────────────────────────────────────
iokit.IOServiceGetMatchingService.restype = ctypes.c_uint
iokit.IOServiceGetMatchingService.argtypes = [ctypes.c_uint, ctypes.c_void_p]
iokit.IOServiceOpen.restype = ctypes.c_int
iokit.IOServiceOpen.argtypes = [ctypes.c_uint, ctypes.c_uint, ctypes.c_uint, ctypes.POINTER(ctypes.c_uint)]
iokit.IOServiceClose.restype = ctypes.c_int
iokit.IOServiceClose.argtypes = [ctypes.c_uint]
iokit.IOConnectCallStructMethod.restype = ctypes.c_int
iokit.IOConnectCallStructMethod.argtypes = [
    ctypes.c_uint, ctypes.c_uint32,
    ctypes.c_void_p, ctypes.c_size_t,
    ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t),
]

_libc = ctypes.CDLL(ctypes.util.find_library("c"))
_libc.mach_task_self.restype = ctypes.c_uint
_libc.mach_task_self.argtypes = []

class _SMCParamStruct(ctypes.Structure):
    # C struct 자연 정렬 기준 80바이트:
    #   vers(6B) → _pad0(2B) → pLimitData(16B) → keyInfo(9B) → _pad1(3B, keyInfo trailing)
    #   → result/status/data8(3B) → _pad2(1B) → data32(4B) → bytes(32B)
    _fields_ = [
        ('key',                    ctypes.c_uint32),    # 0
        ('vers_major',             ctypes.c_uint8),     # 4
        ('vers_minor',             ctypes.c_uint8),     # 5
        ('vers_build',             ctypes.c_uint8),     # 6
        ('vers_reserved',          ctypes.c_uint8),     # 7
        ('vers_release',           ctypes.c_uint16),    # 8
        ('_pad0',                  ctypes.c_uint8 * 2), # 10 (pLimitData 4B 정렬)
        ('pLimit_version',         ctypes.c_uint16),    # 12
        ('pLimit_length',          ctypes.c_uint16),    # 14
        ('pLimit_cpuPLimit',       ctypes.c_uint32),    # 16
        ('pLimit_gpuPLimit',       ctypes.c_uint32),    # 20
        ('pLimit_memPLimit',       ctypes.c_uint32),    # 24
        ('keyInfo_dataSize',       ctypes.c_uint32),    # 28
        ('keyInfo_dataType',       ctypes.c_uint32),    # 32
        ('keyInfo_dataAttributes', ctypes.c_uint8),     # 36
        ('_pad1',                  ctypes.c_uint8 * 3), # 37 (keyInfo struct trailing padding)
        ('result',                 ctypes.c_uint8),     # 40
        ('status',                 ctypes.c_uint8),     # 41
        ('data8',                  ctypes.c_uint8),     # 42
        ('_pad2',                  ctypes.c_uint8),     # 43 (data32 4B 정렬)
        ('data32',                 ctypes.c_uint32),    # 44
        ('bytes',                  ctypes.c_uint8 * 32),# 48
    ]

_kSMCGetKeyInfo = 9
_kSMCReadKey    = 5

def _smc_key_uint(s: str) -> int:
    return _struct.unpack(">I", s.encode())[0]

def _smc_open() -> int | None:
    svc = iokit.IOServiceGetMatchingService(0, iokit.IOServiceMatching(b"AppleSMC"))
    if not svc:
        return None
    conn = ctypes.c_uint()
    ret = iokit.IOServiceOpen(svc, _libc.mach_task_self(), 0, ctypes.byref(conn))
    iokit.IOObjectRelease(svc)
    return conn.value if ret == 0 else None

def _smc_call(conn: int, inp: _SMCParamStruct) -> _SMCParamStruct | None:
    out = _SMCParamStruct()
    out_size = ctypes.c_size_t(ctypes.sizeof(out))
    ret = iokit.IOConnectCallStructMethod(
        conn, 2,
        ctypes.byref(inp), ctypes.sizeof(inp),
        ctypes.byref(out), ctypes.byref(out_size),
    )
    return out if ret == 0 else None

def _smc_read_key(conn: int, key: str) -> tuple[bytes | None, int | None]:
    inp = _SMCParamStruct()
    inp.key = _smc_key_uint(key)
    inp.data8 = _kSMCGetKeyInfo
    out = _smc_call(conn, inp)
    if out is None:
        return None, None
    inp2 = _SMCParamStruct()
    inp2.key = _smc_key_uint(key)
    inp2.keyInfo_dataSize = out.keyInfo_dataSize
    inp2.data8 = _kSMCReadKey
    out2 = _smc_call(conn, inp2)
    if out2 is None:
        return None, None
    return bytes(out2.bytes[:out.keyInfo_dataSize]), out.keyInfo_dataType

def _smc_float(raw: bytes) -> float:
    """Apple Silicon SMC fan value: little-endian IEEE 754 float (flt , 4B)."""
    return _struct.unpack("<f", raw[:4])[0]

_smc_conn = None

def _smc_get_conn() -> int | None:
    global _smc_conn
    if _smc_conn is None:
        _smc_conn = _smc_open()
    return _smc_conn

def _smc_close():
    global _smc_conn
    if _smc_conn is not None:
        try: iokit.IOServiceClose(_smc_conn)
        except Exception: pass
        _smc_conn = None

def get_fan_stats() -> list[dict]:
    """SMC에서 팬 RPM 읽기. 팬 없는 기기는 빈 리스트 반환."""
    global _smc_conn
    try:
        conn = _smc_get_conn()
        if conn is None:
            return []
        num_raw, _ = _smc_read_key(conn, "FNum")
        if num_raw is None:
            _smc_close()
            conn = _smc_get_conn()
            if conn is None:
                return []
            num_raw, _ = _smc_read_key(conn, "FNum")
            if num_raw is None:
                return []
        num_fans = num_raw[0]
        fans = []
        for i in range(num_fans):
            ac_raw, _ = _smc_read_key(conn, f"F{i}Ac")
            mx_raw, _ = _smc_read_key(conn, f"F{i}Mx")
            rpm     = _smc_float(ac_raw) if ac_raw and len(ac_raw) >= 4 else 0.0
            max_rpm = _smc_float(mx_raw) if mx_raw and len(mx_raw) >= 4 else 6000.0
            fans.append({"rpm": rpm, "max_rpm": max_rpm})
        return fans
    except Exception:
        return []

# ── IOHIDEventSystem Thermal Setup (Apple Silicon) ─────────────────
iokit.IOHIDEventSystemClientCreate.restype = ctypes.c_void_p
iokit.IOHIDEventSystemClientCreate.argtypes = [ctypes.c_void_p]
iokit.IOHIDEventSystemClientCopyServices.restype = ctypes.c_void_p
iokit.IOHIDEventSystemClientCopyServices.argtypes = [ctypes.c_void_p]
iokit.IOHIDServiceClientCopyProperty.restype = ctypes.c_void_p
iokit.IOHIDServiceClientCopyProperty.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
iokit.IOHIDServiceClientCopyEvent.restype = ctypes.c_void_p
iokit.IOHIDServiceClientCopyEvent.argtypes = [ctypes.c_void_p, ctypes.c_int64, ctypes.c_int32, ctypes.c_int64]
iokit.IOHIDEventGetFloatValue.restype = ctypes.c_double
iokit.IOHIDEventGetFloatValue.argtypes = [ctypes.c_void_p, ctypes.c_int32]
cf.CFStringGetCString.restype = ctypes.c_bool
cf.CFStringGetCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_long, ctypes.c_uint32]

_HIDEVT_TEMPERATURE = 15
_HIDEVT_TEMP_FIELD  = (_HIDEVT_TEMPERATURE << 16) | 0
_hid_product_key = cf.CFStringCreateWithCString(None, b"Product", 0)
_hid_client = iokit.IOHIDEventSystemClientCreate(None)

def _hid_temp(svc_ptr) -> float:
    evt = iokit.IOHIDServiceClientCopyEvent(svc_ptr, _HIDEVT_TEMPERATURE, 0, 0)
    if not evt:
        return None
    val = iokit.IOHIDEventGetFloatValue(evt, _HIDEVT_TEMP_FIELD)
    cf.CFRelease(evt)
    return val if 0 < val < 150 else None

def get_thermal_stats() -> dict:
    try:
        svc_ptr_arr = iokit.IOHIDEventSystemClientCopyServices(_hid_client)
        if not svc_ptr_arr:
            return {"cpu_temp": 0.0, "gpu_temp": 0.0}
        svcs = objc.objc_object(c_void_p=svc_ptr_arr)
        buf = ctypes.create_string_buffer(64)
        tdie_vals, tdev_vals = [], []
        for svc in svcs:
            svc_ptr = ctypes.c_void_p(objc.pyobjc_id(svc))
            name_ptr = iokit.IOHIDServiceClientCopyProperty(svc_ptr, _hid_product_key)
            if not name_ptr:
                continue
            cf.CFStringGetCString(name_ptr, buf, 64, 0x08000100)
            name = buf.value.decode("utf-8", errors="ignore")
            cf.CFRelease(name_ptr)
            t = _hid_temp(svc_ptr)
            if t is None:
                continue
            if "tdie" in name:
                tdie_vals.append(t)
            elif "tdev" in name:
                tdev_vals.append(t)
        cf.CFRelease(svc_ptr_arr)
        # tdev = CPU die clusters, tdie = GPU die (confirmed vs macmon)
        cpu_t = max(tdev_vals) if tdev_vals else 0.0
        gpu_t = max(tdie_vals) if tdie_vals else 0.0
        return {"cpu_temp": cpu_t, "gpu_temp": gpu_t}
    except Exception:
        return {"cpu_temp": 0.0, "gpu_temp": 0.0}


def animation_interval(load_pct):
    if load_pct >= 80:   return 0.03
    elif load_pct >= 60: return 0.06
    elif load_pct >= 40: return 0.12
    elif load_pct >= 20: return 0.25
    else:                return 0.5

SCREEN_OFF_ANIMATION_INTERVAL = 5.0
SCREEN_OFF_STATS_INTERVAL = 15.0
CHARGER_REFRESH_INTERVAL = 15.0


def get_gpu_stats():
    matching = iokit.IOServiceMatching(b"AGXAccelerator")
    iterator = ctypes.c_uint()
    err = iokit.IOServiceGetMatchingServices(0, matching, ctypes.byref(iterator))
    if err != 0: return {"device": 0, "renderer": 0, "tiler": 0}
    stats = {"device": 0, "renderer": 0, "tiler": 0}
    service = iokit.IOIteratorNext(iterator)
    if service:
        prop_ptr = iokit.IORegistryEntryCreateCFProperty(service, _key_perf_stats, None, 0)
        if prop_ptr:
            try:
                perf_stats = objc.objc_object(c_void_p=prop_ptr)
                stats = {"device": perf_stats.get("Device Utilization %", 0), "renderer": perf_stats.get("Renderer Utilization %", 0), "tiler": perf_stats.get("Tiler Utilization %", 0)}
            except Exception: pass
            cf.CFRelease(prop_ptr)
        iokit.IOObjectRelease(service)
    iokit.IOObjectRelease(iterator)
    return stats


def get_disk_stats():
    try:
        st = os.statvfs("/")
        total_b = st.f_blocks * st.f_frsize
        free_b = st.f_bavail * st.f_frsize
        used_b = total_b - free_b
        total_gb, used_gb = total_b / 1e9, used_b / 1e9
        pct = min(used_gb / total_gb * 100, 100) if total_gb > 0 else 0
        return {"used_gb": used_gb, "total_gb": total_gb, "pct": pct}
    except Exception:
        return {"used_gb": 0.0, "total_gb": 0.0, "pct": 0.0}


def _get_charger_watts():
    try:
        ptr = iokit.IOPSCopyExternalPowerAdapterDetails()
        if not ptr:
            return 0
        try:
            d = objc.objc_object(c_void_p=ptr)
            return int(d.get("Watts", 0))
        finally:
            cf.CFRelease(ptr)
    except Exception:
        return 0


_charger_cache = None

def get_battery_stats():
    global _charger_cache
    bat = psutil.sensors_battery()
    if bat is None: return None
    plugged, secs = bat.power_plugged, bat.secsleft
    now = time.time()
    if not plugged:
        watts = 0
        _charger_cache = (False, 0, now)
    else:
        if (
            _charger_cache is None
            or not _charger_cache[0]
            or _charger_cache[1] == 0
            or (now - _charger_cache[2] >= CHARGER_REFRESH_INTERVAL)
        ):
            watts = _get_charger_watts()
            _charger_cache = (True, watts, now)
        else:
            watts = _charger_cache[1]
    if plugged: remain = f"충전 중: {watts}W" if watts > 0 else "충전 중"
    elif secs == psutil.POWER_TIME_UNLIMITED or secs < 0: remain = "--"
    else:
        h, m = divmod(secs // 60, 60)
        remain = f"{h}시간 {m}분 남음"
    return {"pct": bat.percent, "plugged": plugged, "remain": remain, "watts": watts}


_net_prev, _net_prev_time = None, None

def get_network_stats():
    global _net_prev, _net_prev_time
    now, counters = time.time(), psutil.net_io_counters()
    if _net_prev is None or _net_prev_time is None:
        _net_prev, _net_prev_time = counters, now
        return {"up_kb": 0.0, "down_kb": 0.0, "iface": ""}
    dt = now - _net_prev_time
    up, down = (counters.bytes_sent - _net_prev.bytes_sent) / dt / 1024, (counters.bytes_recv - _net_prev.bytes_recv) / dt / 1024
    _net_prev, _net_prev_time = counters, now
    iface = ""
    try:
        stats = psutil.net_if_stats()
        for name, s in stats.items():
            if s.isup and name not in ("lo0",):
                iface = name
                break
    except Exception: pass
    return {"up_kb": max(up, 0), "down_kb": max(down, 0), "iface": iface}


def get_ollama_api_info():
    try:
        req = urllib.request.urlopen(f"{OLLAMA_API}/api/ps", timeout=1)
        data = json.loads(req.read())
        models = data.get("models", [])
        if not models: return None
        model = max(models, key=lambda m: m.get("size_vram", 0))
        size, vram = model.get("size", 0), model.get("size_vram", 0)
        return {
            "name": model["name"],
            "model": model.get("model") or model["name"],
            "vram_gb": vram / 1024**3,
            "size_gb": size / 1024**3,
            "context": model.get("context_length", 0),
            "offload_pct": (vram / size * 100) if size > 0 else 0.0,
        }
    except Exception: return None


def get_ollama_model_details(model: str):
    """POST /api/show로 모델 아키텍처 메타데이터 조회. 모델당 1회만 호출할 것."""
    try:
        req = urllib.request.Request(
            f"{OLLAMA_API}/api/show",
            data=json.dumps({"model": model}).encode(),
            headers={"Content-Type": "application/json"},
        )
        data = json.loads(urllib.request.urlopen(req, timeout=2).read())
        info, details = data.get("model_info") or {}, data.get("details") or {}
        arch = info.get("general.architecture", "")
        params = info.get("general.parameter_count", 0)
        if params: params_str = f"{params / 1e9:.1f}B"
        else: params_str = details.get("parameter_size", "")
        return {
            "arch": arch or details.get("family", ""),
            "layers": info.get(f"{arch}.block_count", 0),
            "params": params_str,
            "quant": details.get("quantization_level", ""),
        }
    except Exception: return None


class OllamaProcessTracker:
    def __init__(self):
        self._procs: dict[int, psutil.Process] = {}
        self._last_scan_time = 0

    def reset(self):
        self._procs.clear()
        self._last_scan_time = 0

    def update(self) -> bool:
        now = time.time()
        has_new = False
        if now - self._last_scan_time > 5:
            self._last_scan_time = now
            current_pids = set()
            for p in psutil.process_iter(['pid', 'name']):
                try:
                    name = (p.info['name'] or '').lower()
                    if 'ollama' not in name: continue
                    pid = p.pid
                    current_pids.add(pid)
                    if pid not in self._procs:
                        proc = psutil.Process(pid)
                        proc.cpu_percent()
                        self._procs[pid] = proc
                        has_new = True
                except (psutil.NoSuchProcess, psutil.AccessDenied): pass
            for pid in list(self._procs):
                if pid not in current_pids: del self._procs[pid]
        else:
            for pid in list(self._procs):
                if not self._procs[pid].is_running(): del self._procs[pid]
        return has_new

    def stats(self):
        best, best_mem, total_cpu = None, 0, 0.0
        for pid, proc in list(self._procs.items()):
            try:
                cpu, mem = proc.cpu_percent(), proc.memory_info().rss
                total_cpu += cpu
                if mem > best_mem:
                    best_mem = mem
                    best = {"cpu": cpu, "mem_mb": mem / 1024**2}
            except (psutil.NoSuchProcess, psutil.AccessDenied): del self._procs[pid]
        if best: best["total_cpu"] = total_cpu
        return best


class TopProcessTracker:
    """CPU/메모리 상위 소비 프로세스 추적. OllamaProcessTracker와 동일한 캐시 전략."""

    def __init__(self, top_n=3):
        self._procs: dict[int, tuple[psutil.Process, str]] = {}
        self._last_scan_time = 0
        self._top_n = top_n

    def update(self):
        now = time.time()
        if now - self._last_scan_time <= 5:
            return
        self._last_scan_time = now
        current_pids = set()
        for p in psutil.process_iter(['pid']):
            pid = p.pid
            current_pids.add(pid)
            if pid in self._procs: continue
            try:
                proc = psutil.Process(pid)
                name = proc.name()
                proc.cpu_percent()  # 델타 프라이밍
                self._procs[pid] = (proc, name)
            except (psutil.NoSuchProcess, psutil.AccessDenied): pass
        for pid in list(self._procs):
            if pid not in current_pids: del self._procs[pid]

    def stats(self):
        rows = []
        for pid, (proc, name) in list(self._procs.items()):
            try: rows.append((name, proc.cpu_percent(), proc.memory_info().rss / 1024**2))
            except (psutil.NoSuchProcess, psutil.AccessDenied): del self._procs[pid]
        return {
            "cpu": [(n, c) for n, c, _ in sorted(rows, key=lambda r: r[1], reverse=True)[:self._top_n]],
            "mem": [(n, m) for n, _, m in sorted(rows, key=lambda r: r[2], reverse=True)[:self._top_n]],
        }


class HistoryGraph:
    def __init__(self):
        self._cpu, self._gpu = deque([0.0]*HISTORY_LEN, HISTORY_LEN), deque([0.0]*HISTORY_LEN, HISTORY_LEN)

    def push(self, cpu, gpu):
        self._cpu.append(cpu); self._gpu.append(gpu)

    def render_nsimage(self):
        pad, w, h = 8, GRAPH_W * 2, GRAPH_H * 2
        gw, gh = w - pad * 2, h - pad * 2 - 20
        img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.rounded_rectangle([pad, pad + 20, w - pad, h - pad], radius=6, fill=GRAPH_BG)
        for pct in (25, 50, 75):
            y = h - pad - int(gh * pct / 100)
            d.line([(pad, y), (w - pad, y)], fill=(128, 128, 128, 50), width=1)
        def draw_line(hist, color):
            pts = [(pad + int(gw * i / (HISTORY_LEN - 1)), h - pad - int(gh * min(val, 100) / 100)) for i, val in enumerate(list(hist))]
            if len(pts) >= 2: d.line(pts, fill=color + (220,), width=3)
        draw_line(self._gpu, GPU_COLOR); draw_line(self._cpu, CPU_COLOR)
        font = _GRAPH_FONT
        d.ellipse([pad, pad+2, pad+14, pad+16], fill=CPU_COLOR+(230,))
        d.text((pad+20, pad+1), "CPU", font=font, fill=CPU_COLOR+(230,))
        d.ellipse([pad+80, pad+2, pad+94, pad+16], fill=GPU_COLOR+(230,))
        d.text((pad+100, pad+1), "GPU", font=font, fill=GPU_COLOR+(230,))
        buf = io.BytesIO(); img.save(buf, format="PNG")
        data = NSData.dataWithBytes_length_(buf.getvalue(), len(buf.getvalue()))
        ns_img = NSImage.alloc().initWithData_(data)
        ns_img.setSize_(NSSize(GRAPH_W, GRAPH_H))
        return ns_img


def _make_astr(title, bold=False, font_size=13, sub=False, mono=False):
    from AppKit import NSColor
    font = (NSFont.fontWithName_size_("Menlo-Bold" if bold else "Menlo-Regular", font_size) if mono else (NSFont.boldSystemFontOfSize_ if bold else NSFont.systemFontOfSize_)(font_size))
    color = NSColor.secondaryLabelColor() if sub else NSColor.labelColor()
    return NSAttributedString.alloc().initWithString_attributes_(title, {NSFontAttributeName: font, NSForegroundColorAttributeName: color})


def set_title(item, title, bold=False, font_size=13, sub=False, mono=False):
    item._menuitem.setAttributedTitle_(_make_astr(title, bold, font_size, sub, mono))


def _make_critical_color():
    """라이트/다크 모드에 따라 자동 전환되는 경고 빨강."""
    from AppKit import NSColor, NSAppearanceNameAqua, NSAppearanceNameDarkAqua
    light = NSColor.colorWithRed_green_blue_alpha_(0.9, 0.1, 0.1, 1.0)
    dark = NSColor.colorWithRed_green_blue_alpha_(1.0, 0.42, 0.4, 1.0)

    def provider(appearance):
        match = appearance.bestMatchFromAppearancesWithNames_([NSAppearanceNameAqua, NSAppearanceNameDarkAqua])
        return dark if match == NSAppearanceNameDarkAqua else light
    return NSColor.colorWithName_dynamicProvider_(None, provider)

_CRITICAL_COLOR = _make_critical_color()


def _threshold_color(val: float, warn: float, crit: float):
    """val이 crit 이상이면 빨강, warn 이상이면 주황, 미만이면 None(기본색)."""
    from AppKit import NSColor
    if val >= crit:
        return _CRITICAL_COLOR
    if val >= warn:
        return NSColor.colorWithRed_green_blue_alpha_(0.95, 0.5, 0.0, 1.0)
    return None


def _temp_color(temp: float):
    return _threshold_color(temp, warn=70, crit=85)


def _usage_color(pct: float):
    return _threshold_color(pct, warn=70, crit=85)


def set_title_segments(item, segments, bold=False, font_size=13, mono=False):
    """segments: list of (text, color_or_None). 각 구간에 독립적인 색상 적용."""
    from AppKit import NSMutableAttributedString
    result = NSMutableAttributedString.alloc().initWithString_attributes_("", {})
    for text, color in segments:
        if not text:
            continue
        astr = _make_astr(text, bold, font_size, mono=mono)
        if color:
            mut = NSMutableAttributedString.alloc().initWithAttributedString_(astr)
            mut.addAttribute_value_range_(NSForegroundColorAttributeName, color, (0, len(text)))
            result.appendAttributedString_(mut)
        else:
            result.appendAttributedString_(astr)
    item._menuitem.setAttributedTitle_(result)


def make_bar(pct, width=8):
    filled = round(min(pct, 100) / 100 * width)
    return "█" * filled + "░" * (width - filled)


def _safe_callback(fn):
    @functools.wraps(fn)
    def wrapper(self, arg=None):
        try:
            return fn(self, arg)
        except Exception:
            traceback.print_exc()
            return None
    return wrapper


class MonitorApp(rumps.App):
    def __init__(self):
        super().__init__("", quit_button=None)
        self.template = True

        self._cpu, self._mem, self._frame, self._stats_counter = 0.0, 0.0, 0, 0
        self._gpu  = {"device": 0, "renderer": 0, "tiler": 0}
        self._disk = {"used_gb": 0.0, "total_gb": 0.0, "pct": 0.0}
        self._net  = {"up_kb": 0.0, "down_kb": 0.0, "iface": ""}
        self._bat, self._ollama_proc, self._ollama_api = None, None, None
        self._thermal = {"cpu_temp": 0.0, "gpu_temp": 0.0}
        self._fan: list[dict] = []
        self._top = {"cpu": [], "mem": []}
        self._ol_details = None
        self._ol_details_cache: dict[str, dict] = {}
        self._lock = threading.Lock()
        self._tracker, self._graph = OllamaProcessTracker(), HistoryGraph()
        self._top_tracker = TopProcessTracker()
        self._llamacpp, self._llamacpp_info, self._llamacpp_proc = LlamaCppMonitor(), None, None
        self._menu_open = False
        self._menu_just_opened = False
        self._wake = threading.Event()
        self._needs_update = False
        self._screen_off = threading.Event()

        self._frame_images = []
        for p in FRAME_PATHS:
            try:
                img = NSImage.alloc().initWithContentsOfFile_(p)
                if img:
                    orig = img.size()
                    h = 16.0
                    w = h * orig.width / orig.height
                    img.setSize_(NSSize(w, h))
                    img.setTemplate_(True)
                    self._frame_images.append(img)
            except Exception: pass

        self._graph_nsitem = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("", None, "")
        self._graph_nsitem.setEnabled_(False)
        self._graph_inserted = False

        self._item_cpu, self._item_gpu, self._item_gpu_sub = rumps.MenuItem(""), rumps.MenuItem(""), rumps.MenuItem("")
        self._item_fan = rumps.MenuItem("")
        self._item_mem, self._item_disk, self._item_disk_sub = rumps.MenuItem(""), rumps.MenuItem(""), rumps.MenuItem("")
        self._item_bat, self._item_bat_sub = rumps.MenuItem(""), rumps.MenuItem("")
        self._item_net, self._item_net_sub = rumps.MenuItem(""), rumps.MenuItem("")
        self._item_ol_model, self._item_ol_vram, self._item_ol_cpu = rumps.MenuItem(""), rumps.MenuItem(""), rumps.MenuItem("")
        self._item_ol_arch, self._item_ol_gpu = rumps.MenuItem(""), rumps.MenuItem("")
        # 모델, VRAM, 아키텍처, GPU, CPU 순서
        self._items_ol = [self._item_ol_model, self._item_ol_vram, self._item_ol_arch, self._item_ol_gpu, self._item_ol_cpu]
        self._items_lc = [rumps.MenuItem("") for _ in range(5)]
        self._item_top_cpu_hdr, self._item_top_mem_hdr = rumps.MenuItem(""), rumps.MenuItem("")
        self._items_top_cpu = [rumps.MenuItem("") for _ in range(3)]
        self._items_top_mem = [rumps.MenuItem("") for _ in range(3)]

        self.menu = [
            self._item_cpu, self._item_gpu, self._item_gpu_sub, rumps.separator,
            self._item_fan, rumps.separator,
            self._item_mem, rumps.separator,
            self._item_top_cpu_hdr, *self._items_top_cpu,
            self._item_top_mem_hdr, *self._items_top_mem, rumps.separator,
            self._item_disk, self._item_disk_sub, rumps.separator,
            self._item_bat, self._item_bat_sub, rumps.separator, self._item_net, self._item_net_sub, rumps.separator,
            *self._items_ol, rumps.separator,
            *self._items_lc, rumps.separator,
            rumps.MenuItem("Quit", callback=self.quit_app),
        ]

        # 클릭 동작이 없는 항목은 자동으로 비활성화되어 지정한 글자색 대신 흐린 회색으로 그려지므로 자동 비활성화를 끈다
        self._item_cpu._menuitem.menu().setAutoenablesItems_(False)

        self._setup_menu_observers()
        self._setup_power_observers()
        self._start_timer(self._animate, 0.1, common=False)
        self._start_timer(self._refresh_menu, 1.0, common=True)
        
        # Start background stats collection
        self._stats_thread = threading.Thread(target=self._stats_loop, daemon=True)
        self._stats_thread.start()

    def _setup_menu_observers(self):
        from Foundation import NSNotificationCenter
        nc = NSNotificationCenter.defaultCenter()
        nc.addObserver_selector_name_object_(self, "_menu_will_open:", "NSMenuDidBeginTrackingNotification", None)
        nc.addObserver_selector_name_object_(self, "_menu_did_close:", "NSMenuDidEndTrackingNotification", None)

    def _is_our_menu(self, notification):
        try:
            my_menu = self._nsapp.nsstatusitem.menu()
            if notification is not None and my_menu is not None:
                return notification.object() == my_menu
        except Exception:
            pass
        return True

    @_safe_callback
    def _menu_will_open_(self, notification):
        if not self._is_our_menu(notification):
            return
        with self._lock:
            self._menu_open = True
            self._menu_just_opened = True
        self._wake.set()
        self._insert_graph()
        self._update_ui()

    @_safe_callback
    def _menu_did_close_(self, notification):
        if not self._is_our_menu(notification):
            return
        with self._lock:
            self._menu_open = False

    def _setup_power_observers(self):
        from AppKit import NSWorkspace
        nc = NSWorkspace.sharedWorkspace().notificationCenter()
        nc.addObserver_selector_name_object_(self, "_screens_did_sleep:", "NSWorkspaceScreensDidSleepNotification", None)
        nc.addObserver_selector_name_object_(self, "_screens_did_wake:", "NSWorkspaceScreensDidWakeNotification", None)
        nc.addObserver_selector_name_object_(self, "_will_sleep:", "NSWorkspaceWillSleepNotification", None)
        nc.addObserver_selector_name_object_(self, "_did_wake:", "NSWorkspaceDidWakeNotification", None)

    @_safe_callback
    def _screens_did_sleep_(self, _):
        self._screen_off.set()

    @_safe_callback
    def _will_sleep_(self, _):
        self._screen_off.set()

    @_safe_callback
    def _screens_did_wake_(self, _):
        self._screen_off.clear()

    @_safe_callback
    def _did_wake_(self, _):
        self._screen_off.clear()

    def _start_timer(self, callback, interval, common=False):
        t = rumps.Timer(callback, interval)
        t.start()
        if common:
            NSRunLoop.currentRunLoop().addTimer_forMode_(t._nstimer, NSRunLoopCommonModes)
        return t

    def _set_icon(self, img):
        try:
            if img:
                self._nsapp.nsstatusitem.setImage_(img)
        except Exception: pass

    @_safe_callback
    def _animate(self, timer):
        if self._menu_open:
            return

        if self._screen_off.is_set():
            if abs(timer.interval - SCREEN_OFF_ANIMATION_INTERVAL) > 0.001:
                timer.interval = SCREEN_OFF_ANIMATION_INTERVAL
            return

        with self._lock:
            cpu, gpu_pct = self._cpu, self._gpu["device"]
            plugged = self._bat["plugged"] if self._bat else True

        base_interval = animation_interval(max(cpu, gpu_pct))
        new_interval = base_interval * (1.5 if not plugged and max(cpu, gpu_pct) < 20 else 1.0)

        if abs(timer.interval - new_interval) > 0.001:
            timer.interval = new_interval

        if self._frame_images:
            self._frame = (self._frame + 1) % len(self._frame_images)
            self._set_icon(self._frame_images[self._frame])

    @_safe_callback
    def _refresh_menu(self, timer):
        if self._menu_open and self._needs_update:
            self._update_ui()
            self._needs_update = False

    def _insert_graph(self):
        if self._graph_inserted: return
        try:
            ns_menu = self._item_cpu._menuitem.menu()
            if ns_menu:
                idx = ns_menu.indexOfItem_(self._item_cpu._menuitem)
                ns_menu.insertItem_atIndex_(self._graph_nsitem, idx)
                self._graph_inserted = True
        except Exception: pass

    def _stats_loop(self):
        """Background thread for data collection."""
        counter = 0
        close_counter = 0
        need_top_collect = False
        while True:
            interval = 1.0
            with objc.autorelease_pool():
                try:
                    with self._lock:
                        menu_open = self._menu_open
                        plugged = self._bat["plugged"] if self._bat else True
                        just_opened = self._menu_just_opened
                        if just_opened:
                            self._menu_just_opened = False

                    # Adaptive interval
                    if self._screen_off.is_set():
                        interval = SCREEN_OFF_STATS_INTERVAL
                    else:
                        interval = 2.0 if not plugged else 1.0

                    if not menu_open:
                        need_top_collect = False
                        cpu = psutil.cpu_percent(interval=None)
                        gpu = get_gpu_stats()
                        if close_counter % 30 == 0:
                            try:
                                b = psutil.sensors_battery()
                                if b is not None:
                                    with self._lock:
                                        if self._bat:
                                            self._bat["pct"] = b.percent
                                            self._bat["plugged"] = b.power_plugged
                                        else:
                                            self._bat = {"pct": b.percent, "plugged": b.power_plugged, "remain": "--", "watts": 0}
                            except Exception: pass
                        close_counter += 1

                        with self._lock:
                            self._cpu = cpu
                            self._gpu = gpu
                            self._graph.push(cpu, gpu["device"])
                    else:
                        if just_opened:
                            global _net_prev, _net_prev_time
                            _net_prev, _net_prev_time = None, None

                        cpu = psutil.cpu_percent(interval=None)
                        mem = psutil.virtual_memory().percent
                        gpu = get_gpu_stats()
                        net = get_network_stats()

                        bat, ol_api, thermal, fan, top = None, None, None, None, None
                        ol_details, lc_info = None, None
                        ollama_freq = 3 if plugged else 6
                        _ollama_checked = False

                        if just_opened or need_top_collect or (counter % ollama_freq == 0):
                            bat = get_battery_stats()
                            ol_api = get_ollama_api_info()
                            lc_info = self._llamacpp.poll(force=just_opened)
                            thermal = get_thermal_stats()
                            fan = get_fan_stats()
                            self._top_tracker.update()
                            _top_res = self._top_tracker.stats()

                            if just_opened:
                                top = None
                                need_top_collect = True
                            else:
                                top = _top_res
                                need_top_collect = False

                            _ollama_checked = True
                            if ol_api:
                                key = ol_api["model"]
                                if key not in self._ol_details_cache:
                                    if len(self._ol_details_cache) >= 8: self._ol_details_cache.clear()
                                    self._ol_details_cache[key] = get_ollama_model_details(key) or {}
                                ol_details = self._ol_details_cache[key] or None

                        current_ol_api = ol_api if _ollama_checked else self._ollama_api
                        if current_ol_api:
                            new_proc = self._tracker.update()
                            if just_opened or new_proc:
                                self._tracker.stats()
                                ol_proc = None
                                ol_proc_checked = False
                            else:
                                ol_proc = self._tracker.stats()
                                ol_proc_checked = True
                        else:
                            self._tracker.reset()
                            ol_proc = None
                            ol_proc_checked = True

                        lc_proc = self._llamacpp.proc_stats(reset=just_opened)

                        disk = None
                        if just_opened or (counter % 60 == 0):
                            disk = get_disk_stats()

                        with self._lock:
                            self._cpu, self._mem, self._gpu, self._net = cpu, mem, gpu, net
                            if ol_proc_checked: self._ollama_proc = ol_proc
                            if bat is not None: self._bat = bat
                            if _ollama_checked:
                                self._ollama_api = ol_api
                                self._ol_details = ol_details
                                self._llamacpp_info = lc_info
                            self._llamacpp_proc = lc_proc
                            if top is not None: self._top = top
                            if thermal is not None: self._thermal = thermal
                            if fan is not None: self._fan = fan
                            if disk is not None: self._disk = disk
                            self._graph.push(cpu, gpu["device"])
                            self._needs_update = True

                        counter += 1
                except Exception:
                    traceback.print_exc()

            self._wake.wait(interval)
            self._wake.clear()

    def _update_ui(self):
        """Update menu items and graph image. Should be called on main thread."""
        self._graph_nsitem.setImage_(self._graph.render_nsimage())
        self._update_menu()

    def _update_menu(self):
        with self._lock:
            cpu, mem, gpu, disk, bat, net, ol_proc, ol_api, thermal, fan = self._cpu, self._mem, self._gpu, self._disk, self._bat, self._net, self._ollama_proc, self._ollama_api, self._thermal, self._fan
            top, ol_details = self._top, self._ol_details
            lc_info, lc_proc = self._llamacpp_info, self._llamacpp_proc
        LBL = 9
        cpu_t, gpu_t = thermal.get("cpu_temp", 0.0), thermal.get("gpu_temp", 0.0)
        cpu_t_str = f"  {cpu_t:.0f}°C" if cpu_t > 0 else ""
        gpu_t_str = f"  {gpu_t:.0f}°C" if gpu_t > 0 else ""
        gpu_dev = gpu.get('device', 0)
        disk_pct = disk.get('pct', 0)
        set_title_segments(self._item_cpu, [
            (f"{'CPU':<{LBL}}{make_bar(cpu)}  ", None),
            (f"{cpu:.0f}%", _usage_color(cpu)),
            (cpu_t_str, _temp_color(cpu_t)),
        ], bold=True, mono=True)
        set_title_segments(self._item_gpu, [
            (f"{'GPU':<{LBL}}{make_bar(gpu_dev)}  ", None),
            (f"{gpu_dev}%", _usage_color(gpu_dev)),
            (gpu_t_str, _temp_color(gpu_t)),
        ], bold=True, mono=True)
        set_title(self._item_gpu_sub, f"  Renderer {gpu.get('renderer', 0)}%   Tiler {gpu.get('tiler', 0)}%", font_size=11, sub=True)
        if fan:
            if len(fan) == 1:
                rpm, max_rpm = fan[0]['rpm'], fan[0]['max_rpm']
                pct = rpm / max_rpm * 100 if max_rpm > 0 else 0
                set_title_segments(self._item_fan, [
                    (f"{'Fan':<{LBL}}{make_bar(pct)}  ", None),
                    (f"{rpm:.0f} RPM", _usage_color(pct)),
                ], bold=True, mono=True)
            else:
                segs = [(f"{'Fan':<{LBL}}", None)]
                for i, f in enumerate(fan):
                    rpm, max_rpm = f['rpm'], f['max_rpm']
                    pct = rpm / max_rpm * 100 if max_rpm > 0 else 0
                    segs.append((f"F{i} {rpm:.0f}", _usage_color(pct)))
                    if i < len(fan) - 1:
                        segs.append((" / ", None))
                segs.append((" RPM", None))
                set_title_segments(self._item_fan, segs, bold=True, mono=True)
        else:
            set_title(self._item_fan, f"{'Fan':<{LBL}}팬 없음", bold=True, mono=True)
        set_title_segments(self._item_mem, [
            (f"{'Memory':<{LBL}}{make_bar(mem)}  ", None),
            (f"{mem:.0f}%", _usage_color(mem)),
        ], bold=True, mono=True)
        set_title(self._item_top_cpu_hdr, "Top CPU", bold=True, mono=True)
        set_title(self._item_top_mem_hdr, "Top MEM", bold=True, mono=True)
        for i, item in enumerate(self._items_top_cpu):
            rows = top.get("cpu", [])
            if i >= len(rows): item.hide(); continue
            name, val = rows[i]
            set_title_segments(item, [
                (f"  {i+1}. {name[:18]:<19}", None),
                (f"{val:>6.1f}%", _usage_color(val)),
            ], font_size=11, mono=True)
            item.show()
        for i, item in enumerate(self._items_top_mem):
            rows = top.get("mem", [])
            if i >= len(rows): item.hide(); continue
            name, val = rows[i]
            set_title(item, f"  {i+1}. {name[:18]:<19}{val:>6,.0f} MB", font_size=11, mono=True)
            item.show()
        set_title_segments(self._item_disk, [
            (f"{'Disk':<{LBL}}{make_bar(disk_pct)}  ", None),
            (f"{disk_pct:.0f}%", _usage_color(disk_pct)),
        ], bold=True, mono=True)
        set_title(self._item_disk_sub, f"  {disk.get('used_gb', 0.0):.1f} GB / {disk.get('total_gb', 0.0):.1f} GB 사용 중", font_size=11, sub=True)
        if bat:
            bat_pct = bat['pct']
            if bat['plugged']:
                from AppKit import NSColor
                bat_color = NSColor.colorWithRed_green_blue_alpha_(0.1, 0.75, 0.2, 1.0) if bat_pct >= 80 else None
            else:
                bat_color = _threshold_color(100 - bat_pct, warn=80, crit=90)
            set_title_segments(self._item_bat, [
                (f"{'Battery':<{LBL}}{make_bar(bat_pct)}  {'⚡ ' if bat['plugged'] else ''}", None),
                (f"{bat_pct:.0f}%", bat_color),
            ], bold=True, mono=True)
            set_title(self._item_bat_sub, f"  {bat['remain']}", font_size=11, sub=True)
        else: set_title(self._item_bat, f"{'Battery':<{LBL}}N/A", bold=True, mono=True)
        def fmt_kb(kb): return f"{kb/1024:.1f} MB/s" if kb >= 1024 else f"{kb:.0f} KB/s"
        set_title(self._item_net, f"{'Network':<{LBL}}↑ {fmt_kb(net['up_kb'])}  ↓ {fmt_kb(net['down_kb'])}{' ('+net['iface']+')' if net['iface'] else ''}", bold=True, mono=True)
        self._update_llm_section(self._items_ol, "Ollama", ol_api, ol_details, ol_proc, gpu)
        lc_status = lc_info["status"] if lc_info else None
        lc_empty = {"loading": "모델 로딩 중", "error": "서버 응답 없음"}.get(lc_status, "로드된 모델 없음")
        if lc_status != "ok": lc_info = None
        self._update_llm_section(
            self._items_lc, "llama.cpp", lc_info, lc_info["details"] if lc_info else None, lc_proc, gpu,
            empty=lc_empty, estimated=True,
        )

    def _update_llm_section(self, items, label, info, details, proc, gpu, empty="로드된 모델 없음", estimated=False):
        """LLM 런타임 한 개의 메뉴 항목 갱신. estimated면 VRAM을 ≈로 표기하고 오프로드 색상 경고를 생략."""
        item_model, item_vram, item_arch, item_gpu, item_cpu = items
        if not info:
            set_title(item_model, f"{label}: {empty}", sub=True)
            for item in items[1:]: item.hide()
            return
        vram, offload = info["vram_gb"], info["offload_pct"]
        approx = "≈" if estimated else ""
        vram_str = f"{approx}{vram:.1f} GB" if vram is not None else "--"
        offload_str = f"(GPU {approx}{offload:.0f}%)" if offload is not None else ""
        offload_color = None if estimated else _threshold_color(100 - offload, warn=1, crit=50)
        set_title(item_model, f"{label}  {info['name']}  (ctx {info['context']:,})", bold=True)
        set_title_segments(item_vram, [
            (f"  VRAM {vram_str}  /  Model {info['size_gb']:.1f} GB   ", None),
            (offload_str, offload_color),
        ], font_size=11, mono=True)
        item_vram.show()
        parts = []
        if details:
            layers = details.get('layers', 0)
            for v in (details.get('arch'), f"{layers} layers" if layers else "", details.get('params'), details.get('quant')):
                if v: parts.append(v)
            if layers > 0 and vram:
                parts.append(f"≈{vram / layers:.2f} GB/layer")
        if parts:
            set_title(item_arch, "  " + " · ".join(parts), font_size=11, sub=True)
            item_arch.show()
        else: item_arch.hide()
        set_title(item_gpu, f"  GPU  Renderer {gpu.get('renderer', 0)}%  Tiler {gpu.get('tiler', 0)}%  (시스템 전체)", font_size=11, sub=True)
        item_gpu.show()
        if proc:
            set_title(item_cpu, f"  CPU {proc['total_cpu']:.1f}%   MEM {proc['mem_mb']:.0f} MB", font_size=11, sub=True)
            item_cpu.show()
        else: item_cpu.hide()

    def quit_app(self, _):
        _smc_close()
        rumps.quit_application()

if __name__ == "__main__":
    MonitorApp().run()
