# gen_lowl

[![Build](https://github.com/amatarazzoconsulting/gen_lowl/actions/workflows/ci.yml/badge.svg)](https://github.com/amatarazzoconsulting/gen_lowl/actions)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.8%2B-blue.svg)](https://www.python.org)
[![Platform](https://img.shields.io/badge/platform-x86--64-lightgrey.svg)](#)
[![Language](https://img.shields.io/badge/language-LOWL-orange.svg)](https://github.com/amatarazzoconsulting/lowl)
[![Schema](https://img.shields.io/badge/schema-genlowl%2Fv1-green.svg)](#yaml-reference)
[![Status](https://img.shields.io/badge/status-alpha%20%2F%20bring--up-yellow.svg)](#verification--bring-up)
[![PRs Welcome](https://img.shields.io/badge/PRs-welcome-brightgreen.svg)](#)

> **A YAML-driven kernel factory for the [LOWL](https://github.com/amatarazzoconsulting/lowl) systems language — building toward NEBULA OS on Intel x86-64.**

`gen_lowl` turns a single declarative YAML definition into a bootable LOWL kernel: it merges a hardware/use-case **profile**, validates the design, emits LOWL modules + NASM glue, drives the `lowlc` compiler and `nasm`/`ld`, runs self-tests, resolves sources, calls your component factories, and produces a signed, hash-manifested **bundle** ready for an image stage.

It is the LOWL-native sibling of `gen_kernel`, and the orchestrator that ties together the rest of the ecosystem: **cppux / gen_desktop**, **GenContainer / gen_container**, **genetic_cipher / gcgen**, and **gen_webserver**.

---

## Table of contents

- [What it does](#what-it-does)
- [How it works](#how-it-works)
- [Verification & bring-up](#verification--bring-up)
- [Requirements](#requirements)
- [Install](#install)
- [Quick start](#quick-start)
- [Examples](#examples)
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

- **One definition, many targets.** Desktop, server, gaming, real-time robot, industrial machinery — selected by a `profile` label, refined by explicit YAML.
- **Three boot lanes.** `long64` (BIOS → long mode image), `hosted` (the kernel logic as a Linux process for CI self-tests), `multiboot2` (GRUB ELF, experimental).
- **Three execution modes.** `aot`, `vm`, `hybrid` — system-wide **and** per service/application.
- **Multiple implementation kinds.** `lowl` (native), `llvm` (real IR), `msil` / `jvm` (managed images + host loader), `hybrid`.
- **A real driver plane.** One abstract `DeviceDriver` vtable with `native`, `linux_adapter`, and `windows_adapter` backends.
- **Security-first.** Capability mask, longest-prefix directory ACLs (immutable trees), CPU/memory quotas, a dormancy monitor, sandboxing, and a secure-boot hook wired to `genetic_cipher`.
- **Integrated factory pipeline.** Calls `gen_container`, `gcgen`, `gen_desktop`, `gen_webserver`, `gen_kernel` as ordered stages.
- **Source management.** `local`, `repos`, `proprietary` (license-gated), and `cloud` (S3/GCS/Azure) with SHA-384 verification.

## How it works

```
 definition.yaml (genlowl/v1)
        │  profile merge + validation
        ▼
 emit LOWL modules + NASM glue + policy tables + runtime lanes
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

## Verification & bring-up

`gen_lowl` is a **factory**: it emits every subsystem, but a full OS is a large effort. Subsystems are tiered honestly:

| Tier | Subsystems | State |
|---|---|---|
| 🟢 validated | kernel core, IDT/SYSCALL glue, adapter dispatch, hosted self-test lane | assembled/built in earlier sessions |
| 🟡 real code, needs QEMU | context switch, paging, ramfs/VFS, PCI enum, virtio-blk, drvblob loader | generated; runtime bring-up pending |
| 🟠 functional-minimal / scaffold | full TCP/TLS, NVMe, SMP/APIC, KMS, MSIL/JVM execution | structured scaffolds + bring-up notes |

**Always run the hosted lane first** as the smoke gate before trusting a bare-metal image:

```bash
python3 gen_lowl.py build kernel.yaml --boot hosted   # exit code = failed self-tests (0 = pass)
```

Bare-metal bring-up:

```bash
qemu-system-x86_64 -drive format=raw,file=bundle/kernel.img -serial stdio -m 64
qemu-system-x86_64 -d int,cpu_reset -no-reboot -drive format=raw,file=bundle/kernel.img
```

## Requirements

- **Python 3.8+** and **PyYAML**
- **[lowlc.py](https://github.com/amatarazzoconsulting/lowl)** (the LOWL compiler)
- **NASM** (assembler) and **ld** (linker)
- A **C compiler** (`cc`/`gcc`) for the hosted adapter bridges
- **LLVM 15+** (`llc` + `clang`) for the LLVM lane *(optional)*
- **QEMU** (`qemu-system-x86_64`) for bare-metal testing *(optional)*
- `git`, and `aws`/`gsutil`/`az` CLIs for source fetching *(optional)*

## Install

```bash
git clone https://github.com/amatarazzoconsulting/gen_lowl
cd gen_lowl
pip install pyyaml
# point build.lowlc at your lowlc.py, or pass --lowlc /path/to/lowlc.py
```

## Quick start

```bash
python3 gen_lowl.py new aurora.yaml --profile desktop   # scaffold a definition
python3 gen_lowl.py plan aurora.yaml                    # inspect the resolved plan
python3 gen_lowl.py build aurora.yaml --boot hosted     # CI self-tests
python3 gen_lowl.py build aurora.yaml                   # long64 bootable image
make -C aurora.build run                                # launch in QEMU
```

---

## Examples

### 1. Minimal bootable kernel

```yaml
schema: genlowl/v1
name: tiny
version: 0.1.0
profile: minimal
target: {boot: long64, memory_mb: 16}
```
```bash
python3 gen_lowl.py build tiny.yaml
```

### 2. Desktop with the native cppux shell

```yaml
schema: genlowl/v1
name: aurora
profile: desktop
display: {server: cppux, fb: {width: 1920, height: 1080, bpp: 32}}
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
python3 gen_lowl.py build kernel.yaml --boot hosted --set kernel.implementation=llvm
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
Hosted builds compile `bridge_linux.c` / `bridge_windows.c` and dispatch through the 6-slot shim. Bare-metal uses `lowl.drvblob/v1` blobs:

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
python3 gen_lowl.py build kernel.yaml --fetch   # sources + kernel + factories + signature
```

---

## CLI reference

Global override (any command that takes a definition): `--set KEY=VALUE` with a dotted path, e.g. `--set kernel.tick_hz=2000 --set target.memory_mb=128`. Values are parsed as YAML; command templates fall back to plain strings.

| Command | Purpose | Key flags |
|---|---|---|
| `new <file>` | Scaffold a starter definition | `--name`, `--profile`, `--force` |
| `validate <def>` | Schema + semantic checks | `--set` |
| `plan <def>` | Print the resolved build plan | `--set`, `--boot` |
| `emit <def>` | Generate LOWL/glue/tables/lanes only | `-o`, `--boot`, `--fetch`, `--set` |
| `build <def>` | Full pipeline → bundle | `-o`, `--boot`, `--dry-run`, `--no-smoke`, `--fetch`, `--skip-factories`, `--lowlc/--nasm/--ld/--cc/--llc/--clang` |
| `sources <def>` | Resolve/verify sources | `-o`, `--fetch`, `--set` |
| `factories <def>` | Run the factory pipeline | `-o`, `--run`, `--set` |
| `pack-drvblob <bin>` | Build a `lowl.drvblob/v1` blob | `--base`, `--offsets` (6, comma-sep), `-o` |
| `profiles` | List profile packs | — |
| `caps` | List capability bits | — |
| `manual` | Print the built-in manual | — |
| `schema` | Print the full YAML reference | — |

**Build flags in detail**

- `--boot {long64,hosted,multiboot2}` — override the boot lane.
- `--dry-run` — print every stage command without executing.
- `--no-smoke` — skip the hosted self-test run.
- `--fetch` — actually fetch remote sources (repos/cloud); default resolves local only and marks remote *deferred*.
- `--skip-factories` — build the kernel but do not run the factory pipeline.
- `--lowlc / --nasm / --ld / --cc / --llc / --clang` — override tool paths.

---

## YAML reference

Root keys: `schema` (must be `genlowl/v1`), `name`, `version`, `profile`. User YAML always wins over profile defaults (deep merge).

### `profile`
| Value | Intent |
|---|---|
| `minimal` | Smallest bootable kernel |
| `desktop` | cppux shell, POSIX, hybrid exec |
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
| `scheduler` | `priority_rr` | `priority_rr` \| `edf` (real-time) |
| `tick_hz` | `100` | Timer frequency |
| `posix` | `false` | Emit the POSIX personality (Linux syscall numbers) |
| `bringup` | `minimal` | `minimal` \| `full` (full = arch glue + phases C/E) |
| `preempt` | `false` | Preemptive scheduling intent |
| `paging` | `true` | Emit paging + address spaces + mmap |
| `quantum_ms` | `10` | Scheduling quantum |
| `implementation` | `lowl` | `lowl` \| `llvm` \| `msil` \| `jvm` \| `hybrid` |
| `watchdog_ms` | `0` | RT deadline watchdog (0 = off); recommended for `edf` |
| `max_procs` | `64` | Process pool size |
| `max_drivers` | `32` | Driver registry size |

### `execution`
| Key | Type / default | Description |
|---|---|---|
| `mode` | `aot` | `aot` \| `vm` \| `hybrid` (system-wide) |
| `default_runtime` | `native` | `native` \| `llvm` \| `msil` \| `jvm` |

### `runtimes.lanes[]`
Each: `{kind, version, opt, entry}`. `kind` ∈ `native|llvm|msil|jvm`. Declares managed-runtime personalities to embed/host for tiers 2/3. LLVM emits real IR; MSIL/JVM emit managed images + a native host loader (scaffold).

### `drivers`
| Key | Type / default | Description |
|---|---|---|
| `model` | `native` | `native` \| `linux_adapter` \| `windows_adapter` \| `hybrid` |
| `devices[]` | list | See below |

Each device: `{id, class, backend, io{base,irq}, mmio{base}, host_path, match}`.
- `class` ∈ `serial|block|net|gpu|input|bus`
- `backend` ∈ `native|linux_adapter|windows_adapter` (defaults from `model`)
- `host_path` — host file/device for the hosted adapter bridge
- `match` — PCI match hints (e.g. `{pci_vendor: "0x8086"}`)

### `display`
| Key | Type / default | Description |
|---|---|---|
| `server` | `headless` | `cppux` \| `wayland` \| `x11` \| `headless` |
| `fb` | `{width,height,bpp}` | Framebuffer descriptor (default 1024×768×32) |

### `security`
| Key | Type / default | Description |
|---|---|---|
| `model` | `capability` | Security model |
| `secure_boot` | `true` | Enable the secure-boot verify hook (gcgen) |
| `encryption.suite` | `cnsa2` | `cnsa2` \| `cnsa1` \| `classic` (maps to genetic_cipher) |
| `encryption.at_rest` | `true` | Encrypt-at-rest intent |
| `sandbox.default` | `confined` | `confined` \| `off` (seccomp-like syscall filter) |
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
| `type` | `ramfs` | `ramfs` \| `ext2` \| `fat32` (ext2/fat32 are bring-up) |
| `mount[]` | list | `{path, fs}` mount table |

### `net`
| Key | Type / default | Description |
|---|---|---|
| `enabled` | `false` | Emit the net subsystem |
| `mac/ip/gw/mask` | strings | Static configuration |
| `tls` | `genetic_cipher` | `genetic_cipher` \| `none` |

### `services[]`
Each: `{name, tier, caps[], exec, runtime, priority, deadline_ms, quota}`.
- `tier` ∈ `1|2|3` (kernel-adjacent / privileged service / application)
- `caps[]` — capability names (see `gen_lowl caps`)
- `exec` ∈ `aot|vm|hybrid`; `runtime` ∈ `native|llvm|msil|jvm`
- `priority` (0–255), `deadline_ms` (EDF), `quota` overrides

### `sources`
Four lists: `local`, `repos`, `proprietary`, `cloud`. Common fields: `{id, uri/path, sha384}`.
- `repos[]` adds `ref` (branch/tag).
- `proprietary[]` adds `license`, `license_accept` (must be `true` to resolve).
- `cloud[]` adds `provider` ∈ `s3|gcs|azure`, `container` (azure).
Remote fetch is opt-in via `--fetch`; results recorded in `bundle/sources.json`.

### `factories.pipeline[]`
Either a **preset name** (`gen_container`, `gcgen`, `gen_desktop`, `gen_webserver`, `gen_kernel`) or a mapping `{name, command, stage, enabled}`. `command` is a template with `{workdir}`, `{base}`, `{bundle}`, `{manifest}`. `stage` ∈ `pre|post` (relative to the kernel build).

### `libraries`, `components`
- `libraries`: `{paths: ["lib/*.library"], export: glob}` — `.library` packages + a cross-language glob export index.
- `components[]`: `{name, source, key, embed, record}` — GenContainer data components exported as JSON/CSV (optionally embedded via `data_section`).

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

- **`aot`** — everything compiles to native x86-64 (the verified path).
- **`vm`** — the native LOWL substrate hosts a managed-runtime layer; services run as bytecode images.
- **`hybrid`** — per-service `exec` decides native vs managed.

The kernel emits a `runtime_host` module with `runtime_bind`, `exec_dispatch`, and `runtime_host_invoke`, gated by the `vm.exec` capability. **LLVM** is a real compilable lane; **MSIL/JVM** emit managed images + a native host loader and are scaffolds until the runtime substrate is complete.

## Driver adapter model

One abstract `DeviceDriver` vtable (`probe/start/stop/read/write/control`) with three backends. Adapters dispatch through a **6-slot shim table** via NASM glue (`lowl_drv_call`), independent of `lowlc`'s calling-convention details. Hosted builds link C bridges (`bridge_linux.c`, `bridge_windows.c`); bare-metal loads `lowl.drvblob/v1` blobs. The ABI is published as `adapter_abi.json`.

## Security model

- **Capabilities** — a u64 mask per process; every syscall is capability-checked.
- **Directory ACLs** — longest-prefix match, deny-by-default, immutable trees.
- **Quotas** — CPU ticks and memory pages charged per process.
- **Dormancy** — idle processes are frozen / throttled / revoked per policy.
- **Sandbox** — a seccomp-like syscall allow-list.
- **Secure boot** — a verify hook for gcgen signatures; encryption suites map to `genetic_cipher` (CNSA 1.0/2.0).

## Sources

`local` paths are copied; `repos` are shallow-cloned; `proprietary` sources are **license-gated** (skipped unless `license_accept: true`); `cloud` uses the provider CLI with ambient credentials. Every resolved source can be SHA-384 verified. Remote fetching never happens without `--fetch`.

## Factory integration

`gen_lowl` calls your component factories as ordered pipeline stages, passing the bundle/manifest between them — the same orchestration pattern as `gen_kernel`. Presets provide command templates; override them per definition with the real CLIs of your tools.

## Bundle output

```
<name>.build/
├── kernel.lowl            # concatenated translation unit
├── src/*.lowl             # per-subsystem modules
├── lanes/{llvm,msil,jvm}/ # runtime-lane artifacts
├── sources/               # resolved sources
├── manifest.json          # SHA-384 of modules + artifacts, tiers, lanes, sources
├── Makefile, link.ld, grub.cfg
└── bundle/
    ├── kernel.img | kernel.hosted | kernel.elf
    ├── definition.yaml    # resolved definition
    ├── policy/security.json
    ├── tables/*.json|csv  # GenContainer ingestion
    └── sources.json
```

## Roadmap

- **Phase A** — per-task context switch → true preemption; paging + address spaces.
- **Phase B** — VFS + block layer; ext2/FAT32 readers; POSIX wired to VFS.
- **Phase C** — PCI/PCIe + virtio-blk/NVMe; finish the drvblob adapter path.
- **Phase D** — full TCP/TLS (genetic_cipher); secure-boot verification; sandbox.
- **Phase E** — SMP/APIC; KMS + cppux hand-off; service supervisor.
- **Runtime host** — the managed substrate so MSIL/JVM services execute.

## License

MIT © 2026 Anthony Matarazzo. Part of the LOWL / NEBULA OS ecosystem.
