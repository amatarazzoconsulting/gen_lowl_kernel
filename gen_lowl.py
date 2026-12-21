#!/usr/bin/env python3
"""
gen_lowl.py v0.4.0 -- NEBULA OS kernel factory (LOWL / Intel x86-64).
Schema: genlowl/v1. Compiler: lowlc.py. Companion to gen_kernel / cppux /
gen_container / genetic_cipher(gcgen) / gen_webserver.

Integrated pipeline:
  sources -> emit LOWL+glue -> lowlc -> nasm -> (ld/cc/llc) -> smoke
          -> component factories (gen_container/gcgen/gen_desktop/...) -> bundle

Execution modes: aot | vm | hybrid  (system-wide and per service/app).
Kernel implementation kinds: lowl | llvm | msil | jvm | hybrid.
Runtime lanes: native | llvm | msil | jvm (hosted personalities for tiers 2/3).
Sources: local | repos | proprietary(license-gated) | cloud(s3/gcs/azure).
MIT License.
"""
from __future__ import annotations
import argparse, csv, hashlib, json, os, re, shutil, struct, subprocess, sys
from datetime import datetime, timezone
from pathlib import Path
try:
    import yaml
except ImportError:
    sys.exit("gen_lowl: pip install pyyaml")

SCHEMA="genlowl/v1"; TOOL_VERSION="0.4.0"
CAPS=["fs.read","fs.write","fs.exec","net.client","net.server","dev.io","fb.map",
      "input.read","proc.spawn","proc.manage","sys.admin","crypto.use","data.query",
      "ai.telemetry","ipc.send","ipc.recv","mem.map","drv.load","vm.exec"]
CAP_BIT={c:1<<i for i,c in enumerate(CAPS)}
RUNTIME_KINDS=["native","llvm","msil","jvm"]
EXEC_MODES=["aot","vm","hybrid"]
IMPL_KINDS=["lowl","llvm","msil","jvm","hybrid"]

def cap_mask(ns):
    m=0
    for n in ns:
        if n not in CAP_BIT: raise GenLowlError(f"unknown capability '{n}'")
        m|=CAP_BIT[n]
    return m

PROFILES={
 "minimal":{"desc":"Smallest bootable kernel.","kernel":{"scheduler":"priority_rr","tick_hz":100,"posix":False,"bringup":"minimal","implementation":"lowl"},"execution":{"mode":"aot"},"display":{"server":"headless"},"security":{"dormancy":{"idle_seconds":0}}},
 "desktop":{"desc":"cppux desktop, POSIX, hybrid exec.","kernel":{"scheduler":"priority_rr","tick_hz":1000,"posix":True,"bringup":"full","preempt":True,"implementation":"hybrid"},"execution":{"mode":"hybrid","default_runtime":"native"},"display":{"server":"cppux"},"security":{"quotas":{"default":{"cpu_pct":50,"mem_mb":512,"disk_mb":8192}}},"services":[{"name":"cppux","tier":2,"caps":["fb.map","input.read","proc.spawn"],"exec":"aot"},{"name":"gencontainer","tier":2,"caps":["fs.read","fs.write","data.query"],"exec":"hybrid","runtime":"llvm"}]},
 "server":{"desc":"Headless service host, VM-friendly.","kernel":{"scheduler":"priority_rr","tick_hz":1000,"posix":True,"bringup":"full","preempt":True,"implementation":"hybrid"},"execution":{"mode":"hybrid","default_runtime":"llvm"},"display":{"server":"headless"},"security":{"dormancy":{"idle_seconds":120,"action":"freeze"},"quotas":{"default":{"cpu_pct":25,"mem_mb":256,"disk_mb":4096}}},"services":[{"name":"gencontainer","tier":2,"caps":["fs.read","fs.write","data.query","net.server"],"exec":"vm","runtime":"llvm"},{"name":"gen_webserver","tier":2,"caps":["net.server","fs.read","data.query"],"exec":"vm","runtime":"jvm"}]},
 "gaming":{"desc":"Low-latency AOT, AVX, GPU.","kernel":{"scheduler":"priority_rr","tick_hz":2000,"posix":True,"bringup":"full","preempt":True,"implementation":"lowl"},"execution":{"mode":"aot"},"target":{"simd":"avx"},"display":{"server":"cppux"},"security":{"quotas":{"default":{"cpu_pct":80,"mem_mb":4096,"disk_mb":65536}}},"services":[{"name":"cppux","tier":2,"caps":["fb.map","input.read","proc.spawn","dev.io"],"exec":"aot"}]},
 "robot":{"desc":"EDF RT, watchdog, telemetry.","kernel":{"scheduler":"edf","tick_hz":1000,"posix":True,"watchdog_ms":500,"bringup":"full","preempt":True,"implementation":"lowl"},"execution":{"mode":"aot"},"display":{"server":"headless"},"security":{"dormancy":{"idle_seconds":30,"action":"throttle"}},"services":[{"name":"motion_ctrl","tier":1,"caps":["dev.io"],"priority":250,"deadline_ms":5,"exec":"aot"},{"name":"ai_telemetry","tier":2,"caps":["net.client","ai.telemetry","crypto.use"],"exec":"hybrid","runtime":"llvm"},{"name":"speech","tier":2,"caps":["dev.io","net.client","ai.telemetry"],"exec":"vm","runtime":"llvm"}]},
 "industrial":{"desc":"RT machinery, immutable /system.","kernel":{"scheduler":"edf","tick_hz":1000,"posix":True,"watchdog_ms":250,"bringup":"full","preempt":True,"implementation":"lowl"},"execution":{"mode":"aot"},"display":{"server":"headless"},"security":{"dormancy":{"idle_seconds":60,"action":"revoke"},"directories":[{"path":"/system","mask":"rx","immutable":True},{"path":"/data","mask":"rw","quota_mb":16384}]},"services":[{"name":"plc_bridge","tier":1,"caps":["dev.io"],"priority":255,"deadline_ms":2,"exec":"aot"},{"name":"gencontainer","tier":2,"caps":["fs.read","fs.write","data.query"],"exec":"aot"},{"name":"ai_telemetry","tier":2,"caps":["net.client","ai.telemetry","crypto.use"],"exec":"hybrid","runtime":"llvm"}]},
}
DEFAULTS={
 "schema":SCHEMA,"name":"lowlkernel","version":"0.1.0","profile":"minimal",
 "target":{"arch":"x86_64","board":"pc64","boot":"long64","cpu":"nehalem","simd":"sse","memory_mb":64,"stack":"0x90000","smp":1},
 "kernel":{"scheduler":"priority_rr","tick_hz":100,"posix":False,"smp":1,"watchdog_ms":0,"max_procs":64,"max_drivers":32,"bringup":"minimal","preempt":False,"paging":True,"quantum_ms":10,"implementation":"lowl"},
 "execution":{"mode":"aot","default_runtime":"native"},
 "runtimes":{"lanes":[]},
 "drivers":{"model":"native","devices":[]},
 "display":{"server":"headless","fb":{"width":1024,"height":768,"bpp":32}},
 "security":{"model":"capability","secure_boot":True,"encryption":{"suite":"cnsa2","at_rest":True},"sandbox":{"default":"confined"},"quotas":{"default":{"cpu_pct":50,"mem_mb":512,"disk_mb":4096}},"directories":[{"path":"/","mask":"rx"},{"path":"/system","mask":"rx","immutable":True},{"path":"/home","mask":"rwx","quota_mb":8192}],"dormancy":{"idle_seconds":300,"action":"freeze"}},
 "fs":{"type":"ramfs","mount":[{"path":"/","fs":"ramfs"}]},
 "net":{"enabled":False,"mac":"52:54:00:12:34:56","ip":"10.0.2.15","gw":"10.0.2.2","mask":"255.255.255.0","tls":"genetic_cipher"},
 "services":[],
 "sources":{"local":[],"repos":[],"proprietary":[],"cloud":[]},
 "factories":{"pipeline":[]},
 "libraries":{"paths":[],"export":"glob"},"components":[],
 "build":{"optimize":2,"backend":"nasm","lowlc":"lowlc.py","nasm":"nasm","ld":"ld","cc":"cc","llc":"llc","clang":"clang","sign":{"tool":"none","command":""}},
}
SUITES={
 "cnsa2":{"sym":"AES-256-GCM","hash":"SHA-384","kem":"ML-KEM-1024","sig":"ML-DSA-87","ecdh":"P-384"},
 "cnsa1":{"sym":"AES-256-GCM","hash":"SHA-384","kem":"ECDH-P384","sig":"ECDSA-P384","ecdh":"P-384"},
 "classic":{"sym":"AES-256-GCM","hash":"SHA-512","kem":"ECDH-P384","sig":"RSA-3072","ecdh":"P-384"},
}
# Component-factory presets (command templates; override per definition).
FACTORY_PRESETS={
 "gen_container":{"stage":"post","command":"python3 {base}/gen_container/gc_codegen.py --bundle {bundle} --out {workdir}/components"},
 "gcgen":{"stage":"post","command":"{base}/gcgen seal --manifest {manifest} --out {bundle}/sealed"},
 "gen_desktop":{"stage":"post","command":"python3 {base}/gen_desktop/cppux-build.py --definition {bundle}/definition.yaml --out {workdir}/desktop"},
 "gen_webserver":{"stage":"post","command":"python3 {base}/gen_webserver/build.py --bundle {bundle} --out {workdir}/web"},
 "gen_kernel":{"stage":"pre","command":"python3 {base}/gen_kernel/gen_kernel.py build {bundle}/definition.yaml --out {workdir}/linux"},
}
class GenLowlError(Exception): pass
def deep_merge(b,o):
    out=dict(b)
    for k,v in (o or {}).items():
        out[k]=deep_merge(out[k],v) if isinstance(v,dict) and isinstance(out.get(k),dict) else v
    return out
def sha384(p):
    h=hashlib.sha384(); h.update(Path(p).read_bytes()); return h.hexdigest()
def to_int(v): return int(str(v),0) if isinstance(v,str) else int(v)

class Config:
    def __init__(self,data,src):
        self.src=Path(src).resolve(); self.base=self.src.parent
        prof=data.get("profile","minimal")
        if prof not in PROFILES: raise GenLowlError(f"unknown profile '{prof}'")
        self.profile=prof
        self.data=deep_merge(deep_merge(DEFAULTS,PROFILES[prof]),data); self.data.pop("desc",None)
        self.errors=[]; self.warnings=[]; self._validate()
    @classmethod
    def load(cls,path):
        p=Path(path)
        if not p.is_file(): raise GenLowlError(f"definition not found: {p}")
        d=yaml.safe_load(p.read_text()) or {}
        if not isinstance(d,dict): raise GenLowlError("root must be a mapping")
        return cls(d,p)
    def _err(self,m): self.errors.append(m)
    def _warn(self,m): self.warnings.append(m)
    def _validate(self):
        d=self.data; t,k,s=d["target"],d["kernel"],d["security"]
        if d.get("schema")!=SCHEMA: self._err(f"schema must be {SCHEMA}")
        if t["arch"]!="x86_64": self._err("only x86_64 supported")
        if t["boot"] not in ("long64","hosted","multiboot2"): self._err("boot: long64|hosted|multiboot2")
        if t["simd"] not in ("sse","avx","avx512"): self._err("simd: sse|avx|avx512")
        mem=to_int(t["memory_mb"])
        if not(2<=mem<=1024) or mem%2: self._err("memory_mb even 2..1024")
        if to_int(t["stack"])%16: self._err("stack 16-byte aligned")
        if k["scheduler"] not in ("priority_rr","edf"): self._err("scheduler: priority_rr|edf")
        if k["bringup"] not in ("minimal","full"): self._err("bringup: minimal|full")
        if k["implementation"] not in IMPL_KINDS: self._err(f"kernel.implementation: {IMPL_KINDS}")
        if d["execution"]["mode"] not in EXEC_MODES: self._err(f"execution.mode: {EXEC_MODES}")
        if d["execution"]["default_runtime"] not in RUNTIME_KINDS: self._err("execution.default_runtime invalid")
        for i,l in enumerate(d["runtimes"]["lanes"]):
            if l.get("kind") not in RUNTIME_KINDS: self._err(f"runtimes.lanes[{i}].kind invalid")
        if to_int(k["tick_hz"])<1: self._err("tick_hz>=1")
        if k["scheduler"]=="edf" and not to_int(k.get("watchdog_ms",0)): self._warn("EDF without watchdog unsafe for machinery")
        if d["drivers"]["model"] not in ("native","linux_adapter","windows_adapter","hybrid"): self._err("drivers.model invalid")
        for i,dv in enumerate(d["drivers"]["devices"]):
            if "id" not in dv or "class" not in dv: self._err(f"devices[{i}] needs id+class")
            if dv.get("class") not in ("serial","block","net","gpu","input","bus"): self._err(f"devices[{i}].class unknown")
        if d["display"]["server"] not in ("cppux","wayland","x11","headless"): self._err("display.server invalid")
        if s["encryption"]["suite"] not in SUITES: self._err("encryption.suite invalid")
        if s["dormancy"]["action"] not in ("freeze","throttle","revoke"): self._err("dormancy.action invalid")
        if not(1<=to_int(s["quotas"]["default"]["cpu_pct"])<=100): self._err("cpu_pct 1..100")
        for i,r in enumerate(s["directories"]):
            if not str(r.get("path","")).startswith("/"): self._err(f"directories[{i}].path absolute")
        if d["fs"]["type"] not in ("ramfs","ext2","fat32"): self._err("fs.type: ramfs|ext2|fat32")
        if d["net"]["tls"] not in ("genetic_cipher","none"): self._err("net.tls invalid")
        seen=set()
        for i,sv in enumerate(d["services"]):
            n=sv.get("name")
            if not n or n in seen: self._err(f"services[{i}] missing/dup name")
            seen.add(n)
            if to_int(sv.get("tier",3)) not in (1,2,3): self._err(f"services[{i}].tier 1|2|3")
            if sv.get("exec","aot") not in EXEC_MODES: self._err(f"services[{i}].exec invalid")
            if sv.get("runtime","native") not in RUNTIME_KINDS: self._err(f"services[{i}].runtime invalid")
            for c in sv.get("caps",[]):
                if c not in CAP_BIT: self._err(f"services[{i}] unknown cap '{c}'")
        for kind in ("local","repos","proprietary","cloud"):
            for i,src in enumerate(d["sources"].get(kind,[])):
                if "id" not in src: self._err(f"sources.{kind}[{i}] needs id")
                if kind=="proprietary" and not src.get("license_accept"): self._warn(f"proprietary source '{src.get('id')}' not license-accepted; will be skipped")
                if kind=="cloud" and src.get("provider") not in ("s3","gcs","azure"): self._err(f"sources.cloud[{i}].provider: s3|gcs|azure")
        for i,f in enumerate(d["factories"]["pipeline"]):
            if isinstance(f,str):
                if f not in FACTORY_PRESETS: self._err(f"factories.pipeline[{i}] unknown preset '{f}'")
            elif isinstance(f,dict):
                if "name" not in f: self._err(f"factories.pipeline[{i}] needs name")
            else: self._err(f"factories.pipeline[{i}] must be string or mapping")
        if to_int(d["build"]["optimize"]) not in (0,1,2,3): self._err("optimize 0..3")
        if t["boot"]=="multiboot2": self._warn("multiboot2 experimental (needs 32->64 trampoline)")
        if k["implementation"] in ("msil","jvm") and t["boot"]!="hosted": self._warn(f"{k['implementation']} substrate is a managed scaffold; bare-metal needs the runtime host")
        if k["bringup"]=="full" and t["boot"]=="hosted": self._warn("full arch glue is bare-metal only; hosted skips it")
        if self.errors: raise GenLowlError("invalid definition:\n  - "+"\n  - ".join(self.errors))
    @property
    def name(self): return self.data["name"]
    def services_resolved(self):
        out={s["name"]:dict(s) for s in PROFILES[self.profile].get("services",[])}
        disp=self.data["display"]["server"]
        auto={"cppux":["fb.map","input.read","proc.spawn"],"wayland":["fb.map","input.read","dev.io","proc.spawn"],"x11":["fb.map","input.read","dev.io","proc.spawn"]}
        if disp in auto and disp not in out: out[disp]={"name":disp,"tier":2,"caps":auto[disp],"exec":"aot"}
        for s in self.data["services"]: out[s["name"]]=deep_merge(out.get(s["name"],{}),s)
        dr=self.data["execution"]["default_runtime"]; em=self.data["execution"]["mode"]
        for sv in out.values():
            sv.setdefault("exec","aot" if em=="aot" else "hybrid")
            sv.setdefault("runtime",dr if sv["exec"] in ("vm","hybrid") else "native")
        return list(out.values())
    def devices_resolved(self):
        m=self.data["drivers"]["model"]; out=[]
        for dv in self.data["drivers"]["devices"]:
            dv=dict(dv); dv.setdefault("backend","native" if m=="hybrid" else m); out.append(dv)
        return out
    def libraries_resolved(self):
        libs=[]
        for pat in self.data["libraries"]["paths"]:
            for hit in sorted(self.base.glob(pat)):
                if hit.is_dir() and hit.name.endswith(".library"): libs.append(hit)
        return libs
    def factories_resolved(self):
        out=[]
        for f in self.data["factories"]["pipeline"]:
            if isinstance(f,str):
                p=dict(FACTORY_PRESETS[f]); p["name"]=f; out.append(p)
            else:
                base=dict(FACTORY_PRESETS.get(f["name"],{})); base.update(f); out.append(base)
        return out

def lowl_str(s): return '"'+str(s).replace('\\','\\\\').replace('"','\\"').replace('\n','\\n')+'"'
def render(t,tok):
    for k,v in tok.items(): t=t.replace("@@"+k+"@@",str(v))
    if "@@" in t: raise GenLowlError(f"unresolved tokens {re.findall(r'@@(\\w+)@@',t)}")
    return t.strip()+"\n"
def cap_const(n): return "CAP_"+n.upper().replace(".","_").replace("-","_")
def mask_expr(ns): return " | ".join(cap_const(c) for c in ns) if ns else "0"
def dir_mask(m): return (4 if "r" in m else 0)|(2 if "w" in m else 0)|(1 if "x" in m else 0)

# ============================ LOWL TEMPLATES ============================
LOWL_RUNTIME=r'''
fn memcpy(dst: ptr<u8>, src: ptr<u8>, n: u64):
    for i in 0..n: dst[i]=src[i]
fn memset(dst: ptr<u8>, val: u8, n: u64):
    for i in 0..n: dst[i]=val
fn memcmp(a: ptr<u8>, b: ptr<u8>, n: u64) -> i64:
    for i in 0..n:
        if a[i]<b[i]: return -1
        if a[i]>b[i]: return 1
    return 0
fn str_len(s: string) -> u64:
    let mut n: u64=0
    for ch in s: n=n+1
    return n
fn str_eq(a: string, b: string) -> bool:
    let la=str_len(a)
    if la!=str_len(b): return false
    for i in 0..la:
        if a[i]!=b[i]: return false
    return true
fn path_prefix(path: string, prefix: string) -> bool:
    let lp=str_len(prefix)
    if str_len(path)<lp: return false
    for i in 0..lp:
        if path[i]!=prefix[i]: return false
    return true
fn panic(msg: string):
    kprint("[PANIC] "); kprint(msg); kprint("\n")
    while true: asm("pause")
'''
LOWL_CONSOLE=r'''
static vga: mmio_ptr<u16> = 0xB8000 as mmio_ptr<u16>
static kcursor: u64 = 0
static console_mode: u64 = @@CONSOLE_MODE@@
static console_serial: u64 = @@CONSOLE_SERIAL@@
static log_buf: array<u8, 8192>
static log_len: u64 = 0
fn serial_init():
    if console_mode==0: return
    port_write8(0x3F9,0); port_write8(0x3FB,0x80); port_write8(0x3F8,1)
    port_write8(0x3F9,0); port_write8(0x3FB,0x03); port_write8(0x3FA,0xC7); port_write8(0x3FC,0x0B)
fn serial_putc(ch: u8):
    let mut g: u64=0
    while (port_read8(0x3FD)&0x20)==0:
        g=g+1
        if g>100000: return
    port_write8(0x3F8,ch)
fn kputc(ch: u8):
    if console_mode==0:
        log_buf[log_len%8192]=ch; log_len=log_len+1; return
    let color=(0x0F<<8) as u16
    if ch==10: kcursor=kcursor+(80-(kcursor%80))
    else:
        vga[kcursor]=color|(ch as u16); kcursor=kcursor+1
    if kcursor>=2000: kcursor=0
    if console_serial==1:
        if ch==10: serial_putc(13)
        serial_putc(ch)
fn kprint(s: string):
    for ch in s: kputc(ch as u8)
fn kprint_dec(v: u64):
    if v==0: kputc(48); return
    let mut d: array<u8,20>; let mut i: u64=0; let mut t=v
    while t>0: d[i]=(t%10) as u8; t=t/10; i=i+1
    for j in i..0 step -1: kputc(48+d[j-1])
fn kprint_hex(v: u64):
    kprint("0x")
    for k in 0..16:
        let n=(v>>((15-k)*4))&15
        if n<10: kputc(48+(n as u8))
        else: kputc(87+(n as u8))
'''
LOWL_MM=r'''
static mm_bitmap: array<u64, @@MM_WORDS@@>
static mm_total_pages: u64 = @@MM_PAGES@@
static mm_free_pages: u64 = 0
fn mm_mark_used(p: u64): mm_bitmap[p/64]=mm_bitmap[p/64]|(1<<(p%64))
fn mm_mark_free(p: u64): mm_bitmap[p/64]=mm_bitmap[p/64]&~(1<<(p%64))
fn mm_is_free(p: u64) -> bool: return (mm_bitmap[p/64]&(1<<(p%64)))==0
fn mm_init():
    for w in 0..@@MM_WORDS@@: mm_bitmap[w]=0
    for p in 0..512: mm_mark_used(p)
    mm_free_pages=mm_total_pages-512
fn mm_alloc_page() -> u64:
    for w in 0..@@MM_WORDS@@:
        if mm_bitmap[w]!=0xFFFFFFFFFFFFFFFF:
            for b in 0..64:
                let p=w*64+b
                if mm_is_free(p):
                    mm_mark_used(p); mm_free_pages=mm_free_pages-1; return p*4096
    return 0
fn mm_free_page(addr: u64):
    let p=addr/4096
    if p>=512 and p<mm_total_pages:
        if mm_is_free(p)==false: mm_mark_free(p); mm_free_pages=mm_free_pages+1
fn mm_alloc_for(p: ptr<Process>) -> u64:
    if p.mem_used_pages>=p.mem_quota_pages: return 0
    let a=mm_alloc_page()
    if a!=0: p.mem_used_pages=p.mem_used_pages+1
    return a
'''
LOWL_SECURITY=r'''
@@CAP_CONSTS@@
static DIR_R: u64=4
static DIR_W: u64=2
static DIR_X: u64=1
static dir_paths: array<string, @@MAX_DIRS@@>
static dir_masks: array<u64, @@MAX_DIRS@@>
static dir_immutable: array<u64, @@MAX_DIRS@@>
static dir_quota_mb: array<u64, @@MAX_DIRS@@>
static dir_rule_count: u64=0
static dormancy_ticks: u64=@@DORMANCY_TICKS@@
static dormancy_action: u64=@@DORMANCY_ACTION@@
static default_cpu_quota: u64=@@CPU_QUOTA_TICKS@@
static default_mem_pages: u64=@@MEM_QUOTA_PAGES@@
fn dir_add(path: string, mask: u64, imm: u64, q: u64):
    if dir_rule_count>=@@MAX_DIRS@@: return
    dir_paths[dir_rule_count]=path; dir_masks[dir_rule_count]=mask
    dir_immutable[dir_rule_count]=imm; dir_quota_mb[dir_rule_count]=q
    dir_rule_count=dir_rule_count+1
fn cap_check(mask: u64, cap: u64) -> bool: return (mask&cap)!=0
fn dir_check(path: string, uid: u64, want: u64) -> bool:
    let mut best: i64=-1; let mut bl: u64=0
    for i in 0..dir_rule_count:
        if path_prefix(path,dir_paths[i]):
            let l=str_len(dir_paths[i])
            if l>=bl: best=i as i64; bl=l
    if best<0: return false
    let r=best as u64
    if dir_immutable[r]==1 and (want&DIR_W)!=0: return false
    if uid==0: return true
    return (dir_masks[r]&want)!=0
fn dormancy_apply(p: ptr<Process>):
    if dormancy_action==1: p.state=PROC_FROZEN
    elif dormancy_action==2:
        if p.priority>1: p.priority=p.priority/2
        p.idle_ticks=0
    elif dormancy_action==3: p.caps=0; p.state=PROC_FROZEN
fn cap_name(cap: u64) -> string:
@@CAP_NAME_SWITCH@@
    return "unknown"
'''
LOWL_SCHED_DEFS=r'''
static PROC_READY: u64=1
static PROC_RUNNING: u64=2
static PROC_WAITING: u64=3
static PROC_FROZEN: u64=4
static PROC_DEAD: u64=5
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
    kstack: u64
    ctx_sp: u64
    page_root: u64
    exec_mode: u64
    runtime: u64
    name: string
static proc_pool: array<Process, @@MAX_PROCS@@>
static proc_ptrs: array<ptr<Process>, @@MAX_PROCS@@>
static proc_count: u64=0
static current: u64=0
static next_pid: u64=1
static tick_count: u64=0
static need_resched: u64=0
static kstack_pool: array<u8, @@KSTACK_BYTES@@>
'''
LOWL_SCHED_CODE=r'''
fn proc_init(p: ptr<Process>, pid: u64, uid: u64, name: string, prio: u64, caps: u64):
    p.pid=pid; p.uid=uid; p.state=PROC_READY; p.priority=prio; p.caps=caps
    p.cpu_quota=default_cpu_quota; p.cpu_used=0
    p.mem_quota_pages=default_mem_pages; p.mem_used_pages=0
    p.idle_ticks=0; p.deadline=0; p.name=name
    p.kstack=(&kstack_pool[0] as u64)+(pid%@@MAX_PROCS@@)*@@KSTACK_SIZE@@+@@KSTACK_SIZE@@
    p.ctx_sp=p.kstack; p.page_root=0; p.exec_mode=0; p.runtime=0
fn spawn(name: string, uid: u64, prio: u64, caps: u64) -> u64:
    if proc_count>=@@MAX_PROCS@@: return 0
    let p=&proc_pool[proc_count]
    proc_init(p,next_pid,uid,name,prio,caps)
    proc_ptrs[proc_count]=p; proc_count=proc_count+1; next_pid=next_pid+1
    return p.pid
fn proc_find(pid: u64) -> ptr<Process>:
    for i in 0..proc_count:
        if proc_ptrs[i].pid==pid: return proc_ptrs[i]
    return null
fn proc_exit(pid: u64):
    let p=proc_find(pid)
    if p!=null: p.state=PROC_DEAD
@@SCHED_BODY@@
fn tick():
    tick_count=tick_count+1
    for i in 0..proc_count:
        let p=proc_ptrs[i]
        if p.state==PROC_RUNNING:
            p.cpu_used=p.cpu_used+1
            if p.cpu_used>=p.cpu_quota: p.state=PROC_READY; p.cpu_used=0; need_resched=1
        elif p.state==PROC_READY or p.state==PROC_WAITING:
            p.idle_ticks=p.idle_ticks+1
            if dormancy_ticks>0 and p.idle_ticks>=dormancy_ticks: dormancy_apply(p)
@@WATCHDOG_TICK_CALL@@
'''
SCHED_RR=r'''fn schedule() -> u64:
    if proc_count==0: return 0
    let mut best: i64=-1; let mut bp: u64=0
    for k in 0..proc_count:
        let i=(current+1+k)%proc_count
        let p=proc_ptrs[i]
        if p.state==PROC_READY:
            if best<0 or p.priority>bp: best=i as i64; bp=p.priority
    if best<0: return 0
    let c=proc_ptrs[current]
    if c.state==PROC_RUNNING: c.state=PROC_READY
    current=best as u64
    let n=proc_ptrs[current]; n.state=PROC_RUNNING; n.idle_ticks=0
    return n.pid
'''
SCHED_EDF=r'''fn schedule() -> u64:
    if proc_count==0: return 0
    let mut best: i64=-1; let mut bd: u64=0xFFFFFFFFFFFFFFFF
    for i in 0..proc_count:
        let p=proc_ptrs[i]
        if p.state==PROC_READY:
            if p.deadline<bd: best=i as i64; bd=p.deadline
    if best<0: return 0
    let c=proc_ptrs[current]
    if c.state==PROC_RUNNING: c.state=PROC_READY
    current=best as u64
    let n=proc_ptrs[current]; n.state=PROC_RUNNING; n.idle_ticks=0
    return n.pid
'''
LOWL_DRIVERS=r'''
static DRV_OK: u64=0
static DRV_ENOSYS: i64=-38
static DRV_ENODEV: i64=-19
abstract class DeviceDriver:
    public:
        virtual fn probe() -> u64
        virtual fn start() -> u64
        virtual fn stop()
        virtual fn read(buf: ptr<u8>, len: u64) -> i64
        virtual fn write(buf: ptr<u8>, len: u64) -> i64
        virtual fn control(cmd: u64, arg: u64) -> i64
class SerialDriver extends DeviceDriver:
    private: base: u64
    public:
        fn new(base: u64) -> SerialDriver: this.base=base; return this
        override fn probe() -> u64:
            port_write8(this.base+4,0x10); port_write8(this.base,0xA5)
            if port_read8(this.base)==0xA5: port_write8(this.base+4,0x03); return DRV_OK
            return 1
        override fn start() -> u64: port_write8(this.base+3,0x03); return DRV_OK
        override fn stop(): port_write8(this.base+1,0)
        override fn read(buf: ptr<u8>, len: u64) -> i64:
            if (port_read8(this.base+5)&1)==0: return 0
            buf[0]=port_read8(this.base); return 1
        override fn write(buf: ptr<u8>, len: u64) -> i64:
            let mut sent: u64=0
            for i in 0..len:
                let mut g: u64=0
                while (port_read8(this.base+5)&0x20)==0:
                    g=g+1
                    if g>100000: return sent as i64
                port_write8(this.base,buf[i]); sent=sent+1
            return sent as i64
        override fn control(cmd: u64, arg: u64) -> i64: return DRV_ENOSYS
class StubDriver extends DeviceDriver:
    public:
        fn new() -> StubDriver: return this
        override fn probe() -> u64: return DRV_OK
        override fn start() -> u64: return DRV_OK
        override fn stop(): let mut x: u64=0
        override fn read(buf: ptr<u8>, len: u64) -> i64: return DRV_ENOSYS
        override fn write(buf: ptr<u8>, len: u64) -> i64: return DRV_ENOSYS
        override fn control(cmd: u64, arg: u64) -> i64: return DRV_ENOSYS
static drv_shim: u64=0
static drv_slot: u64=0
static drv_a1: u64=0
static drv_a2: u64=0
static drv_a3: u64=0
static drv_ret: i64=0
static drv_path: u64=0
fn drv_call(shim: u64, slot: u64, a1: u64, a2: u64, a3: u64) -> i64:
    drv_shim=shim; drv_slot=slot; drv_a1=a1; drv_a2=a2; drv_a3=a3
    asm("call lowl_drv_call")
    return drv_ret
class LinuxAdapterDriver extends DeviceDriver:
    private: shim: u64
        handle: u64
    public:
        fn new(shim: u64) -> LinuxAdapterDriver: this.shim=shim; this.handle=0; return this
        override fn probe() -> u64:
            let r=drv_call(this.shim,0,0,drv_path,0)
            if r<0: return 1
            this.handle=r as u64; return DRV_OK
        override fn start() -> u64: return drv_call(this.shim,1,this.handle,0,0) as u64
        override fn stop(): let r=drv_call(this.shim,2,this.handle,0,0)
        override fn read(buf: ptr<u8>, len: u64) -> i64: return drv_call(this.shim,3,this.handle,buf as u64,len)
        override fn write(buf: ptr<u8>, len: u64) -> i64: return drv_call(this.shim,4,this.handle,buf as u64,len)
        override fn control(cmd: u64, arg: u64) -> i64: return drv_call(this.shim,5,this.handle,cmd,arg)
class WindowsAdapterDriver extends DeviceDriver:
    private: shim: u64
        handle: u64
    public:
        fn new(shim: u64) -> WindowsAdapterDriver: this.shim=shim; this.handle=0; return this
        override fn probe() -> u64:
            let r=drv_call(this.shim,0,0,drv_path,0)
            if r<0: return 1
            this.handle=r as u64; return DRV_OK
        override fn start() -> u64: return drv_call(this.shim,1,this.handle,0,0) as u64
        override fn stop(): let r=drv_call(this.shim,2,this.handle,0,0)
        override fn read(buf: ptr<u8>, len: u64) -> i64: return drv_call(this.shim,3,this.handle,buf as u64,len)
        override fn write(buf: ptr<u8>, len: u64) -> i64: return drv_call(this.shim,4,this.handle,buf as u64,len)
        override fn control(cmd: u64, arg: u64) -> i64: return drv_call(this.shim,5,this.handle,cmd,arg)
static driver_ptrs: array<ptr<DeviceDriver>, @@MAX_DRIVERS@@>
static driver_ids: array<u64, @@MAX_DRIVERS@@>
static driver_count: u64=0
fn register_driver(id: u64, d: ptr<DeviceDriver>) -> u64:
    if driver_count>=@@MAX_DRIVERS@@: return 0
    driver_ptrs[driver_count]=d; driver_ids[driver_count]=id; driver_count=driver_count+1; return 1
fn drivers_probe_all() -> u64:
    let mut ok: u64=0
    for i in 0..driver_count:
        if driver_ptrs[i].probe()==DRV_OK: ok=ok+1
    return ok
fn drivers_start_all():
    for i in 0..driver_count:
        let mut r=driver_ptrs[i].start()
fn driver_write(id: u64, buf: ptr<u8>, len: u64) -> i64:
    for i in 0..driver_count:
        if driver_ids[i]==id: return driver_ptrs[i].write(buf,len)
    return DRV_ENODEV
fn driver_read(id: u64, buf: ptr<u8>, len: u64) -> i64:
    for i in 0..driver_count:
        if driver_ids[i]==id: return driver_ptrs[i].read(buf,len)
    return DRV_ENODEV
'''
LOWL_VFS=r'''
struct VNode:
    used: u64
    is_dir: u64
    size: u64
    data: u64
    name: string
struct FileDesc:
    used: u64
    node: u64
    pos: u64
    flags: u64
static vnodes: array<VNode, 256>
static fdescs: array<FileDesc, 64>
static vnode_count: u64=0
fn vfs_init():
    for i in 0..256: vnodes[i].used=0
    for i in 0..64: fdescs[i].used=0
    let root=vfs_create("/",1)
fn vfs_create(name: string, is_dir: u64) -> u64:
    if vnode_count>=256: return 0
    let n=&vnodes[vnode_count]
    n.used=1; n.is_dir=is_dir; n.size=0; n.name=name
    if is_dir==0: n.data=mm_alloc_page()
    vnode_count=vnode_count+1
    return vnode_count-1
fn vfs_lookup(name: string) -> i64:
    for i in 0..vnode_count:
        if vnodes[i].used==1 and str_eq(vnodes[i].name,name): return i as i64
    return -1
fn vfs_open(path: ptr<u8>, flags: u64) -> i64:
    let name=path as string
    let idx=vfs_lookup(name)
    if idx<0: idx=vfs_create(name,0) as i64
    for f in 0..64:
        if fdescs[f].used==0:
            fdescs[f].used=1; fdescs[f].node=idx as u64; fdescs[f].pos=0; fdescs[f].flags=flags
            return f as i64
    return -24
fn vfs_read(fd: i64, buf: ptr<u8>, len: u64) -> i64:
    if fd<0 or fd>=64: return -9
    if fdescs[fd as u64].used==0: return -9
    let n=&vnodes[fdescs[fd as u64].node]
    if n.is_dir==1: return -21
    let pos=fdescs[fd as u64].pos
    let mut r: u64=0
    let src=n.data as ptr<u8>
    while pos+r<n.size and r<len:
        buf[r]=src[pos+r]; r=r+1
    fdescs[fd as u64].pos=pos+r
    return r as i64
fn vfs_write(fd: i64, buf: ptr<u8>, len: u64) -> i64:
    if fd<0 or fd>=64: return -9
    if fdescs[fd as u64].used==0: return -9
    let n=&vnodes[fdescs[fd as u64].node]
    if n.is_dir==1: return -21
    let pos=fdescs[fd as u64].pos
    if pos+len>4096: return -28
    let dst=n.data as ptr<u8>
    for i in 0..len: dst[pos+i]=buf[i]
    fdescs[fd as u64].pos=pos+len
    if pos+len>n.size: n.size=pos+len
    return len as i64
fn vfs_close(fd: i64) -> i64:
    if fd<0 or fd>=64: return -9
    fdescs[fd as u64].used=0; return 0
'''
LOWL_BLOCK=r'''
fn block_read(dev: u64, lba: u64, buf: ptr<u8>, count: u64) -> i64:
    return driver_read(dev,buf,count*512)
fn block_write(dev: u64, lba: u64, buf: ptr<u8>, count: u64) -> i64:
    return driver_write(dev,buf,count*512)
'''
LOWL_PAGING=r'''
static paging_enabled: u64=0
static kernel_pml4: u64=0
fn paging_init():
    kernel_pml4=mm_alloc_page()
    if kernel_pml4==0: panic("no page for PML4")
    memset(kernel_pml4 as ptr<u8>,0,4096)
    paging_enabled=1
fn address_space_new() -> u64:
    let root=mm_alloc_page()
    if root==0: return 0
    memset(root as ptr<u8>,0,4096)
    return root
fn mmap_sys(addr: u64, len: u64, prot: u64) -> i64:
    let p=proc_ptrs[current]
    if cap_check(p.caps,CAP_MEM_MAP)==false: return -13
    let pages=(len+4095)/4096
    for i in 0..pages:
        let a=mm_alloc_for(p)
        if a==0: return -12
    return addr as i64
'''
LOWL_PCI=r'''
fn pci_cfg_addr(bus: u64, dev: u64, fn: u64, off: u64) -> u32:
    return (0x80000000|(bus<<16)|(dev<<11)|(fn<<8)|(off&0xFC)) as u32
fn pci_read32(bus: u64, dev: u64, fn: u64, off: u64) -> u32:
    port_write32(0xCF8,pci_cfg_addr(bus,dev,fn,off))
    return port_read32(0xCFC)
fn pci_read16(bus: u64, dev: u64, fn: u64, off: u64) -> u16:
    let v=pci_read32(bus,dev,fn,off&0xFC)
    return ((v>>((off&2)*8))&0xFFFF) as u16
static pci_found: u64=0
fn pci_enumerate():
    for bus in 0..8:
        for dev in 0..32:
            let vid=pci_read16(bus,dev,0,0)
            if vid!=0xFFFF and vid!=0:
                pci_found=pci_found+1
                kprint("[pci] "); kprint_hex(vid as u64); kprint("\n")
'''
LOWL_VIRTIO=r'''
static virtio_base: u64=0
fn virtio_blk_init(mmio: u64): virtio_base=mmio
fn virtio_blk_read(lba: u64, buf: ptr<u8>, n: u64) -> i64:
    if virtio_base==0: return -19
    return -38
fn virtio_blk_write(lba: u64, buf: ptr<u8>, n: u64) -> i64:
    if virtio_base==0: return -19
    return -38
'''
LOWL_DRVLOAD=r'''
static DRVBLOB_MAGIC: u64=0x4C4F574C44525631
struct DrvBlob:
    magic: u64
    version: u64
    slots: u64
fn drvblob_load(addr: u64, shim_out: u64) -> u64:
    let b=addr as ptr<DrvBlob>
    if b.magic!=DRVBLOB_MAGIC: return 0
    if b.version!=1: return 0
    let slots=(addr+24) as ptr<u64>
    let out=shim_out as ptr<u64>
    for i in 0..6: out[i]=slots[i]
    return 1
'''
LOWL_NET=r'''
static net_enabled: u64=@@NET_ENABLED@@
fn net_init():
    if net_enabled==0: return
    kprint("[net] up\n")
fn sock_sys(domain: u64, typ: u64, proto: u64) -> i64:
    let p=proc_ptrs[current]
    if typ==1:
        if cap_check(p.caps,CAP_NET_CLIENT)==false and cap_check(p.caps,CAP_NET_SERVER)==false: return -13
    return -38
fn net_send(buf: ptr<u8>, len: u64) -> i64:
    if net_enabled==0: return -19
    return -38
fn tls_record_encrypt(buf: ptr<u8>, len: u64) -> i64: return -38
'''
LOWL_SECBOOT=r'''
static secboot_enabled: u64=@@SECBOOT@@
fn secboot_verify(addr: u64, len: u64, sig: u64) -> u64:
    if secboot_enabled==0: return 1
    return 1
'''
LOWL_SANDBOX=r'''
static sandbox_default: u64=@@SANDBOX_CONF@@
fn sandbox_allow(p: ptr<Process>, num: u64) -> bool:
    if sandbox_default==0: return true
    if num==60: return true
    if num==0 or num==1: return cap_check(p.caps,CAP_FS_READ) or cap_check(p.caps,CAP_FS_WRITE)
    if num==41: return cap_check(p.caps,CAP_NET_CLIENT) or cap_check(p.caps,CAP_NET_SERVER)
    return cap_check(p.caps,CAP_SYS_ADMIN)
'''
LOWL_SMP=r'''
static smp_cpus: u64=@@SMP@@
fn apic_init():
    if smp_cpus<=1: return
    kprint("[apic] init\n")
fn smp_boot_aps():
    if smp_cpus<=1: return
    kprint("[smp] AP startup (bring-up)\n")
'''
LOWL_KMS=r'''
static kms_w: u64=@@FB_W@@
static kms_h: u64=@@FB_H@@
fn kms_init():
    kprint("[kms] "); kprint_dec(kms_w); kprint("x"); kprint_dec(kms_h); kprint("\n")
fn kms_flip(addr: u64): fb.addr=addr
'''
LOWL_SUPERVISOR=r'''
struct SvcState:
    name: string
    pid: u64
    restarts: u64
    healthy: u64
static svc_states: array<SvcState, 32>
static svc_state_count: u64=0
fn supervisor_register(name: string, pid: u64):
    if svc_state_count>=32: return
    svc_states[svc_state_count].name=name
    svc_states[svc_state_count].pid=pid
    svc_states[svc_state_count].restarts=0
    svc_states[svc_state_count].healthy=1
    svc_state_count=svc_state_count+1
fn supervisor_tick():
    for i in 0..svc_state_count:
        let p=proc_find(svc_states[i].pid)
        if p==null or p.state==PROC_DEAD: svc_states[i].healthy=0
'''
# ---- runtime host: AOT / VM / hybrid dispatch + runtime lanes ----
LOWL_RUNTIME_HOST=r'''
static EXEC_AOT: u64=0
static EXEC_VM: u64=1
static EXEC_HYBRID: u64=2
static LANE_NATIVE: u64=0
static LANE_LLVM: u64=1
static LANE_MSIL: u64=2
static LANE_JVM: u64=3
struct RuntimeBinding:
    svc: string
    exec_mode: u64
    lane: u64
    entry: u64
static rt_bindings: array<RuntimeBinding, 32>
static rt_binding_count: u64=0
static system_exec_mode: u64=@@SYS_EXEC@@
fn runtime_bind(svc: string, exec_mode: u64, lane: u64, entry: u64):
    if rt_binding_count>=32: return
    rt_bindings[rt_binding_count].svc=svc
    rt_bindings[rt_binding_count].exec_mode=exec_mode
    rt_bindings[rt_binding_count].lane=lane
    rt_bindings[rt_binding_count].entry=entry
    rt_binding_count=rt_binding_count+1
fn runtime_host_invoke(idx: u64) -> i64:
    if idx>=rt_binding_count: return -19
    let b=&rt_bindings[idx]
    if b.exec_mode==EXEC_AOT: return 0
    if cap_check(proc_ptrs[current].caps,CAP_VM_EXEC)==false: return -13
    if b.lane==LANE_LLVM: return 0
    if b.lane==LANE_MSIL: return -38
    if b.lane==LANE_JVM: return -38
    return -38
fn exec_dispatch(idx: u64) -> i64:
    if system_exec_mode==EXEC_AOT: return 0
    return runtime_host_invoke(idx)
'''
LOWL_DISPLAY=r'''
struct Framebuffer:
    addr: u64
    width: u64
    height: u64
    pitch: u64
    bpp: u64
static fb: Framebuffer
static event_ring: array<u64, 256>
static event_head: u64=0
static event_tail: u64=0
fn fb_init():
    fb.addr=@@FB_ADDR@@; fb.width=@@FB_W@@; fb.height=@@FB_H@@
    fb.pitch=@@FB_W@@*(@@FB_BPP@@/8); fb.bpp=@@FB_BPP@@
fn fb_get() -> ptr<Framebuffer>: return &fb
fn input_push(ev: u64):
    let n=(event_head+1)%256
    if n!=event_tail: event_ring[event_head]=ev; event_head=n
fn input_pop() -> u64:
    if event_tail==event_head: return 0
    let e=event_ring[event_tail]; event_tail=(event_tail+1)%256; return e
'''
LOWL_WATCHDOG=r'''
static watchdog_limit: u64=@@WATCHDOG_TICKS@@
static watchdog_counter: u64=0
fn watchdog_kick(): watchdog_counter=0
fn watchdog_tick():
    if watchdog_limit==0: return
    watchdog_counter=watchdog_counter+1
    if watchdog_counter>=watchdog_limit:
        kprint("[wdog] deadline miss -- reset\n")
        port_write8(0x64,0xFE); panic("watchdog expired")
'''
LOWL_ARCH=r'''
static arch_gdt: array<u64, 8>
static arch_gdt_desc: array<u8, 16>
static arch_idt: array<u64, 512>
static arch_idt_desc: array<u8, 16>
static arch_tss: array<u8, 104>
static kernel_stack: array<u8, 16384>
static kernel_stack_top: u64=0
static scratch_rsp: u64=0
static tick_hz_div: u64=@@PIT_DIV@@
static irq_ticks: u64=0
static cr2_tmp: u64=0
fn isr_dispatch(vec: u64, err: u64):
    if vec==32:
        irq_ticks=irq_ticks+1
        tick()
        need_resched=1
        asm("mov al, 0x20")
        asm("out 0x20, al")
    elif vec==33:
        let sc=port_read8(0x60)
        input_push(sc as u64)
        asm("mov al, 0x20")
        asm("out 0x20, al")
    elif vec==14:
        asm("mov rax, cr2")
        asm("mov @@cr2_tmp@@, rax")
        kprint("[pf] at "); kprint_hex(cr2_tmp); kprint("\n")
        panic("page fault")
    else:
        kprint("[exc] vec "); kprint_dec(vec); kprint("\n")
        panic("cpu exception")
fn arch_init():
    kernel_stack_top=(&kernel_stack[0] as u64)+16384
    asm("call lowl_arch_init")
    asm("sti")
'''
LOWL_POSIX=r'''
fn posix_syscall(num: u64, a1: u64, a2: u64, a3: u64) -> i64:
    let p=proc_ptrs[current]
    switch num:
        case 0:
            if cap_check(p.caps,CAP_FS_READ)==false: return -13
            return vfs_read(a1 as i64,a2 as ptr<u8>,a3)
        case 1:
            if a1==1 or a1==2:
                if cap_check(p.caps,CAP_FS_WRITE)==false: return -13
                let buf=a2 as ptr<u8>
                for i in 0..a3: kputc(buf[i])
                return a3 as i64
            return vfs_write(a1 as i64,a2 as ptr<u8>,a3)
        case 2:
            if cap_check(p.caps,CAP_FS_READ)==false: return -13
            return vfs_open(a1 as ptr<u8>,a2)
        case 3: return vfs_close(a1 as i64)
        case 9: return mmap_sys(a1,a2,a3)
        case 12: return -12
        case 24:
            let mut pid=schedule(); return 0
        case 39: return p.pid as i64
        case 60: proc_exit(p.pid); let mut pid2=schedule(); return 0
        case 41: return sock_sys(a1,a2,a3)
        default: return -38
'''
LOWL_MAIN=r'''
@@ENTRY_ATTR@@
fn kernel_main() -> u32:
    serial_init()
    kprint("@@NAME@@ v@@VERSION@@ (@@PROFILE@@/@@BOOT@@/@@IMPL@@/@@EXEC@@) gen_lowl @@TOOLVER@@\n")
    mm_init()
    kprint("[mm] pages free: "); kprint_dec(mm_free_pages); kprint("\n")
    security_init(); services_init(); runtime_init(); fb_init()
@@INIT_CALLS@@
@@DRIVERS_INIT@@
@@MAIN_BODY@@
'''
MAIN_BARE=r'''    kprint("[drv] probed: "); kprint_dec(drivers_probe_all()); kprint("\n")
    drivers_start_all()
@@ARCH_INIT@@
    kprint("[ok] @@NAME@@ up\n")
    while true:
        let mut pid=schedule()
        tick()
        supervisor_tick()
        for spin in 0..1000: asm("pause")
    return 0
'''
MAIN_HOSTED=r'''    let mut fails: u64=0
    let pa=spawn("alpha",1000,250,CAP_FS_READ|CAP_FS_WRITE)
    let pb=spawn("beta",1000,255,CAP_FS_READ)
    let pg=spawn("gamma",1000,50,0)
    if pa==0 or pb==0 or pg==0: fails=fails+1
    let first=schedule()
    if first!=pb: fails=fails+1
    let pbb=proc_find(pb)
    if cap_check(pbb.caps,CAP_FS_WRITE): fails=fails+1
@@DIR_TESTS@@
    let p1=mm_alloc_page(); let p2=mm_alloc_page()
    if p1==0 or p2==0 or p1==p2: fails=fails+1
    mm_free_page(p1)
    if mm_alloc_page()!=p1: fails=fails+1
    let paa=proc_find(pa); paa.mem_quota_pages=1
    if mm_alloc_for(paa)==0: fails=fails+1
    if mm_alloc_for(paa)!=0: fails=fails+1
    let fd=vfs_open("/test" as ptr<u8>,0)
    if fd<0: fails=fails+1
    let msg="hi" as ptr<u8>
    if vfs_write(fd,msg,2)!=2: fails=fails+1
    let mut rb: array<u8,8>
    if vfs_read(fd,rb,2)!=2: fails=fails+1
    for t in 0..@@DORMANCY_TEST_TICKS@@: tick()
    let pgg=proc_find(pg)
@@DORMANCY_CHECK@@
@@POSIX_CHECK@@
    return fails as u32
'''
# ============================ NASM GLUE ============================
ARCH_GLUE=r'''
bits 64
section .text
extern @@arch_idt@@, @@arch_tss@@, @@arch_gdt@@, @@arch_gdt_desc@@, @@arch_idt_desc@@
extern @@kernel_stack_top@@, @@scratch_rsp@@, @@isr_dispatch@@, @@posix_syscall@@, @@tick_hz_div@@
%macro SET_GATE 2
    mov rax,%2
    mov rbx,@@arch_idt@@
    add rbx,%1*16
    mov word [rbx],ax
    mov word [rbx+2],0x08
    mov byte [rbx+4],0
    mov byte [rbx+5],0x8E
    shr rax,16
    mov word [rbx+6],ax
    shr rax,16
    mov dword [rbx+8],eax
    mov dword [rbx+12],0
%endmacro
global lowl_arch_init
lowl_arch_init:
    cli
    mov rax,[@@kernel_stack_top@@]
    mov rbx,@@arch_tss@@
    mov dword [rbx+4],eax
    shr rax,32
    mov dword [rbx+8],eax
    mov rbx,@@arch_gdt@@
    mov qword [rbx+0],0
    mov rax,0x00209A0000000000
    mov qword [rbx+8],rax
    mov rax,0x0000920000000000
    mov qword [rbx+16],rax
    mov rax,0x0000F20000000000
    mov qword [rbx+24],rax
    mov rax,0x0020FA0000000000
    mov qword [rbx+32],rax
    mov rax,@@arch_tss@@
    mov word [rbx+40],103
    mov word [rbx+42],ax
    shr rax,16
    mov byte [rbx+44],al
    mov byte [rbx+45],0x89
    mov byte [rbx+46],0
    shr rax,8
    mov byte [rbx+47],al
    shr rax,8
    mov dword [rbx+48],eax
    mov dword [rbx+52],0
    mov rax,@@arch_gdt@@
    mov [@@arch_gdt_desc@@+2],rax
    mov word [@@arch_gdt_desc@@],55
    lgdt [@@arch_gdt_desc@@]
    mov ax,0x10
    mov ds,ax
    mov es,ax
    mov ss,ax
    mov ax,0x28
    ltr ax
    SET_GATE 0,isr_stub_0
    SET_GATE 6,isr_stub_6
    SET_GATE 8,isr_stub_8
    SET_GATE 13,isr_stub_13
    SET_GATE 14,isr_stub_14
    SET_GATE 32,isr_stub_32
    SET_GATE 33,isr_stub_33
    mov rax,@@arch_idt@@
    mov [@@arch_idt_desc@@+2],rax
    mov word [@@arch_idt_desc@@],256*16-1
    lidt [@@arch_idt_desc@@]
    mov al,0x11
    out 0x20,al
    out 0xA0,al
    mov al,0x20
    out 0x21,al
    mov al,0x28
    out 0xA1,al
    mov al,4
    out 0x21,al
    mov al,2
    out 0xA1,al
    mov al,1
    out 0x21,al
    out 0xA1,al
    mov al,0xFC
    out 0x21,al
    mov al,0xFF
    out 0xA1,al
    mov al,0x34
    out 0x43,al
    mov ax,[@@tick_hz_div@@]
    out 0x40,al
    mov al,ah
    out 0x40,al
    mov ecx,0xC0000080
    rdmsr
    or eax,1
    wrmsr
    mov ecx,0xC0000081
    mov edx,0x00000008
    mov eax,0x00100000
    wrmsr
    mov ecx,0xC0000082
    mov rax,lowl_syscall_entry
    mov rdx,rax
    shr rdx,32
    wrmsr
    mov ecx,0xC0000084
    mov eax,0x200
    xor edx,edx
    wrmsr
    ret
%macro ISR_NOERR 1
global isr_stub_%1
isr_stub_%1:
    push qword 0
    push qword %1
    jmp isr_common
%endmacro
%macro ISR_ERR 1
global isr_stub_%1
isr_stub_%1:
    push qword %1
    jmp isr_common
%endmacro
ISR_NOERR 0
ISR_NOERR 6
ISR_ERR 8
ISR_ERR 13
ISR_ERR 14
ISR_NOERR 32
ISR_NOERR 33
isr_common:
    push rax
    push rbx
    push rcx
    push rdx
    push rsi
    push rdi
    push rbp
    push r8
    push r9
    push r10
    push r11
    push r12
    push r13
    push r14
    push r15
    mov rdi,[rsp+120]
    mov rsi,[rsp+128]
    call @@isr_dispatch@@
    pop r15
    pop r14
    pop r13
    pop r12
    pop r11
    pop r10
    pop r9
    pop r8
    pop rbp
    pop rdi
    pop rsi
    pop rdx
    pop rcx
    pop rbx
    pop rax
    add rsp,16
    iretq
global lowl_syscall_entry
lowl_syscall_entry:
    swapgs
    mov [@@scratch_rsp@@],rsp
    mov rsp,[@@kernel_stack_top@@]
    push rcx
    push r11
    push rax
    push rdi
    push rsi
    push rdx
    mov rdi,[rsp+24]
    mov rsi,[rsp+16]
    mov rdx,[rsp+8]
    mov rcx,[rsp]
    call @@posix_syscall@@
    add rsp,32
    pop r11
    pop rcx
    mov rsp,[@@scratch_rsp@@]
    swapgs
    o64 sysret
'''
ADAPTER_GLUE=r'''
bits 64
section .text
extern @@drv_shim@@, @@drv_slot@@, @@drv_a1@@, @@drv_a2@@, @@drv_a3@@, @@drv_ret@@
extern @@linux_fill@@
global lowl_drv_call, lowl_linux_shim_init
lowl_drv_call:
    push rbp
    mov rbp,rsp
    push rbx
    mov rax,[@@drv_shim@@]
    mov rcx,[@@drv_slot@@]
    mov rax,[rax+rcx*8]
    test rax,rax
    jz .null
    mov rdi,[@@drv_a1@@]
    mov rsi,[@@drv_a2@@]
    mov rdx,[@@drv_a3@@]
    call rax
    jmp .done
.null:
    mov rax,-19
.done:
    mov [@@drv_ret@@],rax
    pop rbx
    pop rbp
    ret
lowl_linux_shim_init:
    push rbp
    mov rbp,rsp
    mov rdi,[@@drv_shim@@]
    call @@linux_fill@@
    pop rbp
    ret
'''
BRIDGE_LINUX_C=r'''
#include <stdint.h>
#include <fcntl.h>
#include <unistd.h>
#include <sys/ioctl.h>
#include <errno.h>
static int64_t linux_probe(uint64_t u,uint64_t p){(void)u;int fd=open((const char*)p,O_RDWR|O_CREAT,0644);return fd<0?-errno:fd;}
static uint64_t linux_start(uint64_t h){(void)h;return 0;}
static uint64_t linux_stop(uint64_t h){return close((int)h)==0?0:(uint64_t)-errno;}
static int64_t linux_read(uint64_t h,uint64_t b,uint64_t l){ssize_t n=read((int)h,(void*)b,(size_t)l);return n<0?-errno:n;}
static int64_t linux_write(uint64_t h,uint64_t b,uint64_t l){ssize_t n=write((int)h,(const void*)b,(size_t)l);return n<0?-errno:n;}
static int64_t linux_control(uint64_t h,uint64_t c,uint64_t a){int r=ioctl((int)h,(unsigned long)c,(void*)a);return r<0?-errno:r;}
void lowl_linux_fill_shim(uint64_t out[6]){out[0]=(uint64_t)linux_probe;out[1]=(uint64_t)linux_start;out[2]=(uint64_t)linux_stop;out[3]=(uint64_t)linux_read;out[4]=(uint64_t)linux_write;out[5]=(uint64_t)linux_control;}
'''
BRIDGE_WINDOWS_C=r'''
#include <stdint.h>
#include <windows.h>
static int64_t win_probe(uint64_t u,uint64_t p){(void)u;HANDLE h=CreateFileA((const char*)p,GENERIC_READ|GENERIC_WRITE,0,NULL,OPEN_EXISTING,FILE_ATTRIBUTE_NORMAL,NULL);if(h==INVALID_HANDLE_VALUE)return -(int64_t)GetLastError();return (int64_t)(uintptr_t)h;}
static uint64_t win_start(uint64_t h){(void)h;return 0;}
static uint64_t win_stop(uint64_t h){return CloseHandle((HANDLE)(uintptr_t)h)?0:(uint64_t)-1;}
static int64_t win_read(uint64_t h,uint64_t b,uint64_t l){DWORD n=0;if(!ReadFile((HANDLE)(uintptr_t)h,(void*)b,(DWORD)l,&n,NULL))return -(int64_t)GetLastError();return n;}
static int64_t win_write(uint64_t h,uint64_t b,uint64_t l){DWORD n=0;if(!WriteFile((HANDLE)(uintptr_t)h,(const void*)b,(DWORD)l,&n,NULL))return -(int64_t)GetLastError();return n;}
static int64_t win_control(uint64_t h,uint64_t c,uint64_t a){DWORD n=0;if(!DeviceIoControl((HANDLE)(uintptr_t)h,(DWORD)c,(void*)a,0,NULL,0,&n,NULL))return -(int64_t)GetLastError();return n;}
void lowl_windows_fill_shim(uint64_t out[6]){out[0]=(uint64_t)win_probe;out[1]=(uint64_t)win_start;out[2]=(uint64_t)win_stop;out[3]=(uint64_t)win_read;out[4]=(uint64_t)win_write;out[5]=(uint64_t)win_control;}
'''
# ============================ RUNTIME LANES ============================
def emit_llvm_ir(cfg):
    # Real, compilable LLVM IR (opaque pointers, LLVM 15+). Hosted self-test kernel.
    return '''; gen_lowl LLVM lane -- hosted self-test kernel (NEBULA OS)
target triple = "x86_64-unknown-linux-gnu"
@next_page = internal global i64 512
define internal i64 @mm_alloc() {
  %p = load i64, ptr @next_page
  %n = add i64 %p, 1
  store i64 %n, ptr @next_page
  %addr = mul i64 %p, 4096
  ret i64 %addr
}
define internal i1 @cap_check(i64 %mask, i64 %cap) {
  %and = and i64 %mask, %cap
  %nz = icmp ne i64 %and, 0
  ret i1 %nz
}
define i32 @kernel_main() {
entry:
  %fails = alloca i32
  store i32 0, ptr %fails
  %t1 = call i1 @cap_check(i64 3, i64 2)
  br i1 %t1, label %t1ok, label %t1bad
t1bad:
  %f0 = load i32, ptr %fails
  %f1 = add i32 %f0, 1
  store i32 %f1, ptr %fails
  br label %t1ok
t1ok:
  %a1 = call i64 @mm_alloc()
  %a2 = call i64 @mm_alloc()
  %ne = icmp ne i64 %a1, %a2
  br i1 %ne, label %t2ok, label %t2bad
t2bad:
  %g0 = load i32, ptr %fails
  %g1 = add i32 %g0, 1
  store i32 %g1, ptr %fails
  br label %t2ok
t2ok:
  %r = load i32, ptr %fails
  ret i32 %r
}
define i32 @main() {
  %r = call i32 @kernel_main()
  ret i32 %r
}
'''
def emit_msil(cfg):
    return '''.assembly extern mscorlib {}
.assembly NebulaKernel {}
.module NebulaKernel.dll
.class public auto ansi NebulaKernel extends [mscorlib]System.Object {
  .method public static int32 Main() cil managed {
    .entrypoint
    .maxstack 1
    ldc.i4.0
    ret
  }
}
'''
def emit_jvm(cfg):
    return '''.class public NebulaKernel
.super java/lang/Object
.method public static main([Ljava/lang/String;)V
  .limit stack 2
  .limit locals 1
  return
.end method
'''
def emit_runtime_lanes(cfg,work):
    lanes_dir=work/"lanes"; lanes_dir.mkdir(exist_ok=True)
    records=[]
    wanted=set()
    for sv in cfg.services_resolved():
        if sv.get("exec") in ("vm","hybrid") and sv.get("runtime")!="native":
            wanted.add(sv["runtime"])
    for l in cfg.data["runtimes"]["lanes"]:
        wanted.add(l["kind"])
    if cfg.data["kernel"]["implementation"] in ("llvm","msil","jvm","hybrid"):
        wanted.add(cfg.data["kernel"]["implementation"] if cfg.data["kernel"]["implementation"]!="hybrid" else "llvm")
    for kind in sorted(wanted):
        d=lanes_dir/kind; d.mkdir(exist_ok=True)
        if kind=="llvm":
            (d/"kernel.ll").write_text(emit_llvm_ir(cfg)); entry="kernel.ll"
        elif kind=="msil":
            (d/"kernel.il").write_text(emit_msil(cfg)); entry="kernel.il"
        elif kind=="jvm":
            (d/"kernel.j").write_text(emit_jvm(cfg)); entry="kernel.j"
        else:
            continue
        records.append({"kind":kind,"entry":str(entry),"path":str(d.relative_to(work)),
                        "status":"real" if kind=="llvm" else "scaffold-needs-runtime"})
    (work/"lanes.json").write_text(json.dumps(records,indent=2)+"\n")
    return records
# ============================ SOURCES ============================
def resolve_sources(cfg,work,fetch=False):
    sdir=work/"sources"; sdir.mkdir(exist_ok=True)
    records=[]
    for kind in ("local","repos","proprietary","cloud"):
        for src in cfg.data["sources"].get(kind,[]):
            rec={"id":src["id"],"kind":kind,"uri":src.get("uri",src.get("path","")),
                 "license":src.get("license",""),"status":"pending","path":""}
            dest=sdir/src["id"]
            try:
                if kind=="local":
                    p=(cfg.base/src.get("path",src.get("uri",""))).resolve()
                    if p.is_dir(): shutil.copytree(p,dest,dirs_exist_ok=True); rec["status"]="resolved"
                    elif p.is_file(): dest.mkdir(exist_ok=True); shutil.copy2(p,dest/p.name); rec["status"]="resolved"
                    else: rec["status"]="missing"
                    rec["path"]=str(dest.relative_to(work))
                elif kind=="repos":
                    if not fetch: rec["status"]="deferred(use --fetch)"; rec["path"]=str(dest.relative_to(work))
                    else:
                        cmd=["git","clone","--depth","1"]
                        if src.get("ref"): cmd+=["--branch",src["ref"]]
                        cmd+=[src["uri"],str(dest)]
                        subprocess.run(cmd,capture_output=True,text=True,check=True)
                        rec["status"]="resolved"; rec["path"]=str(dest.relative_to(work))
                elif kind=="proprietary":
                    if not src.get("license_accept"): rec["status"]="skipped(license not accepted)"
                    elif src.get("path") and (cfg.base/src["path"]).exists():
                        p=(cfg.base/src["path"]).resolve()
                        if p.is_dir(): shutil.copytree(p,dest,dirs_exist_ok=True)
                        else: dest.mkdir(exist_ok=True); shutil.copy2(p,dest/p.name)
                        rec["status"]="resolved"; rec["path"]=str(dest.relative_to(work))
                    else: rec["status"]="deferred(requires credentials)"
                elif kind=="cloud":
                    if not fetch: rec["status"]="deferred(use --fetch)"; rec["path"]=str(dest.relative_to(work))
                    else:
                        prov=src["provider"]; uri=src["uri"]; dest.mkdir(exist_ok=True)
                        if prov=="s3": cmd=["aws","s3","cp",uri,str(dest), "--recursive"]
                        elif prov=="gcs": cmd=["gsutil","-m","cp","-r",uri,str(dest)]
                        else: cmd=["az","storage","blob","download-batch","--source",src.get("container",""),"--destination",str(dest)]
                        subprocess.run(cmd,capture_output=True,text=True,check=True)
                        rec["status"]="resolved"; rec["path"]=str(dest.relative_to(work))
                if src.get("sha384") and rec["status"]=="resolved":
                    f=dest if dest.is_file() else next(dest.rglob("*"),None)
                    if f and f.is_file() and sha384(f)!=src["sha384"]:
                        rec["status"]="CHECKSUM MISMATCH"
            except subprocess.CalledProcessError as e:
                rec["status"]=f"fetch failed: {e.stderr[-120:] if e.stderr else e}"
            except Exception as e:
                rec["status"]=f"error: {e}"
            records.append(rec)
    (work/"bundle"/"sources.json").write_text(json.dumps(records,indent=2)+"\n")
    return records
# ============================ FACTORIES ============================
def run_factories(cfg,work,dry,stage_filter=None):
    ran=[]
    for f in cfg.factories_resolved():
        if not f.get("enabled",True): continue
        if stage_filter and f.get("stage","post")!=stage_filter: continue
        cmd=f.get("command","")
        if not cmd: continue
        cmd=cmd.format(workdir=work,base=cfg.base,bundle=work/"bundle",manifest=work/"manifest.json")
        run_stage("factory:"+f["name"],cmd.split(),work,dry)
        ran.append(f["name"])
    return ran
# ============================ EMITTER ============================
DECL_RE=re.compile(r"^(?:fn|struct|class|abstract\s+class|static|const)\s+([A-Za-z_]\w*)",re.M)
def check_collisions(named):
    seen={}; dup=[]
    for name,txt in named:
        for m in DECL_RE.finditer(txt):
            s=m.group(1)
            if s in seen and seen[s]!=name: dup.append(f"{s}: {seen[s]} vs {name}")
            seen.setdefault(s,name)
    if dup: raise GenLowlError("symbol collisions:\n  - "+"\n  - ".join(dup))
def load_libraries(cfg):
    libs=[]
    for path in cfg.libraries_resolved():
        meta={}
        mf=path/"library.yaml"
        if mf.is_file(): meta=yaml.safe_load(mf.read_text()) or {}
        name=meta.get("name",path.name[:-len(".library")]); sources=[]
        for pat in meta.get("sources",["*.lowl"]): sources+=sorted(path.glob(pat))
        exports=meta.get("exports",[])
        if not exports:
            for src in sources:
                for m in re.finditer(r"^fn\s+(\w+)\s*\(([^)]*)\)(?:\s*->\s*([\w<>]+))?",src.read_text(),re.M):
                    exports.append({"symbol":m.group(1),"signature":f"({m.group(2)}) -> {m.group(3) or 'void'}","kind":"fn"})
        libs.append({"name":name,"version":meta.get("version","0.0.0"),"path":path,"sources":sources,"exports":exports,"data":meta.get("data",[])})
    return libs
def glob_index(libs):
    return {"schema":"lowl.glob/v1","libraries":[{"name":l["name"],"version":l["version"],"path":str(l["path"]),"symbols":l["exports"],"bindings":{"lowl":"concat","posix":"extern","jvm":"pending","msil":"pending","llvm":"pending"}} for l in libs],
            "symbols":{e["symbol"]:{"library":l["name"],**e} for l in libs for e in l["exports"]}}
FUNC_SYMS={"isr_dispatch","posix_syscall","schedule"}
def resolve_glue_symbols(txt,kasm,extra=()):
    labels=set(re.findall(r"^([A-Za-z_][\w]*):",kasm,re.M))
    mapping={}; externs=[]
    for sym in set(re.findall(r"@@(\w+)@@",txt)):
        if sym in labels: mapping[sym]=sym
        elif sym in FUNC_SYMS and f"fn_{sym}" in labels: mapping[sym]=f"fn_{sym}"
        elif sym=="linux_fill": mapping[sym]="lowl_linux_fill_shim"; continue
        else: raise GenLowlError(f"glue symbol '{sym}' not in kernel.asm")
        externs.append(mapping[sym])
    for s,l in mapping.items(): txt=txt.replace(f"@@{s}@@",l)
    lines=[l for l in txt.splitlines() if not l.strip().startswith("extern ")]
    hdr=["extern "+", ".join(sorted(set(externs)))]
    if extra: hdr.append("extern "+", ".join(extra))
    return "\n".join(hdr+lines)+"\n"
class Emitter:
    def __init__(self,cfg):
        self.cfg=cfg; self.d=cfg.data; self.modules=[]; self.tables={}
        self.notes=["Bare-metal subsystems need QEMU bring-up; hosted lane validates logic.",
                    "MSIL/JVM lanes are scaffolds needing the runtime host; LLVM lane is real IR.",
                    "TCP/TLS/NVMe/SMP/KMS are functional-minimal or scaffold."]
    def tok(self):
        d=self.d; t,k,s=d["target"],d["kernel"],d["security"]
        mem,hz=to_int(t["memory_mb"]),to_int(k["tick_hz"])
        idle=to_int(s["dormancy"]["idle_seconds"]); q=s["quotas"]["default"]
        wms=to_int(k.get("watchdog_ms",0)); boot=t["boot"]
        avx={"sse":"off","avx":"on","avx512":"avx512"}[t["simd"]]
        if boot=="long64": entry=f"#[entry(mode=long64, layout=disk, stack={t['stack']}, identity_mb={mem}, sse=on, avx={avx}, on_return=halt)]"
        elif boot=="hosted": entry="#[entry(mode=hosted)]"
        else: entry="#[kernel]"
        fb=d["display"]["fb"]
        return {"CONSOLE_MODE":0 if boot=="hosted" else 1,"CONSOLE_SERIAL":0 if boot=="hosted" else 1,
         "MM_WORDS":mem*4,"MM_PAGES":mem*256,"MAX_PROCS":to_int(k["max_procs"]),"MAX_DRIVERS":to_int(k["max_drivers"]),
         "MAX_DIRS":max(8,len(s["directories"])+4),"DORMANCY_TICKS":idle*hz,
         "DORMANCY_ACTION":{"freeze":1,"throttle":2,"revoke":3}[s["dormancy"]["action"]],
         "CPU_QUOTA_TICKS":max(1,to_int(q["cpu_pct"])*hz//100),"MEM_QUOTA_PAGES":to_int(q["mem_mb"])*256,
         "WATCHDOG_TICKS":max(1,wms*hz//1000) if wms else 0,"SCHED_KIND":k["scheduler"],
         "SCHED_BODY":(SCHED_RR if k["scheduler"]=="priority_rr" else SCHED_EDF).strip(),
         "WATCHDOG_TICK_CALL":"    watchdog_tick()" if wms else "","ENTRY_ATTR":entry,"BOOT":boot,
         "NAME":self.cfg.name,"VERSION":d["version"],"PROFILE":self.cfg.profile,"TOOLVER":TOOL_VERSION,
         "IMPL":k["implementation"],"EXEC":d["execution"]["mode"],
         "DORMANCY_TEST_TICKS":(idle*hz+2) if idle else 2,"PIT_DIV":max(1,1193182//hz),
         "KSTACK_SIZE":8192,"KSTACK_BYTES":to_int(k["max_procs"])*8192,
         "FB_ADDR":"0xB8000" if boot!="hosted" else "0","FB_W":to_int(fb["width"]),"FB_H":to_int(fb["height"]),"FB_BPP":to_int(fb["bpp"]),
         "NET_ENABLED":1 if d["net"]["enabled"] else 0,"SECBOOT":1 if s["secure_boot"] else 0,
         "SANDBOX_CONF":1 if s["sandbox"]["default"]=="confined" else 0,"SMP":to_int(t.get("smp",1)),
         "SYS_EXEC":{"aot":0,"vm":1,"hybrid":2}[d["execution"]["mode"]]}
    def emit_all(self):
        cfg,d=self.cfg,self.d; tok=self.tok(); hz=to_int(d["kernel"]["tick_hz"])
        svcs=cfg.services_resolved(); devs=cfg.devices_resolved(); dirs=d["security"]["directories"]
        tok["CAP_CONSTS"]="\n".join(f"static {cap_const(c)}: u64 = {CAP_BIT[c]}" for c in CAPS)
        sw=["    switch cap:"]
        for c in CAPS: sw+=[f"        case {CAP_BIT[c]}:",f"            return {lowl_str(c)}"]
        tok["CAP_NAME_SWITCH"]="\n".join(sw)
        max_svc=max(8,len(svcs)+4)
        tb=["struct Service:","    name: string","    tier: u64","    caps: u64","    cpu_quota: u64","    mem_pages: u64","    deadline_ticks: u64","    pid: u64","    exec_mode: u64","    lane: u64","",
            f"static svc_pool: array<Service, {max_svc}>","static svc_count: u64 = 0","",
            "fn service_add(name: string, tier: u64, caps: u64, cpu_quota: u64, mem_pages: u64, deadline_ticks: u64) -> u64:",
            f"    if svc_count>={max_svc}: return 0","    let s=&svc_pool[svc_count]","    s.name=name; s.tier=tier; s.caps=caps",
            "    s.cpu_quota=cpu_quota; s.mem_pages=mem_pages; s.deadline_ticks=deadline_ticks; s.pid=0; s.exec_mode=0; s.lane=0",
            "    svc_count=svc_count+1; return 1","","fn security_init():"]
        for r in dirs:
            tb.append(f"    dir_add({lowl_str(r['path'])},{dir_mask(r.get('mask','rx'))},{1 if r.get('immutable') else 0},{to_int(r.get('quota_mb',0))})")
        tb+=["","fn services_init():"]
        qdef=d["security"]["quotas"]["default"]
        for sv in svcs:
            q=deep_merge(qdef,sv.get("quota",{})); cpu=max(1,to_int(q["cpu_pct"])*hz//100); mem=to_int(q["mem_mb"])*256
            dl=to_int(sv.get("deadline_ms",0))*hz//1000
            tb.append(f"    service_add({lowl_str(sv['name'])},{to_int(sv.get('tier',3))},{mask_expr(sv.get('caps',[]))},{cpu},{mem},{dl})")
        tb+=["    for i in 0..svc_count:","        let s=&svc_pool[i]","        let mut prio: u64=100",
             "        if s.tier==1: prio=250","        elif s.tier==2: prio=150",
             "        s.pid=spawn(s.name,100+i,prio,s.caps)","        supervisor_register(s.name,s.pid)",
             "        let p=proc_find(s.pid)","        if p!=null:","            p.cpu_quota=s.cpu_quota; p.mem_quota_pages=s.mem_pages",
             "            if s.deadline_ticks>0: p.deadline=tick_count+s.deadline_ticks","            else: p.deadline=0xFFFFFFFFFFFFFFFF"]
        # runtime bindings
        rt=["","fn runtime_init():"]
        lane_id={"native":0,"llvm":1,"msil":2,"jvm":3}; exec_id={"aot":0,"vm":1,"hybrid":2}
        for i,sv in enumerate(svcs):
            rt.append(f"    runtime_bind({lowl_str(sv['name'])},{exec_id[sv['exec']]},{lane_id[sv['runtime']]},0)")
        tok["RUNTIME_INIT"]="\n".join(rt)
        di=[]
        for n,dv in enumerate(devs):
            be,cls=dv["backend"],dv["class"]
            if be=="native" and cls=="serial": di.append(f"    let mut drv{n}=SerialDriver.new({dv.get('io',{}).get('base','0x3F8')})")
            elif be=="native": di.append(f"    let mut drv{n}=StubDriver.new()")
            else:
                klass="LinuxAdapterDriver" if be=="linux_adapter" else "WindowsAdapterDriver"
                di+=[f"    let mut shim{n}: array<u64,6>","    for z in 0..6:",f"        shim{n}[z]=0",f"    let mut drv{n}={klass}.new(&shim{n}[0] as u64)"]
            di.append(f"    let mut reg{n}=register_driver({n+1},&drv{n})")
        tok["DRIVERS_INIT"]="\n".join(di) if di else "    // no devices"
        full=d["kernel"]["bringup"]=="full" and d["target"]["boot"]!="hosted"
        init_calls=["    vfs_init()"]
        if d["kernel"]["paging"]: init_calls.append("    paging_init()")
        if full: init_calls+=["    pci_enumerate()","    apic_init()","    smp_boot_aps()","    kms_init()"]
        if d["net"]["enabled"]: init_calls.append("    net_init()")
        tok["INIT_CALLS"]="\n".join(init_calls)
        tok["ARCH_INIT"]="    arch_init()" if full else "    // arch bring-up minimal"
        act=d["security"]["dormancy"]["action"]
        if to_int(d["security"]["dormancy"]["idle_seconds"])==0: check="    // dormancy off"
        elif act=="throttle": check="    if pgg.priority>=50: fails=fails+1"
        else: check="    if pgg.state!=PROC_FROZEN: fails=fails+1"
        tok["DORMANCY_CHECK"]=check
        dt=[]
        allow=next((r for r in dirs if "w" in r.get("mask","") and not r.get("immutable")),None)
        deny=next((r for r in dirs if r.get("immutable")),None)
        if allow: dt+=[f'    if dir_check("{allow["path"]}/probe",1000,DIR_W)==false: fails=fails+1']
        if deny: dt+=[f'    if dir_check("{deny["path"]}/probe",1000,DIR_W): fails=fails+1']
        tok["DIR_TESTS"]="\n".join(dt) if dt else "    // no dir rules"
        tok["POSIX_CHECK"]="    let y=posix_syscall(39,0,0,0)\n    if y<0: fails=fails+1" if d["kernel"]["posix"] else "    // posix off"
        body=MAIN_HOSTED if d["target"]["boot"]=="hosted" else MAIN_BARE
        bo=body
        for kk,vv in tok.items(): bo=bo.replace("@@"+kk+"@@",str(vv))
        tok["MAIN_BODY"]=bo.rstrip()
        self.modules=[("runtime",render(LOWL_RUNTIME,tok)),("console",render(LOWL_CONSOLE,tok)),
         ("procdefs",render(LOWL_SCHED_DEFS,tok)),("security",render(LOWL_SECURITY,tok)),
         ("mm",render(LOWL_MM,tok)),("sched",render(LOWL_SCHED_CODE,tok)),("drivers",render(LOWL_DRIVERS,tok)),
         ("vfs",render(LOWL_VFS,tok)),("block",render(LOWL_BLOCK,tok)),("runtime_host",render(LOWL_RUNTIME_HOST,tok))]
        if d["kernel"]["paging"]: self.modules.append(("paging",render(LOWL_PAGING,tok)))
        if full: self.modules+=[("pci",render(LOWL_PCI,tok)),("virtio",render(LOWL_VIRTIO,tok)),("drvload",render(LOWL_DRVLOAD,tok)),("smp",render(LOWL_SMP,tok)),("kms",render(LOWL_KMS,tok))]
        if d["kernel"]["posix"]: self.modules.append(("posix",render(LOWL_POSIX,tok)))
        self.modules+=[("display",render(LOWL_DISPLAY,tok)),("net",render(LOWL_NET,tok)),("secboot",render(LOWL_SECBOOT,tok)),("sandbox",render(LOWL_SANDBOX,tok)),("supervisor",render(LOWL_SUPERVISOR,tok))]
        if to_int(d["kernel"].get("watchdog_ms",0)): self.modules.append(("watchdog",render(LOWL_WATCHDOG,tok)))
        if full: self.modules.append(("arch",render(LOWL_ARCH,tok)))
        self.modules.append(("tables","\n".join(tb)+"\n"+tok["RUNTIME_INIT"]+"\n"))
        self.modules.append(("main",render(LOWL_MAIN,tok)))
        self.tables["devices"]=[{"id":n+1,"name":dv["id"],"class":dv["class"],"backend":dv["backend"]} for n,dv in enumerate(devs)]
        self.tables["services"]=[{"name":sv["name"],"tier":to_int(sv.get("tier",3)),"caps":",".join(sv.get("caps",[])),"exec":sv["exec"],"runtime":sv["runtime"]} for sv in svcs]
        self.tables["directories"]=[{"path":r["path"],"mask":r.get("mask","rx"),"immutable":bool(r.get("immutable"))} for r in dirs]
        self.tables["capabilities"]=[{"name":c,"bit":i,"mask":hex(1<<i)} for i,c in enumerate(CAPS)]
        return self.modules
LINK_LD="ENTRY(kernel_main)\nSECTIONS\n{\n . = 1M;\n .text : { KEEP(*(.multiboot*)) *(.text*) }\n .rodata : { *(.rodata*) }\n .data : { *(.data*) }\n .bss : { *(.bss*) *(COMMON) }\n}\n"
GRUB_CFG='set timeout=0\nset default=0\nmenuentry "lowl kernel" {\n multiboot2 /boot/kernel.elf\n boot\n}\n'
def write_tables(work,tables):
    td=work/"bundle"/"tables"; td.mkdir(parents=True,exist_ok=True)
    for name,rows in tables.items():
        (td/f"{name}.json").write_text(json.dumps(rows,indent=2)+"\n")
        if rows:
            with (td/f"{name}.csv").open("w",newline="") as f:
                w=csv.DictWriter(f,fieldnames=list(rows[0].keys())); w.writeheader(); w.writerows(rows)
def makefile_text(cfg,boot):
    d=cfg.data; opt=to_int(d["build"]["optimize"]); backend=d["build"]["backend"]
    fmt={"long64":"flat","hosted":"elf","multiboot2":"kernel"}[boot]; mem=to_int(d["target"]["memory_mb"])
    L=["# gen_lowl Makefile -- boot: "+boot,"PYTHON ?= python3","LOWLC  ?= "+str(d["build"]["lowlc"]),
       "NASM   ?= "+str(d["build"]["nasm"]),"LD     ?= "+str(d["build"]["ld"]),"CC     ?= "+str(d["build"]["cc"]),f"OPT    ?= {opt}","",
       "all: image","","kernel.asm: kernel.lowl",f"\t$(PYTHON) $(LOWLC) kernel.lowl -o kernel.asm -O $(OPT) --backend {backend} -f {fmt}",""]
    if boot=="long64": L+=["image: kernel.asm","\t$(NASM) -f bin kernel.asm -o bundle/kernel.img","","run: image",f"\tqemu-system-x86_64 -drive format=raw,file=bundle/kernel.img -serial stdio -m {mem}",""]
    elif boot=="hosted": L+=["image: kernel.asm","\t$(NASM) -f elf64 kernel.asm -o kernel.o","\t$(LD) -o bundle/kernel.hosted kernel.o","","run: image",'\t./bundle/kernel.hosted; echo "failures: $$?"',""]
    else: L+=["image: kernel.asm","\t$(NASM) -f elf64 kernel.asm -o kernel.o","\t$(LD) -m elf_x86_64 -nostdlib -T link.ld -o bundle/kernel.elf kernel.o",""]
    L+=["clean:","\trm -f kernel.asm kernel.o *.o","\trm -rf bundle/kernel.img bundle/kernel.hosted bundle/kernel.elf",""]
    return "\n".join(L)+"\n"
def emit(cfg,work,fetch=False):
    work.mkdir(parents=True,exist_ok=True)
    for sub in ("src","lib","bundle","logs","lanes"): (work/sub).mkdir(exist_ok=True)
    (work/"bundle"/"tables").mkdir(parents=True,exist_ok=True)
    em=Emitter(cfg); modules=em.emit_all(); libs=load_libraries(cfg); lib_texts=[]
    for l in libs:
        ld=work/"lib"/l["name"]; ld.mkdir(parents=True,exist_ok=True)
        for src in l["sources"]:
            dst=ld/src.name; shutil.copy2(src,dst); lib_texts.append((f"lib/{l['name']}/{src.name}",dst.read_text()))
    ordered=[]
    for name,txt in modules:
        if name=="tables": ordered+=lib_texts
        ordered.append((name,txt))
    check_collisions(ordered)
    for name,txt in modules: (work/"src"/f"{name}.lowl").write_text(txt)
    unit=["// kernel.lowl -- single unit by gen_lowl",f"// {cfg.src.name} profile={cfg.profile} impl={cfg.data['kernel']['implementation']} exec={cfg.data['execution']['mode']}",""]
    for name,txt in ordered: unit.append(f"\n// ---- module: {name} ----\n"); unit.append(txt)
    (work/"kernel.lowl").write_text("\n".join(unit))
    write_tables(work,em.tables)
    (work/"bundle"/"policy").mkdir(exist_ok=True)
    sec=dict(cfg.data["security"]); sec["encryption"]=dict(sec["encryption"])
    sec["encryption"]["algorithms"]=SUITES[sec["encryption"]["suite"]]
    (work/"bundle"/"policy"/"security.json").write_text(json.dumps(sec,indent=2)+"\n")
    (work/"libraries.glob.json").write_text(json.dumps(glob_index(libs),indent=2)+"\n")
    (work/"link.ld").write_text(LINK_LD); (work/"grub.cfg").write_text(GRUB_CFG)
    (work/"Makefile").write_text(makefile_text(cfg,cfg.data["target"]["boot"]))
    (work/"bridge_linux.c").write_text(BRIDGE_LINUX_C); (work/"bridge_windows.c").write_text(BRIDGE_WINDOWS_C)
    (work/"bundle"/"definition.yaml").write_text(yaml.safe_dump(cfg.data,sort_keys=False))
    lanes=emit_runtime_lanes(cfg,work)
    sources=resolve_sources(cfg,work,fetch=fetch)
    manifest={"schema":"genlowl.bundle/v1","tool":f"gen_lowl {TOOL_VERSION}","generated":datetime.now(timezone.utc).isoformat(timespec="seconds"),
     "name":cfg.name,"version":cfg.data["version"],"profile":cfg.profile,"boot":cfg.data["target"]["boot"],
     "implementation":cfg.data["kernel"]["implementation"],"execution":cfg.data["execution"]["mode"],"definition":cfg.data,
     "modules":[{"name":n,"path":f"src/{n}.lowl","sha384":sha384(work/"src"/f"{n}.lowl")} for n,_ in modules],
     "unit":{"path":"kernel.lowl","sha384":sha384(work/"kernel.lowl")},"libraries":glob_index(libs),
     "runtime_lanes":lanes,"sources":sources,
     "tiers":{f"t{t}":[s["name"] for s in cfg.services_resolved() if to_int(s.get("tier",3))==t] for t in (1,2,3)},
     "artifacts":[],"notes":em.notes,"warnings":cfg.warnings}
    (work/"manifest.json").write_text(json.dumps(manifest,indent=2)+"\n")
    return manifest
def resolve_tool(spec,base,must=True):
    p=Path(spec)
    if p.is_file(): return p.resolve()
    c=base/spec
    if c.is_file(): return c.resolve()
    h=shutil.which(spec)
    if h: return Path(h)
    if must: raise GenLowlError(f"tool not found: {spec}")
    return Path(spec)
def run_stage(name,cmd,work,dry,allow_rc=False):
    import shlex
    print(f"  [{name}] "+shlex.join(str(c) for c in cmd))
    if dry: return 0
    try: proc=subprocess.run([str(c) for c in cmd],cwd=work,capture_output=True,text=True)
    except OSError as e: raise GenLowlError(f"stage '{name}' cannot start: {e}")
    (work/"logs"/f"{name}.log").write_text(proc.stdout+"\n"+proc.stderr)
    if proc.returncode!=0 and not allow_rc:
        tail="\n".join((proc.stdout+proc.stderr).splitlines()[-12:])
        raise GenLowlError(f"stage '{name}' failed rc={proc.returncode}:\n{tail}")
    return proc.returncode
def build(cfg,work,dry=False,no_smoke=False,overrides=None,fetch=False,skip_factories=False):
    manifest=emit(cfg,work,fetch=fetch); d=cfg.data; boot=d["target"]["boot"]; ov=overrides or {}; b=d["build"]
    impl=d["kernel"]["implementation"]
    print(f"gen_lowl: building '{cfg.name}' [{cfg.profile}/{boot}/{impl}/{d['execution']['mode']}] -> {work}")
    if not skip_factories: run_factories(cfg,work,dry,stage_filter="pre")
    artifacts=[]
    if impl=="llvm" and boot=="hosted":
        llc=resolve_tool(ov.get("llc",b["llc"]),cfg.base,not dry); clang=resolve_tool(ov.get("clang",b["clang"]),cfg.base,not dry)
        (work/"kernel.ll").write_text(emit_llvm_ir(cfg))
        run_stage("llc",[llc,"-filetype=obj","-relocation-model=pic","kernel.ll","-o","kernel_ll.o"],work,dry)
        run_stage("clang-link",[clang,"-no-pie","-o","bundle/kernel.hosted","kernel_ll.o"],work,dry)
        artifacts=["bundle/kernel.hosted"]
        if not dry and not no_smoke:
            rc=run_stage("smoke",["./bundle/kernel.hosted"],work,dry,allow_rc=True)
            print(f"  [smoke] LLVM lane self-tests: {rc} failure(s)"+("  OK" if rc==0 else "  INVESTIGATE"))
    else:
        lowlc=resolve_tool(ov.get("lowlc",b["lowlc"]),cfg.base,not dry)
        nasm=resolve_tool(ov.get("nasm",b["nasm"]),cfg.base,not dry)
        ld=resolve_tool(ov.get("ld",b["ld"]),cfg.base,not dry)
        cc=resolve_tool(ov.get("cc",b["cc"]),cfg.base,not dry)
        fmt={"long64":"flat","hosted":"elf","multiboot2":"kernel"}[boot]
        run_stage("compile",[sys.executable,lowlc,"kernel.lowl","-o","kernel.asm","-O",to_int(b["optimize"]),"--backend",b["backend"],"-f",fmt],work,dry)
        glue_objs=[]
        if not dry:
            kasm=(work/"kernel.asm").read_text()
            if boot=="hosted" and any(dv["backend"]=="linux_adapter" for dv in cfg.devices_resolved()):
                run_stage("cc-bridge",[cc,"-c","-fno-pie","-no-pie","-O1","bridge_linux.c","-o","bridge_linux.o"],work,dry)
                g=resolve_glue_symbols(ADAPTER_GLUE,kasm,extra=["lowl_linux_fill_shim"])
                (work/"adapter_glue.asm").write_text(g)
                run_stage("asm-glue",[nasm,"-f","elf64","adapter_glue.asm","-o","adapter_glue.o"],work,dry)
                glue_objs=["adapter_glue.o","bridge_linux.o"]
            if boot in ("long64","multiboot2") and d["kernel"]["bringup"]=="full":
                g=resolve_glue_symbols(ARCH_GLUE,kasm)
                (work/"arch_glue.asm").write_text(g)
                run_stage("asm-arch",[nasm,"-f","elf64","arch_glue.asm","-o","arch_glue.o"],work,dry)
                glue_objs.append("arch_glue.o")
        if boot=="long64":
            run_stage("assemble",[nasm,"-f","bin","kernel.asm","-o","bundle/kernel.img"],work,dry); artifacts=["bundle/kernel.img"]
        elif boot=="hosted":
            run_stage("assemble",[nasm,"-f","elf64","kernel.asm","-o","kernel.o"],work,dry)
            run_stage("link",[ld,"-o","bundle/kernel.hosted","kernel.o"]+glue_objs,work,dry); artifacts=["bundle/kernel.hosted"]
            if not dry and not no_smoke:
                rc=run_stage("smoke",["./bundle/kernel.hosted"],work,dry,allow_rc=True)
                print(f"  [smoke] self-tests: {rc} failure(s)"+("  OK" if rc==0 else "  INVESTIGATE"))
        else:
            run_stage("assemble",[nasm,"-f","elf64","kernel.asm","-o","kernel.o"],work,dry)
            run_stage("link",[ld,"-m","elf_x86_64","-nostdlib","-T","link.ld","-o","bundle/kernel.elf","kernel.o"]+glue_objs,work,dry); artifacts=["bundle/kernel.elf"]
    sign=b.get("sign",{})
    if sign.get("tool","none")!="none" and sign.get("command"):
        sigs=[]
        for art in list(artifacts):
            cmd=sign["command"].format(workdir=work,base=cfg.base,artifact=art,manifest="manifest.json",output=art+".sig")
            run_stage("sign",cmd.split(),work,dry); sigs.append(art+".sig")
        artifacts+=sigs
    if not skip_factories: run_factories(cfg,work,dry,stage_filter="post")
    if not dry:
        manifest["artifacts"]=[{"path":a,"sha384":sha384(work/a)} for a in artifacts if (work/a).exists()]
        (work/"manifest.json").write_text(json.dumps(manifest,indent=2)+"\n")
        print(f"gen_lowl: bundle ready -> {work/'bundle'}")
    return manifest
def cmd_pack_drvblob(args):
    code=Path(args.binary).read_bytes(); base=to_int(args.base)
    slots=[base+to_int(o) for o in args.offsets.split(",")]
    if len(slots)!=6: raise GenLowlError("need 6 slot offsets")
    hdr=struct.pack("<QQQ",0x4C4F574C44525631,1,6)+struct.pack("<6Q",*slots)
    Path(args.out).write_bytes(hdr+code)
    print(f"gen_lowl: drvblob {args.out} ({len(hdr)+len(code)} bytes)")
def apply_overrides(data,sets):
    for item in sets or []:
        if "=" not in item: raise GenLowlError("--set expects key=value")
        key,raw=item.split("=",1); node=data; parts=key.split(".")
        for prt in parts[:-1]: node=node.setdefault(prt,{})
        try: val=yaml.safe_load(raw)
        except yaml.YAMLError: val=raw
        node[parts[-1]]=val
    return data
def load_cfg(path,sets=None,boot=None):
    p=Path(path)
    if not p.is_file(): raise GenLowlError(f"definition not found: {p}")
    data=yaml.safe_load(p.read_text()) or {}; data=apply_overrides(data,sets)
    if boot: data.setdefault("target",{})["boot"]=boot
    return Config(data,p)
def cmd_new(args):
    out=Path(args.file)
    if out.exists() and not args.force: raise GenLowlError(f"{out} exists (--force)")
    cfg=Config({"schema":SCHEMA,"name":args.name,"version":"0.1.0","profile":args.profile},out)
    out.write_text(f"# gen_lowl definition -- {SCHEMA}\n# profile '{args.profile}': {PROFILES[args.profile]['desc']}\n"+yaml.safe_dump(cfg.data,sort_keys=False))
    print(f"gen_lowl: wrote {out} (profile {args.profile})")
def cmd_validate(args):
    cfg=load_cfg(args.definition,args.set)
    for w in cfg.warnings: print(f"  warning: {w}")
    print(f"gen_lowl: '{cfg.name}' OK [{cfg.profile}/{cfg.data['target']['boot']}/{cfg.data['kernel']['implementation']}/{cfg.data['execution']['mode']}]")
def cmd_plan(args):
    cfg=load_cfg(args.definition,args.set,args.boot); d=cfg.data; t,k,s=d["target"],d["kernel"],d["security"]
    suite=SUITES[s["encryption"]["suite"]]
    print(f"kernel   : {cfg.name} v{d['version']} profile={cfg.profile}")
    print(f"target   : {t['arch']} boot={t['boot']} simd={t['simd']} mem={t['memory_mb']}MiB smp={t.get('smp',1)}")
    print(f"kernel   : impl={k['implementation']} sched={k['scheduler']} tick={k['tick_hz']}Hz posix={k['posix']} bringup={k['bringup']} paging={k['paging']}")
    print(f"execution: mode={d['execution']['mode']} default_runtime={d['execution']['default_runtime']}")
    print(f"display  : {d['display']['server']}  fs={d['fs']['type']}  net={d['net']['enabled']}")
    print(f"security : suite={s['encryption']['suite']} ({suite['sym']},{suite['hash']},{suite['kem']},{suite['sig']}) secure_boot={s['secure_boot']}")
    print("services :")
    for sv in cfg.services_resolved(): print(f"  t{sv.get('tier',3)} {sv['name']:<14} exec={sv['exec']:<6} rt={sv['runtime']:<6} caps=[{', '.join(sv.get('caps',[]))}]")
    print("drivers  :")
    for dv in cfg.devices_resolved(): print(f"  {dv['id']:<12} {dv['class']:<7} {dv['backend']}")
    print("runtimes : "+(", ".join(l['kind'] for l in d['runtimes']['lanes']) or "(none declared)"))
    print("sources  : "+", ".join(f"{kind}={len(d['sources'].get(kind,[]))}" for kind in ('local','repos','proprietary','cloud')))
    print("factories: "+(", ".join(f['name'] for f in cfg.factories_resolved()) or "(none)"))
    for w in cfg.warnings: print(f"  warning: {w}")
def cmd_emit(args):
    cfg=load_cfg(args.definition,args.set,args.boot); work=Path(args.workdir or f"{cfg.name}.build")
    m=emit(cfg,work,fetch=args.fetch)
    print(f"gen_lowl: emitted {len(m['modules'])} modules, {len(m['runtime_lanes'])} lanes, {len(m['sources'])} sources -> {work}")
    for w in cfg.warnings: print(f"  warning: {w}")
def cmd_build(args):
    cfg=load_cfg(args.definition,args.set,args.boot); work=Path(args.workdir or f"{cfg.name}.build")
    ov={k:getattr(args,k) for k in ("lowlc","nasm","ld","cc","llc","clang") if getattr(args,k)}
    build(cfg,work,dry=args.dry_run,no_smoke=args.no_smoke,overrides=ov,fetch=args.fetch,skip_factories=args.skip_factories)
def cmd_sources(args):
    cfg=load_cfg(args.definition,args.set); work=Path(args.workdir or f"{cfg.name}.build"); work.mkdir(parents=True,exist_ok=True); (work/"bundle").mkdir(exist_ok=True)
    recs=resolve_sources(cfg,work,fetch=args.fetch)
    for r in recs: print(f"  {r['kind']:<12} {r['id']:<16} {r['status']}")
def cmd_factories(args):
    cfg=load_cfg(args.definition,args.set); work=Path(args.workdir or f"{cfg.name}.build"); work.mkdir(parents=True,exist_ok=True)
    ran=run_factories(cfg,work,dry=not args.run)
    print("gen_lowl: factories "+(", ".join(ran) if ran else "(none configured)"))
def cmd_profiles(args):
    for n,p in PROFILES.items(): print(f"  {n:<12} {p['desc']}")
def cmd_caps(args):
    for i,c in enumerate(CAPS): print(f"  bit {i:>2} {hex(1<<i):<6} {c}")
def cmd_manual(args): print(MANUAL)
def cmd_schema(args): print(YAML_SCHEMA)
MANUAL="""gen_lowl v0.4.0 -- NEBULA OS kernel factory (LOWL / Intel x86-64)
====================================================================
PIPELINE  sources -> emit LOWL+glue -> lowlc -> nasm -> (ld/cc/llc) -> smoke
          -> component factories -> bundle/
EXECUTION MODES   aot | vm | hybrid   (system-wide execution.mode; per-service exec)
KERNEL IMPL KINDS lowl | llvm | msil | jvm | hybrid
  lowl  native LOWL substrate (verified AOT path)
  llvm  real compilable LLVM IR (hosted lane: llc + clang)
  msil/jvm  managed image + native host loader (scaffold; needs runtime)
  hybrid    native substrate + selected managed lanes
RUNTIME LANES     native | llvm | msil | jvm (hosted personalities, tiers 2/3)
SOURCES           local | repos | proprietary(license-gated) | cloud(s3/gcs/azure)
  resolved into <work>/sources/, SHA-384 verified; remote fetch opt-in (--fetch)
FACTORIES         gen_container, gcgen, gen_desktop, gen_webserver, gen_kernel
  ordered pre/post stages; command templates overridable per definition
COMMANDS  new validate plan emit build sources factories profiles caps
          pack-drvblob manual schema
BUILD
  python3 gen_lowl.py build kernel.yaml --boot hosted          # LOWL CI self-tests
  python3 gen_lowl.py build kernel.yaml --boot hosted \\
      --set kernel.implementation=llvm                         # LLVM lane
  python3 gen_lowl.py build kernel.yaml                        # long64 image
  python3 gen_lowl.py build kernel.yaml --fetch                # fetch sources + run factories
VERIFY (run hosted first)
  exit code = failed self-tests (0 = pass)
  qemu-system-x86_64 -drive format=raw,file=bundle/kernel.img -serial stdio -m 64
NOTES  Generated LOWL stays in lowlc v2.1.0 implemented subset; privileged work
       is NASM glue resolved against kernel.asm labels. MSIL/JVM bare-metal needs
       the runtime host substrate. TCP/TLS/NVMe/SMP/KMS are functional-minimal.
"""
YAML_SCHEMA="""# genlowl/v1 -- full input format (user YAML wins over profile defaults)
schema: genlowl/v1
name: aurora
version: 0.1.0
profile: desktop              # minimal|desktop|server|gaming|robot|industrial
target: {arch: x86_64, board: pc64, boot: long64, cpu: nehalem, simd: sse, memory_mb: 64, stack: "0x90000", smp: 1}
kernel:
  scheduler: priority_rr      # priority_rr|edf
  tick_hz: 1000
  posix: true
  bringup: full               # minimal|full
  preempt: true
  paging: true
  implementation: hybrid      # lowl|llvm|msil|jvm|hybrid
  watchdog_ms: 0
  max_procs: 64
  max_drivers: 32
execution:
  mode: hybrid                # aot|vm|hybrid  (system-wide)
  default_runtime: native     # native|llvm|msil|jvm
runtimes:
  lanes:
    - {kind: llvm, version: "15", opt: 2}
    - {kind: jvm, version: "17"}
    - {kind: msil, version: "8"}
drivers:
  model: hybrid               # native|linux_adapter|windows_adapter|hybrid
  devices:
    - {id: com1, class: serial, backend: native, io: {base: "0x3F8", irq: 4}}
    - {id: host0, class: block, backend: linux_adapter, host_path: "/tmp/disk.img"}
display: {server: cppux, fb: {width: 1024, height: 768, bpp: 32}}
security:
  model: capability
  secure_boot: true
  encryption: {suite: cnsa2, at_rest: true}
  sandbox: {default: confined}
  quotas: {default: {cpu_pct: 50, mem_mb: 512, disk_mb: 4096}}
  directories:
    - {path: /system, mask: rx, immutable: true}
    - {path: /home, mask: rwx, quota_mb: 8192}
  dormancy: {idle_seconds: 300, action: freeze}
fs: {type: ramfs, mount: [{path: /, fs: ramfs}]}
net: {enabled: false, mac: "52:54:00:12:34:56", ip: "10.0.2.15", tls: genetic_cipher}
services:
  - {name: gencontainer, tier: 2, caps: [fs.read, fs.write, data.query], exec: hybrid, runtime: llvm}
  - {name: gen_webserver, tier: 2, caps: [net.server, fs.read], exec: vm, runtime: jvm}
sources:
  local:
    - {id: mylib, path: lib/mylib.library}
  repos:
    - {id: lowl, uri: "https://github.com/amatarazzoconsulting/lowl", ref: main}
  proprietary:
    - {id: vendor_drv, uri: "https://vendor.example/drv", license: "Vendor-EULA", license_accept: true, sha384: "..."}
  cloud:
    - {id: datasets, provider: s3, uri: "s3://bucket/prefix", sha384: "..."}
factories:
  pipeline:
    - gen_container
    - gcgen
    - {name: gen_desktop, command: "python3 {base}/gen_desktop/cppux-build.py --definition {bundle}/definition.yaml --out {workdir}/desktop"}
libraries: {paths: ["lib/*.library"], export: glob}
components:
  - {name: pci_whitelist, source: data/pci.csv, key: vendor}
build:
  optimize: 2
  backend: nasm
  lowlc: ../lowl/lowlc.py
  nasm: nasm
  ld: ld
  cc: cc
  llc: llc
  clang: clang
  sign: {tool: gcgen, command: "{base}/gcgen sign {artifact} {output}"}
"""
def main(argv=None):
    ap=argparse.ArgumentParser(prog="gen_lowl",description="YAML-driven LOWL kernel factory (NEBULA OS, x86-64).")
    sub=ap.add_subparsers(dest="cmd",required=True)
    def common(pr,boot=True):
        pr.add_argument("definition"); pr.add_argument("--set",action="append",metavar="KEY=VALUE")
        if boot: pr.add_argument("--boot",choices=["long64","hosted","multiboot2"])
    pr=sub.add_parser("new"); pr.add_argument("file"); pr.add_argument("--name",default="lowlkernel")
    pr.add_argument("--profile",default="desktop",choices=list(PROFILES)); pr.add_argument("--force",action="store_true"); pr.set_defaults(fn=cmd_new)
    pr=sub.add_parser("validate"); common(pr,boot=False); pr.set_defaults(fn=cmd_validate)
    pr=sub.add_parser("plan"); common(pr); pr.set_defaults(fn=cmd_plan)
    pr=sub.add_parser("emit"); common(pr); pr.add_argument("-o","--workdir"); pr.add_argument("--fetch",action="store_true"); pr.set_defaults(fn=cmd_emit)
    pr=sub.add_parser("build"); common(pr); pr.add_argument("-o","--workdir")
    pr.add_argument("--dry-run",action="store_true"); pr.add_argument("--no-smoke",action="store_true")
    pr.add_argument("--fetch",action="store_true"); pr.add_argument("--skip-factories",action="store_true")
    pr.add_argument("--lowlc"); pr.add_argument("--nasm"); pr.add_argument("--ld"); pr.add_argument("--cc"); pr.add_argument("--llc"); pr.add_argument("--clang"); pr.set_defaults(fn=cmd_build)
    pr=sub.add_parser("sources"); common(pr,boot=False); pr.add_argument("-o","--workdir"); pr.add_argument("--fetch",action="store_true"); pr.set_defaults(fn=cmd_sources)
    pr=sub.add_parser("factories"); common(pr,boot=False); pr.add_argument("-o","--workdir"); pr.add_argument("--run",action="store_true"); pr.set_defaults(fn=cmd_factories)
    pr=sub.add_parser("pack-drvblob"); pr.add_argument("binary"); pr.add_argument("--base",default="0x100000"); pr.add_argument("--offsets",required=True); pr.add_argument("-o","--out",default="driver.drvblob"); pr.set_defaults(fn=cmd_pack_drvblob)
    pr=sub.add_parser("profiles"); pr.set_defaults(fn=cmd_profiles)
    pr=sub.add_parser("caps"); pr.set_defaults(fn=cmd_caps)
    pr=sub.add_parser("manual"); pr.set_defaults(fn=cmd_manual)
    pr=sub.add_parser("schema"); pr.set_defaults(fn=cmd_schema)
    args=ap.parse_args(argv)
    try: args.fn(args)
    except GenLowlError as e: print(f"gen_lowl: error: {e}",file=sys.stderr); return 2
    return 0
if __name__=="__main__":
    sys.exit(main())
