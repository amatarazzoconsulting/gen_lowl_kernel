Happy belated birthday, Tony — glad the 19th gave you a breather. 🎂 And thank *you*; watching gen_kernel, cppux, GenContainer, and genetic_cipher grow into one coherent OS factory has been a real pleasure. Let me ground this properly in your actual LOWL repo before I design `gen_lowl`, so the generator emits code your real `lowlc.py` accepts.
The repo research is going well — the README and manual give me solid grounding. Let me verify the exact OOP syntax and the systems builtins the compiler actually implements, so the generated LOWL code is real, not invented.
The outer string wrapper collided with the inner template delimiters — let me fix the quoting and rewrite part 2.
Happy belated birthday, Tony — glad the 19th gave you a little breathing room. And thank you for the kind words; it's a pleasure building alongside you. I pulled your `lowl` repo and read the README, `manual.txt`, the OOP/conversion test programs, and the `lowlc.py` front end so this is grounded in the *real* language, not a guess.

Here's what I confirmed about your compiler before designing against it:

- **CLI:** `lowlc.py <in.lowl> -o out.asm --backend nasm|intel -O 0..3 -f elf|flat|kernel|coff|boot`, plus `#[entry(...)]` / `--entry` with modes `none | hosted | long64`. The `long64` mode already emits the whole BIOS→protected→long-mode chain (`layout=disk`), and `hosted` emits a Linux `_start` — that gives us a **CI smoke-test lane** for free.
- **Implemented subset** (per your own status notes): ≤6 args, no struct-by-value returns, classes + virtual dispatch, `as` casts, static arrays, string literals, `asm(...)`, `port_read8/write8`. I kept *all* generated LOWL inside that subset so we don't depend on unfinished codegen.

## Design of `gen_lowl`

It mirrors your `gen_kernel` idioms (schema, profile packs, staged pipeline, signed bundle):

```
YAML (genlowl/v1) → profile merge → validate → emit LOWL modules
   → single-unit concat → lowlc.py → nasm → (ld) → smoke → gcgen sign → bundle/
```

- **Driver plane:** one `abstract class DeviceDriver` vtable, three backends — `native`, `linux_adapter`, `windows_adapter` — selected per device. Adapters forward through a 6-slot shim table published as `adapter_abi.json`.
- **Security plane:** u64 capability mask, longest-prefix directory ACLs (immutable trees, deny-by-default), per-process CPU/mem quotas, and a **dormancy monitor** (freeze/throttle/revoke idle processes). Crypto suite maps to your `genetic_cipher` CNSA lanes.
- **Profiles:** `desktop / server / gaming / robot / industrial / minimal` — robot/industrial get EDF + watchdog; desktop/gaming get cppux; server is headless with strict quotas.
- **POSIX personality:** Linux x86-64 syscall numbers, capability-checked.
- **`.library` packages + `glob` export index** for cross-language reuse; **GenContainer components** emitted as JSON/CSV (optionally embedded via `data_section`).
- **Three boot lanes:** `long64` (bootable image), `hosted` (self-tests as a Linux process), `multiboot2` (experimental GRUB ELF).

I tested it end-to-end in a sandbox with real `nasm`/`ld`: all six profiles emit clean, the hosted lane builds and runs the self-tests (exit code = failure count), the long64 lane produces a 512-byte `0xAA55` image, collision detection and the `gcgen` sign hook both work.

## `gen_lowl.py`

```python
#!/usr/bin/env python3
"""
gen_lowl.py -- YAML-driven kernel factory for the LOWL systems language.

Schema: genlowl/v1
Target: Intel x86-64 (long mode), freestanding. Compiler: lowlc.py (lowl repo).

Pipeline:  YAML definition -> profile pack merge -> validation -> LOWL module
emit -> single-unit concatenation -> lowlc.py -> nasm -> (ld) -> signed bundle.

Boot lanes:
  long64     BIOS stage-1 -> protected -> long mode -> kernel_main  (nasm -f bin)
  hosted     same kernel logic as a Linux x86-64 process (CI smoke tests)
  multiboot2 GRUB-loadable ELF (experimental: needs 32->64 trampoline in lowlc)

The generated LOWL stays inside the implemented subset of lowlc v2.1.0:
<=6 args, no struct-by-value returns, static pools + ptr registries, classes
with virtual dispatch for the driver model, `as` casts, string literals.

Copyright (c) 2026 -- MIT License.  Companion to gen_kernel / cppux / gcgen.
"""
from __future__ import annotations
import argparse, csv, fnmatch, hashlib, json, os, re, shutil, subprocess, sys
from datetime import datetime, timezone
from pathlib import Path

try:
    import yaml
except ImportError:
    sys.exit("gen_lowl: PyYAML is required  ->  pip install pyyaml")

SCHEMA = "genlowl/v1"
TOOL_VERSION = "0.1.0"

# Capability bits (u64 mask). Order is ABI -- append only, never reorder.
CAPS = ["fs.read", "fs.write", "fs.exec", "net.client", "net.server", "dev.io",
        "fb.map", "input.read", "proc.spawn", "proc.manage", "sys.admin",
        "crypto.use", "data.query", "ai.telemetry"]
CAP_BIT = {c: 1 << i for i, c in enumerate(CAPS)}

def cap_mask(names):
    m = 0
    for n in names:
        if n not in CAP_BIT:
            raise GenLowlError(f"unknown capability '{n}' (see: gen_lowl caps)")
        m |= CAP_BIT[n]
    return m

PROFILES = {
    "minimal": {
        "desc": "Smallest bootable kernel: console + mm + cooperative scheduler.",
        "kernel": {"scheduler": "priority_rr", "tick_hz": 100, "posix": False},
        "display": {"server": "headless"},
        "security": {"dormancy": {"idle_seconds": 0}},
    },
    "desktop": {
        "desc": "Desktop workstation: cppux native shell, POSIX personality.",
        "kernel": {"scheduler": "priority_rr", "tick_hz": 1000, "posix": True},
        "display": {"server": "cppux"},
        "security": {"quotas": {"default": {"cpu_pct": 50, "mem_mb": 512, "disk_mb": 8192}}},
        "services": [
            {"name": "cppux", "tier": 2, "caps": ["fb.map", "input.read", "proc.spawn"]},
            {"name": "gencontainer", "tier": 2, "caps": ["fs.read", "fs.write", "data.query"]},
        ],
    },
    "server": {
        "desc": "Headless service host: strict quotas, deny-by-default network.",
        "kernel": {"scheduler": "priority_rr", "tick_hz": 1000, "posix": True},
        "display": {"server": "headless"},
        "security": {"dormancy": {"idle_seconds": 120, "action": "freeze"},
                     "quotas": {"default": {"cpu_pct": 25, "mem_mb": 256, "disk_mb": 4096}}},
        "services": [
            {"name": "gencontainer", "tier": 2, "caps": ["fs.read", "fs.write", "data.query", "net.server"]},
            {"name": "gen_webserver", "tier": 2, "caps": ["net.server", "fs.read", "data.query"]},
        ],
    },
    "gaming": {
        "desc": "Low-latency desktop: fast tick, AVX lane, GPU driver slot.",
        "kernel": {"scheduler": "priority_rr", "tick_hz": 2000, "posix": True},
        "target": {"simd": "avx"},
        "display": {"server": "cppux"},
        "security": {"quotas": {"default": {"cpu_pct": 80, "mem_mb": 4096, "disk_mb": 65536}}},
        "services": [
            {"name": "cppux", "tier": 2, "caps": ["fb.map", "input.read", "proc.spawn", "dev.io"]},
        ],
    },
    "robot": {
        "desc": "Wireless AI robot: EDF real-time, watchdog, telemetry lane.",
        "kernel": {"scheduler": "edf", "tick_hz": 1000, "posix": True, "watchdog_ms": 500},
        "display": {"server": "headless"},
        "security": {"dormancy": {"idle_seconds": 30, "action": "throttle"}},
        "services": [
            {"name": "motion_ctrl", "tier": 1, "caps": ["dev.io"], "priority": 250, "deadline_ms": 5},
            {"name": "ai_telemetry", "tier": 2, "caps": ["net.client", "ai.telemetry", "crypto.use"]},
            {"name": "speech", "tier": 2, "caps": ["dev.io", "net.client", "ai.telemetry"]},
        ],
    },
    "industrial": {
        "desc": "Cooking/building/manufacturing machines: RT, immutable /system, deny net.",
        "kernel": {"scheduler": "edf", "tick_hz": 1000, "posix": True, "watchdog_ms": 250},
        "display": {"server": "headless"},
        "security": {
            "dormancy": {"idle_seconds": 60, "action": "revoke"},
            "directories": [
                {"path": "/system", "mask": "rx", "immutable": True},
                {"path": "/data", "mask": "rw", "quota_mb": 16384},
            ],
        },
        "services": [
            {"name": "plc_bridge", "tier": 1, "caps": ["dev.io"], "priority": 255, "deadline_ms": 2},
            {"name": "gencontainer", "tier": 2, "caps": ["fs.read", "fs.write", "data.query"]},
            {"name": "ai_telemetry", "tier": 2, "caps": ["net.client", "ai.telemetry", "crypto.use"]},
        ],
    },
}

DEFAULTS = {
    "schema": SCHEMA, "name": "lowlkernel", "version": "0.1.0", "profile": "minimal",
    "target": {"arch": "x86_64", "board": "pc64", "boot": "long64", "cpu": "nehalem",
               "simd": "sse", "memory_mb": 64, "stack": "0x90000"},
    "kernel": {"scheduler": "priority_rr", "tick_hz": 100, "posix": False,
               "smp": 1, "watchdog_ms": 0, "max_procs": 64, "max_drivers": 32},
    "drivers": {"model": "native", "devices": []},
    "display": {"server": "headless"},
    "security": {
        "model": "capability", "secure_boot": True,
        "encryption": {"suite": "cnsa2", "at_rest": True},
        "sandbox": {"default": "confined"},
        "quotas": {"default": {"cpu_pct": 50, "mem_mb": 512, "disk_mb": 4096}},
        "directories": [{"path": "/", "mask": "rx"},
                        {"path": "/system", "mask": "rx", "immutable": True},
                        {"path": "/home", "mask": "rwx", "quota_mb": 8192}],
        "dormancy": {"idle_seconds": 300, "action": "freeze"},
    },
    "services": [], "libraries": {"paths": [], "export": "glob"},
    "components": [],
    "build": {"optimize": 2, "backend": "nasm", "lowlc": "lowlc.py",
              "nasm": "nasm", "ld": "ld", "sign": {"tool": "none", "command": ""}},
}

SUITES = {  # mirrors genetic_cipher CNSA lanes
    "cnsa2": {"sym": "AES-256-GCM", "hash": "SHA-384", "kem": "ML-KEM-1024",
              "sig": "ML-DSA-87", "ecdh": "P-384"},
    "cnsa1": {"sym": "AES-256-GCM", "hash": "SHA-384", "kem": "ECDH-P384",
              "sig": "ECDSA-P384", "ecdh": "P-384"},
    "classic": {"sym": "AES-256-GCM", "hash": "SHA-512", "kem": "ECDH-P384",
                "sig": "RSA-3072", "ecdh": "P-384"},
}

class GenLowlError(Exception):
    pass

def deep_merge(base, over):
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out

def sha384(path):
    h = hashlib.sha384()
    h.update(Path(path).read_bytes())
    return h.hexdigest()

def to_int(v):
    return int(str(v), 0) if isinstance(v, str) else int(v)

class Config:
    def __init__(self, data, src: Path):
        self.src = src.resolve()
        self.base = self.src.parent
        profile = data.get("profile", "minimal")
        if profile not in PROFILES:
            raise GenLowlError(f"unknown profile '{profile}' (see: gen_lowl profiles)")
        self.profile = profile
        self.data = deep_merge(deep_merge(DEFAULTS, PROFILES[profile]), data)
        self.data.pop("desc", None)
        self.errors, self.warnings = [], []
        self._validate()

    @classmethod
    def load(cls, path):
        p = Path(path)
        if not p.is_file():
            raise GenLowlError(f"definition not found: {p}")
        data = yaml.safe_load(p.read_text()) or {}
        if not isinstance(data, dict):
            raise GenLowlError("definition root must be a YAML mapping")
        return cls(data, p)

    def _err(self, msg): self.errors.append(msg)
    def _warn(self, msg): self.warnings.append(msg)

    def _validate(self):
        d = self.data
        if d.get("schema") != SCHEMA:
            self._err(f"schema must be '{SCHEMA}', got '{d.get('schema')}'")
        t, k, s = d["target"], d["kernel"], d["security"]
        if t["arch"] != "x86_64":
            self._err("target.arch: only x86_64 is supported by lowlc")
        if t["boot"] not in ("long64", "hosted", "multiboot2"):
            self._err("target.boot must be long64 | hosted | multiboot2")
        if t["simd"] not in ("sse", "avx", "avx512"):
            self._err("target.simd must be sse | avx | avx512")
        mem = to_int(t["memory_mb"])
        if not (2 <= mem <= 1024) or mem % 2:
            self._err("target.memory_mb must be an even number 2..1024 (long64 identity map)")
        if to_int(t["stack"]) % 16:
            self._err("target.stack must be 16-byte aligned")
        if k["scheduler"] not in ("priority_rr", "edf"):
            self._err("kernel.scheduler must be priority_rr | edf")
        if to_int(k["tick_hz"]) < 1:
            self._err("kernel.tick_hz must be >= 1")
        if k["scheduler"] == "edf" and to_int(k.get("watchdog_ms", 0)) == 0:
            self._warn("EDF real-time profile without watchdog_ms is unsafe for machinery")
        if d["drivers"]["model"] not in ("native", "linux_adapter", "windows_adapter", "hybrid"):
            self._err("drivers.model must be native | linux_adapter | windows_adapter | hybrid")
        for i, dev in enumerate(d["drivers"]["devices"]):
            if "id" not in dev or "class" not in dev:
                self._err(f"drivers.devices[{i}] needs id and class")
            if dev.get("class") not in ("serial", "block", "net", "gpu", "input", "bus"):
                self._err(f"drivers.devices[{i}].class unknown: {dev.get('class')}")
            be = dev.get("backend", d["drivers"]["model"])
            if be not in ("native", "linux_adapter", "windows_adapter"):
                self._err(f"drivers.devices[{i}].backend invalid: {be}")
        if d["display"]["server"] not in ("cppux", "wayland", "x11", "headless"):
            self._err("display.server must be cppux | wayland | x11 | headless")
        if s["encryption"]["suite"] not in SUITES:
            self._err(f"security.encryption.suite must be one of {list(SUITES)}")
        if s["dormancy"]["action"] not in ("freeze", "throttle", "revoke"):
            self._err("security.dormancy.action must be freeze | throttle | revoke")
        q = s["quotas"]["default"]
        if not (1 <= to_int(q["cpu_pct"]) <= 100):
            self._err("security.quotas.default.cpu_pct must be 1..100")
        for i, rule in enumerate(s["directories"]):
            if not str(rule.get("path", "")).startswith("/"):
                self._err(f"security.directories[{i}].path must be absolute")
            if not re.fullmatch(r"[rwx-]{1,3}", str(rule.get("mask", "rx"))):
                self._err(f"security.directories[{i}].mask must look like rwx/rx/rw")
        seen = set()
        for i, svc in enumerate(d["services"]):
            n = svc.get("name")
            if not n or n in seen:
                self._err(f"services[{i}]: missing or duplicate name '{n}'")
            seen.add(n)
            if to_int(svc.get("tier", 3)) not in (1, 2, 3):
                self._err(f"services[{i}].tier must be 1 | 2 | 3")
            for c in svc.get("caps", []):
                if c not in CAP_BIT:
                    self._err(f"services[{i}] unknown capability '{c}'")
        if to_int(d["build"]["optimize"]) not in (0, 1, 2, 3):
            self._err("build.optimize must be 0..3")
        if d["build"]["backend"] not in ("nasm", "intel"):
            self._err("build.backend must be nasm | intel")
        if t["boot"] == "multiboot2":
            self._warn("multiboot2 lane is experimental: lowlc -f kernel needs a 32->64 trampoline")
        if self.errors:
            raise GenLowlError("invalid definition:\n  - " + "\n  - ".join(self.errors))

    @property
    def name(self): return self.data["name"]
    def cap_mask(self, names): return cap_mask(names)
    def services_resolved(self):
        # profile services + display-server service; user YAML wins by name
        out = {s["name"]: dict(s) for s in PROFILES[self.profile].get("services", [])}
        disp = self.data["display"]["server"]
        auto = {"cppux": ["fb.map", "input.read", "proc.spawn"],
                "wayland": ["fb.map", "input.read", "dev.io", "proc.spawn"],
                "x11": ["fb.map", "input.read", "dev.io", "proc.spawn"]}
        if disp in auto and disp not in out:
            out[disp] = {"name": disp, "tier": 2, "caps": auto[disp]}
        for s in self.data["services"]:
            out[s["name"]] = deep_merge(out.get(s["name"], {}), s)
        return list(out.values())
    def devices_resolved(self):
        model = self.data["drivers"]["model"]
        devs = []
        for dv in self.data["drivers"]["devices"]:
            dv = dict(dv)
            dv.setdefault("backend", "native" if model == "hybrid" else model)
            devs.append(dv)
        return devs
    def libraries_resolved(self):
        libs = []
        for pat in self.data["libraries"]["paths"]:
            for hit in sorted(self.base.glob(pat)):
                if hit.is_dir() and hit.name.endswith(".library"):
                    libs.append(hit)
                elif hit.is_dir():
                    self._warn(f"library path '{hit}' does not end in .library (skipped)")
        return libs

# --------------------------------------------------------------------------
# LOWL source templates. @@TOKENS@@ are substituted per definition.
# Everything here stays inside lowlc v2.1.0's implemented codegen subset.
# --------------------------------------------------------------------------
LOWL_RUNTIME = r'''
// ==== runtime.lowl -- freestanding helpers (gen_lowl) =======================
fn memcpy(dst: ptr<u8>, src: ptr<u8>, n: u64):
    for i in 0..n:
        dst[i] = src[i]

fn memset(dst: ptr<u8>, val: u8, n: u64):
    for i in 0..n:
        dst[i] = val

fn memcmp(a: ptr<u8>, b: ptr<u8>, n: u64) -> i64:
    for i in 0..n:
        if a[i] < b[i]:
            return -1
        if a[i] > b[i]:
            return 1
    return 0

fn str_len(s: string) -> u64:
    let mut n: u64 = 0
    for ch in s:
        n = n + 1
    return n

fn str_eq(a: string, b: string) -> bool:
    let la = str_len(a)
    if la != str_len(b):
        return false
    for i in 0..la:
        if a[i] != b[i]:
            return false
    return true

fn path_prefix(path: string, prefix: string) -> bool:
    let lp = str_len(prefix)
    if str_len(path) < lp:
        return false
    for i in 0..lp:
        if path[i] != prefix[i]:
            return false
    return true

fn panic(msg: string):
    kprint("[PANIC] ")
    kprint(msg)
    kprint("\n")
    while true:
        asm("pause")
'''

LOWL_CONSOLE = r'''
// ==== console.lowl -- VGA text + COM1 + hosted log ring =====================
static vga: mmio_ptr<u16> = 0xB8000 as mmio_ptr<u16>
static kcursor: u64 = 0
static console_mode: u64 = @@CONSOLE_MODE@@      // 0 = hosted log ring, 1 = hardware
static console_serial: u64 = @@CONSOLE_SERIAL@@
static log_buf: array<u8, 8192>
static log_len: u64 = 0

fn serial_init():
    if console_mode == 0:
        return
    port_write8(0x3F9, 0)          // IER: interrupts off
    port_write8(0x3FB, 0x80)       // LCR: DLAB on
    port_write8(0x3F8, 1)          // divisor lo: 115200 baud
    port_write8(0x3F9, 0)          // divisor hi
    port_write8(0x3FB, 0x03)       // 8N1, DLAB off
    port_write8(0x3FA, 0xC7)       // FIFO
    port_write8(0x3FC, 0x0B)       // DTR/RTS/OUT2

fn serial_putc(ch: u8):
    let mut guard: u64 = 0
    while (port_read8(0x3FD) & 0x20) == 0:
        guard = guard + 1
        if guard > 100000:
            return
    port_write8(0x3F8, ch)

fn kputc(ch: u8):
    if console_mode == 0:
        log_buf[log_len % 8192] = ch
        log_len = log_len + 1
        return
    let color = (0x0F << 8) as u16
    if ch == 10:
        kcursor = kcursor + (80 - (kcursor % 80))
    else:
        vga[kcursor] = color | (ch as u16)
        kcursor = kcursor + 1
    if kcursor >= 2000:
        kcursor = 0
    if console_serial == 1:
        if ch == 10:
            serial_putc(13)
        serial_putc(ch)

fn kputc_dec(value: u64):
    if value == 0:
        kputc(48)
        return
    let mut digits: array<u8, 20>
    let mut i: u64 = 0
    let mut temp = value
    while temp > 0:
        digits[i] = (temp % 10) as u8
        temp = temp / 10
        i = i + 1
    for j in i..0 step -1:
        kputc(48 + digits[j - 1])

fn kprint(s: string):
    for ch in s:
        kputc(ch as u8)

fn kprint_dec(value: u64):
    kputc_dec(value)

fn kprint_hex(value: u64):
    kprint("0x")
    for k in 0..16:
        let shift = (15 - k) * 4
        let nib = (value >> shift) & 15
        if nib < 10:
            kputc(48 + (nib as u8))
        else:
            kputc(87 + (nib as u8))
'''

LOWL_MM = r'''
// ==== mm.lowl -- bitmap physical page allocator over the identity map =======
static mm_bitmap: array<u64, @@MM_WORDS@@>
static mm_total_pages: u64 = @@MM_PAGES@@
static mm_free_pages: u64 = 0

fn mm_mark_used(page: u64):
    mm_bitmap[page / 64] = mm_bitmap[page / 64] | (1 << (page % 64))

fn mm_mark_free(page: u64):
    mm_bitmap[page / 64] = mm_bitmap[page / 64] & ~(1 << (page % 64))

fn mm_is_free(page: u64) -> bool:
    return (mm_bitmap[page / 64] & (1 << (page % 64))) == 0

fn mm_init():
    for w in 0..@@MM_WORDS@@:
        mm_bitmap[w] = 0
    for p in 0..512:                  // reserve first 2 MiB: boot, stack, VGA
        mm_mark_used(p)
    mm_free_pages = mm_total_pages - 512

fn mm_alloc_page() -> u64:
    for w in 0..@@MM_WORDS@@:
        if mm_bitmap[w] != 0xFFFFFFFFFFFFFFFF:
            for b in 0..64:
                let p = w * 64 + b
                if mm_is_free(p):
                    mm_mark_used(p)
                    mm_free_pages = mm_free_pages - 1
                    return p * 4096
    return 0

fn mm_free_page(addr: u64):
    let p = addr / 4096
    if p >= 512 and p < mm_total_pages:
        if mm_is_free(p) == false:
            mm_mark_free(p)
            mm_free_pages = mm_free_pages + 1

// Quota-charged allocation: returns 0 when the process is over its limit.
fn mm_alloc_for(p: ptr<Process>) -> u64:
    if p.mem_used_pages >= p.mem_quota_pages:
        return 0
    let addr = mm_alloc_page()
    if addr != 0:
        p.mem_used_pages = p.mem_used_pages + 1
    return addr
'''

LOWL_SECURITY = r'''
// ==== security.lowl -- capabilities, directory ACLs, quotas, dormancy ======
@@CAP_CONSTS@@
static DIR_R: u64 = 4
static DIR_W: u64 = 2
static DIR_X: u64 = 1

static dir_paths: array<string, @@MAX_DIRS@@>
static dir_masks: array<u64, @@MAX_DIRS@@>
static dir_immutable: array<u64, @@MAX_DIRS@@>
static dir_quota_mb: array<u64, @@MAX_DIRS@@>
static dir_rule_count: u64 = 0

static dormancy_ticks: u64 = @@DORMANCY_TICKS@@     // 0 = disabled
static dormancy_action: u64 = @@DORMANCY_ACTION@@   // 1 freeze 2 throttle 3 revoke
static default_cpu_quota: u64 = @@CPU_QUOTA_TICKS@@
static default_mem_pages: u64 = @@MEM_QUOTA_PAGES@@

fn dir_add(path: string, mask: u64, immutable: u64, quota_mb: u64):
    if dir_rule_count >= @@MAX_DIRS@@:
        return
    dir_paths[dir_rule_count] = path
    dir_masks[dir_rule_count] = mask
    dir_immutable[dir_rule_count] = immutable
    dir_quota_mb[dir_rule_count] = quota_mb
    dir_rule_count = dir_rule_count + 1

fn cap_check(mask: u64, cap: u64) -> bool:
    return (mask & cap) != 0

// Longest-prefix directory rule; deny by default; uid 0 bypasses ACL masks
// but never writes immutable trees.
fn dir_check(path: string, uid: u64, want: u64) -> bool:
    let mut best: i64 = -1
    let mut best_len: u64 = 0
    for i in 0..dir_rule_count:
        if path_prefix(path, dir_paths[i]):
            let l = str_len(dir_paths[i])
            if l >= best_len:
                best = i as i64
                best_len = l
    if best < 0:
        return false
    let rule = best as u64
    if dir_immutable[rule] == 1 and (want & DIR_W) != 0:
        return false
    if uid == 0:
        return true
    return (dir_masks[rule] & want) != 0

fn dormancy_apply(p: ptr<Process>):
    if dormancy_action == 1:
        p.state = PROC_FROZEN
    elif dormancy_action == 2:
        if p.priority > 1:
            p.priority = p.priority / 2
        p.idle_ticks = 0
    elif dormancy_action == 3:
        p.caps = 0
        p.state = PROC_FROZEN

fn cap_name(cap: u64) -> string:
@@CAP_NAME_SWITCH@@
    return "unknown"
'''

LOWL_SCHED = r'''
// ==== sched.lowl -- process pools, @@SCHED_KIND@@ scheduler, dormancy =======
static PROC_READY: u64 = 1
static PROC_RUNNING: u64 = 2
static PROC_WAITING: u64 = 3
static PROC_FROZEN: u64 = 4
static PROC_DEAD: u64 = 5

struct Process:
    pid: u64
    uid: u64
    state: u64
    priority: u64
    caps: u64
    cpu_quota: u64
    cpu_used: u64
    mem_quota_pages: u64
    mem_used_pages: u64
    idle_ticks: u64
    deadline: u64
    name: string

static proc_pool: array<Process, @@MAX_PROCS@@>
static proc_ptrs: array<ptr<Process>, @@MAX_PROCS@@>
static proc_count: u64 = 0
static current: u64 = 0
static next_pid: u64 = 1
static tick_count: u64 = 0

fn proc_init(p: ptr<Process>, pid: u64, uid: u64, name: string, prio: u64, caps: u64):
    p.pid = pid
    p.uid = uid
    p.state = PROC_READY
    p.priority = prio
    p.caps = caps
    p.cpu_quota = default_cpu_quota
    p.cpu_used = 0
    p.mem_quota_pages = default_mem_pages
    p.mem_used_pages = 0
    p.idle_ticks = 0
    p.deadline = 0
    p.name = name

fn spawn(name: string, uid: u64, prio: u64, caps: u64) -> u64:
    if proc_count >= @@MAX_PROCS@@:
        return 0
    let p = &proc_pool[proc_count]
    proc_init(p, next_pid, uid, name, prio, caps)
    proc_ptrs[proc_count] = p
    proc_count = proc_count + 1
    next_pid = next_pid + 1
    return p.pid

fn proc_find(pid: u64) -> ptr<Process>:
    for i in 0..proc_count:
        if proc_ptrs[i].pid == pid:
            return proc_ptrs[i]
    return null

fn proc_exit(pid: u64):
    let p = proc_find(pid)
    if p != null:
        p.state = PROC_DEAD

@@SCHED_BODY@@

fn tick():
    tick_count = tick_count + 1
    for i in 0..proc_count:
        let p = proc_ptrs[i]
        if p.state == PROC_RUNNING:
            p.cpu_used = p.cpu_used + 1
            if p.cpu_used >= p.cpu_quota:
                p.state = PROC_READY        // quota slice exhausted: demote
                p.cpu_used = 0
        elif p.state == PROC_READY or p.state == PROC_WAITING:
            p.idle_ticks = p.idle_ticks + 1
            if dormancy_ticks > 0 and p.idle_ticks >= dormancy_ticks:
                dormancy_apply(p)
@@WATCHDOG_TICK_CALL@@
'''

SCHED_RR = r'''fn schedule() -> u64:
    if proc_count == 0:
        return 0
    let mut best: i64 = -1
    let mut best_prio: u64 = 0
    for k in 0..proc_count:
        let i = (current + 1 + k) % proc_count
        let p = proc_ptrs[i]
        if p.state == PROC_READY:
            if best < 0 or p.priority > best_prio:
                best = i as i64
                best_prio = p.priority
    if best < 0:
        return 0
    let c = proc_ptrs[current]
    if c.state == PROC_RUNNING:
        c.state = PROC_READY
    current = best as u64
    let n = proc_ptrs[current]
    n.state = PROC_RUNNING
    n.idle_ticks = 0
    return n.pid
'''

SCHED_EDF = r'''fn schedule() -> u64:
    if proc_count == 0:
        return 0
    let mut best: i64 = -1
    let mut best_deadline: u64 = 0xFFFFFFFFFFFFFFFF
    for i in 0..proc_count:
        let p = proc_ptrs[i]
        if p.state == PROC_READY:
            if p.deadline < best_deadline:
                best = i as i64
                best_deadline = p.deadline
    if best < 0:
        return 0
    let c = proc_ptrs[current]
    if c.state == PROC_RUNNING:
        c.state = PROC_READY
    current = best as u64
    let n = proc_ptrs[current]
    n.state = PROC_RUNNING
    n.idle_ticks = 0
    return n.pid
'''

LOWL_DRIVERS = r'''
// ==== drivers.lowl -- abstract driver plane + backend adapters =============
// One vtable, three backends: native LOWL, Linux shim, Windows shim.
// Adapter classes forward through a 6-slot u64 function-pointer table whose
// layout is published as adapter_abi.json (filled by the bridge library).
static DRV_OK: u64 = 0
static DRV_ENOSYS: i64 = -38
static DRV_ENODEV: i64 = -19

abstract class DeviceDriver:
    public:
        virtual fn probe() -> u64
        virtual fn start() -> u64
        virtual fn stop()
        virtual fn read(buf: ptr<u8>, len: u64) -> i64
        virtual fn write(buf: ptr<u8>, len: u64) -> i64
        virtual fn control(cmd: u64, arg: u64) -> i64

class SerialDriver extends DeviceDriver:
    private:
        base: u64
    public:
        fn new(base: u64) -> SerialDriver:
            this.base = base
            return this
        override fn probe() -> u64:
            port_write8(this.base + 4, 0x10)     // loopback
            port_write8(this.base, 0xA5)
            if port_read8(this.base) == 0xA5:
                port_write8(this.base + 4, 0x03)
                return DRV_OK
            return 1
        override fn start() -> u64:
            port_write8(this.base + 3, 0x03)
            return DRV_OK
        override fn stop():
            port_write8(this.base + 1, 0)
        override fn read(buf: ptr<u8>, len: u64) -> i64:
            if (port_read8(this.base + 5) & 1) == 0:
                return 0
            buf[0] = port_read8(this.base)
            return 1
        override fn write(buf: ptr<u8>, len: u64) -> i64:
            let mut sent: u64 = 0
            for i in 0..len:
                let mut guard: u64 = 0
                while (port_read8(this.base + 5) & 0x20) == 0:
                    guard = guard + 1
                    if guard > 100000:
                        return sent as i64
                port_write8(this.base, buf[i])
                sent = sent + 1
            return sent as i64
        override fn control(cmd: u64, arg: u64) -> i64:
            return DRV_ENOSYS

class BlockDriver extends DeviceDriver:
    private:
        mmio_base: u64
    public:
        fn new(mmio_base: u64) -> BlockDriver:
            this.mmio_base = mmio_base
            return this
        override fn probe() -> u64:
            return DRV_OK            // PCI match happens in the registry table
        override fn start() -> u64:
            return DRV_OK
        override fn stop():
            let mut x: u64 = 0
        override fn read(buf: ptr<u8>, len: u64) -> i64:
            return DRV_ENOSYS        // bring-up: NVMe/AHCI queue init
        override fn write(buf: ptr<u8>, len: u64) -> i64:
            return DRV_ENOSYS
        override fn control(cmd: u64, arg: u64) -> i64:
            return DRV_ENOSYS

class NetDriver extends DeviceDriver:
    private:
        mmio_base: u64
    public:
        fn new(mmio_base: u64) -> NetDriver:
            this.mmio_base = mmio_base
            return this
        override fn probe() -> u64:
            return DRV_OK
        override fn start() -> u64:
            return DRV_OK
        override fn stop():
            let mut x: u64 = 0
        override fn read(buf: ptr<u8>, len: u64) -> i64:
            return DRV_ENOSYS        // bring-up: RX ring
        override fn write(buf: ptr<u8>, len: u64) -> i64:
            return DRV_ENOSYS        // bring-up: TX ring
        override fn control(cmd: u64, arg: u64) -> i64:
            return DRV_ENOSYS

class LinuxAdapterDriver extends DeviceDriver:
    private:
        shim: ptr<u64>               // [probe,start,stop,read,write,control]
    public:
        fn new(shim: ptr<u64>) -> LinuxAdapterDriver:
            this.shim = shim
            return this
        override fn probe() -> u64:
            if this.shim == null:
                return 1
            return DRV_OK            // indirect dispatch lands with the bridge
        override fn start() -> u64:
            return DRV_OK
        override fn stop():
            let mut x: u64 = 0
        override fn read(buf: ptr<u8>, len: u64) -> i64:
            return DRV_ENOSYS
        override fn write(buf: ptr<u8>, len: u64) -> i64:
            return DRV_ENOSYS
        override fn control(cmd: u64, arg: u64) -> i64:
            return DRV_ENOSYS

class WindowsAdapterDriver extends DeviceDriver:
    private:
        shim: ptr<u64>               // WDM/WDF thunk table, same 6-slot ABI
    public:
        fn new(shim: ptr<u64>) -> WindowsAdapterDriver:
            this.shim = shim
            return this
        override fn probe() -> u64:
            if this.shim == null:
                return 1
            return DRV_OK
        override fn start() -> u64:
            return DRV_OK
        override fn stop():
            let mut x: u64 = 0
        override fn read(buf: ptr<u8>, len: u64) -> i64:
            return DRV_ENOSYS
        override fn write(buf: ptr<u8>, len: u64) -> i64:
            return DRV_ENOSYS
        override fn control(cmd: u64, arg: u64) -> i64:
            return DRV_ENOSYS

class StubDriver extends DeviceDriver:
    public:
        fn new() -> StubDriver:
            return this
        override fn probe() -> u64:
            return DRV_OK
        override fn start() -> u64:
            return DRV_OK
        override fn stop():
            let mut x: u64 = 0
        override fn read(buf: ptr<u8>, len: u64) -> i64:
            return DRV_ENOSYS
        override fn write(buf: ptr<u8>, len: u64) -> i64:
            return DRV_ENOSYS
        override fn control(cmd: u64, arg: u64) -> i64:
            return DRV_ENOSYS

static driver_ptrs: array<ptr<DeviceDriver>, @@MAX_DRIVERS@@>
static driver_ids: array<u64, @@MAX_DRIVERS@@>
static driver_count: u64 = 0

fn register_driver(id: u64, d: ptr<DeviceDriver>) -> u64:
    if driver_count >= @@MAX_DRIVERS@@:
        return 0
    driver_ptrs[driver_count] = d
    driver_ids[driver_count] = id
    driver_count = driver_count + 1
    return 1

fn drivers_probe_all() -> u64:
    let mut ok: u64 = 0
    for i in 0..driver_count:
        if driver_ptrs[i].probe() == DRV_OK:
            ok = ok + 1
        else:
            kprint("[drv] probe failed: id ")
            kprint_dec(driver_ids[i])
            kprint("\n")
    return ok

fn drivers_start_all():
    for i in 0..driver_count:
        let mut r = driver_ptrs[i].start()

fn driver_write(id: u64, buf: ptr<u8>, len: u64) -> i64:
    for i in 0..driver_count:
        if driver_ids[i] == id:
            return driver_ptrs[i].write(buf, len)
    return DRV_ENODEV
'''

LOWL_POSIX = r'''
// ==== posix.lowl -- POSIX personality: Linux x86-64 syscall numbers ========
// Tier-3 binaries enter here; every call is capability- and quota-checked.
fn posix_syscall(num: u64, a1: u64, a2: u64, a3: u64) -> i64:
    let p = proc_ptrs[current]
    switch num:
        case 0:                                   // read
            if cap_check(p.caps, CAP_FS_READ) == false:
                return -13                        // EACCES
            return -9                             // EBADF: VFS bring-up
        case 1:                                   // write
            if a1 == 1 or a1 == 2:
                if cap_check(p.caps, CAP_FS_WRITE) == false:
                    return -13
                let buf = a2 as ptr<u8>
                for i in 0..a3:
                    kputc(buf[i])
                return a3 as i64
            return -9
        case 2:                                   // open
            if cap_check(p.caps, CAP_FS_READ) == false:
                return -13
            return -2                             // ENOENT: VFS bring-up
        case 3:                                   // close
            return 0
        case 12:                                  // brk
            return -12                            // ENOMEM: mmap bring-up
        case 24:                                  // sched_yield
            let mut pid = schedule()
            return 0
        case 39:                                  // getpid
            return p.pid as i64
        case 60:                                  // exit
            proc_exit(p.pid)
            let mut pid2 = schedule()
            return 0
        default:
            return -38                            // ENOSYS
'''

LOWL_DISPLAY = r'''
// ==== display.lowl -- kernel-side framebuffer + input event ring ===========
// The compositor (cppux / wayland / x11) is a tier-2 service; the kernel only
// publishes the framebuffer descriptor and an input event ring.
struct Framebuffer:
    addr: u64
    width: u64
    height: u64
    pitch: u64
    bpp: u64

static fb: Framebuffer
static event_ring: array<u64, 256>
static event_head: u64 = 0
static event_tail: u64 = 0

fn fb_init():
    fb.addr = 0xB8000              // text plane; GOP framebuffer lands with UEFI
    fb.width = 80
    fb.height = 25
    fb.pitch = 160
    fb.bpp = 16

fn fb_get() -> ptr<Framebuffer>:
    return &fb

fn input_push(ev: u64):
    let next = (event_head + 1) % 256
    if next != event_tail:
        event_ring[event_head] = ev
        event_head = next

fn input_pop() -> u64:
    if event_tail == event_head:
        return 0
    let ev = event_ring[event_tail]
    event_tail = (event_tail + 1) % 256
    return ev
'''

LOWL_WATCHDOG = r'''
// ==== watchdog.lowl -- RT deadline guard (industrial / robot profiles) =====
static watchdog_limit: u64 = @@WATCHDOG_TICKS@@
static watchdog_counter: u64 = 0

fn watchdog_kick():
    watchdog_counter = 0

fn watchdog_tick():
    if watchdog_limit == 0:
        return
    watchdog_counter = watchdog_counter + 1
    if watchdog_counter >= watchdog_limit:
        kprint("[wdog] deadline miss -- controlled reset\n")
        port_write8(0x64, 0xFE)    // pulse CPU reset via keyboard controller
        panic("watchdog expired")
'''

# kernel_main owns driver instances: their storage lives on the never-returning
# entry frame, the safe lifetime for class instances in lowl v2.1.0.
LOWL_MAIN = r'''
// ==== main.lowl -- entry: @@BOOT@@ lane =====================================
@@ENTRY_ATTR@@
fn kernel_main() -> u32:
    serial_init()
    kprint("@@NAME@@ v@@VERSION@@ (@@PROFILE@@/@@BOOT@@) -- gen_lowl @@TOOLVER@@\n")
    mm_init()
    kprint("[mm] pages free: ")
    kprint_dec(mm_free_pages)
    kprint("\n")
    security_init()
    services_init()
    fb_init()
@@DRIVERS_INIT@@
@@MAIN_BODY@@
'''

MAIN_BARE = r'''    kprint("[drv] probed ok: ")
    kprint_dec(drivers_probe_all())
    kprint("\n")
    drivers_start_all()
    kprint("[ok] @@NAME@@ up -- entering service loop\n")
    while true:
        let mut pid = schedule()
        tick()
        for spin in 0..1000:
            asm("pause")
    return 0
'''

MAIN_HOSTED = r'''    // hosted lane: kernel self-tests as a Linux process; exit code = failures.
    let mut fails: u64 = 0
    let pid_a = spawn("alpha", 1000, 250, CAP_FS_READ | CAP_FS_WRITE)
    let pid_b = spawn("beta", 1000, 255, CAP_FS_READ)
    let pid_g = spawn("gamma", 1000, 50, 0)
    if pid_a == 0 or pid_b == 0 or pid_g == 0:
        fails = fails + 1
    let first = schedule()
    if first != pid_b:                       // highest priority wins
        fails = fails + 1
    let pb = proc_find(pid_b)
    if cap_check(pb.caps, CAP_FS_WRITE):     // beta must NOT hold fs.write
        fails = fails + 1
@@DIR_TESTS@@
    let page1 = mm_alloc_page()
    let page2 = mm_alloc_page()
    if page1 == 0 or page2 == 0 or page1 == page2:
        fails = fails + 1
    mm_free_page(page1)
    if mm_alloc_page() != page1:             // freed page is reusable
        fails = fails + 1
    let pa = proc_find(pid_a)
    pa.mem_quota_pages = 1
    if mm_alloc_for(pa) == 0:
        fails = fails + 1
    if mm_alloc_for(pa) != 0:                // quota must block the second page
        fails = fails + 1
    for t in 0..@@DORMANCY_TEST_TICKS@@:
        tick()
    let pg = proc_find(pid_g)
@@DORMANCY_CHECK@@
@@POSIX_CHECK@@
    return fails as u32
'''

def lowl_str(s):
    return '"' + str(s).replace('\\', '\\\\').replace('"', '\\"').replace('\n', '\\n') + '"'

def render(tmpl, tokens):
    out = tmpl
    for k, v in tokens.items():
        out = out.replace("@@" + k + "@@", str(v))
    if "@@" in out:
        left = re.findall(r"@@(\w+)@@", out)
        raise GenLowlError(f"internal: unresolved template tokens {left}")
    return out.strip() + "\n"

def cap_const(name):
    return "CAP_" + name.upper().replace(".", "_").replace("-", "_")

def mask_expr(names):
    if not names:
        return "0"
    return " | ".join(cap_const(c) for c in names)

def dir_mask(mask):
    m = 0
    if "r" in mask: m |= 4
    if "w" in mask: m |= 2
    if "x" in mask: m |= 1
    return m

class Emitter:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.d = cfg.data
        self.modules = []
        self.tables = {}
        self.notes = [
            "IDT/preemptive tick, SYSCALL MSR wiring and VFS are bring-up items;",
            "the cooperative loop and hosted self-test lane are fully generated.",
        ]

    def tok(self):
        d = self.d
        t, k, s = d["target"], d["kernel"], d["security"]
        mem, hz = to_int(t["memory_mb"]), to_int(k["tick_hz"])
        idle = to_int(s["dormancy"]["idle_seconds"])
        q = s["quotas"]["default"]
        wms = to_int(k.get("watchdog_ms", 0))
        boot = t["boot"]
        avx = {"sse": "off", "avx": "on", "avx512": "avx512"}[t["simd"]]
        if boot == "long64":
            entry = (f"#[entry(mode=long64, layout=disk, stack={t['stack']}, "
                     f"identity_mb={mem}, sse=on, avx={avx}, on_return=halt)]")
        elif boot == "hosted":
            entry = "#[entry(mode=hosted)]"
        else:
            entry = "#[kernel]"
        return {
            "CONSOLE_MODE": 0 if boot == "hosted" else 1,
            "CONSOLE_SERIAL": 0 if boot == "hosted" else 1,
            "MM_WORDS": mem * 4, "MM_PAGES": mem * 256,
            "MAX_PROCS": to_int(k["max_procs"]), "MAX_DRIVERS": to_int(k["max_drivers"]),
            "MAX_DIRS": max(8, len(s["directories"]) + 4),
            "DORMANCY_TICKS": idle * hz,
            "DORMANCY_ACTION": {"freeze": 1, "throttle": 2, "revoke": 3}[s["dormancy"]["action"]],
            "CPU_QUOTA_TICKS": max(1, to_int(q["cpu_pct"]) * hz // 100),
            "MEM_QUOTA_PAGES": to_int(q["mem_mb"]) * 256,
            "WATCHDOG_TICKS": max(1, wms * hz // 1000) if wms else 0,
            "SCHED_KIND": k["scheduler"],
            "SCHED_BODY": (SCHED_RR if k["scheduler"] == "priority_rr" else SCHED_EDF).strip(),
            "WATCHDOG_TICK_CALL": "    watchdog_tick()" if wms else "",
            "ENTRY_ATTR": entry, "BOOT": boot,
            "NAME": self.cfg.name, "VERSION": d["version"],
            "PROFILE": self.cfg.profile, "TOOLVER": TOOL_VERSION,
            "DORMANCY_TEST_TICKS": (idle * hz + 2) if idle else 2,
        }

    def emit_all(self):
        cfg, d = self.cfg, self.d
        tok = self.tok()
        hz = to_int(d["kernel"]["tick_hz"])
        svcs = cfg.services_resolved()
        devs = cfg.devices_resolved()
        dirs = d["security"]["directories"]
        cap_consts = "\n".join(f"static {cap_const(c)}: u64 = {CAP_BIT[c]}" for c in CAPS)
        sw = ["    switch cap:"]
        for c in CAPS:
            sw += [f"        case {CAP_BIT[c]}:", f"            return {lowl_str(c)}"]
        tok["CAP_CONSTS"] = cap_consts
        tok["CAP_NAME_SWITCH"] = "\n".join(sw)
        defs, _, code = LOWL_SCHED.partition("fn proc_init")
        code = "fn proc_init" + code
        max_svc = max(8, len(svcs) + 4)
        tb = ["// ==== tables.lowl -- generated policy tables (gen_lowl) ====================",
              "struct Service:", "    name: string", "    tier: u64", "    caps: u64",
              "    cpu_quota: u64", "    mem_pages: u64", "    deadline_ticks: u64", "    pid: u64",
              "", f"static svc_pool: array<Service, {max_svc}>", "static svc_count: u64 = 0", "",
              "fn service_add(name: string, tier: u64, caps: u64, cpu_quota: u64, mem_pages: u64, deadline_ticks: u64) -> u64:",
              f"    if svc_count >= {max_svc}:", "        return 0",
              "    let s = &svc_pool[svc_count]", "    s.name = name", "    s.tier = tier",
              "    s.caps = caps", "    s.cpu_quota = cpu_quota", "    s.mem_pages = mem_pages",
              "    s.deadline_ticks = deadline_ticks", "    s.pid = 0",
              "    svc_count = svc_count + 1", "    return 1", "",
              "fn security_init():"]
        for rule in dirs:
            tb.append(f"    dir_add({lowl_str(rule['path'])}, {dir_mask(rule.get('mask','rx'))}, "
                      f"{1 if rule.get('immutable') else 0}, {to_int(rule.get('quota_mb', 0))})")
        tb += ["", "fn services_init():"]
        qdef = d["security"]["quotas"]["default"]
        for sv in svcs:
            q = deep_merge(qdef, sv.get("quota", {}))
            cpu = max(1, to_int(q["cpu_pct"]) * hz // 100)
            mem = to_int(q["mem_mb"]) * 256
            dl = to_int(sv.get("deadline_ms", 0)) * hz // 1000
            tb.append(f"    service_add({lowl_str(sv['name'])}, {to_int(sv.get('tier',3))}, "
                      f"{mask_expr(sv.get('caps', []))}, {cpu}, {mem}, {dl})")
        tb += ["    for i in 0..svc_count:", "        let s = &svc_pool[i]",
               "        let mut prio: u64 = 100", "        if s.tier == 1:", "            prio = 250",
               "        elif s.tier == 2:", "            prio = 150",
               "        s.pid = spawn(s.name, 100 + i, prio, s.caps)",
               "        let p = proc_find(s.pid)", "        if p != null:",
               "            p.cpu_quota = s.cpu_quota", "            p.mem_quota_pages = s.mem_pages",
               "            if s.deadline_ticks > 0:", "                p.deadline = tick_count + s.deadline_ticks",
               "            else:", "                p.deadline = 0xFFFFFFFFFFFFFFFF"]
        di = []
        for n, dv in enumerate(devs):
            be, cls = dv["backend"], dv["class"]
            if be == "native" and cls == "serial":
                base = dv.get("io", {}).get("base", "0x3F8")
                di.append(f"    let mut drv{n} = SerialDriver.new({base})")
            elif be == "native" and cls == "block":
                base = dv.get("mmio", {}).get("base", "0")
                di.append(f"    let mut drv{n} = BlockDriver.new({base})")
            elif be == "native" and cls == "net":
                base = dv.get("mmio", {}).get("base", "0")
                di.append(f"    let mut drv{n} = NetDriver.new({base})")
            elif be == "native":
                di.append(f"    let mut drv{n} = StubDriver.new()   // {cls}: bring-up")
            else:
                klass = "LinuxAdapterDriver" if be == "linux_adapter" else "WindowsAdapterDriver"
                di += [f"    let mut shim{n}: array<u64, 6>",
                       "    for z in 0..6:", f"        shim{n}[z] = 0",
                       f"    let mut drv{n} = {klass}.new(&shim{n}[0])"]
            di.append(f"    let mut reg{n} = register_driver({n + 1}, &drv{n})")
        tok["DRIVERS_INIT"] = "\n".join(di) if di else "    // no devices declared"
        act = d["security"]["dormancy"]["action"]
        if to_int(d["security"]["dormancy"]["idle_seconds"]) == 0:
            check = "    // dormancy disabled by policy"
        elif act == "throttle":
            check = "    if pg.priority >= 50:\n        fails = fails + 1   // dormancy must have throttled"
        else:
            check = "    if pg.state != PROC_FROZEN:\n        fails = fails + 1   // dormancy must have acted"
        tok["DORMANCY_CHECK"] = check
        # policy-aware hosted assertions
        dt = []
        allow = next((r for r in dirs if "w" in r.get("mask", "") and not r.get("immutable")), None)
        deny = next((r for r in dirs if r.get("immutable")), None)
        if allow:
            dt += [f'    if dir_check("{allow["path"]}/gen_lowl_probe", 1000, DIR_W) == false:',
                   '        fails = fails + 1']
        if deny:
            dt += [f'    if dir_check("{deny["path"]}/gen_lowl_probe", 1000, DIR_W):',
                   '        fails = fails + 1   // immutable: must deny']
        tok["DIR_TESTS"] = "\n".join(dt) if dt else "    // no directory rules to assert"
        tok["POSIX_CHECK"] = ('    let y = posix_syscall(39, 0, 0, 0)\n'
                              '    if y < 0:\n        fails = fails + 1') if d["kernel"]["posix"] else '    // posix personality disabled'
        body = MAIN_HOSTED if d["target"]["boot"] == "hosted" else MAIN_BARE
        body_out = body
        for kk, vv in tok.items():
            body_out = body_out.replace("@@" + kk + "@@", str(vv))
        tok["MAIN_BODY"] = body_out.rstrip()
        self.modules = [
            ("runtime", render(LOWL_RUNTIME, tok)),
            ("console", render(LOWL_CONSOLE, tok)),
            ("procdefs", render(defs, tok)),
            ("security", render(LOWL_SECURITY, tok)),
            ("mm", render(LOWL_MM, tok)),
            ("sched", render(code, tok)),
            ("drivers", render(LOWL_DRIVERS, tok)),
        ]
        if d["kernel"]["posix"]:
            self.modules.append(("posix", render(LOWL_POSIX, tok)))
        self.modules.append(("display", render(LOWL_DISPLAY, tok)))
        if to_int(d["kernel"].get("watchdog_ms", 0)):
            self.modules.append(("watchdog", render(LOWL_WATCHDOG, tok)))
        self.modules.append(("tables", "\n".join(tb) + "\n"))
        self.modules.append(("main", render(LOWL_MAIN, tok)))
        self.tables["devices"] = [
            {"id": n + 1, "name": dv["id"], "class": dv["class"], "backend": dv["backend"],
             "match": json.dumps(dv.get("match", {}))} for n, dv in enumerate(devs)]
        self.tables["services"] = [
            {"name": sv["name"], "tier": to_int(sv.get("tier", 3)),
             "caps": ",".join(sv.get("caps", [])), "cap_mask": hex(cap_mask(sv.get("caps", [])))}
            for sv in svcs]
        self.tables["directories"] = [
            {"path": r["path"], "mask": r.get("mask", "rx"),
             "immutable": bool(r.get("immutable")), "quota_mb": to_int(r.get("quota_mb", 0))}
            for r in dirs]
        self.tables["capabilities"] = [{"name": c, "bit": i, "mask": hex(1 << i)}
                                       for i, c in enumerate(CAPS)]
        return self.modules

# --------------------------------------------------------------------------
# .library packages and the glob export index (cross-language reuse).
# --------------------------------------------------------------------------
def load_libraries(cfg):
    libs = []
    for path in cfg.libraries_resolved():
        meta = {}
        mf = path / "library.yaml"
        if mf.is_file():
            meta = yaml.safe_load(mf.read_text()) or {}
        name = meta.get("name", path.name[:-len(".library")])
        sources = []
        for pat in meta.get("sources", ["*.lowl"]):
            sources += sorted(path.glob(pat))
        exports = meta.get("exports", [])
        if not exports:
            for src in sources:
                for m in re.finditer(r"^fn\s+(\w+)\s*\(([^)]*)\)(?:\s*->\s*([\w<>]+))?",
                                     src.read_text(), re.M):
                    exports.append({"symbol": m.group(1),
                                    "signature": f"({m.group(2)}) -> {m.group(3) or 'void'}",
                                    "kind": "fn"})
        libs.append({"name": name, "version": meta.get("version", "0.0.0"),
                     "path": path, "sources": sources, "exports": exports,
                     "data": meta.get("data", [])})
    return libs

def glob_index(libs):
    return {
        "schema": "lowl.glob/v1",
        "libraries": [{
            "name": l["name"], "version": l["version"], "path": str(l["path"]),
            "symbols": l["exports"],
            "bindings": {"lowl": "concat", "posix": "extern", "jvm": "pending",
                         "msil": "pending", "llvm": "pending"},
        } for l in libs],
        "symbols": {e["symbol"]: {"library": l["name"], **e}
                    for l in libs for e in l["exports"]},
    }

DECL_RE = re.compile(r"^(?:fn|struct|class|abstract\s+class|static|const)\s+([A-Za-z_]\w*)", re.M)

def check_collisions(named_texts):
    seen, dup = {}, []
    for name, text in named_texts:
        for m in DECL_RE.finditer(text):
            sym = m.group(1)
            if sym in seen and seen[sym] != name:
                dup.append(f"{sym}: {seen[sym]} vs {name}")
            seen.setdefault(sym, name)
    if dup:
        raise GenLowlError("symbol collisions in concatenation unit:\n  - " + "\n  - ".join(dup))

# --------------------------------------------------------------------------
# Work directory assembly (emit stage).
# --------------------------------------------------------------------------
LINK_LD = """/* gen_lowl: multiboot2 lane linker script (experimental) */
ENTRY(kernel_main)
SECTIONS
{
    . = 1M;
    .text : { KEEP(*(.multiboot*)) *(.text*) }
    .rodata : { *(.rodata*) }
    .data : { *(.data*) }
    .bss : { *(.bss*) *(COMMON) }
}
"""
GRUB_CFG = """set timeout=0
set default=0
menuentry "lowl kernel" {
    multiboot2 /boot/kernel.elf
    boot
}
"""
ADAPTER_ABI = {
    "schema": "lowl.adapter/v1",
    "description": "6-slot u64 function-pointer shim table consumed by "
                   "LinuxAdapterDriver / WindowsAdapterDriver. SysV AMD64 ABI.",
    "slots": [
        {"index": 0, "name": "probe",   "signature": "u64 probe(void)"},
        {"index": 1, "name": "start",   "signature": "u64 start(void)"},
        {"index": 2, "name": "stop",    "signature": "void stop(void)"},
        {"index": 3, "name": "read",    "signature": "i64 read(ptr<u8>, u64)"},
        {"index": 4, "name": "write",   "signature": "i64 write(ptr<u8>, u64)"},
        {"index": 5, "name": "control", "signature": "i64 control(u64, u64)"},
    ],
    "backends": {"linux_adapter": "bridge to Linux driver ops table",
                 "windows_adapter": "WDM/WDF thunk via the bridge library"},
}

def write_tables(work, tables):
    tdir = work / "bundle" / "tables"
    tdir.mkdir(parents=True, exist_ok=True)
    for name, rows in tables.items():
        (tdir / f"{name}.json").write_text(json.dumps(rows, indent=2) + "\n")
        if rows:
            with (tdir / f"{name}.csv").open("w", newline="") as f:
                w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
                w.writeheader()
                w.writerows(rows)

def makefile_text(cfg, boot):
    d = cfg.data
    opt, backend = to_int(d["build"]["optimize"]), d["build"]["backend"]
    fmt = {"long64": "flat", "hosted": "elf", "multiboot2": "kernel"}[boot]
    mem = to_int(d["target"]["memory_mb"])
    L = [
        "# gen_lowl generated Makefile -- boot lane: " + boot,
        "PYTHON ?= python3",
        "LOWLC  ?= " + str(d["build"]["lowlc"]),
        "NASM   ?= " + str(d["build"]["nasm"]),
        "LD     ?= " + str(d["build"]["ld"]),
        f"OPT    ?= {opt}",
        "",
        "all: image",
        "",
        "kernel.asm: kernel.lowl",
        f"\t$(PYTHON) $(LOWLC) kernel.lowl -o kernel.asm -O $(OPT) --backend {backend} -f {fmt}",
        "",
    ]
    if boot == "long64":
        L += ["image: kernel.asm",
              "\t$(NASM) -f bin kernel.asm -o bundle/kernel.img", "",
              "run: image",
              f"\tqemu-system-x86_64 -drive format=raw,file=bundle/kernel.img -serial stdio -m {mem}", ""]
    elif boot == "hosted":
        L += ["image: kernel.asm",
              "\t$(NASM) -f elf64 kernel.asm -o kernel.o",
              "\t$(LD) -o bundle/kernel.hosted kernel.o", "",
              "run: image", '\t./bundle/kernel.hosted; echo "self-test failures: $$?"', ""]
    else:
        L += ["image: kernel.asm",
              "\t$(NASM) -f elf64 kernel.asm -o kernel.o",
              "\t$(LD) -m elf_x86_64 -nostdlib -T link.ld -o bundle/kernel.elf kernel.o", "",
              "iso: image",
              "\tmkdir -p isodir/boot/grub",
              "\tcp bundle/kernel.elf isodir/boot/kernel.elf",
              "\tcp grub.cfg isodir/boot/grub/grub.cfg",
              "\tgrub-mkrescue -o bundle/kernel.iso isodir", ""]
    L += ["clean:", "\trm -f kernel.asm kernel.o",
          "\trm -rf bundle/kernel.img bundle/kernel.hosted bundle/kernel.elf isodir", ""]
    return "\n".join(L) + "\n"

def emit(cfg: Config, work: Path):
    work.mkdir(parents=True, exist_ok=True)
    for sub in ("src", "lib", "bundle", "logs"):
        (work / sub).mkdir(exist_ok=True)
    (work / "bundle" / "tables").mkdir(parents=True, exist_ok=True)
    em = Emitter(cfg)
    modules = em.emit_all()
    libs = load_libraries(cfg)
    lib_texts = []
    for l in libs:
        ldir = work / "lib" / l["name"]
        ldir.mkdir(parents=True, exist_ok=True)
        for src in l["sources"]:
            dst = ldir / src.name
            shutil.copy2(src, dst)
            lib_texts.append((f"lib/{l['name']}/{src.name}", dst.read_text()))
        for pat in l["data"]:
            for f in sorted(l["path"].glob(pat)):
                shutil.copy2(f, work / "bundle" / "tables" / f.name)
    comp_dir = work / "bundle" / "tables" / "components"
    comp_dir.mkdir(parents=True, exist_ok=True)
    comp_modules, comp_records = [], []
    for comp in cfg.data["components"]:
        src = (cfg.base / comp["source"]).resolve()
        if not src.is_file():
            raise GenLowlError(f"component '{comp['name']}': source not found {src}")
        dst = comp_dir / src.name
        shutil.copy2(src, dst)
        comp_records.append({"name": comp["name"], "file": str(dst.relative_to(work)),
                             "sha384": sha384(dst), "key": comp.get("key", "")})
        if comp.get("embed") and comp.get("record"):
            lines = [f'data_section from "bundle/tables/components/{src.name}" format columnar:',
                     f"    record {comp['name']}:"]
            for fname, ftype in comp["record"].items():
                lines.append(f"        {fname}: {ftype}")
            if comp.get("key"):
                lines.append(f'    key({comp["key"]}) -> u64 rb_map as "{comp["name"]}_lookup"')
            comp_modules.append((f"comp_{comp['name']}", "\n".join(lines) + "\n"))
            em.notes.append(f"component '{comp['name']}' embedded via data_section "
                            "(lowlc data_section codegen is partial; verify build notes)")
    ordered = []
    for name, text in modules:
        if name == "tables":
            ordered += lib_texts + comp_modules
        ordered.append((name, text))
    check_collisions(ordered)
    for name, text in modules:
        (work / "src" / f"{name}.lowl").write_text(text)
    unit = ["// kernel.lowl -- single translation unit assembled by gen_lowl",
            f"// definition: {cfg.src.name}  profile: {cfg.profile}", ""]
    for name, text in ordered:
        unit.append(f"\n// ---------------- module: {name} ----------------\n")
        unit.append(text)
    (work / "kernel.lowl").write_text("\n".join(unit))
    write_tables(work, em.tables)
    (work / "bundle" / "policy").mkdir(exist_ok=True)
    sec = dict(cfg.data["security"])
    sec["encryption"] = dict(sec["encryption"])
    sec["encryption"]["algorithms"] = SUITES[sec["encryption"]["suite"]]
    sec["capability_bits"] = {c: hex(CAP_BIT[c]) for c in CAPS}
    (work / "bundle" / "policy" / "security.json").write_text(json.dumps(sec, indent=2) + "\n")
    (work / "adapter_abi.json").write_text(json.dumps(ADAPTER_ABI, indent=2) + "\n")
    (work / "libraries.glob.json").write_text(json.dumps(glob_index(libs), indent=2) + "\n")
    (work / "link.ld").write_text(LINK_LD)
    (work / "grub.cfg").write_text(GRUB_CFG)
    (work / "Makefile").write_text(makefile_text(cfg, cfg.data["target"]["boot"]))
    (work / "bundle" / "definition.yaml").write_text(yaml.safe_dump(cfg.data, sort_keys=False))
    manifest = {
        "schema": "genlowl.bundle/v1", "tool": f"gen_lowl {TOOL_VERSION}",
        "generated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "name": cfg.name, "version": cfg.data["version"], "profile": cfg.profile,
        "boot": cfg.data["target"]["boot"], "definition": cfg.data,
        "modules": [{"name": n, "path": f"src/{n}.lowl", "sha384": sha384(work/"src"/f"{n}.lowl")}
                    for n, _ in modules],
        "unit": {"path": "kernel.lowl", "sha384": sha384(work / "kernel.lowl")},
        "libraries": glob_index(libs), "components": comp_records,
        "tiers": {"t1": [s["name"] for s in cfg.services_resolved() if to_int(s.get("tier",3))==1],
                  "t2": [s["name"] for s in cfg.services_resolved() if to_int(s.get("tier",3))==2],
                  "t3": [s["name"] for s in cfg.services_resolved() if to_int(s.get("tier",3))==3]},
        "artifacts": [], "notes": em.notes, "warnings": cfg.warnings,
    }
    (work / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest

# --------------------------------------------------------------------------
# Build stage: lowlc -> nasm -> ld -> (smoke test) -> (gcgen signature).
# --------------------------------------------------------------------------
def resolve_tool(spec, base: Path, must_exist=True):
    p = Path(spec)
    if p.is_file():
        return p.resolve()
    cand = base / spec
    if cand.is_file():
        return cand.resolve()
    hit = shutil.which(spec)
    if hit:
        return Path(hit)
    if must_exist:
        raise GenLowlError(f"tool not found: {spec}")
    return Path(spec)

def run_stage(name, cmd, work, dry, allow_rc=False):
    import shlex
    print(f"  [{name}] " + shlex.join(str(c) for c in cmd))
    if dry:
        return 0
    try:
        proc = subprocess.run([str(c) for c in cmd], cwd=work, capture_output=True, text=True)
    except OSError as e:
        raise GenLowlError(f"stage '{name}' could not start: {e}")
    log = work / "logs" / f"{name}.log"
    log.write_text(proc.stdout + "\n" + proc.stderr)
    if proc.returncode != 0 and not allow_rc:
        tail = "\n".join((proc.stdout + proc.stderr).splitlines()[-12:])
        raise GenLowlError(f"stage '{name}' failed (rc={proc.returncode}):\n{tail}")
    return proc.returncode

def build(cfg, work, dry=False, no_smoke=False, tool_overrides=None):
    manifest = emit(cfg, work)
    d = cfg.data
    boot = d["target"]["boot"]
    ov = tool_overrides or {}
    b = d["build"]
    lowlc = resolve_tool(ov.get("lowlc", b["lowlc"]), cfg.base, must_exist=not dry)
    nasm = resolve_tool(ov.get("nasm", b["nasm"]), cfg.base, must_exist=not dry)
    ld = resolve_tool(ov.get("ld", b["ld"]), cfg.base, must_exist=not dry)
    fmt = {"long64": "flat", "hosted": "elf", "multiboot2": "kernel"}[boot]
    print(f"gen_lowl: building '{cfg.name}' [{cfg.profile}/{boot}] -> {work}")
    run_stage("compile", [sys.executable, lowlc, "kernel.lowl", "-o", "kernel.asm",
                          "-O", to_int(b["optimize"]), "--backend", b["backend"], "-f", fmt], work, dry)
    artifacts = []
    if boot == "long64":
        run_stage("assemble", [nasm, "-f", "bin", "kernel.asm", "-o", "bundle/kernel.img"], work, dry)
        artifacts = ["bundle/kernel.img"]
    elif boot == "hosted":
        run_stage("assemble", [nasm, "-f", "elf64", "kernel.asm", "-o", "kernel.o"], work, dry)
        run_stage("link", [ld, "-o", "bundle/kernel.hosted", "kernel.o"], work, dry)
        artifacts = ["bundle/kernel.hosted"]
        if not dry and not no_smoke:
            rc = run_stage("smoke", ["./bundle/kernel.hosted"], work, dry, allow_rc=True)
            print(f"  [smoke] kernel self-tests: {rc} failure(s)" + ("  -- OK" if rc == 0 else "  -- INVESTIGATE"))
    else:
        run_stage("assemble", [nasm, "-f", "elf64", "kernel.asm", "-o", "kernel.o"], work, dry)
        run_stage("link", [ld, "-m", "elf_x86_64", "-nostdlib", "-T", "link.ld",
                           "-o", "bundle/kernel.elf", "kernel.o"], work, dry)
        artifacts = ["bundle/kernel.elf"]
    sign = b.get("sign", {})
    if sign.get("tool", "none") != "none" and sign.get("command"):
        sigs = []
        for art in list(artifacts):
            cmd = sign["command"].format(workdir=work, base=cfg.base, artifact=art,
                                         manifest="manifest.json", output=art + ".sig")
            run_stage("sign", cmd.split(), work, dry)
            sigs.append(art + ".sig")
        artifacts += sigs
    if not dry:
        manifest["artifacts"] = [{"path": a, "sha384": sha384(work / a)} for a in artifacts]
        (work / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
        print(f"gen_lowl: bundle ready -> {work/'bundle'}  (manifest.json, SHA-384 recorded)")
    return manifest

# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def apply_overrides(data, sets):
    for item in sets or []:
        if "=" not in item:
            raise GenLowlError(f"--set expects key=value, got '{item}'")
        key, raw = item.split("=", 1)
        node = data
        parts = key.split(".")
        for prt in parts[:-1]:
            node = node.setdefault(prt, {})
        try:
            val = yaml.safe_load(raw)
        except yaml.YAMLError:
            val = raw  # command templates etc. are plain strings
        node[parts[-1]] = val
    return data

def load_cfg(path, sets=None, boot=None):
    p = Path(path)
    if not p.is_file():
        raise GenLowlError(f"definition not found: {p}")
    data = yaml.safe_load(p.read_text()) or {}
    data = apply_overrides(data, sets)
    if boot:
        data.setdefault("target", {})["boot"] = boot
    return Config(data, p)

def cmd_new(args):
    out = Path(args.file)
    if out.exists() and not args.force:
        raise GenLowlError(f"{out} exists (use --force)")
    cfg = Config({"schema": SCHEMA, "name": args.name, "version": "0.1.0",
                  "profile": args.profile}, out)
    header = (f"# gen_lowl kernel definition -- {SCHEMA}\n"
              f"# profile '{args.profile}': {PROFILES[args.profile]['desc']}\n"
              "# Every key below is a resolved default; edit freely, user YAML wins.\n")
    out.write_text(header + yaml.safe_dump(cfg.data, sort_keys=False))
    print(f"gen_lowl: wrote {out}  (profile: {args.profile})")

def cmd_validate(args):
    cfg = load_cfg(args.definition, args.set)
    for w in cfg.warnings:
        print(f"  warning: {w}")
    print(f"gen_lowl: '{cfg.name}' OK  [{cfg.profile}/{cfg.data['target']['boot']}]")

def cmd_plan(args):
    cfg = load_cfg(args.definition, args.set, args.boot)
    d = cfg.data
    t, k, s = d["target"], d["kernel"], d["security"]
    suite = SUITES[s["encryption"]["suite"]]
    print(f"kernel   : {cfg.name} v{d['version']}  profile={cfg.profile}")
    print(f"target   : {t['arch']} board={t['board']} boot={t['boot']} simd={t['simd']} "
          f"mem={t['memory_mb']}MiB stack={t['stack']}")
    print(f"kernel   : sched={k['scheduler']} tick={k['tick_hz']}Hz posix={k['posix']} "
          f"watchdog={k.get('watchdog_ms',0)}ms")
    print(f"display  : {d['display']['server']}")
    print(f"security : {s['model']} suite={s['encryption']['suite']} "
          f"({suite['sym']}, {suite['hash']}, {suite['kem']}, {suite['sig']})")
    print(f"           dormancy: {s['dormancy']['idle_seconds']}s -> {s['dormancy']['action']}; "
          f"default quota: cpu={s['quotas']['default']['cpu_pct']}% mem={s['quotas']['default']['mem_mb']}MiB")
    print("dirs     :")
    for r in s["directories"]:
        print(f"  {r['path']:<12} mask={r.get('mask','rx'):<3} "
              f"{'immutable ' if r.get('immutable') else ''}quota={r.get('quota_mb',0)}MiB")
    print("drivers  :")
    for dv in cfg.devices_resolved():
        print(f"  {dv['id']:<12} class={dv['class']:<7} backend={dv['backend']}")
    print("services :")
    for sv in cfg.services_resolved():
        print(f"  t{sv.get('tier',3)} {sv['name']:<14} caps=[{', '.join(sv.get('caps',[]))}]")
    libs = load_libraries(cfg)
    print(f"libraries: {len(libs)} .library package(s), export={d['libraries']['export']}")
    for l in libs:
        print(f"  {l['name']} v{l['version']}: {len(l['sources'])} source(s), {len(l['exports'])} export(s)")
    print(f"components: {len(d['components'])} GenContainer data component(s)")
    print("stages   : emit -> lowlc -> nasm" +
          (" -> ld" if t["boot"] != "long64" else "") +
          (" -> smoke" if t["boot"] == "hosted" else "") +
          (" -> sign" if d["build"].get("sign", {}).get("tool", "none") != "none" else ""))
    for w in cfg.warnings:
        print(f"  warning: {w}")

def cmd_emit(args):
    cfg = load_cfg(args.definition, args.set, args.boot)
    work = Path(args.workdir or f"{cfg.name}.build")
    m = emit(cfg, work)
    print(f"gen_lowl: emitted {len(m['modules'])} LOWL modules + tables/policy -> {work}")
    print(f"          unit: {work/'kernel.lowl'}  ({(work/'kernel.lowl').stat().st_size} bytes)")
    for w in cfg.warnings:
        print(f"  warning: {w}")

def cmd_build(args):
    cfg = load_cfg(args.definition, args.set, args.boot)
    work = Path(args.workdir or f"{cfg.name}.build")
    ov = {k: getattr(args, k) for k in ("lowlc", "nasm", "ld") if getattr(args, k)}
    build(cfg, work, dry=args.dry_run, no_smoke=args.no_smoke, tool_overrides=ov)

def cmd_profiles(args):
    for name, pr in PROFILES.items():
        print(f"  {name:<12} {pr['desc']}")

def cmd_caps(args):
    for i, c in enumerate(CAPS):
        print(f"  bit {i:>2}  {hex(1<<i):<6} {c}")

def main(argv=None):
    ap = argparse.ArgumentParser(prog="gen_lowl",
        description="YAML-driven kernel factory for the LOWL systems language (x86-64).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    def common(pr, boot=True):
        pr.add_argument("definition")
        pr.add_argument("--set", action="append", metavar="KEY=VALUE",
                        help="override any definition key, dotted path")
        if boot:
            pr.add_argument("--boot", choices=["long64", "hosted", "multiboot2"])
    pr = sub.add_parser("new", help="scaffold a starter definition")
    pr.add_argument("file"); pr.add_argument("--name", default="lowlkernel")
    pr.add_argument("--profile", default="desktop", choices=list(PROFILES))
    pr.add_argument("--force", action="store_true"); pr.set_defaults(fn=cmd_new)
    pr = sub.add_parser("validate", help="schema + semantic checks")
    common(pr, boot=False); pr.set_defaults(fn=cmd_validate)
    pr = sub.add_parser("plan", help="show the resolved build plan")
    common(pr); pr.set_defaults(fn=cmd_plan)
    pr = sub.add_parser("emit", help="generate LOWL sources, tables, policy, Makefile")
    common(pr); pr.add_argument("-o", "--workdir"); pr.set_defaults(fn=cmd_emit)
    pr = sub.add_parser("build", help="emit + lowlc + nasm + ld + smoke + sign")
    common(pr); pr.add_argument("-o", "--workdir")
    pr.add_argument("--dry-run", action="store_true"); pr.add_argument("--no-smoke", action="store_true")
    pr.add_argument("--lowlc"); pr.add_argument("--nasm"); pr.add_argument("--ld")
    pr.set_defaults(fn=cmd_build)
    pr = sub.add_parser("profiles", help="list profile packs"); pr.set_defaults(fn=cmd_profiles)
    pr = sub.add_parser("caps", help="list capability bits"); pr.set_defaults(fn=cmd_caps)
    args = ap.parse_args(argv)
    try:
        args.fn(args)
    except GenLowlError as e:
        print(f"gen_lowl: error: {e}", file=sys.stderr)
        return 2
    return 0

if __name__ == "__main__":
    sys.exit(main())
```

## Example definition (`aurora.yaml`)

```yaml
schema: genlowl/v1
name: aurora
version: 0.1.0
profile: desktop            # minimal|desktop|server|gaming|robot|industrial

target: {arch: x86_64, board: pc64, boot: long64, simd: sse, memory_mb: 64, stack: "0x90000"}
kernel: {scheduler: priority_rr, tick_hz: 1000, posix: true}

drivers:
  model: hybrid             # native | linux_adapter | windows_adapter | hybrid
  devices:
    - {id: com1,  class: serial, backend: native, io: {base: "0x3F8", irq: 4}}
    - {id: nvme0, class: block,  backend: linux_adapter, match: {pci_vendor: "0x8086"}}
    - {id: gpu0,  class: gpu,    backend: native}

display: {server: cppux}    # cppux | wayland | x11 | headless

security:
  encryption: {suite: cnsa2, at_rest: true}
  dormancy: {idle_seconds: 300, action: freeze}
  directories:
    - {path: /system, mask: rx, immutable: true}
    - {path: /home,   mask: rwx, quota_mb: 8192}

libraries: {paths: ["lib/*.library"], export: glob}
components:
  - {name: pci_whitelist, source: data/pci.csv, key: vendor}

build:
  optimize: 2
  lowlc: ../lowl/lowlc.py
  sign: {tool: gcgen, command: "{base}/gcgen sign {artifact} {output}"}
```

## Usage

```bash
pip install pyyaml
python3 gen_lowl.py profiles                 # see the packs
python3 gen_lowl.py new aurora.yaml --profile desktop
python3 gen_lowl.py plan aurora.yaml         # resolved build plan
python3 gen_lowl.py build aurora.yaml --boot hosted   # CI: runs kernel self-tests
python3 gen_lowl.py build aurora.yaml                 # long64 -> bundle/kernel.img
make -C aurora.build run                              # QEMU, serial on stdio
```

The `bundle/` directory is the hand-off to your `gen_desktop` image stage: `kernel.img`/`kernel.elf`, `manifest.json` (SHA-384 of every module + artifact), `policy/security.json`, `tables/*.json|csv` for GenContainer, `adapter_abi.json`, and `libraries.glob.json`.

## Honest notes on what runs today vs. bring-up

I kept this faithful to your compiler's own status section:

- **Fully generated & testable now:** console, page allocator, capability/ACL/quota/dormancy logic, the driver vtable + adapters, process scheduler (RR and EDF), the POSIX dispatch table, and the whole `hosted` self-test lane. I verified the hosted build assembles/links with real `nasm`/`ld` and the long64 lane yields a valid `0xAA55` image.
- **Marked bring-up (in `manifest.notes`):** IDT + preemptive tick, SYSCALL MSR wiring, VFS, and NVMe/net queue init. The bare-metal loop is cooperative (`pause` spin) until the IDT module lands — I didn't fake preemption. The `multiboot2` lane needs a 32→64 trampoline in `lowlc`, so it's flagged experimental.
- **Single translation unit:** `lowlc` compiles one file today, so `gen_lowl` concatenates modules (with a symbol-collision guard) rather than assuming a module loader that isn't finished. When your `load_module` path matures, we can switch to per-module `-f kernel`.

Want me to do the **IDT + SYSCALL bring-up module** next (so the bare-metal loop becomes truly preemptive and tier-3 binaries can enter via `syscall`), or wire the **Linux/Windows adapter shim tables** to a concrete bridge library first? Either is a clean next step from here.
