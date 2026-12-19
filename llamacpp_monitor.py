"""로컬에서 실행 중인 llama.cpp(llama-server)의 모델 정보 수집.

llama-server API는 VRAM을 제공하지 않으므로, GGUF 헤더의 텐서 크기와 실행 옵션으로
GPU에 배치된 가중치 크기를 추정한다. KV 캐시와 연산 버퍼는 포함하지 않는다.
모든 함수는 백그라운드 수집 스레드에서만 호출할 것.
"""
import json
import os
import re
import struct
import time
import urllib.error
import urllib.request

import psutil

SCAN_INTERVAL = 5
DEFAULT_PORT = 8080

# llama.cpp common/common.h의 LLM_FFN_EXPS_REGEX와 동일
_MOE_PATTERN = r"\.ffn_(up|down|gate|gate_up)_(ch|)exps"
# llama.cpp가 항상 CPU에 두는 입력 레이어 텐서
_INPUT_TENSORS = ("token_embd.", "per_layer_token_embd.")

_GGUF_STRING, _GGUF_ARRAY = 8, 9
_GGUF_SCALARS = {0: "B", 1: "b", 2: "H", 3: "h", 4: "I", 5: "i", 6: "f", 7: "?", 10: "Q", 11: "q", 12: "d"}

# 시스템 프록시를 거치지 않고 로컬 서버에 직접 연결
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _get_json(url, timeout=1):
    with _opener.open(url, timeout=timeout) as res:
        return json.loads(res.read())


# ── GGUF 헤더 ──────────────────────────────────────────────────────
def _read_gguf_header(path):
    """(메타데이터, {텐서 이름: 바이트 크기}) 반환. 배열 값은 건너뛴다."""
    with open(path, "rb") as f:
        def read(fmt):
            fmt = "<" + fmt
            return struct.unpack(fmt, f.read(struct.calcsize(fmt)))[0]

        def read_str():
            return f.read(read("Q")).decode("utf-8", errors="replace")

        def read_value(vtype):
            if vtype == _GGUF_STRING:
                return read_str()
            if vtype == _GGUF_ARRAY:
                etype, count = read("I"), read("Q")
                if etype == _GGUF_STRING:
                    for _ in range(count): f.seek(read("Q"), os.SEEK_CUR)
                else:
                    f.seek(count * struct.calcsize("<" + _GGUF_SCALARS[etype]), os.SEEK_CUR)
                return None
            return read(_GGUF_SCALARS[vtype])

        if f.read(4) != b"GGUF":
            raise ValueError(f"GGUF 파일이 아님: {path}")
        read("I")  # version
        n_tensors, n_kv = read("Q"), read("Q")
        meta = {}
        for _ in range(n_kv):
            key = read_str()
            meta[key] = read_value(read("I"))
        tensors = []
        for _ in range(n_tensors):
            name = read_str()
            f.seek(read("I") * 8, os.SEEK_CUR)  # 차원
            read("I")                            # ggml 타입
            tensors.append((read("Q"), name))
        align = meta.get("general.alignment") or 32
        data_start = (f.tell() + align - 1) // align * align
        data_len = os.fstat(f.fileno()).st_size - data_start

    # 텐서는 연속 배치되므로 다음 텐서와의 오프셋 차이가 크기(정렬 패딩 포함)
    tensors.sort()
    ends = [off for off, _ in tensors[1:]] + [data_len]
    return meta, {name: end - off for (off, name), end in zip(tensors, ends)}


def _split_paths(path):
    """분할 GGUF(-00001-of-0000N.gguf)면 전체 파일 목록을 반환."""
    m = re.fullmatch(r"(.*-)\d{5}-of-(\d{5})\.gguf", path)
    if not m:
        return [path]
    return [f"{m[1]}{i:05d}-of-{m[2]}.gguf" for i in range(1, int(m[2]) + 1)]


def read_model(path):
    """{"arch", "layers", "tensors"} 반환."""
    meta, tensors = {}, {}
    for p in _split_paths(path):
        part_meta, part_tensors = _read_gguf_header(p)
        meta = meta or part_meta  # 모델 메타데이터는 첫 파일에만 있음
        tensors.update(part_tensors)
    arch = meta.get("general.architecture") or ""
    return {"arch": arch, "layers": meta.get(f"{arch}.block_count") or 0, "tensors": tensors}


# ── 실행 옵션 ──────────────────────────────────────────────────────
_VALUE_OPTS = {
    "--host": "host", "--port": "port", "--api-prefix": "prefix",
    "-ngl": "ngl", "--gpu-layers": "ngl", "--n-gpu-layers": "ngl",
    "-dev": "device", "--device": "device",
}
_ENV_OPTS = {
    "LLAMA_ARG_HOST": "host", "LLAMA_ARG_PORT": "port", "LLAMA_ARG_API_PREFIX": "prefix",
    "LLAMA_ARG_N_GPU_LAYERS": "ngl", "LLAMA_ARG_DEVICE": "device",
}


def _parse_override_tensor(value):
    rules = []
    for item in value.split(","):
        pattern, _, buft = item.partition("=")
        rules.append((pattern, buft.upper().startswith("CPU")))
    return rules


def _n_cpu_moe(value):
    return [(rf"blk\.{i}{_MOE_PATTERN}", True) for i in range(int(value))]


def parse_options(args, env=None):
    """llama-server 실행 인자 해석. overrides는 (정규식, CPU 여부) 목록으로 먼저 일치한 규칙이 우선.
    배치 옵션을 해석할 수 없으면 overrides가 None."""
    env = env or {}
    opts = {"host": "127.0.0.1", "port": str(DEFAULT_PORT), "prefix": "", "ngl": "auto", "device": ""}
    opts.update({key: env[name] for name, key in _ENV_OPTS.items() if env.get(name)})
    overrides = []
    try:
        if env.get("LLAMA_ARG_OVERRIDE_TENSOR"):
            overrides += _parse_override_tensor(env["LLAMA_ARG_OVERRIDE_TENSOR"])
        if env.get("LLAMA_ARG_CPU_MOE", "").lower() in ("1", "true", "on", "enabled"):
            overrides.append((_MOE_PATTERN, True))
        if env.get("LLAMA_ARG_N_CPU_MOE"):
            overrides += _n_cpu_moe(env["LLAMA_ARG_N_CPU_MOE"])
    except ValueError:
        overrides = None

    for i, arg in enumerate(args):
        value = args[i + 1] if i + 1 < len(args) else ""
        if arg in _VALUE_OPTS:
            opts[_VALUE_OPTS[arg]] = value
        elif overrides is None:
            continue
        elif arg in ("-ot", "--override-tensor"):
            overrides += _parse_override_tensor(value)
        elif arg in ("-cmoe", "--cpu-moe"):
            overrides.append((_MOE_PATTERN, True))
        elif arg in ("-ncmoe", "--n-cpu-moe"):
            try: overrides += _n_cpu_moe(value)
            except ValueError: overrides = None
    opts["overrides"] = overrides
    return opts


def base_url(opts):
    host = opts["host"].split(",")[0].strip()
    if host in ("", "0.0.0.0"): host = "127.0.0.1"
    elif host == "::": host = "::1"
    if ":" in host: host = f"[{host}]"
    return f"http://{host}:{opts['port']}{opts['prefix']}"


def estimate_gpu_bytes(model, opts):
    """GPU에 배치된 가중치 바이트 추정. 옵션을 해석할 수 없으면 None."""
    if opts["overrides"] is None:
        return None
    tensors, layers = model["tensors"], model["layers"]
    ngl = opts["ngl"]
    if opts["device"] == "none":
        ngl = 0
    elif ngl in ("auto", "all"):
        ngl = layers + 1
    else:
        try: ngl = int(ngl)
        except ValueError: return None
        if ngl < 0: ngl = layers + 1  # -1=auto, -2=all
    # llama.cpp는 마지막 레이어부터 GPU에 올리며, 출력 레이어를 layers번째로 센다
    gpu_start = layers + 1 - ngl
    try:
        rules = [(re.compile(pattern), on_cpu) for pattern, on_cpu in opts["overrides"]]
    except re.error:
        return None
    tied_output = "output.weight" not in tensors

    total = 0
    for name, size in tensors.items():
        rule = next((on_cpu for pattern, on_cpu in rules if pattern.search(name)), None)
        if rule is not None:
            on_cpu = rule
        elif name == "token_embd.weight" and tied_output:
            on_cpu = layers < gpu_start  # 출력 가중치로 재사용되어 GPU에도 올라감
        elif name.startswith(_INPUT_TENSORS):
            on_cpu = True
        else:
            m = re.match(r"blk\.(\d+)\.", name)
            on_cpu = (int(m[1]) if m else layers) < gpu_start
        if not on_cpu:
            total += size
    return total


# ── 서버 추적 ──────────────────────────────────────────────────────
class _Server:
    def __init__(self, proc):
        self.proc = proc
        try: env = proc.environ()
        except (psutil.Error, OSError): env = {}
        self.opts = parse_options(proc.cmdline()[1:], env)
        self.url = base_url(self.opts)
        self._model = None
        self._gpu_bytes = None

    def _load_model(self):
        """GGUF 분석. 성공한 결과만 캐시하고, 실패하면 다음 조회 때 재시도."""
        if self._model is None:
            try:
                path = _get_json(f"{self.url}/props")["model_path"]
                model = read_model(os.path.join(self.proc.cwd(), path))
                self._gpu_bytes = estimate_gpu_bytes(model, self.opts)
                self._model = model
            except Exception:
                return None
        return self._model

    def query(self):
        try:
            entry = _get_json(f"{self.url}/v1/models")["data"][0]
            meta = entry["meta"]
            size = meta["size"]
        except urllib.error.HTTPError as e:
            return {"status": "loading" if e.code == 503 else "error"}
        except Exception:
            return {"status": "error"}

        model = self._load_model()
        gpu_bytes = self._gpu_bytes if model else None
        total = sum(model["tensors"].values()) if model else 0
        params = meta.get("n_params") or 0
        return {
            "status": "ok",
            "name": entry["id"],
            "size_gb": size / 1024**3,
            "context": meta.get("n_ctx") or 0,
            "vram_gb": gpu_bytes / 1024**3 if gpu_bytes is not None else None,
            "offload_pct": gpu_bytes / total * 100 if gpu_bytes is not None and total else None,
            "details": {
                "arch": model["arch"] if model else "",
                "layers": model["layers"] if model else 0,
                "params": f"{params / 1e9:.1f}B" if params else "",
                "quant": (meta.get("ftype") or "").split(" - ")[0],
            },
        }


def _is_ollama_child(proc):
    """Ollama가 내부 러너로 띄운 llama-server는 Ollama 항목에서 이미 표시된다."""
    if "/Ollama.app/" in proc.exe():
        return True
    parent = proc.parent()
    return parent is not None and "ollama" in parent.name().lower()


class LlamaCppMonitor:
    def __init__(self):
        self._servers: dict[int, _Server] = {}
        self._last_scan = 0.0
        self._selected: psutil.Process | None = None
        self._primed = False

    def _scan(self, force):
        for pid, server in list(self._servers.items()):
            if not server.proc.is_running(): del self._servers[pid]
        now = time.time()
        if not force and now - self._last_scan <= SCAN_INTERVAL:
            return
        self._last_scan = now
        for p in psutil.process_iter(["name"]):
            if p.info["name"] != "llama-server" or p.pid in self._servers: continue
            try:
                proc = psutil.Process(p.pid)
                if not _is_ollama_child(proc): self._servers[p.pid] = _Server(proc)
            except (psutil.Error, OSError): pass

    def poll(self, force=False):
        """가장 큰 모델의 정보 반환. 실행 중인 서버가 없으면 None."""
        self._scan(force)
        results = [(server.query(), server.proc) for server in self._servers.values()]
        if not results:
            self._selected = None
            return None
        rank = {"error": 0, "loading": 1, "ok": 2}
        info, proc = max(results, key=lambda r: (rank[r[0]["status"]], r[0].get("size_gb", 0)))
        if proc != self._selected:
            self._selected, self._primed = proc, False
        return info

    def proc_stats(self, reset=False):
        """선택된 서버의 CPU/메모리. 첫 호출과 reset 시에는 CPU 기준점만 잡고 None 반환."""
        if self._selected is None:
            return None
        try:
            cpu, mem = self._selected.cpu_percent(), self._selected.memory_info().rss
        except psutil.Error:
            return None
        if reset or not self._primed:
            self._primed = True
            return None
        return {"total_cpu": cpu, "mem_mb": mem / 1024**2}
