#!/usr/bin/env python3
"""
gen_lowl.py v0.6.0 -- NEBULA OS kernel factory (LOWL / Intel x86-64).
Schema: genlowl/v1. Compiler: lowlc.py. Companion to gen_kernel / gen_desktop /
gen_container / genetic_cipher(gcgen) / gen_webserver.

v0.6.0 CHANGE: long64 and Multiboot2 boot/link contracts, configuration-driven
module selection, build matrix, and reproducible artifact/boot-test reports.
Templates remain external and are loaded by TemplateLoader.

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

SCHEMA="genlowl/v1"; TOOL_VERSION="0.6.0"
CAPS=["fs.read","fs.write","fs.exec","net.client","net.server","dev.io","fb.map",
      "input.read","proc.spawn","proc.manage","sys.admin","crypto.use","data.query",
      "ai.telemetry","ipc.send","ipc.recv","mem.map","drv.load","vm.exec"]
CAP_BIT={c:1<<i for i,c in enumerate(CAPS)}
RUNTIME_KINDS=["native","llvm","msil","jvm"]
EXEC_MODES=["aot","vm","hybrid"]
IMPL_KINDS=["lowl","llvm","msil","jvm","hybrid"]

# ============================ TEMPLATE LOADER ============================
# External template root. Resolution order:
#   1. --templates DIR (CLI)
#   2. GEN_LOWL_TEMPLATES env var
#   3. <script_dir>/templates
#   4. <cwd>/templates
#   5. <definition_dir>/templates
class TemplateLoader:
    """Loads .tmpl files from an external directory. No embedded fallback:
    a missing template is a hard error, so 'incomplete LOWL source' is visible
    as a missing file rather than a buried string."""
    def __init__(self,root=None):
        self.root=self._resolve(root)
    @staticmethod
    def _resolve(root):
        cands=[]
        if root: cands.append(Path(root))
        env=os.environ.get("GEN_LOWL_TEMPLATES")
        if env: cands.append(Path(env))
        here=Path(__file__).resolve().parent
        cands.append(here/"templates")
        cands.append(Path.cwd()/"templates")
        for c in cands:
            if c.is_dir(): return c.resolve()
        return (here/"templates").resolve()  # will error on first load
    def path(self,name):
        # name may include subdirs: "sched/edf" -> templates/sched/edf.lowl.tmpl
        p=self.root/name
        if p.is_file(): return p
        for ext in (".lowl.tmpl",".asm.tmpl",".c.tmpl",".ld.tmpl",".cfg.tmpl",".tmpl",".lowl",".asm",".c"):
            q=Path(str(p)+ext)
            if q.is_file(): return q
        raise GenLowlError(f"template not found: '{name}' under {self.root} "
                           f"(tried .lowl.tmpl/.asm.tmpl/.c.tmpl/.ld.tmpl/.cfg.tmpl)")
    def read(self,name):
        return self.path(name).read_text()
    def render(self,name,tok):
        t=self.read(name)
        # Placeholder documentation in source comments is descriptive text,
        # not an executable template token. Strip the delimiters on comment
        # lines before substitution so comments cannot trigger false errors.
        cleaned=[]
        for line in t.splitlines():
            stripped=line.lstrip()
            if stripped.startswith(("//", ";")):
                line=re.sub(r"@@([A-Za-z_][A-Za-z0-9_]*)@@", r"\1", line)
            cleaned.append(line)
        t="\n".join(cleaned)
        for k,v in tok.items():
            t=t.replace("@@"+k+"@@",str(v))
        missing=re.findall(r"@@([A-Za-z_][A-Za-z0-9_]*)@@",t)
        if missing:
            raise GenLowlError(f"template '{name}' has unresolved tokens: {sorted(set(missing))}")
        return t.strip()+"\n"
    def list_all(self):
        if not self.root.is_dir(): return []
        return sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*")
                      if p.is_file() and p.suffix in (".tmpl",".lowl",".asm",".c",".ld",".cfg"))
    def glob(self,pattern):
        if not self.root.is_dir(): return []
        return sorted(self.root.glob(pattern))

# ============================ CONSTANTS ============================
def cap_mask(ns):
    m=0
    for n in ns:
        if n not in CAP_BIT: raise GenLowlError(f"unknown capability '{n}'")
        m|=CAP_BIT[n]
    return m

PROFILES={
 "minimal":{"desc":"Smallest bootable kernel.","kernel":{"scheduler":"priority_rr","tick_hz":100,"posix":False,"bringup":"minimal","implementation":"lowl"},"execution":{"mode":"aot"},"display":{"server":"headless"},"security":{"dormancy":{"idle_seconds":0}}},
 "desktop":{"desc":"ui desktop, POSIX, hybrid exec.","kernel":{"scheduler":"priority_rr","tick_hz":1000,"posix":True,"bringup":"full","preempt":True,"implementation":"hybrid"},"execution":{"mode":"hybrid","default_runtime":"native"},"display":{"server":"ui"},"security":{"quotas":{"default":{"cpu_pct":50,"mem_mb":512,"disk_mb":8192}}},"services":[{"name":"ui","tier":2,"caps":["fb.map","input.read","proc.spawn"],"exec":"aot"},{"name":"gencontainer","tier":2,"caps":["fs.read","fs.write","data.query"],"exec":"hybrid","runtime":"llvm"}]},
 "server":{"desc":"Headless service host, VM-friendly.","kernel":{"scheduler":"priority_rr","tick_hz":1000,"posix":True,"bringup":"full","preempt":True,"implementation":"hybrid"},"execution":{"mode":"hybrid","default_runtime":"llvm"},"display":{"server":"headless"},"security":{"dormancy":{"idle_seconds":120,"action":"freeze"},"quotas":{"default":{"cpu_pct":25,"mem_mb":256,"disk_mb":4096}}},"services":[{"name":"gencontainer","tier":2,"caps":["fs.read","fs.write","data.query","net.server"],"exec":"vm","runtime":"llvm"},{"name":"gen_webserver","tier":2,"caps":["net.server","fs.read","data.query"],"exec":"vm","runtime":"jvm"}]},
 "gaming":{"desc":"Low-latency AOT, AVX, GPU.","kernel":{"scheduler":"priority_rr","tick_hz":2000,"posix":True,"bringup":"full","preempt":True,"implementation":"lowl"},"execution":{"mode":"aot"},"target":{"simd":"avx"},"display":{"server":"ui"},"security":{"quotas":{"default":{"cpu_pct":80,"mem_mb":4096,"disk_mb":65536}}},"services":[{"name":"ui","tier":2,"caps":["fb.map","input.read","proc.spawn","dev.io"],"exec":"aot"}]},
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

# ============================ CONFIG ============================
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
        if not (1 <= to_int(t.get("smp",1)) <= 64): self._err("target.smp must be 1..64")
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
        device_ids=set()
        for i,dv in enumerate(d["drivers"]["devices"]):
            if "id" not in dv or "class" not in dv:
                self._err(f"devices[{i}] needs id+class")
                continue
            ident=str(dv["id"])
            if not re.fullmatch(r"[A-Za-z0-9_.-]+",ident): self._err(f"devices[{i}].id must be a safe identifier")
            if ident in device_ids: self._err(f"devices[{i}].id duplicate: {ident}")
            device_ids.add(ident)
            if dv.get("class") not in ("serial","block","net","gpu","input","bus"): self._err(f"devices[{i}].class unknown")
            backend=dv.get("backend", "native" if d["drivers"]["model"]=="hybrid" else d["drivers"]["model"])
            if backend not in ("native","linux_adapter","windows_adapter"):
                self._err(f"devices[{i}].backend invalid: {backend}")
            transport=dv.get("transport", "none")
            if transport not in ("none", "pci", "virtio"):
                self._err(f"devices[{i}].transport invalid: {transport}")
            if transport=="virtio" and dv.get("class") not in ("block","net","gpu","input"):
                self._err(f"devices[{i}].transport virtio requires block/net/gpu/input class")
            if dv.get("class") in ("block","net","gpu","input") and backend=="native":
                self._warn(f"device '{ident}' selects its subsystem module but currently binds StubDriver; hardware operations are not implemented")
        if d["display"]["server"] not in ("ui","cppux","wayland","x11","headless"): self._err("display.server invalid")
        if d["display"]["server"] in ("ui","cppux","wayland","x11"):
            self._warn(f"display.server={d['display']['server']} selects the kernel framebuffer provider; its user-space display server is not built here")
        if s["encryption"]["suite"] not in SUITES: self._err("encryption.suite invalid")
        if s["dormancy"]["action"] not in ("freeze","throttle","revoke"): self._err("dormancy.action invalid")
        if not(1<=to_int(s["quotas"]["default"]["cpu_pct"])<=100): self._err("cpu_pct 1..100")
        for i,r in enumerate(s["directories"]):
            if not str(r.get("path","")).startswith("/"): self._err(f"directories[{i}].path absolute")
        if d["fs"]["type"] != "ramfs":
            self._err("fs.type: only ramfs is implemented; ext2 and fat32 are not yet supported")
        if d["net"]["tls"] not in ("genetic_cipher","none"): self._err("net.tls invalid")
        if d["net"]["enabled"]:
            self._warn("network module is a bring-up scaffold; socket send and TLS operations currently return ENOSYS")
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
                elif not re.fullmatch(r"[A-Za-z0-9_.-]+",str(src["id"])): self._err(f"sources.{kind}[{i}].id must be a safe path component")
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
        auto={"ui":["fb.map","input.read","proc.spawn"],"cppux":["fb.map","input.read","proc.spawn"],"wayland":["fb.map","input.read","dev.io","proc.spawn"],"x11":["fb.map","input.read","dev.io","proc.spawn"]}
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
def cap_const(n): return "CAP_"+n.upper().replace(".","_").replace("-","_")
def mask_expr(ns): return " | ".join(cap_const(c) for c in ns) if ns else "0"
def dir_mask(m): return (4 if "r" in m else 0)|(2 if "w" in m else 0)|(1 if "x" in m else 0)

# ============================ EMITTER (template-driven) ============================
class Emitter:
    def __init__(self,cfg,loader):
        self.cfg=cfg; self.loader=loader; self.d=cfg.data; self.modules=[]; self.tables={}
        self.notes=["Bare-metal subsystems need NASM/linker/QEMU bring-up; hosted lane validates logic.",
                    "Only RAMFS is currently implemented as a filesystem selection.",
                    "Non-serial native device bindings, TCP/TLS, VirtIO data I/O, SMP startup, and KMS remain bring-up scaffolds.",
                    "LLVM/MSIL/JVM lanes are demonstration or runtime scaffolds, not kernel backends.",
                    "Templates loaded from external directory."]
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
         "WATCHDOG_TICK_CALL":"    watchdog_tick()" if wms else "","ENTRY_ATTR":entry,"BOOT":boot,
         "NAME":self.cfg.name,"VERSION":d["version"],"PROFILE":self.cfg.profile,"TOOLVER":TOOL_VERSION,
         "IMPL":k["implementation"],"EXEC":d["execution"]["mode"],
         "DORMANCY_TEST_TICKS":(idle*hz+2) if idle else 2,"PIT_DIV":max(1,1193182//hz),
         "KSTACK_SIZE":8192,"KSTACK_BYTES":to_int(k["max_procs"])*8192,
         "FB_ADDR":"0xB8000" if boot!="hosted" else "0","FB_W":to_int(fb["width"]),"FB_H":to_int(fb["height"]),"FB_BPP":to_int(fb["bpp"]),
         "NET_ENABLED":1 if d["net"]["enabled"] else 0,"SECBOOT":1 if s["secure_boot"] else 0,
         "SANDBOX_CONF":1 if s["sandbox"]["default"]=="confined" else 0,"SMP":to_int(t.get("smp",1)),
         "SYS_EXEC":{"aot":0,"vm":1,"hybrid":2}[d["execution"]["mode"]]}
    def _sched_template(self):
        # template name chosen by kernel.scheduler
        return {"priority_rr":"sched/priority_rr","edf":"sched/edf"}[self.d["kernel"]["scheduler"]]
    def _main_body_template(self):
        return {"hosted":"main/hosted","long64":"main/bare","multiboot2":"main/bare"}[self.d["target"]["boot"]]
    def emit_all(self):
        cfg,d,L=self.cfg,self.d,self.loader; tok=self.tok(); hz=to_int(d["kernel"]["tick_hz"])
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
        classes={dv.get("class") for dv in devs}
        transports={dv.get("transport","none") for dv in devs}
        net_on=bool(d["net"]["enabled"] or "net" in classes or any(c.startswith("net.") for sv in svcs for c in sv.get("caps",[])))
        display_on=d["display"]["server"]!="headless"
        gpu_on="gpu" in classes
        smp_count=to_int(d["target"].get("smp",1))
        init_calls=["    vfs_init()"]
        if d["kernel"]["paging"]: init_calls.append("    paging_init()")
        if full and (devs or "pci" in transports): init_calls.append("    pci_enumerate()")
        if full: init_calls.append("    apic_init()")
        if full and smp_count>1: init_calls.append("    smp_boot_aps()")
        if gpu_on and display_on: init_calls.append("    kms_init()")
        if net_on: init_calls.append("    net_init()")
        tok["INIT_CALLS"]="\n".join(init_calls)
        tok["DISPLAY_INIT"]="    fb_init()" if display_on else "    // headless display: serial/console only"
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
        # main body from external template
        body=L.read(self._main_body_template())
        bo=body
        for kk,vv in tok.items(): bo=bo.replace("@@"+kk+"@@",str(vv))
        tok["MAIN_BODY"]=bo.rstrip()
        # ---- module assembly: all from external templates ----
        core=[("runtime","core/runtime"),("console","core/console"),
              ("procdefs","sched/defs"),("security","security/policy"),
              ("mm","mm/bitmap"),("sched","sched/code"),("drivers","drivers/plane"),
              ("vfs","fs/ramfs"),("runtime_host","runtime/host")]
        self.modules=[(n,L.render(p,tok)) for n,p in core]
        self.modules.append(("sched_choice",L.render(self._sched_template(),tok)))
        if any(dv.get("class")=="block" for dv in devs):
            self.modules.append(("block",L.render("fs/block",tok)))
        if d["kernel"]["paging"]: self.modules.append(("paging",L.render("mm/paging",tok)))
        if full or "input" in classes:
            self.modules.append(("input",L.render("input/input",tok)))
        if full and devs:
            self.modules.append(("pci",L.render("bus/pci",tok)))
        if any(dv.get("transport")=="virtio" for dv in devs):
            self.modules.append(("virtio",L.render("bus/virtio",tok)))
        if full and any(dv.get("backend") in ("linux_adapter","windows_adapter") for dv in devs):
            self.modules.append(("drvload",L.render("drivers/drvblob",tok)))
        if full:
            self.modules.append(("smp",L.render("arch/smp",tok)))
        if gpu_on and display_on:
            self.modules.append(("kms",L.render("display/kms",tok)))
        if d["kernel"]["posix"]:
            self.modules.append(("posix",L.render("personality/posix",tok)))
        elif full:
            # The architecture syscall entry remains present in full bare-metal
            # builds.  Provide a defined ENOSYS-compatible dispatcher when the
            # optional POSIX personality is disabled.
            self.modules.append(("syscall_stub", "fn posix_syscall(num: u64, a1: u64, a2: u64, a3: u64) -> i64:\n    return -38\n"))
        if display_on:
            self.modules.append(("display",L.render("display/fb",tok)))
        if net_on:
            tok["NET_ENABLED"]=1
            self.modules.append(("net",L.render("net/net",tok)))
        for n,p in [("secboot","security/secboot"),
                    ("sandbox","security/sandbox"),("supervisor","service/supervisor")]:
            self.modules.append((n,L.render(p,tok)))
        if to_int(d["kernel"].get("watchdog_ms",0)): 
          self.modules.append(("watchdog", L.render("sched/watchdog", tok)))
        if full: self.modules.append(("arch",L.render("arch/entry",tok)))
        self.modules.append(("tables","\n".join(tb)+"\n"+tok["RUNTIME_INIT"]+"\n"))
        self.modules.append(("main",L.render("main/kernel_main",tok)))
        self.tables["devices"]=[{"id":n+1,"name":dv["id"],"class":dv["class"],"backend":dv["backend"],"transport":dv.get("transport","none")} for n,dv in enumerate(devs)]
        self.tables["services"]=[{"name":sv["name"],"tier":to_int(sv.get("tier",3)),"caps":",".join(sv.get("caps",[])),"exec":sv["exec"],"runtime":sv["runtime"]} for sv in svcs]
        self.tables["directories"]=[{"path":r["path"],"mask":r.get("mask","rx"),"immutable":bool(r.get("immutable"))} for r in dirs]
        self.tables["capabilities"]=[{"name":c,"bit":i,"mask":hex(1<<i)} for i,c in enumerate(CAPS)]
        return self.modules

# ============================ RUNTIME LANES ============================
def emit_llvm_ir(cfg):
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
                        "status":"demonstration-not-kernel-backend" if kind=="llvm" else "scaffold-needs-runtime"})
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

# ============================ EMIT ============================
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
    # NASM comments may document placeholder syntax; they are not references.
    active="\n".join(line for line in txt.splitlines() if not line.lstrip().startswith(";"))
    labels=set(re.findall(r"^([A-Za-z_][\w]*):",kasm,re.M))
    mapping={}; externs=[]
    for sym in set(re.findall(r"@@(\w+)@@",active)):
        if sym in labels: mapping[sym]=sym
        elif sym in FUNC_SYMS and f"fn_{sym}" in labels: mapping[sym]=f"fn_{sym}"
        elif sym=="linux_fill": mapping[sym]="lowl_linux_fill_shim"; continue
        else: raise GenLowlError(f"glue symbol '{sym}' not in kernel.asm")
        externs.append(mapping[sym])
    for s,l in mapping.items(): active=active.replace(f"@@{s}@@",l)
    lines=[l for l in active.splitlines() if not l.strip().startswith("extern ")]
    hdr=["extern "+", ".join(sorted(set(externs)))]
    if extra: hdr.append("extern "+", ".join(extra))
    return "\n".join(hdr+lines)+"\n"

def _clean_glue(glue_asm, keep_sections=False):
    cleaned=[]
    for line in glue_asm.splitlines():
        directive=line.strip().lower()
        if directive.startswith(("extern ","global ")):
            continue
        if not keep_sections and directive.startswith("section "):
            continue
        cleaned.append(line)
    return "\n".join(cleaned).strip()+"\n"

def combine_flat_assembly(kernel_asm, glue_asm):
    """Insert 64-bit glue before the BIOS image_end marker.

    LOWL's long64 entry computes IMAGE_SECTORS from image_start..image_end.
    Appending glue after image_end would produce a file that contains the glue
    but whose stage-1 loader never reads it. Keep glue inside that measured
    image range and remove section changes so it remains in the loaded image.
    """
    match=re.search(r"(?m)^times .*image_start.*$",kernel_asm)
    if not match:
        raise GenLowlError("long64 compiler output has no image padding marker; cannot integrate architecture glue")
    glue=_clean_glue(glue_asm,keep_sections=False)
    return kernel_asm[:match.start()]+"; ---- integrated architecture glue (inside image_start..image_end) ----\n"+glue+kernel_asm[match.start():]

def combine_elf64_assembly(kernel_asm, glue_asm):
    """Combine LOWL ELF64 source and architecture glue in one NASM unit."""
    return kernel_asm.rstrip()+"\n\n; ---- integrated architecture glue ----\n"+_clean_glue(glue_asm,keep_sections=True)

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
    if boot=="long64":
        source="kernel.flat.asm" if d["kernel"]["bringup"]=="full" else "kernel.asm"
        L += ["# Run 'gen_lowl.py build' first to generate the LOWL assembly and integrate architecture glue.",
              f"image: {source}",f"\t$(NASM) -f bin {source} -o bundle/kernel.img","",
              "run: image",f"\tqemu-system-x86_64 -drive format=raw,file=bundle/kernel.img -serial stdio -m {mem}",""]
    elif boot=="hosted": L+=["image: kernel.asm","\t$(NASM) -f elf64 kernel.asm -o kernel.o","\t$(LD) -o bundle/kernel.hosted kernel.o","","run: image",'\t./bundle/kernel.hosted; echo "failures: $$?"',""]
    else: L += ["# Run 'gen_lowl.py build' first to emit the Multiboot2 bootstrap source.",
                 "image: kernel.multiboot2.asm", "\t$(NASM) -f elf64 kernel.multiboot2.asm -o kernel.o",
                 "\t$(LD) -m elf_x86_64 -nostdlib -z max-page-size=0x1000 -T link.ld -o bundle/kernel.elf kernel.o", "",
                 "iso: image", "\tmkdir -p iso_root/boot/grub", "\tcp bundle/kernel.elf iso_root/boot/kernel.elf",
                 "\tcp grub.cfg iso_root/boot/grub/grub.cfg", "\tgrub-mkrescue -o bundle/kernel.iso iso_root", "",
                 "run: iso", "\tqemu-system-x86_64 -cdrom bundle/kernel.iso -serial stdio -display none -no-reboot", ""]
    L+=["clean:","\trm -f kernel.asm kernel.flat.asm arch_glue.asm kernel.o *.o","\trm -rf bundle/kernel.img bundle/kernel.hosted bundle/kernel.elf",""]
    return "\n".join(L)+"\n"

def emit(cfg,work,fetch=False,loader=None):
    loader=loader or TemplateLoader()
    d=cfg.data
    work.mkdir(parents=True,exist_ok=True)
    for sub in ("src","lib","bundle","logs","lanes"): (work/sub).mkdir(exist_ok=True)
    (work/"bundle"/"tables").mkdir(parents=True,exist_ok=True)
    em=Emitter(cfg,loader); modules=em.emit_all(); libs=load_libraries(cfg); lib_texts=[]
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
    # linker/grub/template-sourced files
    (work/"link.ld").write_text(loader.read("link/link.ld"))
    (work/"grub.cfg").write_text(loader.read("boot/grub.cfg"))
    (work/"Makefile").write_text(makefile_text(cfg,cfg.data["target"]["boot"]))
    (work/"bridge_linux.c").write_text(loader.read("bridge/linux.c"))
    (work/"bridge_windows.c").write_text(loader.read("bridge/windows.c"))
    (work/"bundle"/"definition.yaml").write_text(yaml.safe_dump(cfg.data,sort_keys=False))
    lanes=emit_runtime_lanes(cfg,work)
    sources=resolve_sources(cfg,work,fetch=fetch)
    epoch=os.environ.get("SOURCE_DATE_EPOCH")
    generated=(datetime.fromtimestamp(int(epoch),timezone.utc).isoformat(timespec="seconds") if epoch else datetime.now(timezone.utc).isoformat(timespec="seconds"))
    manifest={"schema":"genlowl.bundle/v1","tool":f"gen_lowl {TOOL_VERSION}","generated":generated,
     "name":cfg.name,"version":cfg.data["version"],"profile":cfg.profile,"boot":cfg.data["target"]["boot"],
     "implementation":cfg.data["kernel"]["implementation"],"execution":cfg.data["execution"]["mode"],"definition":cfg.data,
     "templates":{"root":"templates/","files":loader.list_all()},
     "modules":[{"name":n,"path":f"src/{n}.lowl","sha384":sha384(work/"src"/f"{n}.lowl")} for n,_ in modules],
     "module_selection":{"filesystem":d["fs"]["type"],"display":d["display"]["server"],
       "network":bool(d["net"]["enabled"] or any(x.get("class")=="net" for x in cfg.devices_resolved()) or any(c.startswith("net.") for sv in cfg.services_resolved() for c in sv.get("caps",[]))),
       "devices":[{"id":x["id"],"class":x["class"],"transport":x.get("transport","none")} for x in cfg.devices_resolved()]},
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

def validate_long64_image(path):
    data=Path(path).read_bytes()
    if len(data)<512 or len(data)%512:
        raise GenLowlError(f"long64 image size must be a positive multiple of 512 bytes (got {len(data)})")
    if data[510:512]!=b"\x55\xAA":
        raise GenLowlError("long64 image is missing the BIOS 0xAA55 boot signature")
    return {"status":"passed","format":"raw-bios-image","size_bytes":len(data),
            "sector_count":len(data)//512,"boot_signature":"55aa"}

def validate_multiboot2_elf(path):
    data=Path(path).read_bytes()
    if len(data)<64 or data[:4]!=b"\x7fELF":
        raise GenLowlError("Multiboot2 output is not an ELF file")
    if data[4]!=2 or data[5]!=1:
        raise GenLowlError("Multiboot2 kernel must be little-endian ELF64")
    machine=struct.unpack_from("<H",data,18)[0]
    if machine!=62:
        raise GenLowlError(f"Multiboot2 kernel ELF machine must be x86-64 (62), got {machine}")
    entry=struct.unpack_from("<Q",data,24)[0]
    magic=b"\xd6\x50\x52\xe8"
    offset=data[:32768].find(magic)
    if offset<0:
        raise GenLowlError("Multiboot2 header magic not found within first 32 KiB of ELF")
    if offset%8:
        raise GenLowlError("Multiboot2 header is not 8-byte aligned in the file")
    if offset+24>len(data):
        raise GenLowlError("truncated Multiboot2 header")
    hdr_magic,arch,length,checksum=struct.unpack_from("<IIII",data,offset)
    if hdr_magic!=0xE85250D6 or arch!=0 or length<24 or offset+length>len(data):
        raise GenLowlError("invalid Multiboot2 header fields")
    if (hdr_magic+arch+length+checksum)&0xFFFFFFFF:
        raise GenLowlError("Multiboot2 header checksum is invalid")
    tag_type,tag_flags,tag_size=struct.unpack_from("<HHI",data,offset+length-8)
    if (tag_type,tag_flags,tag_size)!=(0,0,8):
        raise GenLowlError("Multiboot2 header is missing its required end tag")
    if entry==0:
        raise GenLowlError("Multiboot2 ELF entry point is zero")
    return {"status":"passed","format":"multiboot2-elf64","size_bytes":len(data),
            "header_file_offset":offset,"header_bytes":length,"entry_point":hex(entry),
            "machine":"x86_64","checksum":"valid"}

def validate_with_grub_file(path):
    tool=shutil.which("grub-file")
    if not tool:
        return {"status":"unavailable","reason":"grub-file is not installed"}
    proc=subprocess.run([tool,"--is-x86-multiboot2",str(path)],capture_output=True,text=True)
    if proc.returncode:
        raise GenLowlError("grub-file rejected the kernel as a Multiboot2 image: "+(proc.stderr or proc.stdout).strip())
    return {"status":"passed","tool":tool,"check":"--is-x86-multiboot2"}

def tool_version(path,flag):
    try:
        p=subprocess.run([str(path),flag],capture_output=True,text=True,timeout=5)
        return (p.stdout or p.stderr).splitlines()[0] if (p.stdout or p.stderr).splitlines() else "unknown"
    except Exception as e: return f"unavailable: {e}"

def run_qemu_boot_test(qemu,boot,work,timeout_s,kernel_name):
    """Run a bounded QEMU boot and require the kernel's serial ready marker."""
    import time
    log=work/"logs"/"qemu-serial.log"; log.parent.mkdir(parents=True,exist_ok=True)
    if boot=="long64":
        image=work/"bundle"/"kernel.img"
        cmd=[str(qemu),"-machine","pc","-m","128M","-drive",f"file={image},format=raw,if=ide",
             "-display","none","-serial",f"file:{log}","-no-reboot","-no-shutdown"]
    elif boot=="multiboot2":
        image=work/"bundle"/"kernel.elf"
        cmd=[str(qemu),"-machine","pc","-m","128M","-kernel",str(image),"-display","none",
             "-serial",f"file:{log}","-no-reboot","-no-shutdown"]
    else:
        return {"status":"not-applicable","reason":"hosted builds do not boot in QEMU","command":[]}
    started=datetime.now(timezone.utc).isoformat(timespec="seconds")
    proc=None
    try:
        proc=subprocess.Popen(cmd,cwd=work,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        deadline=time.monotonic()+max(1,int(timeout_s)); marker=f"[ok] {kernel_name} up"
        while time.monotonic()<deadline:
            if log.exists() and marker in log.read_text(errors="replace"):
                return {"status":"passed","marker":marker,"started":started,"command":cmd,"serial_log":str(log.relative_to(work))}
            if proc.poll() is not None: break
            time.sleep(0.2)
        serial=log.read_text(errors="replace") if log.exists() else ""
        return {"status":"failed","reason":"ready marker not observed before timeout or QEMU exited",
                "returncode":proc.poll(),"started":started,"command":cmd,"serial_log":str(log.relative_to(work)),
                "serial_tail":"\n".join(serial.splitlines()[-80:])}
    except OSError as e:
        return {"status":"unavailable","reason":str(e),"started":started,"command":cmd}
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try: proc.wait(timeout=2)
            except subprocess.TimeoutExpired: proc.kill(); proc.wait()

def build(cfg,work,dry=False,no_smoke=False,overrides=None,fetch=False,skip_factories=False,loader=None,boot_test=False,qemu="qemu-system-x86_64",boot_timeout=8):
    loader=loader or TemplateLoader()
    manifest=emit(cfg,work,fetch=fetch,loader=loader); d=cfg.data; boot=d["target"]["boot"]; ov=overrides or {}; b=d["build"]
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
                g=resolve_glue_symbols(loader.read("glue/adapter.asm"),kasm,extra=["lowl_linux_fill_shim"])
                (work/"adapter_glue.asm").write_text(g)
                run_stage("asm-glue",[nasm,"-f","elf64","adapter_glue.asm","-o","adapter_glue.o"],work,dry)
                glue_objs=["adapter_glue.o","bridge_linux.o"]
            if boot in ("long64","multiboot2") and d["kernel"]["bringup"]=="full":
                g=resolve_glue_symbols(loader.read("glue/arch.asm"),kasm)
                (work/"arch_glue.asm").write_text(g)
                if boot=="multiboot2":
                    # The Multiboot2 bootstrap and LOWL kernel must share one
                    # ELF64 object so local LOWL symbols resolve without a
                    # fragile second-object symbol export contract.
                    (work/"kernel.multiboot2.asm").write_text(
                        loader.read("boot/multiboot2_entry.asm")+"\n"+combine_elf64_assembly(kasm,g))
                else:
                    (work/"kernel.flat.asm").write_text(combine_flat_assembly(kasm,g))
            elif boot=="multiboot2":
                (work/"kernel.multiboot2.asm").write_text(loader.read("boot/multiboot2_entry.asm")+"\n"+kasm)
        if boot=="long64":
            flat_source="kernel.flat.asm" if d["kernel"]["bringup"]=="full" else "kernel.asm"
            run_stage("assemble",[nasm,"-f","bin",flat_source,"-o","bundle/kernel.img"],work,dry); artifacts=["bundle/kernel.img"]
        elif boot=="hosted":
            run_stage("assemble",[nasm,"-f","elf64","kernel.asm","-o","kernel.o"],work,dry)
            run_stage("link",[ld,"-o","bundle/kernel.hosted","kernel.o"]+glue_objs,work,dry); artifacts=["bundle/kernel.hosted"]
            if not dry and not no_smoke:
                rc=run_stage("smoke",["./bundle/kernel.hosted"],work,dry,allow_rc=True)
                print(f"  [smoke] self-tests: {rc} failure(s)"+("  OK" if rc==0 else "  INVESTIGATE"))
        else:
            run_stage("assemble",[nasm,"-f","elf64","kernel.multiboot2.asm","-o","kernel.o"],work,dry)
            run_stage("link",[ld,"-m","elf_x86_64","-nostdlib","-z","max-page-size=0x1000","-T","link.ld","-o","bundle/kernel.elf","kernel.o"],work,dry)
            artifacts=["bundle/kernel.elf"]
    validations=[]
    if not dry:
        if boot=="long64": validations.append(validate_long64_image(work/"bundle"/"kernel.img"))
        elif boot=="multiboot2":
            validations.append(validate_multiboot2_elf(work/"bundle"/"kernel.elf"))
            validations.append(validate_with_grub_file(work/"bundle"/"kernel.elf"))
        else: validations.append({"status":"not-applicable","format":"hosted-elf"})
    sign=b.get("sign",{})
    if sign.get("tool","none")!="none" and sign.get("command"):
        sigs=[]
        for art in list(artifacts):
            cmd=sign["command"].format(workdir=work,base=cfg.base,artifact=art,manifest="manifest.json",output=art+".sig")
            run_stage("sign",cmd.split(),work,dry); sigs.append(art+".sig")
        artifacts+=sigs
    if not skip_factories: run_factories(cfg,work,dry,stage_filter="post")
    if not dry:
        manifest["artifacts"]=[{"path":a,"sha384":sha384(work/a),"size_bytes":(work/a).stat().st_size} for a in artifacts if (work/a).exists()]
        manifest["build"]={"status":"linked","boot_test":"not-run","format":{"long64":"raw-bios-image","hosted":"hosted-elf","multiboot2":"multiboot2-elf64"}[boot]}
        (work/"manifest.json").write_text(json.dumps(manifest,indent=2)+"\n")
        report={"schema":"genlowl.build-report/v1","name":cfg.name,"profile":cfg.profile,"boot":boot,
                "status":"linked","artifacts":manifest["artifacts"],"validation":validations,
                "toolchain":{"lowlc":lowlc.name,"lowlc_sha384":sha384(lowlc) if lowlc.is_file() else None,
                             "nasm":nasm.name,"nasm_version":tool_version(nasm,"-v"),
                             "ld":ld.name,"ld_version":tool_version(ld,"--version")},
                "reproducibility":{"source_date_epoch":os.environ.get("SOURCE_DATE_EPOCH"),
                                   "definition_sha384":sha384(cfg.src) if cfg.src.is_file() else None,
                                   "template_sha384":{f:sha384(loader.root/f) for f in loader.list_all()}},
                "boot_test":{"status":"not-run","reason":"QEMU boot test was not requested"}}
        boot_report={"status":"not-run","reason":"QEMU boot test was not requested"}
        if boot_test:
            qemu_path=resolve_tool(qemu,cfg.base,False)
            boot_report=run_qemu_boot_test(qemu_path,boot,work,boot_timeout,cfg.name)
            report["boot_test"]=boot_report
            manifest["build"]["boot_test"]=boot_report["status"]
            (work/"manifest.json").write_text(json.dumps(manifest,indent=2)+"\n")
        (work/"bundle"/"boot-test.json").write_text(json.dumps(boot_report,indent=2)+"\n")
        (work/"bundle"/"build-report.json").write_text(json.dumps(report,indent=2)+"\n")
        if boot_test and boot_report.get("status")=="failed":
            raise GenLowlError("QEMU boot test failed; see bundle/boot-test.json and logs/qemu-serial.log")
        print(f"gen_lowl: bundle ready -> {work/'bundle'}")
    return manifest

# ============================ CLI ============================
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
    loader=TemplateLoader(args.templates)
    m=emit(cfg,work,fetch=args.fetch,loader=loader)
    print(f"gen_lowl: emitted {len(m['modules'])} modules, {len(m['runtime_lanes'])} lanes, {len(m['sources'])} sources -> {work}")
    for w in cfg.warnings: print(f"  warning: {w}")
def cmd_build(args):
    cfg=load_cfg(args.definition,args.set,args.boot); work=Path(args.workdir or f"{cfg.name}.build")
    ov={k:getattr(args,k) for k in ("lowlc","nasm","ld","cc","llc","clang") if getattr(args,k)}
    loader=TemplateLoader(args.templates)
    build(cfg,work,dry=args.dry_run,no_smoke=args.no_smoke,overrides=ov,fetch=args.fetch,
          skip_factories=args.skip_factories,loader=loader,boot_test=args.boot_test,
          qemu=args.qemu,boot_timeout=args.boot_timeout)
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
def cmd_templates(args):
    loader=TemplateLoader(args.templates)
    print(f"template root: {loader.root}")
    for f in loader.list_all(): print(f"  {f}")
def cmd_manual(args): print(MANUAL)
def cmd_schema(args): print(YAML_SCHEMA)

MANUAL="""gen_lowl v0.6.0 -- NEBULA OS kernel factory (LOWL / Intel x86-64)
====================================================================
CHANGE (v0.6.0): boot contracts, configuration-driven modules, and build reports are verified separately.
  Template resolution: --templates DIR > GEN_LOWL_TEMPLATES > ./templates
  Missing template = hard error naming the expected file.
PIPELINE  sources -> emit LOWL+glue (from templates/) -> lowlc -> nasm
          -> (ld/cc/llc) -> smoke -> component factories -> bundle/
EXECUTION MODES   aot | vm | hybrid
KERNEL IMPL KINDS lowl | llvm | msil | jvm | hybrid
RUNTIME LANES     native | llvm | msil | jvm
SOURCES           local | repos | proprietary(license-gated) | cloud(s3/gcs/azure)
FACTORIES         gen_container, gcgen, gen_desktop, gen_webserver, gen_kernel
COMMANDS  new validate plan emit build sources factories templates profiles
          caps pack-drvblob manual schema
BUILD
  python3 gen_lowl.py build kernel.yaml --boot hosted
  python3 gen_lowl.py build kernel.yaml --boot hosted --templates ./templates
  python3 gen_lowl.py build kernel.yaml --set kernel.implementation=llvm
  python3 gen_lowl.py build kernel.yaml --fetch
VERIFY  exit code = failed self-tests (0 = pass)
  qemu-system-x86_64 -drive format=raw,file=bundle/kernel.img -serial stdio -m 64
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
  mode: hybrid                # aot|vm|hybrid
  default_runtime: native     # native|llvm|msil|jvm
runtimes:
  lanes:
    - {kind: llvm, version: "15", opt: 2}
    - {kind: jvm, version: "17"}
    - {kind: msil, version: "8"}
drivers:
  model: hybrid               # native|linux_adapter|windows_adapter|hybrid
  devices:
    - {id: com1, class: serial, backend: native, transport: none, io: {base: "0x3F8", irq: 4}}
    - {id: disk0, class: block, backend: native, transport: virtio}
display: {server: ui, fb: {width: 1024, height: 768, bpp: 32}}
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
        pr.add_argument("--templates",metavar="DIR",default=None,
                        help="external template directory (default: ./templates)")
        if boot: pr.add_argument("--boot",choices=["long64","hosted","multiboot2"])
    pr=sub.add_parser("new"); pr.add_argument("file"); pr.add_argument("--name",default="lowlkernel")
    pr.add_argument("--profile",default="desktop",choices=list(PROFILES)); pr.add_argument("--force",action="store_true"); pr.set_defaults(fn=cmd_new)
    pr=sub.add_parser("validate"); common(pr,boot=False); pr.set_defaults(fn=cmd_validate)
    pr=sub.add_parser("plan"); common(pr); pr.set_defaults(fn=cmd_plan)
    pr=sub.add_parser("emit"); common(pr); pr.add_argument("-o","--workdir"); pr.add_argument("--fetch",action="store_true"); pr.set_defaults(fn=cmd_emit)
    pr=sub.add_parser("build"); common(pr); pr.add_argument("-o","--workdir")
    pr.add_argument("--dry-run",action="store_true"); pr.add_argument("--no-smoke",action="store_true")
    pr.add_argument("--fetch",action="store_true"); pr.add_argument("--skip-factories",action="store_true")
    pr.add_argument("--lowlc"); pr.add_argument("--nasm"); pr.add_argument("--ld"); pr.add_argument("--cc"); pr.add_argument("--llc"); pr.add_argument("--clang")
    pr.add_argument("--boot-test",action="store_true",help="run QEMU boot verification after linking")
    pr.add_argument("--qemu",default="qemu-system-x86_64",help="QEMU system emulator")
    pr.add_argument("--boot-timeout",type=int,default=8,help="seconds to wait for the kernel ready marker")
    pr.set_defaults(fn=cmd_build)
    pr=sub.add_parser("sources"); common(pr,boot=False); pr.add_argument("-o","--workdir"); pr.add_argument("--fetch",action="store_true"); pr.set_defaults(fn=cmd_sources)
    pr=sub.add_parser("factories"); common(pr,boot=False); pr.add_argument("-o","--workdir"); pr.add_argument("--run",action="store_true"); pr.set_defaults(fn=cmd_factories)
    pr=sub.add_parser("templates"); pr.add_argument("--templates",metavar="DIR",default=None); pr.set_defaults(fn=cmd_templates)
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
