# gen_lowl

[![Version](https://img.shields.io/badge/version-0.6.0-blue.svg)](https://github.com/amatarazzoconsulting/gen_lowl_kernel/releases)
[![Schema](https://img.shields.io/badge/schema-genlowl%2Fv1-2ea44f.svg)](#yaml-reference)
[![License](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.8%2B-3776ab.svg?logo=python&logoColor=white)](https://www.python.org/)
[![Target](https://img.shields.io/badge/target-x86--64-lightgrey.svg)](#target)
[![LOWL](https://img.shields.io/badge/language-LOWL-orange.svg)](https://github.com/amatarazzoconsulting/lowl)
[![Templates](https://img.shields.io/badge/templates-external-ff69b4.svg)](#templates)
[![Status](https://img.shields.io/badge/status-prototype-yellow.svg)](#verification--bring-up)

> **A YAML-driven kernel factory for the LOWL systems language — building toward NEBULA OS on Intel x86-64.**

`gen_lowl` turns a declarative YAML definition into generated LOWL source and build artifacts. Bootability depends on the selected lane and remains unverified for the supplied bare-metal image path: it merges a hardware/use-case **profile**, validates the design, loads **external LOWL/NASM/C templates**, emits LOWL modules + NASM glue, drives the `lowlc` compiler and `nasm`/`ld`, runs self-tests, resolves sources, calls your component factories, and produces a signed, hash-manifested **bundle** ready for an image stage.

It is the LOWL-native sibling of `gen_kernel`, and the orchestrator that ties together the rest of the ecosystem: **ui / gen_desktop**, **GenContainer / gen_container**, **genetic_cipher / gcgen**, and **gen_webserver**.

**v0.6.0 change:** added a BIOS flat-image glue contract, Multiboot2 ELF64 bootstrap/linker contract, configuration-driven module selection, build matrix, and reproducible artifact/boot-test reporting. The external `templates/` tree remains the source of truth for generated LOWL, NASM glue, C bridges, linker script, and GRUB configuration.

---

## Table of contents

- [What it does](#what-it-does)
- [How it works](#how-it-works)
- [Templates](#templates)
  - [Resolution order](#resolution-order)
  - [Tree (37 files)](#tree-37-files)
  - [Token substitution](#token-substitution)
  - [Tier status](#tier-status)
  - [Editing templates](#editing-templates)
- [Verification & bring-up](#verification--bring-up)
- [Requirements](#requirements)
- [Install](#install)
- [Quick start](#quick-start)
- [Examples](#examples)
  - [1. Minimal kernel](#1-minimal-kernel)
  - [2. Desktop with the native ui shell](#2-desktop-with-the-native-cppux-shell)
  - [3. Headless server — hybrid execution, JVM web tier](#3-headless-server--hybrid-execution-jvm-web-tier)
  - [4. Real-time AI robot (EDF + watchdog + telemetry)](#4-real-time-ai-robot-edf--watchdog--telemetry)
  - [5. Industrial machine — immutable /system, deny-by-default](#5-industrial-machine--immutable-system-deny-by-default)
  - [6. Gaming platform (AVX lane, low latency)](#6-gaming-platform-avx-lane-low-latency)
  - [7. LLVM implementation lane (hosted)](#7-llvm-implementation-lane-hosted)
  - [8. Linux / Windows driver adapters](#8-linux--windows-driver-adapters)
  - [9. Sources — proprietary + cloud, verified](#9-sources--proprietary--cloud-verified)
  - [10. Factory pipeline + signed bundle](#10-factory-pipeline--signed-bundle)
- [CLI reference](#cli-reference)
- [YAML reference](#yaml-reference)
- [Execution modes & runtime lanes](#execution-modes--runtime-lanes)
- [Driver adapter model](#driver-adapter-model)
- [Security model](#security-model)
- [Sources](#sources)
- [Factory integration](#factory-integration)
- [Bundle output](#bundle-output)
- [Roadmap](#roadmap)
- [License](#license)

---

## What it does

You describe **what** the system should be; `gen_lowl` generates **how** it is built.

  * **One definition, many targets.** Desktop, server, gaming, real-time robot, industrial machinery — selected by a `profile` label, refined by explicit YAML.
  * **Three boot lanes.** `long64` (BIOS → long mode image), `hosted` (the kernel logic as a Linux process for CI self-tests), `multiboot2` (GRUB ELF, experimental).
  * **Three execution modes.** `aot`, `vm`, `hybrid` — system-wide **and** per service/application.
  * **Implementation selections.** `lowl` is the native compiler path. `llvm` currently emits a standalone hosted demonstration IR, not a translation of generated LOWL modules. `msil` / `jvm` are scaffolds; `hybrid` combines selected runtime-lane metadata with the LOWL kernel path.
  * **A real driver plane.** One abstract `DeviceDriver` vtable with `native`, `linux_adapter`, and `windows_adapter` backends.
  * **Security-first.** Capability mask, longest-prefix directory ACLs (immutable trees), CPU/memory quotas, a dormancy monitor, sandboxing, and a secure-boot hook wired to `genetic_cipher`.
  * **Integrated factory pipeline.** Calls `gen_container`, `gcgen`, `gen_desktop`, `gen_webserver`, `gen_kernel` as ordered stages.
  * **Source management.** `local`, `repos`, `proprietary` (license-gated), and `cloud` (S3/GCS/Azure) with SHA-384 verification.
  * **External templates.** All LOWL/NASM/C source lives in `templates/` as `.tmpl` files with `@@TOKEN@@` placeholders — reviewable, diffable, and versioned independently of the generator.

---

## How it works

```
definition.yaml (genlowl/v1)
       │  profile merge + validation
       ▼
templates/  ──►  substitute @@TOKEN@@  ──►  LOWL modules + NASM glue + policy tables + runtime lanes
       │
       │  single-unit concatenation (symbol-collision guarded)
       ▼
lowlc.py ──► nasm ──► ld / cc / llc
       │              │
       │         hosted smoke test (exit code = failed self-tests)
       ▼
resolve sources ──► component factories (pre/post) ──► gcgen sign
       ▼
bundle/  (kernel image, manifest.json w/ SHA-384, policy/, tables/, lanes/)
```

The generated LOWL stays inside `lowlc` v2.1.0's **implemented** subset; privileged and indirect work lives in generated **NASM glue** whose symbols are resolved against the real `kernel.asm` labels — so no compiler modifications are required.

---

## Templates

Templates are **external files**. There is no embedded fallback: a missing template is a hard error naming the expected file, so "incomplete LOWL source" is visible as a missing file rather than a buried Python string.

### Resolution order

1. `--templates DIR` (CLI flag, highest priority)
2. `$GEN_LOWL_TEMPLATES` (env var)
3. `<script_dir>/templates` (default)
4. `<cwd>/templates` (fallback)

### Tree (37 files)

```
templates/
├── core/
│   ├── runtime.lowl.tmpl          🟢
│   └── console.lowl.tmpl          🟢
├── sched/
│   ├── defs.lowl.tmpl             🟢
│   ├── code.lowl.tmpl             🟢
│   ├── priority_rr.lowl.tmpl      🟢
│   ├── edf.lowl.tmpl              🟢
│   └── watchdog.lowl.tmpl         🟢
├── mm/
│   ├── bitmap.lowl.tmpl           🟢
│   └── paging.lowl.tmpl           🟡
├── security/
│   ├── policy.lowl.tmpl           🟢
│   ├── secboot.lowl.tmpl          🟡
│   └── sandbox.lowl.tmpl          🟢
├── drivers/
│   ├── plane.lowl.tmpl            🟢
│   └── drvblob.lowl.tmpl          🟡
├── fs/
│   ├── ramfs.lowl.tmpl            🟢
│   └── block.lowl.tmpl            🟢
├── runtime/
│   └── host.lowl.tmpl             🟢
├── bus/
│   ├── pci.lowl.tmpl              🟢
│   └── virtio.lowl.tmpl           🟠
├── arch/
│   ├── entry.lowl.tmpl            🟢
│   └── smp.lowl.tmpl              🟠
├── display/
│   ├── fb.lowl.tmpl               🟢
│   └── kms.lowl.tmpl              🟠
├── input/
│   └── input.lowl.tmpl            🟢
├── net/
│   └── net.lowl.tmpl              🟠
├── personality/
│   └── posix.lowl.tmpl            🟢
├── service/
│   └── supervisor.lowl.tmpl       🟢
├── main/
│   ├── bare.lowl.tmpl             🟢
│   ├── hosted.lowl.tmpl           🟢
│   └── kernel_main.lowl.tmpl      🟢
├── glue/
│   ├── arch.asm.tmpl              🟢
│   └── adapter.asm.tmpl           🟢
├── bridge/
│   ├── linux.c.tmpl               🟢
│   └── windows.c.tmpl             🟢
├── link/
│   └── link.ld.tmpl               🟢
└── boot/
    ├── grub.cfg.tmpl              🟢
    └── multiboot2_entry.asm.tmpl  🟡
```

### Token substitution

Each `.lowl.tmpl` carries `@@TOKEN@@` placeholders filled by `Emitter.tok()` at emit time (e.g. `@@MAX_PROCS@@`, `@@DORMANCY_TICKS@@`, `@@SCHED_KIND@@`). Glue `.asm.tmpl` tokens are resolved against `kernel.asm` labels by `resolve_glue_symbols()` (e.g. `@@isr_dispatch@@` → `fn_isr_dispatch` or the real label). An unresolved token is a hard error.

### Tier status

| Tier | Meaning | Templates |
|---|---|---|
| 🟢 validated | Faithful to the original embedded strings; pass the hosted self-test lane | 26 files (core, sched, mm/bitmap, security/policy, drivers/plane, fs/*, runtime/host, bus/pci, arch/entry, display/fb, personality/posix, service/supervisor, main/*, glue/*, bridge/*, link/*, boot/*) |
| 🟡 real code, needs QEMU | Generated, runtime bring-up pending | `mm/paging`, `security/secboot`, `drivers/drvblob` |
| 🟠 scaffold | Structured stub + bring-up notes; not production-ready by design | `bus/virtio`, `arch/smp`, `display/kms`, `net/net` |

> Template colors are historical bring-up labels, not a claim that the complete subsystem is production-ready. The generator now tolerates placeholder documentation in comment lines and accepts explicit template filenames. Hosted source generation and LOWL compilation have been exercised across all six built-in profiles. Bare-metal assembly, linking, and QEMU boot have not been verified in this environment.

### Editing templates

`templates/` is the source of truth. `gen_lowl.py` does not contain LOWL code. To change a subsystem, edit the corresponding `.tmpl` file, then rebuild:

```bash
python3 gen_lowl.py templates --templates ./templates
python3 gen_lowl.py build kernel.yaml --boot hosted --templates ./templates
```

---

## Verification & bring-up

`gen_lowl` is a **factory**: it emits every subsystem, but a full OS is a large effort. Subsystems are tiered honestly (see the [per-template tier table](#tier-status)):

**Always run the hosted lane first** as the smoke gate before trusting a bare-metal image:

```bash
python3 gen_lowl.py build kernel.yaml --boot hosted --templates ./templates
# exit code = failed self-tests (0 = pass)
```

Bare-metal bring-up:

```bash
qemu-system-x86_64 -drive format=raw,file=bundle/kernel.img -serial stdio -m 64
qemu-system-x86_64 -d int,cpu_reset -no-reboot -drive format=raw,file=bundle/kernel.img
```

---

## Requirements

  * **Python 3.8+** and **PyYAML**
  * **lowlc.py** (the LOWL compiler — separate repo `amatarazzoconsulting/lowl`)
  * **NASM** (assembler) and **ld** (linker)
  * A **C compiler** (`cc`/`gcc`) for the hosted adapter bridges
  * **LLVM 15+** (`llc` + `clang`) for the LLVM lane *(optional)*
  * **QEMU** (`qemu-system-x86_64`) for bare-metal testing *(optional)*
  * `git`, and `aws`/`gsutil`/`az` CLIs for source fetching *(optional)*

---

## Install

```bash
git clone https://github.com/amatarazzoconsulting/gen_lowl
cd gen_lowl
pip install pyyaml
# templates/ is in the repo; lowlc.py is in the lowl repo:
#   git clone https://github.com/amatarazzoconsulting/lowl
# point build.lowlc at your lowlc.py, or pass --lowlc /path/to/lowlc.py
```

---

## Quick start

```bash
python3 gen_lowl.py templates --templates ./templates          # list discovered templates
python3 gen_lowl.py new aurora.yaml --profile desktop          # scaffold a definition
python3 gen_lowl.py plan aurora.yaml                           # inspect the resolved plan
python3 gen_lowl.py build aurora.yaml --boot hosted --templates ./templates   # CI self-tests
python3 gen_lowl.py build aurora.yaml --templates ./templates  # long64 bootable image
make -C aurora.build run                                       # launch in QEMU
```

---

## Examples

### 1. Minimal kernel

```yaml
schema: genlowl/v1
name: tiny
version: 0.1.0
profile: minimal
target: {boot: long64, memory_mb: 16}
```

```bash
python3 gen_lowl.py build tiny.yaml --templates ./templates
```

### 2. Desktop with the native ui shell

```yaml
schema: genlowl/v1
name: aurora
profile: desktop
display: {server: ui, fb: {width: 1920, height: 1080, bpp: 32}}
kernel: {posix: true, bringup: full, preempt: true}
```

### 3. Headless server — hybrid execution, JVM web tier

```yaml
schema: genlowl/v1
name: nebula-srv
profile: server
execution: {mode: hybrid, default_runtime: llvm}
services:
  - {name: gencontainer, tier: 2, caps: [fs.read, fs.write, data.query, net.server], exec: vm, runtime: llvm}
  - {name: gen_webserver, tier: 2, caps: [net.server, fs.read], exec: vm, runtime: jvm}
net: {enabled: true, tls: genetic_cipher}
```

### 4. Real-time AI robot (EDF + watchdog + telemetry)

```yaml
schema: genlowl/v1
name: rover
profile: robot
kernel: {scheduler: edf, watchdog_ms: 500}
services:
  - {name: motion_ctrl, tier: 1, caps: [dev.io], priority: 250, deadline_ms: 5, exec: aot}
  - {name: ai_telemetry, tier: 2, caps: [net.client, ai.telemetry, crypto.use], exec: hybrid, runtime: llvm}
  - {name: speech, tier: 2, caps: [dev.io, net.client, ai.telemetry], exec: vm, runtime: llvm}
```

### 5. Industrial machine — immutable `/system`, deny-by-default

```yaml
schema: genlowl/v1
name: oven
profile: industrial
security:
  dormancy: {idle_seconds: 60, action: revoke}
  directories:
    - {path: /system, mask: rx, immutable: true}
    - {path: /data, mask: rw, quota_mb: 16384}
```

### 6. Gaming platform (AVX lane, low latency)

```yaml
schema: genlowl/v1
name: rig
profile: gaming
target: {simd: avx}
kernel: {tick_hz: 2000}
```

### 7. LLVM implementation lane (hosted)

```bash
python3 gen_lowl.py build kernel.yaml --boot hosted --set kernel.implementation=llvm --templates ./templates
# emits kernel.ll (opaque-pointer IR, LLVM 15+), compiles via llc + clang
```

### 8. Linux / Windows driver adapters

```yaml
drivers:
  model: hybrid
  devices:
    - {id: com1,  class: serial, backend: native, io: {base: "0x3F8", irq: 4}}
    - {id: disk0, class: block,  backend: linux_adapter, host_path: "/tmp/disk.img"}
    - {id: win0,  class: net,    backend: windows_adapter}
```

Hosted builds compile `bridge_linux.c` / `bridge_windows.c` (from `templates/bridge/`) and dispatch through the 6-slot shim. Bare-metal uses `lowl.drvblob/v1` blobs:

```bash
python3 gen_lowl.py pack-drvblob driver.bin --base 0x100000 \
    --offsets 0x0,0x40,0x80,0xC0,0x140,0x1C0 -o driver.drvblob
```

### 9. Sources — proprietary + cloud, verified

```yaml
sources:
  local:
    - {id: mylib, path: lib/mylib.library}
  repos:
    - {id: lowl, uri: "https://github.com/amatarazzoconsulting/lowl", ref: main}
  proprietary:
    - {id: vendor_drv, uri: "https://vendor.example/drv", license: "Vendor-EULA", license_accept: true}
  cloud:
    - {id: datasets, provider: s3, uri: "s3://bucket/prefix"}
```

```bash
python3 gen_lowl.py sources kernel.yaml --fetch   # resolve + SHA-384 verify
```

### 10. Factory pipeline + signed bundle

```yaml
factories:
  pipeline:
    - gen_container
    - gcgen
    - {name: gen_desktop, command: "python3 {base}/gen_desktop/cppux-build.py --definition {bundle}/definition.yaml --out {workdir}/desktop"}
build:
  sign: {tool: gcgen, command: "{base}/gcgen sign {artifact} {output}"}
```

```bash
python3 gen_lowl.py build kernel.yaml --fetch --templates ./templates
# sources + kernel + factories + signature
```

---

## CLI reference

Global override (any command that takes a definition): `--set KEY=VALUE` with a dotted path, e.g. `--set kernel.tick_hz=2000 --set target.memory_mb=128`. Values are parsed as YAML; command templates fall back to plain strings.

Every command that reads templates accepts `--templates DIR` (default `./templates`).

| Command | Purpose | Key flags |
|---|---|---|
| `new <file>` | Scaffold a starter definition | `--name`, `--profile`, `--force` |
| `validate <def>` | Schema + semantic checks | `--set` |
| `plan <def>` | Print the resolved build plan | `--set`, `--boot` |
| `emit <def>` | Generate LOWL/glue/tables/lanes only | `-o`, `--boot`, `--fetch`, `--set`, `--templates` |
| `build <def>` | Full pipeline → bundle | `-o`, `--boot`, `--dry-run`, `--no-smoke`, `--fetch`, `--skip-factories`, `--templates`, `--lowlc/--nasm/--ld/--cc/--llc/--clang` |
| `sources <def>` | Resolve/verify sources | `-o`, `--fetch`, `--set` |
| `factories <def>` | Run the factory pipeline | `-o`, `--run`, `--set` |
| `templates` | List all discovered template files | `--templates` |
| `pack-drvblob <bin>` | Build a `lowl.drvblob/v1` blob | `--base`, `--offsets` (6, comma-sep), `-o` |
| `profiles` | List profile packs | — |
| `caps` | List capability bits | — |
| `manual` | Print the built-in manual | — |
| `schema` | Print the full YAML reference | — |

**Build flags in detail**

  * `--templates DIR` — external template root (default `./templates`).
  * `--boot {long64,hosted,multiboot2}` — override the boot lane.
  * `--dry-run` — print every stage command without executing.
  * `--no-smoke` — skip the hosted self-test run.
  * `--fetch` — actually fetch remote sources (repos/cloud); default resolves local only and marks remote _deferred_.
  * `--skip-factories` — build the kernel but do not run the factory pipeline.
  * `--lowlc / --nasm / --ld / --cc / --llc / --clang` — override tool paths.

---

## YAML reference

Root keys: `schema` (must be `genlowl/v1`), `name`, `version`, `profile`. User YAML always wins over profile defaults (deep merge).

### `profile`

| Value | Intent |
|---|---|
| `minimal` | Smallest bootable kernel |
| `desktop` | ui shell, POSIX, hybrid exec |
| `server` | Headless, strict quotas, VM-friendly |
| `gaming` | Low-latency AOT, AVX, GPU slot |
| `robot` | EDF real-time, watchdog, telemetry |
| `industrial` | RT machinery, immutable `/system`, deny net |

### `target`

| Key | Type / default | Description |
|---|---|---|
| `arch` | `x86_64` | Only x86-64 is supported by `lowlc` |
| `board` | `pc64` | Board label (profile hint) |
| `boot` | `long64` | `long64` \| `hosted` \| `multiboot2` |
| `cpu` | `nehalem` | Baseline microarchitecture |
| `simd` | `sse` | `sse` \| `avx` \| `avx512` (entry enables XSAVE state) |
| `memory_mb` | `64` | Identity-map MiB; even, 2..1024 |
| `stack` | `"0x90000"` | Initial stack top; 16-byte aligned |
| `smp` | `1` | CPU count (SMP is bring-up tier) |

### `kernel`

| Key | Type / default | Description |
|---|---|---|
| `scheduler` | `priority_rr` | `priority_rr` \| `edf` (real-time) — selects `templates/sched/priority_rr.lowl.tmpl` or `templates/sched/edf.lowl.tmpl` |
| `tick_hz` | `100` | Timer frequency |
| `posix` | `false` | Emit the POSIX personality (Linux syscall numbers) — loads `templates/personality/posix.lowl.tmpl` |
| `bringup` | `minimal` | `minimal` \| `full` (full = arch glue + phases C/E) |
| `preempt` | `false` | Preemptive scheduling intent |
| `paging` | `true` | Emit paging + address spaces + mmap — loads `templates/mm/paging.lowl.tmpl` |
| `quantum_ms` | `10` | Scheduling quantum |
| `implementation` | `lowl` | `lowl` \| `llvm` \| `msil` \| `jvm` \| `hybrid` |
| `watchdog_ms` | `0` | RT deadline watchdog (0 = off); enables `templates/sched/watchdog.lowl.tmpl` |
| `max_procs` | `64` | Process pool size |
| `max_drivers` | `32` | Driver registry size |

### `execution`

| Key | Type / default | Description |
|---|---|---|
| `mode` | `aot` | `aot` \| `vm` \| `hybrid` (system-wide) |
| `default_runtime` | `native` | `native` \| `llvm` \| `msil` \| `jvm` |

### `runtimes.lanes[]`

Each: `{kind, version, opt, entry}`. `kind` ∈ `native|llvm|msil|jvm`. Declares managed-runtime personalities to embed/host for tiers 2/3. The current LLVM output is a standalone hosted demonstration and is not generated from the LOWL kernel modules. MSIL/JVM emit scaffolding; none is a production kernel backend.

### `drivers`

| Key | Type / default | Description |
|---|---|---|
| `model` | `native` | `native` \| `linux_adapter` \| `windows_adapter` \| `hybrid` |
| `devices[]` | list | See below |

Each device: `{id, class, backend, transport, io{base,irq}, mmio{base}, host_path, match}`.

  * `class` ∈ `serial|block|net|gpu|input|bus`
  * `backend` ∈ `native|linux_adapter|windows_adapter` (defaults from `model`)
  * `transport` ∈ `none|pci|virtio`; `virtio` selects the VirtIO template for supported device classes
  * `host_path` — host file/device for the hosted adapter bridge
  * `match` — PCI match hints (e.g. `{pci_vendor: "0x8086"}`)

### `display`

| Key | Type / default | Description |
|---|---|---|
| `server` | `headless` | `ui` \| legacy `cppux` \| `wayland` \| `x11` \| `headless` |
| `fb` | `{width,height,bpp}` | Framebuffer descriptor (default 1024×768×32) |

### `security`

| Key | Type / default | Description |
|---|---|---|
| `model` | `capability` | Security model |
| `secure_boot` | `true` | Enable the secure-boot verify hook (gcgen) — loads `templates/security/secboot.lowl.tmpl` |
| `encryption.suite` | `cnsa2` | `cnsa2` \| `cnsa1` \| `classic` (maps to genetic_cipher) |
| `encryption.at_rest` | `true` | Encrypt-at-rest intent |
| `sandbox.default` | `confined` | `confined` \| `off` (seccomp-like syscall filter) — loads `templates/security/sandbox.lowl.tmpl` |
| `quotas.default` | `{cpu_pct,mem_mb,disk_mb}` | Per-process default quotas |
| `directories[]` | list | `{path, mask, immutable, quota_mb}` — longest-prefix ACLs |
| `dormancy.idle_seconds` | `300` | Idle threshold (0 = disabled) |
| `dormancy.action` | `freeze` | `freeze` \| `throttle` \| `revoke` |

`mask` is `rwx`-style; `immutable: true` denies writes even to uid 0. Encryption suites:

| Suite | Symmetric | Hash | KEM | Signature |
|---|---|---|---|---|
| `cnsa2` | AES-256-GCM | SHA-384 | ML-KEM-1024 | ML-DSA-87 |
| `cnsa1` | AES-256-GCM | SHA-384 | ECDH-P384 | ECDSA-P384 |
| `classic` | AES-256-GCM | SHA-512 | ECDH-P384 | RSA-3072 |

### `fs`

| Key | Type / default | Description |
|---|---|---|
| `type` | `ramfs` | `ramfs` only; ext2 and fat32 are rejected until implementations are added |
| `mount[]` | list | `{path, fs}` mount table |

### `net`

| Key | Type / default | Description |
|---|---|---|
| `enabled` | `false` | Emit the net subsystem — loads `templates/net/net.lowl.tmpl` |
| `mac/ip/gw/mask` | strings | Static configuration |
| `tls` | `genetic_cipher` | `genetic_cipher` \| `none` |

### `services[]`

Each: `{name, tier, caps[], exec, runtime, priority, deadline_ms, quota}`.

  * `tier` ∈ `1|2|3` (kernel-adjacent / privileged service / application)
  * `caps[]` — capability names (see `gen_lowl caps`)
  * `exec` ∈ `aot|vm|hybrid`; `runtime` ∈ `native|llvm|msil|jvm`
  * `priority` (0–255), `deadline_ms` (EDF), `quota` overrides

### `sources`

Four lists: `local`, `repos`, `proprietary`, `cloud`. Common fields: `{id, uri/path, sha384}`.

  * `repos[]` adds `ref` (branch/tag).
  * `proprietary[]` adds `license`, `license_accept` (must be `true` to resolve).
  * `cloud[]` adds `provider` ∈ `s3|gcs|azure`, `container` (azure). Remote fetch is opt-in via `--fetch`; results recorded in `bundle/sources.json`.

### `factories.pipeline[]`

Either a **preset name** (`gen_container`, `gcgen`, `gen_desktop`, `gen_webserver`, `gen_kernel`) or a mapping `{name, command, stage, enabled}`. `command` is a template with `{workdir}`, `{base}`, `{bundle}`, `{manifest}`. `stage` ∈ `pre|post` (relative to the kernel build).

### `libraries`, `components`

  * `libraries`: `{paths: ["lib/*.library"], export: glob}` — `.library` packages + a cross-language glob export index.
  * `components[]`: `{name, source, key, embed, record}` — GenContainer data components exported as JSON/CSV (optionally embedded via `data_section`).

### `build`

| Key | Default | Description |
|---|---|---|
| `optimize` | `2` | `lowlc -O` level (0–3) |
| `backend` | `nasm` | `nasm` \| `intel` |
| `lowlc` | `lowlc.py` | Path to the LOWL compiler |
| `nasm` / `ld` / `cc` | tools | Assembler / linker / C compiler |
| `llc` / `clang` | tools | LLVM lane |
| `sign` | `{tool,command}` | Signature step; `command` template with `{artifact}`, `{output}`, `{base}`, `{manifest}` |

---

## Execution modes & runtime lanes

  * **`aot`** — everything compiles to native x86-64 (the verified path).
  * **`vm`** — the native LOWL substrate hosts a managed-runtime layer; services run as bytecode images.
  * **`hybrid`** — per-service `exec` decides native vs managed.

The kernel emits a `runtime_host` module (`templates/runtime/host.lowl.tmpl`) with `runtime_bind`, `exec_dispatch`, and `runtime_host_invoke`, gated by the `vm.exec` capability. **LLVM** is currently a separately compiled hosted demonstration, not a backend for the generated LOWL kernel; **MSIL/JVM** are scaffolds until their runtime substrates are implemented.

---

## Driver adapter model

One abstract `DeviceDriver` vtable (`probe/start/stop/read/write/control`) with three backends — all defined in `templates/drivers/plane.lowl.tmpl`. Adapters dispatch through a **6-slot shim table** via NASM glue (`templates/glue/adapter.asm.tmpl`, symbol `lowl_drv_call`), independent of `lowlc`'s calling-convention details. Hosted builds link C bridges (`templates/bridge/linux.c.tmpl`, `templates/bridge/windows.c.tmpl`); bare-metal loads `lowl.drvblob/v1` blobs (`templates/drivers/drvblob.lowl.tmpl`). The ABI is published as `adapter_abi.json`.

---

## Security model

  * **Capabilities** — a u64 mask per process; every syscall is capability-checked.
  * **Directory ACLs** — longest-prefix match, deny-by-default, immutable trees (`templates/security/policy.lowl.tmpl`).
  * **Quotas** — CPU ticks and memory pages charged per process.
  * **Dormancy** — idle processes are frozen / throttled / revoked per policy.
  * **Sandbox** — a seccomp-like syscall allow-list (`templates/security/sandbox.lowl.tmpl`).
  * **Secure boot** — a verify hook for gcgen signatures (`templates/security/secboot.lowl.tmpl`); encryption suites map to `genetic_cipher` (CNSA 1.0/2.0).

---

## Sources

`local` paths are copied; `repos` are shallow-cloned; `proprietary` sources are **license-gated** (skipped unless `license_accept: true`); `cloud` uses the provider CLI with ambient credentials. Every resolved source can be SHA-384 verified. Remote fetching never happens without `--fetch`.

---

## Factory integration

`gen_lowl` calls your component factories as ordered pipeline stages, passing the bundle/manifest between them — the same orchestration pattern as `gen_kernel`. Presets provide command templates; override them per definition with the real CLIs of your tools.

---

## Bundle output

```
<name>.build/
├── kernel.lowl            # concatenated translation unit (from templates/)
├── src/*.lowl             # per-subsystem modules (emitted from templates/)
├── lanes/{llvm,msil,jvm}/ # runtime-lane artifacts
├── sources/               # resolved sources
├── manifest.json          # SHA-384 of modules + artifacts, tiers, lanes, sources, template list
├── Makefile, link.ld, grub.cfg
└── bundle/
    ├── kernel.img | kernel.hosted | kernel.elf
    ├── definition.yaml    # resolved definition
    ├── policy/security.json
    ├── tables/*.json|csv  # GenContainer ingestion
    └── sources.json
```

`manifest.json` now also records the template root and the list of template files used:

```json
"templates": {"root": "templates/", "files": ["core/runtime.lowl.tmpl", ...]}
```

---

## Roadmap

  * **Phase A** — per-task context switch → true preemption; paging + address spaces.
  * **Phase B** — VFS + block layer; ext2/FAT32 readers; POSIX wired to VFS.
  * **Phase C** — PCI/PCIe + virtio-blk/NVMe; finish the drvblob adapter path.
  * **Phase D** — full TCP/TLS (genetic_cipher); secure-boot verification; sandbox.
  * **Phase E** — SMP/APIC; KMS + ui hand-off; service supervisor.
  * **Runtime host** — the managed substrate so MSIL/JVM services execute.
  * **v0.5.0** — external templates; missing template = hard error.
  * **v0.6.0** — long64 glue is inside the BIOS-loaded image range; Multiboot2 has a real ELF64 entry/linker contract; module inclusion follows configuration; build matrix and artifact/boot-test reports added.

---

## License

MIT © 2026 Anthony Matarazzo. Part of the LOWL / NEBULA OS ecosystem.
```


### Anchor notes

The anchors follow GitHub's slug rules:
- Spaces → `-`; punctuation (`&`, `—`, `.`, `/`, `+`, `,`) dropped; multiple hyphens collapse.
- Examples: `## Verification & bring-up` → `#verification--bring-up`; `### 5. Industrial machine — immutable /system, deny-by-default` → `#5-industrial-machine--immutable-system-deny-by-default`.
- If you rename any heading, update the matching TOC link. The `#tier-status` link inside *Verification & bring-up* is the only in-body cross-reference and must stay in sync with the `### Tier status` heading.


## Current implementation status (source audit)

The following limits are enforced or documented by the current generator:

- `fs.type` accepts only `ramfs`; `ext2` and `fat32` are not implemented and are rejected.
- Device IDs and source IDs must be safe, unique path components where applicable.
- Device backends are validated against `native`, `linux_adapter`, and `windows_adapter`.
- The LLVM lane is a standalone hosted demonstration, not a compiler backend for generated LOWL modules.
- Hosted generation and LOWL compilation were verified for `minimal`, `desktop`, `server`, `gaming`, `robot`, and `industrial` using LOWL compiler optimization level O0.
- The available environment did not include NASM or QEMU; no bare-metal link or boot success is claimed.
- The `long64` build path still needs a coherent object/link strategy for architecture glue. The current flat-binary assembly path cannot simply absorb a separately assembled ELF object.

Run generator unit tests with `python3 -m unittest discover -s tests -v`.


## Bare-metal build integration status

For `target.boot: long64`, LOWL's `-f flat` output already contains the BIOS boot sector and long-mode transition. Full bring-up builds also need the architecture glue. The generator now resolves the glue symbols against the compiled LOWL assembly, combines the glue into `kernel.flat.asm`, and assembles that single source as a flat binary. It does not attempt to link a separate ELF object into a flat binary. Minimal bring-up continues to assemble `kernel.asm` directly.

Run `python3 -m unittest discover -s tests -v` for generator regression tests. `tests/verify_profiles.py --lowlc /path/to/lowlc.py --opt 0` checks all six built-in profiles through the hosted LOWL compilation lane. The current environment used for this update did not have NASM or QEMU, so a real bootable image has not yet been verified.

## Bare-metal build and verification (v0.6.0)

The factory has three x86-64 boot lanes:

- `long64`: LOWL's BIOS disk-image entry (`-f flat`). The generated architecture glue is inserted **before** `image_end`, so the BIOS stage-1 sector includes it in `IMAGE_SECTORS`.
- `multiboot2`: an ELF64 kernel with a Multiboot2 header, 32-bit protected-mode entry shim, 4 KiB-aligned page tables, long-mode transition, and a linker entry of `mb2_entry`.
- `hosted`: a hosted ELF validation lane; it is not a bare-metal boot target.

### Toolchain requirements

- Python 3.8+ and PyYAML
- LOWL `lowlc.py`
- NASM
- GNU `ld` (x86-64 ELF support)
- QEMU `qemu-system-x86_64` for boot verification
- Optional: `grub-file`, `grub-mkrescue`, and `xorriso` for additional Multiboot2/ISO checks

### Build

```sh
python3 gen_lowl.py validate nebula.yaml
python3 gen_lowl.py build nebula.yaml \
  --lowlc ../lowl/lowlc.py --nasm nasm --ld ld \
  --skip-factories -o out/nebula
```

For a reproducible manifest and build report, pin the source epoch:

```sh
SOURCE_DATE_EPOCH=1798675200 python3 gen_lowl.py build nebula.yaml \
  --lowlc ../lowl/lowlc.py --nasm nasm --ld ld \
  --skip-factories -o out/nebula
```

To request a bounded QEMU boot test (the kernel must print `[ok] NAME up` on serial):

```sh
python3 gen_lowl.py build nebula.yaml \
  --lowlc ../lowl/lowlc.py --nasm nasm --ld ld \
  --boot-test --qemu qemu-system-x86_64 --boot-timeout 10 \
  --skip-factories -o out/nebula
```

The build writes `bundle/build-report.json`, `bundle/boot-test.json`, `manifest.json`, artifact SHA-384 hashes, and logs. A missing QEMU is recorded as `unavailable`; it is never reported as a passed boot.

### Build matrix

```sh
python3 tools/build_matrix.py \
  --definition nebula.yaml \
  --lowlc ../lowl/lowlc.py \
  --out out/build-matrix
```

The matrix checks hosted minimal, long64 minimal, long64 full with device selections, Multiboot2 minimal, and Multiboot2 full with device selections. It always emits and compiles LOWL. When NASM and `ld` are installed it also links each row; `--boot-test` requests QEMU verification.

### Configuration-to-module selection

- `fs.type`: only `ramfs` is currently implemented and accepted. Other values are rejected instead of silently generating RAMFS.
- `display.server=headless`: omits framebuffer and KMS modules. `ui`, legacy `cppux`, `wayland`, and `x11` select the framebuffer provider; they do not build a user-space display server.
- `net.enabled`, a network device, or a service with `net.*` capabilities selects the network module.
- `block` devices select the block layer; `transport: virtio` selects the VirtIO template; GPU devices plus a non-headless display select KMS.
- Device class/transport selection controls module inclusion, but non-serial native device bindings still use `StubDriver`. The network, VirtIO I/O, KMS, and SMP startup templates remain bring-up scaffolds and are explicitly reported as such.

A successful LOWL compile is not equivalent to a linked image, and a linked image is not equivalent to a QEMU boot. The report records these stages separately.
