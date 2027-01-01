#!/usr/bin/env python3
# gen_lowl.py -- YAML-driven LOWL kernel factory (schema genlowl/v1).
# Turns a declarative definition into LOWL modules + NASM glue + boot artifacts
# via lowlc.py (amatarazzoconsulting/lowl). Sibling of gen_kernel; orchestrates
# the NEBULA ecosystem (gen_desktop, GenContainer, genetic_cipher/gcgen, gen_webserver).
#
# This revision adds the native architecture layers: CPUID/ACPI/ECAM/APIC/SMP,
# real paging + kernel heap + DMA runs, NVMe/AHCI/virtio block, the Linux-style
# VFS file-object model (inode/file/ops), pipes, devfs, AF_UNIX sockets, the
# Ethernet/ARP/IPv4/UDP core, native 802.11 + Bluetooth HCI modules, and the
# grub / busybox-initramfs / native lowlboot boot platforms.
#
# (c) 2026 Anthony Matarazzo -- MIT License
import argparse, hashlib, json, os, re, shutil, subprocess, sys
from pathlib import Path

TOOL_VERSION = "0.9.0"
SCHEMA = "genlowl/v1"

class GenLowlError(Exception): pass

try:
    import yaml
except ImportError:
    yaml = None

CAPS = ["fs.read","fs.write","fs.exec","net.client","net.server","dev.io","fb.map",
        "input.read","proc.spawn","proc.manage","sys.admin","crypto.use","data.query",
        "ai.telemetry","ipc.send","ipc.recv","mem.map","drv.load","vm.exec"]
CAP_BIT = {c: 1 << i for i, c in enumerate(CAPS)}
LANES = {"lowl":0,"llvm":1,"msil":2,"jvm":3}
EXEC_MODES = {"aot":0,"vm":1,"hybrid":2}
BOOTS = ("long64","hosted","multiboot2","busybox","native")
DEV_CLASSES = ("serial","block","net","gpu","input","bus","nvme","ahci","wifi","bt","usb")
DEV_TRANSPORTS = ("none","pci","pcie","virtio","usb","uart")
DEV_BACKENDS = ("native","linux_adapter","windows_adapter")
SCHEDS = ("priority_rr","edf")
SIMDS = ("sse","avx","avx512")

def cap_const(c): return "CAP_" + c.upper().replace(".", "_")
def lowl_str(s): return '"' + str(s).replace("\\","\\\\").replace('"','\\"').replace("\n","\\n") + '"'
def to_int(v):
    if isinstance(v, bool): return int(v)
    if isinstance(v, int): return v
    return int(str(v), 0)
def mask_bits(m):
    b = 0
    for ch in str(m):
        if ch == "r": b |= 4
        elif ch == "w": b |= 2
        elif ch == "x": b |= 1
    return b
def deep_merge(base, over):
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict): out[k] = deep_merge(out[k], v)
        else: out[k] = v
    return out
def sha384_file(p):
    h = hashlib.sha384()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""): h.update(chunk)
    return h.hexdigest()

DEFAULTS = {
    "schema": SCHEMA, "name": "nebula", "version": "0.1.0", "profile": "minimal",
    "target": {"boot":"long64","memory_mb":64,"stack":16384,"simd":"sse","smp":1,
               "boot_timeout":3,"initramfs":False},
    "kernel": {"implementation":"lowl","scheduler":"priority_rr","tick_hz":1000,
               "max_procs":32,"max_drivers":16,"paging":True,"posix":True,
               "bringup":"full","preempt":True,"watchdog_ms":0,"heap_mb":8},
    "execution": {"mode":"aot","default_runtime":"lowl"},
    "display": {"server":"headless","fb":{"width":1920,"height":1080,"bpp":32}},
    "net": {"enabled":False},
    "security": {"secure_boot":False,"sandbox":{"default":"open"},
                 "dormancy":{"idle_seconds":0,"action":"freeze"},
                 "quotas":{"default":{"cpu_pct":50,"mem_mb":16}},
                 "directories":[{"path":"/","mask":"rwx","immutable":False,"quota_mb":0}]},
    "drivers": {"model":"native","devices":[],"bt":{"uart":"0x2F8"},
                "ahci":{"sectors":2097152}},
    "services": [], "sources": [], "factory": {},
}

class Config:
    def __init__(self, path=None, data=None, boot=None):
        if data is None:
            if yaml is None: raise GenLowlError("PyYAML required: pip install pyyaml")
            data = yaml.safe_load(Path(path).read_text()) or {}
        self.path = Path(path).resolve() if path else None
        self.d = deep_merge(DEFAULTS, data)
        if boot: self.d["target"]["boot"] = boot
        self.name = str(self.d["name"]); self.profile = str(self.d["profile"])
        self._fixups(); self._validate()
    def _fixups(self):
        d = self.d
        classes = {dv.get("class") for dv in d["drivers"]["devices"]}
        transports = {dv.get("transport","none") for dv in d["drivers"]["devices"]}
        if classes & {"nvme","ahci","usb"} or "pcie" in transports:
            d["kernel"]["paging"] = True   # ECAM/BAR mapping requires the walker
        if d["target"]["boot"] == "busybox": d["target"]["initramfs"] = True
    def _err(self, errs, msg): errs.append(msg)
    def _validate(self):
        d = self.d; errs = []
        if d["schema"] != SCHEMA: self._err(errs, f"schema must be {SCHEMA}")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", self.name): self._err(errs, "name must be a safe identifier")
        t, k, s = d["target"], d["kernel"], d["security"]
        if t["boot"] not in BOOTS: self._err(errs, f"target.boot must be one of {BOOTS}")
        if t["simd"] not in SIMDS: self._err(errs, f"target.simd must be one of {SIMDS}")
        if to_int(t["memory_mb"]) < 4: self._err(errs, "target.memory_mb >= 4")
        if to_int(t["smp"]) < 1: self._err(errs, "target.smp >= 1")
        if k["implementation"] not in LANES: self._err(errs, "kernel.implementation invalid")
        if k["scheduler"] not in SCHEDS: self._err(errs, f"kernel.scheduler must be one of {SCHEDS}")
        if to_int(k["tick_hz"]) < 1: self._err(errs, "kernel.tick_hz >= 1")
        if to_int(k["max_procs"]) < 1: self._err(errs, "kernel.max_procs >= 1")
        if to_int(k["heap_mb"]) < 1: self._err(errs, "kernel.heap_mb >= 1")
        if k["bringup"] not in ("minimal","full"): self._err(errs, "kernel.bringup must be minimal|full")
        if d["execution"]["mode"] not in EXEC_MODES: self._err(errs, "execution.mode invalid")
        if d["execution"]["default_runtime"] not in LANES: self._err(errs, "execution.default_runtime invalid")
        if s["dormancy"]["action"] not in ("freeze","throttle","revoke"): self._err(errs, "dormancy.action invalid")
        if s["sandbox"]["default"] not in ("open","confined"): self._err(errs, "sandbox.default invalid")
        if d["drivers"]["model"] not in ("native","hybrid","linux_adapter","windows_adapter"):
            self._err(errs, "drivers.model invalid")
        ids = set()
        for i, dv in enumerate(d["drivers"]["devices"]):
            if "id" not in dv or "class" not in dv: self._err(errs, f"devices[{i}] needs id+class"); continue
            ident = str(dv["id"])
            if not re.fullmatch(r"[A-Za-z0-9_.-]+", ident): self._err(errs, f"devices[{i}].id must be a safe identifier")
            if ident in ids: self._err(errs, f"devices[{i}].id duplicate: {ident}")
            ids.add(ident)
            if dv["class"] not in DEV_CLASSES: self._err(errs, f"devices[{i}].class unknown: {dv['class']}")
            be = dv.get("backend", "native" if d["drivers"]["model"] == "hybrid" else d["drivers"]["model"])
            if be not in DEV_BACKENDS: self._err(errs, f"devices[{i}].backend invalid")
            tr = dv.get("transport", "none")
            if tr not in DEV_TRANSPORTS: self._err(errs, f"devices[{i}].transport invalid")
            if tr == "virtio" and dv["class"] not in ("block","net","gpu","input"):
                self._err(errs, f"devices[{i}].transport virtio requires block/net/gpu/input class")
            if dv["class"] in ("nvme","ahci") and tr not in ("pci","pcie","none"):
                self._err(errs, f"devices[{i}] {dv['class']} requires pci/pcie transport")
        for i, sv in enumerate(d["services"]):
            if "name" not in sv: self._err(errs, f"services[{i}] needs name"); continue
            for c in sv.get("caps", []):
                if c not in CAP_BIT: self._err(errs, f"services[{i}] unknown cap: {c}")
            if sv.get("exec", d["execution"]["mode"]) not in EXEC_MODES: self._err(errs, f"services[{i}].exec invalid")
            if sv.get("runtime", d["execution"]["default_runtime"]) not in LANES: self._err(errs, f"services[{i}].runtime invalid")
        for i, dr in enumerate(s["directories"]):
            if "path" not in dr or not str(dr["path"]).startswith("/"): self._err(errs, f"directories[{i}].path must be absolute")
        if errs: raise GenLowlError("definition errors:\n  - " + "\n  - ".join(errs))
    def devices_resolved(self):
        d = self.d; out = []
        for i, dv in enumerate(d["drivers"]["devices"]):
            r = dict(dv)
            r["backend"] = dv.get("backend", "native" if d["drivers"]["model"] == "hybrid" else d["drivers"]["model"])
            r["transport"] = dv.get("transport", "none")
            if r["transport"] == "virtio": r["mmio"] = str(dv.get("mmio", hex(0xFE000000 + i * 0x200)))
            if r["class"] == "serial": r.setdefault("io", {}).setdefault("base", "0x3F8")
            out.append(r)
        return out
    def services_resolved(self):
        d = self.d; out = []
        for sv in d["services"]:
            r = dict(sv)
            r["exec"] = sv.get("exec", d["execution"]["mode"])
            r["runtime"] = sv.get("runtime", d["execution"]["default_runtime"])
            r["tier"] = to_int(sv.get("tier", 2))
            r["priority"] = to_int(sv.get("priority", 100))
            r["uid"] = to_int(sv.get("uid", 1000 + r["tier"]))
            r["caps"] = sv.get("caps", [])
            out.append(r)
        return out
    def net_on(self):
        d = self.d
        devs = self.devices_resolved(); svcs = self.services_resolved()
        classes = {dv["class"] for dv in devs}
        return bool(d["net"]["enabled"] or d["kernel"]["posix"]
                    or classes & {"net","wifi"}
                    or any(dv["transport"] == "virtio" and dv["class"] == "net" for dv in devs)
                    or any(c.startswith("net.") for sv in svcs for c in sv["caps"]))

# ---------------------------------------------------------------- templates
class TemplateLoader:
    EXTS = (".lowl.tmpl",".asm.tmpl",".c.tmpl",".ld.tmpl",".cfg.tmpl",".sh.tmpl",
            ".tmpl",".lowl",".asm",".c")
    def __init__(self, root=None, defdir=None):
        self.root = self._resolve(root, defdir)
    @staticmethod
    def _resolve(root, defdir):
        cands = []
        if root: cands.append(Path(root))
        env = os.environ.get("GEN_LOWL_TEMPLATES")
        if env: cands.append(Path(env))
        here = Path(__file__).resolve().parent
        cands.append(here / "templates")
        cands.append(Path.cwd() / "templates")
        if defdir: cands.append(Path(defdir) / "templates")
        for c in cands:
            if c.is_dir(): return c.resolve()
        return (here / "templates").resolve()
    def path(self, name):
        p = self.root / name
        if p.is_file(): return p
        for ext in self.EXTS:
            q = Path(str(p) + ext)
            if q.is_file(): return q
        raise GenLowlError(f"template not found: '{name}' under {self.root} "
                           f"(use --templates or $GEN_LOWL_TEMPLATES; no embedded fallback)")
    def read(self, name): return self.path(name).read_text()
    def render(self, name, tok):
        txt = self.read(name)
        for k, v in tok.items(): txt = txt.replace("@@" + k + "@@", str(v))
        left = sorted(set(re.findall(r"@@(\w+)@@", txt)))
        if left: raise GenLowlError(f"template '{name}': unresolved tokens {left}")
        return txt
    def list_all(self):
        if not self.root.is_dir(): return []
        return sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*")
                      if p.is_file() and p.suffix in (".tmpl",".lowl",".asm",".c",".ld",".cfg",".sh"))

# ---------------------------------------------------------------- emitter
# Appended to drivers/ahci module: plane wrapper (kept here so the template
# stays pure hardware code; constructors must run in kernel_main scope).
AHCI_DRIVER_CLASS = """
class AhciDriver extends DeviceDriver:
    private: port: u64
    public:
        fn new(port: u64) -> AhciDriver: this.port=port; return this
        override fn probe() -> u64:
            if ahci_ready==1: return DRV_OK
            return 1
        override fn start() -> u64: return DRV_OK
        override fn stop(): ahci_ready=0
        override fn read(buf: ptr<u8>, len: u64) -> i64:
            return block_stream_read(65,0,buf,len)
        override fn write(buf: ptr<u8>, len: u64) -> i64:
            return block_stream_write(65,0,buf,len)
        override fn control(cmd: u64, arg: u64) -> i64: return DRV_ENOSYS
"""
DRIVER_CONTROL_FN = """
fn driver_control(id: u64, cmd: u64, arg: u64) -> i64:
    for i in 0..driver_count:
        if driver_ids[i]==id: return driver_ptrs[i].control(cmd,arg)
    return DRV_ENODEV
"""
# Weak stubs: appended to the tables module for every gated-off layer so the
# always-emitted modules (vfs/block/net glue paths) keep a closed symbol set.
STUBS = {
 "nvme":  ["fn nvme_irq(): let mut x: u64=0",
           "fn nvme_xfer(o: u64, l: u64, b: u64, n: u64) -> i64: return -38"],
 "ahci":  ["fn ahci_irq(): let mut x: u64=0",
           "fn ahci_xfer(w: u64, l: u64, b: u64, n: u64, p: u64) -> i64: return -38"],
 "xhci":  ["fn xhci_irq(): let mut x: u64=0"],
 "virtio":["static virtio_net_ready: u64=0",
           "fn virtio_irq(p: u64): let mut x: u64=0",
           "fn virtio_net_poll(): let mut x: u64=0",
           "fn virtio_net_send(b: ptr<u8>, l: u64) -> i64: return -38",
           "fn virtio_blk_io(w: u64, l: u64, b: u64, n: u64) -> i64: return -38"],
 "wifi":  ["fn wifi_irq(): let mut x: u64=0",
           "fn wifi_rx_poll(): let mut x: u64=0",
           "fn wifi_data_xmit(b: ptr<u8>, l: u64) -> i64: return -38"],
 "bt":    ["fn bt_irq(): let mut x: u64=0",
           "fn bt_poll(): let mut x: u64=0"],
 "net":   ["fn net_rx_frame(b: ptr<u8>, l: u64, i: u64): let mut x: u64=0",
           "fn netif_register(k: u64, m: u64, d: u64) -> u64: return 0",
           "fn net_rx_poll(): let mut x: u64=0"],
 "paging":["static paging_enabled: u64=0", "static kernel_pml4: u64=0",
           "static PG_RW: u64=2", "static invlpg_va: u64=0", "static cr3_val: u64=0",
           "fn paging_map_page(r: u64, v: u64, p: u64, f: u64) -> u64: return 0",
           "fn paging_map_range(r: u64, v: u64, p: u64, l: u64, f: u64) -> u64: return 0",
           "fn paging_translate(r: u64, v: u64) -> u64: return 0",
           "fn vm_pf(v: u64) -> u64: return 0"],
 "pcie":  ["fn pcie_map(p: u64): let mut x: u64=0"],
}

class Emitter:
    def __init__(self, cfg, loader):
        self.cfg = cfg; self.d = cfg.d; self.loader = loader
        self.modules = []; self.glue = []; self.tokvals = {}
    def tok(self):
        d = self.d; t, k, s = d["target"], d["kernel"], d["security"]
        mem, hz = to_int(t["memory_mb"]), to_int(k["tick_hz"])
        idle = to_int(s["dormancy"]["idle_seconds"]); q = s["quotas"]["default"]
        wms = to_int(k.get("watchdog_ms", 0)); boot = t["boot"]
        avx = {"sse":"off","avx":"on","avx512":"avx512"}[t["simd"]]
        if boot in ("long64","native"):
            entry = (f"#[entry(mode=long64, layout=disk, stack={t['stack']}, "
                     f"identity_mb={mem}, sse=on, avx={avx}, on_return=halt)]")
        elif boot == "hosted": entry = "#[entry(mode=hosted)]"
        else: entry = "#[kernel]"
        fb = d["display"]["fb"]
        mb2 = boot in ("multiboot2","busybox")
        return {"CONSOLE_MODE":0 if boot=="hosted" else 1,
         "CONSOLE_SERIAL":0 if boot=="hosted" else 1,
         "MM_WORDS":mem*4, "MM_PAGES":mem*256,
         "MAX_PROCS":to_int(k["max_procs"]), "MAX_DRIVERS":to_int(k["max_drivers"]),
         "MAX_DIRS":max(8, len(s["directories"])+4),
         "DORMANCY_TICKS":idle*hz,
         "DORMANCY_ACTION":{"freeze":1,"throttle":2,"revoke":3}[s["dormancy"]["action"]],
         "CPU_QUOTA_TICKS":max(1, to_int(q["cpu_pct"])*hz//100),
         "MEM_QUOTA_PAGES":to_int(q["mem_mb"])*256,
         "WATCHDOG_TICKS":max(1, wms*hz//1000) if wms else 0,
         "SCHED_KIND":k["scheduler"],
         "WATCHDOG_TICK_CALL":"    watchdog_tick()" if wms else "",
         "ENTRY_ATTR":entry, "BOOT":boot,
         "NAME":self.cfg.name, "VERSION":d["version"], "PROFILE":self.cfg.profile,
         "TOOLVER":TOOL_VERSION, "IMPL":k["implementation"], "EXEC":d["execution"]["mode"],
         "DORMANCY_TEST_TICKS":(idle*hz+2) if idle else 2,
         "PIT_DIV":max(1, 1193182//hz), "TICK_HZ":hz,
         "KSTACK_SIZE":8192, "KSTACK_BYTES":to_int(k["max_procs"])*8192,
         "HEAP_MB":to_int(k.get("heap_mb", 8)),
         "FB_ADDR":"0xB8000" if boot!="hosted" else "0",
         "FB_W":to_int(fb["width"]), "FB_H":to_int(fb["height"]), "FB_BPP":to_int(fb["bpp"]),
         "NET_ENABLED":1 if d["net"]["enabled"] else 0,
         "SECBOOT":1 if s["secure_boot"] else 0,
         "SANDBOX_CONF":1 if s["sandbox"]["default"]=="confined" else 0,
         "SMP":to_int(t.get("smp",1)),
         "SYS_EXEC":EXEC_MODES[d["execution"]["mode"]],
         "BT_UART":str(d["drivers"].get("bt",{}).get("uart","0x2F8")),
         "AHCI_SECTORS":to_int(d["drivers"].get("ahci",{}).get("sectors",2097152)),
         "KERNEL_MAIN_ARGS":"(info: u64, magic: u64)" if mb2 else "()",
         "MB2_PARSE":"    mb2_parse(info,magic)" if mb2 else "",
         "BOOT_TIMEOUT":to_int(t.get("boot_timeout",3)),
         "GRUB_MODULES":" module2 /boot/initramfs.cpio" if (t.get("initramfs") or boot=="busybox") else "",
         "ARCH_INIT":"", "DISPLAY_INIT":"", "NET_POLL":"", "RUNTIME_INIT":"",
         "INIT_CALLS":"", "DRIVERS_INIT":"    // no devices", "MAIN_BODY":"    return 0"}
    def _main_body_template(self):
        return {"hosted":"main/hosted"}.get(self.d["target"]["boot"], "main/bare")
    def _sched_template(self):
        return {"priority_rr":"sched/priority_rr","edf":"sched/edf"}[self.d["kernel"]["scheduler"]]
    def emit_all(self):
        cfg, d, L = self.cfg, self.d, self.loader
        tok = self.tok(); hz = to_int(d["kernel"]["tick_hz"])
        svcs = cfg.services_resolved(); devs = cfg.devices_resolved()
        dirs = d["security"]["directories"]; boot = d["target"]["boot"]
        tok["CAP_CONSTS"] = "\n".join(f"static {cap_const(c)}: u64 = {CAP_BIT[c]}" for c in CAPS)
        sw = ["    switch cap:"]
        for c in CAPS: sw += [f"        case {CAP_BIT[c]}:", f"            return {lowl_str(c)}"]
        tok["CAP_NAME_SWITCH"] = "\n".join(sw)
        full = d["kernel"]["bringup"] == "full" and boot != "hosted"
        classes = {dv["class"] for dv in devs}
        transports = {dv["transport"] for dv in devs}
        adapters = any(dv["backend"] in ("linux_adapter","windows_adapter") for dv in devs)
        nvme_on, ahci_on, usb_on = "nvme" in classes, "ahci" in classes, "usb" in classes
        wifi_on, bt_on = "wifi" in classes, "bt" in classes
        virtio_devs = [dv for dv in devs if dv["transport"] == "virtio"]
        virtio_on = bool(virtio_devs)
        arch_full = full or nvme_on or ahci_on or usb_on or "pcie" in transports
        paging_on = bool(d["kernel"]["paging"])
        net_on = cfg.net_on()
        display_on = d["display"]["server"] != "headless"
        gpu_on = "gpu" in classes
        smp_count = to_int(d["target"].get("smp", 1))
        initramfs = bool(d["target"].get("initramfs")) or boot == "busybox"
        # ---- INIT_CALLS -------------------------------------------------
        init = ["    heap_init()", "    vfs_init()", "    devfs_init()"]
        if paging_on: init.append("    paging_init()")
        if display_on: init.append("    fb_init()")
        if arch_full: init += ["    cpuid_init()", "    acpi_init()"]
        if full and (devs or "pci" in transports): init.append("    pci_enumerate()")
        if arch_full: init.append("    pcie_init()")
        if full: init.append("    apic_init()")
        if full and smp_count > 1: init.append("    smp_boot_aps()")
        if nvme_on: init.append("    nvme_init()")
        if ahci_on: init.append("    ahci_init()")
        for dv in virtio_devs:
            fn = "virtio_net_init" if dv["class"] == "net" else "virtio_blk_init"
            init.append(f"    {fn}({dv['mmio']})")
        if usb_on: init.append("    xhci_init()")
        if net_on: init.append("    net_init()")
        if wifi_on: init.append("    wifi_init()")
        if bt_on: init.append("    bt_init()")
        if initramfs: init.append("    cpio_mount_mb2()")
        if gpu_on and display_on: init.append("    kms_init()")
        tok["INIT_CALLS"] = "\n".join(init)
        tok["ARCH_INIT"] = "    arch_init()" if full else ""
        tok["NET_POLL"] = ("        net_rx_poll()\n        bt_poll()"
                           if (net_on or bt_on) else "")
        # ---- DRIVERS_INIT -----------------------------------------------
        di = []
        for n, dv in enumerate(devs):
            be, cls, did = dv["backend"], dv["class"], n + 1
            if be == "native":
                ctor = {"serial": f"SerialDriver.new({dv.get('io',{}).get('base','0x3F8')})",
                        "nvme": "NvmeDriver.new(0)", "ahci": "AhciDriver.new(0)",
                        "wifi": "WifiDriver.new(0)", "bt": f"BtDriver.new({tok['BT_UART']})",
                        "usb": "XhciDriver.new()"}.get(cls, "StubDriver.new()")
                di.append(f"    let mut drv{n}={ctor}")
            else:
                klass = ("WifiDriver" if cls == "wifi" else
                         "LinuxAdapterDriver" if be == "linux_adapter" else "WindowsAdapterDriver")
                di += [f"    let mut shim{n}: array<u64,6>", "    for z in 0..6:",
                       f"        shim{n}[z]=0",
                       f"    let mut drv{n}={klass}.new(&shim{n}[0] as u64)"]
            di.append(f"    let mut reg{n}=register_driver({did},&drv{n})")
            if cls not in ("block","nvme","ahci"):
                di.append(f"    devfs_add({lowl_str(dv['id'])},{did})")
        tok["DRIVERS_INIT"] = "\n".join(di) if di else "    // no devices"
        # ---- policy / service / runtime tables ---------------------------
        tb = ["// generated tables: policy directories, services, runtime lanes", ""]
        tb.append("fn security_init():")
        if dirs:
            for dr in dirs:
                tb.append(f"    dir_add({lowl_str(dr['path'])},{mask_bits(dr.get('mask','rwx'))},"
                          f"{1 if dr.get('immutable') else 0},{to_int(dr.get('quota_mb',0))})")
        else: tb.append("    let mut x: u64=0")
        tb += ["", "fn services_init():"]
        if svcs:
            for i, sv in enumerate(svcs):
                caps = 0
                for c in sv["caps"]: caps |= CAP_BIT[c]
                tb.append(f"    let mut pid{i}=spawn({lowl_str(sv['name'])},{sv['uid']},"
                          f"{sv['priority']},{caps})")
                tb.append(f"    supervisor_register({lowl_str(sv['name'])},pid{i})")
                tb.append(f"    let p{i}=proc_find(pid{i})")
                tb.append(f"    p{i}.exec_mode={EXEC_MODES[sv['exec']]}")
                tb.append(f"    p{i}.runtime={LANES[sv['runtime']]}")
                if sv.get("deadline_ms"):
                    tb.append(f"    p{i}.deadline={max(1,to_int(sv['deadline_ms'])*hz//1000)}")
        else: tb.append("    let mut x: u64=0")
        tb += ["", "fn runtime_init():"]
        binds = [sv for sv in svcs if sv["exec"] != "aot" or sv["runtime"] != "lowl"]
        if binds:
            for i, sv in enumerate(binds):
                tb.append(f"    runtime_bind({lowl_str(sv['name'])},{EXEC_MODES[sv['exec']]},"
                          f"{LANES[sv['runtime']]},{i})")
        else: tb.append("    let mut x: u64=0")
        # ---- module list --------------------------------------------------
        core = [("runtime","core/runtime"), ("console","core/console"), ("irq","core/irq"),
                ("procdefs","sched/defs"), ("security","security/policy"),
                ("mm","mm/bitmap"), ("heap","mm/heap"), ("sched","sched/code"),
                ("drivers","drivers/plane"), ("vfs","fs/vfs"), ("ramfs","fs/ramfs"),
                ("devfs","fs/devfs"), ("pipe","fs/pipe"), ("unix","net/unix"),
                ("block","fs/block"), ("runtime_host","runtime/host")]
        self.modules = [(n, L.render(p, tok)) for n, p in core]
        self.modules.append(("sched_choice", L.render(self._sched_template(), tok)))
        emitted = {n for n, _ in self.modules}
        def add(name, path, cond):
            if cond:
                txt = L.render(path, tok)
                if name == "ahci": txt += AHCI_DRIVER_CLASS
                self.modules.append((name, txt)); emitted.add(name)
        add("paging", "mm/paging", paging_on)
        add("cpuid", "arch/cpuid", arch_full)
        add("acpi", "bus/acpi", arch_full)
        add("pcie", "bus/pcie", arch_full)
        add("apic", "arch/apic", arch_full)
        add("input", "input/input", full or "input" in classes)
        add("pci", "bus/pci", full and bool(devs))
        add("nvme", "drivers/nvme", nvme_on)
        add("ahci", "drivers/ahci", ahci_on)
        add("virtio", "bus/virtio", virtio_on)
        add("xhci", "drivers/xhci", usb_on)
        add("drvload", "drivers/drvblob", full and adapters)
        add("smp", "arch/smp", full)
        add("kms", "display/kms", gpu_on and display_on)
        add("net", "net/net", net_on)
        add("wifi", "net/wifi", wifi_on)
        add("bt", "net/bt", bt_on)
        add("mb2info", "boot/mb2info", True)
        add("cpio", "fs/cpio", initramfs)
        if d["kernel"]["posix"]: self.modules.append(("posix", L.render("personality/posix", tok)))
        elif full:
            self.modules.append(("syscall_stub",
                "fn posix_syscall(num: u64, a1: u64, a2: u64, a3: u64) -> i64:\n    return -38\n"))
        add("display", "display/fb", display_on)
        for n, p in [("secboot","security/secboot"), ("sandbox","security/sandbox"),
                     ("supervisor","service/supervisor")]:
            self.modules.append((n, L.render(p, tok)))
        if to_int(d["kernel"].get("watchdog_ms", 0)):
            self.modules.append(("watchdog", L.render("sched/watchdog", tok)))
        add("arch", "arch/entry", full)
        # weak stubs for gated-off layers + plane control helper
        for name, lines in STUBS.items():
            if name not in emitted: tb += ["", f"// weak stubs: {name} layer disabled"] + lines
        self.modules = [(n, t + DRIVER_CONTROL_FN if n == "drivers" and "fn driver_control" not in t else t)
                        for n, t in self.modules]
        self.modules.append(("tables", "\n".join(tb) + "\n" + tok["RUNTIME_INIT"] + "\n"))
        body = L.read(self._main_body_template())
        for kk, vv in tok.items(): body = body.replace("@@" + kk + "@@", str(vv))
        tok["MAIN_BODY"] = body.rstrip()
        self.modules.append(("main", L.render("main/kernel_main", tok)))
        # ---- glue selection ----------------------------------------------
        self.glue = []
        if boot == "hosted":
            if adapters: self.glue.append("glue/adapter")
        elif full:
            self.glue += ["glue/arch", "glue/cpu"]
            if adapters: self.glue.append("glue/adapter")
        self.tokvals = tok
        return self.modules

# ---------------------------------------------------------------- glue symbols
FUNC_SYMS = {"isr_dispatch", "posix_syscall", "schedule"}
def resolve_glue_symbols(txt, kasm, extra=()):
    active = "\n".join(line for line in txt.splitlines() if not line.lstrip().startswith(";"))
    labels = set(re.findall(r"^([A-Za-z_][\w]*):", kasm, re.M))
    mapping = {}; externs = []
    for sym in sorted(set(re.findall(r"@@(\w+)@@", active))):
        if sym in labels: mapping[sym] = sym
        elif sym in FUNC_SYMS and f"fn_{sym}" in labels: mapping[sym] = f"fn_{sym}"
        elif sym == "linux_fill": mapping[sym] = "lowl_linux_fill_shim"; continue
        else: raise GenLowlError(f"glue symbol '{sym}' not in kernel.asm")
        externs.append(mapping[sym])
    for s, l in mapping.items(): active = active.replace(f"@@{s}@@", l)
    lines = [l for l in active.splitlines() if not l.strip().startswith("extern ")]
    hdr = ["extern " + ", ".join(sorted(set(externs)))] if externs else []
    if extra: hdr.append("extern " + ", ".join(extra))
    return "\n".join(hdr + lines) + "\n"

# ---------------------------------------------------------------- build stages
def run_stage(name, cmd, work, dry=False):
    print(f"[stage:{name}] " + " ".join(str(c) for c in cmd))
    if not dry:
        subprocess.run([str(c) for c in cmd], cwd=str(work), check=True)

def write_sources(cfg, em, work, args):
    d = cfg.d; boot = d["target"]["boot"]; L = em.loader; tok = em.tokvals
    (work / "modules").mkdir(parents=True, exist_ok=True)
    (work / "glue").mkdir(parents=True, exist_ok=True)
    chunks = []
    for name, txt in em.modules:
        (work / "modules" / f"{name}.lowl").write_text(txt)
        chunks.append(f"// ===== module: {name} =====\n{txt.rstrip()}\n")
    (work / "kernel.lowl").write_text("\n".join(chunks))
    for g in em.glue:
        (work / "glue" / (Path(g).name + ".asm.tmpl")).write_text(L.read(g))
    if boot in ("multiboot2","busybox"):
        (work / "link.ld").write_text(L.render("link/link", tok))
        (work / "grub.cfg").write_text(L.render("boot/grub.cfg", tok))
        (work / "mb2_entry.asm").write_text(L.read("boot/multiboot2_entry"))
    if boot == "busybox" or d["target"].get("initramfs"):
        (work / "busybox-init.sh").write_text(L.render("boot/busybox/init.sh", tok))
    devs = cfg.devices_resolved()
    if any(dv["backend"] == "linux_adapter" for dv in devs):
        (work / "bridge_linux.c").write_text(L.render("bridge/linux", tok))
    if any(dv["backend"] == "windows_adapter" for dv in devs):
        (work / "bridge_windows.c").write_text(L.render("bridge/windows", tok))
    if not args.no_makefile:
        (work / "Makefile").write_text(makefile_text(cfg, args))

def _cpio_pad(b, align=4):
    r = len(b) % align
    return b + b"\0" * ((align - r) % align)

def make_initramfs(busybox, initsh, dest):
    # Minimal newc writer: dirs + /bin/busybox + /init (no external cpio needed).
    out = bytearray(); ino = 1
    def entry(name, mode, data=b"", nlink=1):
        nonlocal ino
        nm = name.encode() + b"\0"
        hdr = b"070701" + b"".join(f"{v:08X}".encode() for v in
              (ino, mode, 0, 0, nlink, 0, len(data), 0, 0, 0, 0, len(nm), 0))
        out.extend(_cpio_pad(hdr + nm)); out.extend(_cpio_pad(data)); ino += 1
    for dname in (".", "bin", "dev", "proc", "sys", "sbin", "newroot", "tmp"):
        entry(dname, 0o040755, nlink=2)
    entry("bin/busybox", 0o100755, Path(busybox).read_bytes())
    entry("init", 0o100755, Path(initsh).read_bytes())
    entry("TRAILER!!!", 0)
    Path(dest).write_bytes(bytes(out))
    return dest

def makefile_text(cfg, args):
    d = cfg.d; t = d["target"]; boot = t["boot"]
    mem = to_int(t["memory_mb"]); smp = to_int(t.get("smp", 1))
    busy = args.busybox or "$(BUSYBOX)"
    qemu = f"qemu-system-x86_64 -m {mem} -smp {smp} -serial stdio"
    if boot in ("multiboot2","busybox"):
        image = "bundle/kernel.elf"; run = f"{qemu} -kernel bundle/kernel.elf"
    elif boot == "native":
        image = "bundle/lowlboot.img"; run = f"{qemu} -drive file=bundle/lowlboot.img,format=raw"
    elif boot == "long64":
        image = "bundle/kernel.img"; run = f"{qemu} -drive file=bundle/kernel.img,format=raw"
    else:
        image = "bundle/kernel.hosted"; run = "./bundle/kernel.hosted"
    iso = ""
    if boot in ("multiboot2","busybox"):
        iso = ("\niso: image initramfs.cpio\n"
               "\tmkdir -p iso_root/boot/grub\n"
               "\tcp bundle/kernel.elf iso_root/boot/kernel.elf\n"
               "\tcp bundle/initramfs.cpio iso_root/boot/initramfs.cpio\n"
               "\tcp grub.cfg iso_root/boot/grub/grub.cfg\n"
               "\tgrub-mkrescue -o bundle/kernel.iso iso_root\n")
    initramfs = ("\ninitramfs.cpio:\n"
                 f"\tmkdir -p initramfs/bin initramfs/dev initramfs/proc initramfs/sys initramfs/sbin\n"
                 f"\tcp {busy} initramfs/bin/busybox\n"
                 "\tcp busybox-init.sh initramfs/init && chmod +x initramfs/init\n"
                 "\t(cd initramfs && find . | cpio -o -H newc) > bundle/initramfs.cpio\n")
    nvme = (f"\nrun-nvme: image\n\t{run} -drive file=disk.img,if=none,id=n0 "
            "-device nvme,drive=n0,serial=deadbeef\n")
    return (f"# generated by gen_lowl {TOOL_VERSION}\n"
            f"LOWLC ?= {args.lowlc}\nNASM ?= nasm\nLD ?= ld\nCC ?= cc\n"
            f"BUSYBOX ?= /bin/busybox\n\nall: image\n\nimage:\n"
            f"\t@echo 'run: python3 gen_lowl.py build <definition.yaml>'\n"
            f"{initramfs}{iso}\nrun: image\n\t{run}\n{nvme}\n"
            "clean:\n\trm -rf kernel.o *.bin iso_root initramfs bundle\n")

def resolve_sources(cfg, out, dry=False):
    srcs = cfg.d.get("sources", [])
    if not srcs: return []
    root = out / "sources"; root.mkdir(parents=True, exist_ok=True)
    got = []
    for s in srcs:
        name = s.get("name") or re.sub(r"\W+", "-", s["url"].rstrip("/").split("/")[-1])
        dest = root / name
        if dest.exists():
            run_stage(f"source-update:{name}", ["git", "-C", str(dest), "pull", "--ff-only"], root, dry)
        else:
            cmd = ["git", "clone", "--depth", "1"]
            if s.get("ref"): cmd += ["--branch", s["ref"]]
            cmd += [s["url"], str(dest)]
            run_stage(f"source:{name}", cmd, root, dry)
        got.append({"name": name, "url": s["url"], "path": str(dest)})
    return got

def write_bundle(cfg, em, out, artifacts, sources, dry=False):
    d = cfg.d; b = out / "bundle"; b.mkdir(parents=True, exist_ok=True)
    (b / "policy").mkdir(exist_ok=True); (b / "tables").mkdir(exist_ok=True); (b / "lanes").mkdir(exist_ok=True)
    s = d["security"]
    (b / "policy" / "policy.json").write_text(json.dumps(
        {"directories": s["directories"], "dormancy": s["dormancy"], "quotas": s["quotas"],
         "secure_boot": s["secure_boot"], "sandbox": s["sandbox"],
         "caps": {c: CAP_BIT[c] for c in CAPS}}, indent=2))
    (b / "tables" / "services.json").write_text(json.dumps(cfg.services_resolved(), indent=2))
    (b / "lanes" / "runtime.json").write_text(json.dumps(
        {"system_exec": d["execution"]["mode"], "default_runtime": d["execution"]["default_runtime"],
         "bindings": [{"svc": sv["name"], "exec": sv["exec"], "lane": sv["runtime"]}
                      for sv in cfg.services_resolved()]}, indent=2))
    arts = {}
    for a in artifacts:
        p = out / a
        if p.is_file(): arts[a] = {"sha384": sha384_file(p), "size": p.stat().st_size}
        elif dry: arts[a] = {"sha384": "dry-run", "size": 0}
    manifest = {"schema": "genlowl-bundle/v1", "tool": TOOL_VERSION,
                "name": cfg.name, "version": d["version"], "profile": cfg.profile,
                "boot": d["target"]["boot"], "implementation": d["kernel"]["implementation"],
                "execution": d["execution"]["mode"], "artifacts": arts,
                "devices": cfg.devices_resolved(), "sources": sources}
    (b / "manifest.json").write_text(json.dumps(manifest, indent=2))
    (b / "factory.json").write_text(json.dumps(
        {"kernel_bundle": str(b.resolve()), "manifest": str((b / "manifest.json").resolve()),
         "consumed_by": ["gen_desktop.image", "gen_container", "gen_webserver"],
         "factory": d.get("factory", {})}, indent=2))
    return manifest

def build(cfg, args):
    d = cfg.d; boot = d["target"]["boot"]; dry = args.dry_run
    out = Path(args.out).resolve(); work = Path(args.work).resolve() if args.work else out / "build"
    work.mkdir(parents=True, exist_ok=True); (out / "bundle").mkdir(parents=True, exist_ok=True)
    loader = TemplateLoader(args.templates, cfg.path.parent if cfg.path else None)
    em = Emitter(cfg, loader); em.emit_all()
    write_sources(cfg, em, work, args)
    print(f"[emit] {len(em.modules)} LOWL modules, glue: {em.glue or 'none'} -> {work}")
    if args.emit_only:
        write_bundle(cfg, em, out, [], [], dry=True); return
    full = d["kernel"]["bringup"] == "full" and boot != "hosted"
    fmt = {"long64":"flat","hosted":"elf","multiboot2":"kernel","busybox":"kernel","native":"flat"}[boot]
    run_stage("compile", [sys.executable, args.lowlc, "kernel.lowl", "-f", fmt, "-o", "kernel.asm"], work, dry)
    kasm_path = work / "kernel.asm"
    kasm = kasm_path.read_text() if kasm_path.is_file() else ""
    def glue_text():
        parts = []
        for g in em.glue:
            raw = loader.read(g)
            parts.append(resolve_glue_symbols(raw, kasm) if kasm else raw)
        return "\n".join(parts)
    artifacts = []
    if boot in ("long64","native"):
        src = "kernel.asm"
        if full:
            if kasm: (work / "kernel.flat.asm").write_text(kasm + "\n" + glue_text())
            src = "kernel.flat.asm"
        run_stage("assemble", ["nasm", "-f", "bin", src, "-o", "bundle/kernel.img"], work, dry)
        artifacts = ["bundle/kernel.img"]
        if boot == "native":
            img = out / "bundle" / "kernel.img"
            nsect = max(1, (img.stat().st_size + 511) // 512) if img.is_file() else 1
            btok = {"STAGE2_SECTORS": 8, "KERNEL_LBA": 9, "KERNEL_SECTORS": nsect}
            for st in ("lowlboot_stage1", "lowlboot_stage2"):
                (work / f"{st}.asm").write_text(loader.render(f"boot/{st}", btok))
                run_stage(f"boot:{st}", ["nasm", "-f", "bin", f"{st}.asm", "-o", f"{st}.bin"], work, dry)
            if not dry:
                with open(out / "bundle" / "lowlboot.img", "wb") as f:
                    for st in ("lowlboot_stage1", "lowlboot_stage2"):
                        f.write((work / f"{st}.bin").read_bytes())
                    f.write(img.read_bytes())
            artifacts.append("bundle/lowlboot.img")
    elif boot == "hosted":
        run_stage("assemble", ["nasm", "-f", "elf64", "kernel.asm", "-o", "kernel.o"], work, dry)
        objs = ["kernel.o"]
        if em.glue:
            if kasm: (work / "glue_hosted.asm").write_text(glue_text())
            run_stage("glue", ["nasm", "-f", "elf64", "glue_hosted.asm", "-o", "glue_hosted.o"], work, dry)
            objs.append("glue_hosted.o")
        if (work / "bridge_linux.c").is_file():
            run_stage("bridge", [args.cc, "-c", "bridge_linux.c", "-o", "bridge_linux.o"], work, dry)
            objs.append("bridge_linux.o")
        run_stage("link", [args.ld, "-o", "bundle/kernel.hosted"] + objs, work, dry)
        artifacts = ["bundle/kernel.hosted"]
    else:  # multiboot2 / busybox
        if kasm:
            (work / "kernel.multiboot2.asm").write_text(
                (work / "mb2_entry.asm").read_text() + "\n" + kasm + "\n" + glue_text())
        run_stage("assemble", ["nasm", "-f", "elf64", "kernel.multiboot2.asm", "-o", "kernel.o"], work, dry)
        run_stage("link", [args.ld, "-m", "elf_x86_64", "-nostdlib", "-z", "max-page-size=0x1000",
                           "-T", "link.ld", "-o", "bundle/kernel.elf", "kernel.o"], work, dry)
        artifacts = ["bundle/kernel.elf"]
        shutil.copy(work / "grub.cfg", out / "bundle" / "grub.cfg")
        if boot == "busybox" or d["target"].get("initramfs"):
            shutil.copy(work / "busybox-init.sh", out / "bundle" / "busybox-init.sh")
            if args.busybox and not dry:
                make_initramfs(args.busybox, work / "busybox-init.sh", out / "bundle" / "initramfs.cpio")
                print("[initramfs] bundle/initramfs.cpio written (newc)")
            artifacts.append("bundle/initramfs.cpio")
    sources = resolve_sources(cfg, out, dry)
    manifest = write_bundle(cfg, em, out, artifacts, sources, dry)
    print(f"[bundle] {out/'bundle'} artifacts={list(manifest['artifacts'])}")

# ---------------------------------------------------------------- profiles
PROFILES = {
 "minimal": {"profile":"minimal","target":{"boot":"long64","memory_mb":16},
             "kernel":{"posix":False,"bringup":"minimal","paging":False},
             "display":{"server":"headless"}},
 "desktop": {"profile":"desktop","target":{"boot":"multiboot2","memory_mb":256,"smp":2},
             "display":{"server":"ui","fb":{"width":1920,"height":1080,"bpp":32}},
             "kernel":{"posix":True,"bringup":"full","preempt":True},
             "drivers":{"devices":[{"id":"nvme0","class":"nvme","transport":"pcie"},
                                   {"id":"wlan0","class":"wifi"},
                                   {"id":"bt0","class":"bt","transport":"uart"}]},
             "net":{"enabled":True}},
 "server": {"profile":"server","target":{"boot":"multiboot2","memory_mb":512,"smp":4},
            "execution":{"mode":"hybrid","default_runtime":"llvm"},
            "drivers":{"devices":[{"id":"nvme0","class":"nvme","transport":"pcie"}]},
            "services":[{"name":"gencontainer","tier":2,
                         "caps":["fs.read","fs.write","data.query","net.server"],
                         "exec":"vm","runtime":"llvm"}]},
 "robot": {"profile":"robot","kernel":{"scheduler":"edf","watchdog_ms":500},
           "services":[{"name":"motion_ctrl","tier":1,"caps":["dev.io"],
                        "priority":250,"deadline_ms":5,"exec":"aot"}]},
 "industrial": {"profile":"industrial",
                "security":{"dormancy":{"idle_seconds":60,"action":"revoke"},
                            "directories":[{"path":"/system","mask":"rx","immutable":True},
                                           {"path":"/data","mask":"rw","quota_mb":16384}]}},
 "gaming": {"profile":"gaming","target":{"simd":"avx","memory_mb":1024},
            "kernel":{"tick_hz":2000},
            "drivers":{"devices":[{"id":"gpu0","class":"gpu","transport":"pcie"}]}},
 "llvm": {"profile":"llvm","target":{"boot":"hosted"},
          "kernel":{"implementation":"llvm"},"execution":{"mode":"vm","default_runtime":"llvm"}},
 "adapters": {"profile":"adapters","target":{"boot":"hosted"},"drivers":{"model":"hybrid",
              "devices":[{"id":"ser0","class":"serial","backend":"linux_adapter"},
                         {"id":"blk0","class":"block","backend":"linux_adapter"}]}},
 "cloud": {"profile":"cloud","target":{"boot":"busybox","memory_mb":256},
           "drivers":{"devices":[{"id":"vda","class":"block","transport":"virtio"},
                                 {"id":"eth0","class":"net","transport":"virtio"}]},
           "net":{"enabled":True}},
 "factory": {"profile":"factory","target":{"boot":"native","memory_mb":256,"smp":2},
             "drivers":{"devices":[{"id":"nvme0","class":"nvme","transport":"pcie"},
                                   {"id":"ahci0","class":"ahci","transport":"pcie"},
                                   {"id":"usb0","class":"usb","transport":"pcie"},
                                   {"id":"bt0","class":"bt","transport":"uart"}]},
             "factory":{"consumer":"gen_desktop","image_stage":True}},
}

def scaffold(profile, name):
    if profile not in PROFILES:
        raise GenLowlError(f"unknown profile '{profile}' (have: {', '.join(PROFILES)})")
    base = {"schema": SCHEMA, "name": name, "version": "0.1.0"}
    return deep_merge(base, PROFILES[profile])

def find_lowlc():
    env = os.environ.get("LOWLC")
    if env and Path(env).is_file(): return env
    here = Path(__file__).resolve().parent
    for c in (here.parent / "lowl" / "lowlc.py", here / "lowlc.py", Path.cwd() / "lowlc.py"):
        if c.is_file(): return str(c)
    return "lowlc.py"

def main(argv=None):
    ap = argparse.ArgumentParser(prog="gen_lowl.py",
        description=f"LOWL kernel factory {TOOL_VERSION} (schema {SCHEMA})")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("templates", help="list discovered templates")
    p.add_argument("--templates")
    p = sub.add_parser("new", help="scaffold a definition")
    p.add_argument("file"); p.add_argument("--profile", default="minimal")
    p.add_argument("--name"); p.add_argument("--force", action="store_true")
    p = sub.add_parser("build", help="emit + compile + bundle")
    p.add_argument("definition")
    p.add_argument("--templates"); p.add_argument("--boot", choices=BOOTS)
    p.add_argument("--out", default="out"); p.add_argument("--work")
    p.add_argument("--lowlc", default=find_lowlc())
    p.add_argument("--ld", default="ld"); p.add_argument("--cc", default="cc")
    p.add_argument("--busybox", help="static busybox binary for the initramfs")
    p.add_argument("--dry-run", action="store_true"); p.add_argument("--emit-only", action="store_true")
    p.add_argument("--no-makefile", action="store_true")
    args = ap.parse_args(argv)
    try:
        if args.cmd == "templates":
            L = TemplateLoader(args.templates)
            print(f"templates root: {L.root}")
            for t in L.list_all(): print("  " + t)
        elif args.cmd == "new":
            if yaml is None: raise GenLowlError("PyYAML required: pip install pyyaml")
            dest = Path(args.file)
            if dest.exists() and not args.force: raise GenLowlError(f"{dest} exists (use --force)")
            name = args.name or dest.stem
            dest.write_text(yaml.safe_dump(scaffold(args.profile, name), sort_keys=False))
            print(f"[new] {dest} (profile {args.profile})")
        else:
            cfg = Config(args.definition, boot=args.boot)
            build(cfg, args)
    except GenLowlError as e:
        print(f"gen_lowl: error: {e}", file=sys.stderr); return 2
    except subprocess.CalledProcessError as e:
        print(f"gen_lowl: stage failed: {e}", file=sys.stderr); return 1
    return 0

if __name__ == "__main__":
    sys.exit(main())
