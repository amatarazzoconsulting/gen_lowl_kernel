<div align="center">

# gen_lowl_kernel

**A YAML-driven kernel factory for the LOWL systems language — building toward NEBULA OS on Intel x86-64.**

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Schema](https://img.shields.io/badge/schema-genlowl%2Fv1-8A2BE2)](#yaml-reference)
[![Tool](https://img.shields.io/badge/gen__lowl-0.9.0-brightgreen)](gen_lowl.py)
[![lowlc](https://img.shields.io/badge/lowlc-2.1.0-orange)](https://github.com/amatarazzoconsulting/lowl)
[![Target](https://img.shields.io/badge/target-x86--64-0071C5?logo=intel&logoColor=white)](#architecture)
[![Templates](https://img.shields.io/badge/templates-58-informational)](#templates)
[![Boot platforms](https://img.shields.io/badge/boot-5%20platforms-success)](#boot-platforms)
[![Status](https://img.shields.io/badge/status-QEMU%20bring--up-yellow)](#verification--bring-up)

[![gen_desktop](https://img.shields.io/badge/ecosystem-gen__desktop-9cf)](https://github.com/amatarazzoconsulting/malicious)
[![genetic_cipher](https://img.shields.io/badge/ecosystem-genetic__cipher-9cf)](https://github.com/amatarazzoconsulting/genetic_cipher)
[![lowl](https://img.shields.io/badge/ecosystem-lowl-9cf)](https://github.com/amatarazzoconsulting/lowl)

[What it does](#what-it-does) · [Quick start](#quick-start) · [Examples](#examples) · [Templates](#templates) · [YAML](#yaml-reference) · [CLI](#cli-reference) · [Roadmap](#roadmap)

</div>

---

`gen_lowl` turns a **declarative YAML definition** into generated LOWL source, NASM glue,
and bootable artifacts. It is the LOWL-native sibling of `gen_kernel`, and the orchestrator
that ties the ecosystem together: **ui / gen_desktop**, **GenContainer / gen_container**,
**genetic_cipher / gcgen**, and **gen_webserver**.

The generated kernel is shaped after **Linux's architecture** — a real page-table walker and
kernel heap, an inode/file-object VFS with an ops vector, a block layer with partition
discovery, Unix-style sockets, and a capability-gated POSIX personality. The platform focus
is **NVMe and recent chipsets** (ACPI → PCIe ECAM → MSI-X), plus native **802.11 WiFi** and
**Bluetooth HCI** communications modules.

Everything privileged that `lowlc` v2.1.0 cannot express lives in generated NASM glue whose
symbols are resolved against the real `kernel.asm` labels — **no compiler modifications are
required**.

## Table of contents

- [What it does](#what-it-does)
- [Concepts](#concepts)
- [Architecture](#architecture)
- [How it works](#how-it-works)
- [Boot platforms](#boot-platforms)
- [Requirements](#requirements)
- [Install](#install)
- [Quick start](#quick-start)
- [Examples](#examples)
- [Templates](#templates)
- [CLI reference](#cli-reference)
- [YAML reference](#yaml-reference)
- [Devices: classes, transports, backends](#devices-classes-transports-backends)
- [Execution modes & runtime lanes](#execution-modes--runtime-lanes)
- [Driver adapter model](#driver-adapter-model)
- [Security model](#security-model)
- [POSIX personality](#posix-personality)
- [Sources](#sources)
- [Factory integration](#factory-integration)
- [Bundle output](#bundle-output)
- [Verification & bring-up](#verification--bring-up)
- [Bring-up notes & known gaps](#bring-up-notes--known-gaps)
- [Roadmap](#roadmap)
- [License](#license)

---

## What it does

| | |
|---|---|
| **Validate** | A `genlowl/v1` definition — profiles, quotas, capabilities, devices, services, directories. Errors are collected and reported together. |
| **Render** | External templates with `@@TOKEN@@` substitution. A missing template is a **hard error**; there is no embedded fallback. |
| **Emit** | One LOWL translation unit (`kernel.lowl`) plus per-module sources, NASM glue, C bridges, a linker script, and boot configuration. |
| **Compile** | `lowlc.py` → `nasm` → `ld` / `cc`. Glue symbols are resolved against the compiled assembly. |
| **Boot** | Five platforms: `long64`, `multiboot2`, `busybox`, `native`, `hosted`. |
| **Chain** | Resolve external `sources:` (git), then write a `bundle/` with a SHA-384 manifest consumed by `gen_desktop`'s image stage. |

## Concepts

Short glossary — these words appear throughout the tool and the YAML.

| Term | Meaning |
|---|---|
| **definition** | The input YAML file (`schema: genlowl/v1`). One definition = one kernel. |
| **profile** | A named starting preset (`minimal`, `desktop`, `server`, …). `new --profile` scaffolds a definition from it; the profile name is also stamped into the boot banner. |
| **template** | An external `.tmpl` file under `templates/`. The single source of truth for generated code. |
| **token** | A `@@NAME@@` placeholder inside a template, filled by `Emitter.tok()` from the definition. |
| **module** | One rendered template, emitted as `build/modules/<name>.lowl` and concatenated into `kernel.lowl`. |
| **glue** | NASM assembly for privileged work (GDT/IDT/TSS, MSR/CPUID, CR3/INVLPG, syscall entry, AP trampoline). Its `@@symbol@@` tokens bind to LOWL labels. |
| **bridge** | C source for hosted adapter builds (`bridge/linux.c`, `bridge/windows.c`). |
| **lane** | A runtime implementation: `lowl` (native), `llvm`, `msil`, `jvm`. |
| **tier** | Template maturity: 🟢 logic-complete · 🟡 real code, QEMU pending · 🟠 scaffold+. |
| **capability** | A single bit in a process's `caps` mask, checked before every privileged operation. |
| **quota / dormancy** | Per-process CPU/memory limits, and the automatic action taken on idle processes. |
| **personality** | The syscall surface. `personality/posix` implements Linux x86-64 numbers. |
| **shim** | A 6-slot function table used by adapter drivers to call into a host OS. |
| **bundle** | The signed output directory: image + manifest + policy + tables + lanes. |

## Architecture

Each design point maps to concrete templates:

| Design point | Layer | Templates |
|---|---|---|
| CPU / interrupt architecture | `arch`, `core`, `glue` | `arch/cpuid`, `arch/apic`, `arch/entry`, `arch/smp`, `core/irq`, `glue/arch.asm`, `glue/cpu.asm` |
| Firmware & recent chipsets | `bus` | `bus/acpi` (RSDP→XSDT→MCFG/MADT), `bus/pcie` (ECAM, BARs, cap walk, MSI-X), `bus/pci` (legacy CF8/CFC) |
| Memory work | `mm` | `mm/bitmap` (pages, contiguous runs, DMA, firmware-map hooks), `mm/heap` (`kalloc`/`kfree`), `mm/paging` (4-level walker, 2 MiB bootstrap, `mmap`, demand faults) |
| Block work — **NVMe focus** | `drivers`, `fs` | `drivers/nvme`, `drivers/ahci`, `bus/virtio` (blk + net), `fs/block` (LBA registry, 512e/4Kn translation, MBR/GPT) |
| File information as **file objects** | `fs` | `fs/vfs` (INode + FileObj + ops vector, dentry-style path walk), `fs/ramfs`, `fs/devfs`, `fs/pipe`, `fs/cpio` |
| **Unix-style sockets** | `net` | `net/unix` (AF_UNIX stream/dgram, bind/listen/accept/socketpair/shutdown), `net/net` (AF_INET dgram) |
| WiFi communications | `net` | `net/wifi` (802.11 MAC state machine, mgmt frames, EAPOL/RSNA with gcgen hooks) |
| Bluetooth communications | `net`, `drivers` | `net/bt` (HCI H4 over UART, BR/EDR + LE, ACL/L2CAP/ATT), `drivers/xhci` (USB transport substrate) |
| Boot platforms | `boot` | `boot/grub.cfg`, `boot/multiboot2_entry.asm`, `boot/mb2info`, `boot/busybox/init.sh`, `boot/lowlboot_stage1/2.asm` |
| Linux syscall surface | `personality` | `personality/posix` |

**Generated init order** (`@@INIT_CALLS@@`):

```
heap → vfs → devfs → paging → fb → cpuid → acpi → pci_enumerate → pcie →
apic → smp → nvme → ahci → virtio(blk/net) → xhci → net → wifi → bt →
cpio_mount_mb2 → kms → [DRIVERS_INIT: probe/start] → arch_init → idle loop
```

The idle loop runs `schedule()`, `tick()`, `supervisor_tick()`, and — when enabled —
`net_rx_poll()` and `bt_poll()`.

## How it works

```mermaid
flowchart LR
    A[definition.yaml] --> B[validate]
    B --> C[templates/ @@TOKEN@@]
    C --> D[LOWL modules]
    C --> E[NASM glue]
    C --> F[policy tables + runtime lanes]
    D --> G[kernel.lowl]
    G --> H[lowlc.py]
    H --> I[kernel.asm]
    I --> J[resolve_glue_symbols]
    E --> J
    J --> K[nasm]
    K --> L[ld / cc / llc]
    L --> M[boot artifacts]
    M --> N[resolve sources]
    N --> O[factories]
    O --> P[bundle/]
```

All modules compile as a **single translation unit**; `lowlc`'s whole-program symbol table
makes forward references legal, so module ordering is flexible.

**Glue symbol resolution.** `resolve_glue_symbols()` strips comment lines, collects labels
from `kernel.asm`, and binds each `@@symbol@@`:

- exact label match → used directly (`arch_idt`, `msr_idx`, …)
- `isr_dispatch`, `posix_syscall`, `schedule` → `fn_<name>`
- `linux_fill` → `lowl_linux_fill_shim`
- anything else → **hard error** naming the missing symbol

For `target.boot: long64`, LOWL's `-f flat` output already contains the BIOS boot sector and
long-mode transition. The generator resolves glue against that assembly, concatenates into
`kernel.flat.asm`, and assembles **one flat binary** — it never tries to link a separate ELF
object into a flat image.

## Boot platforms

| `target.boot` | Artifact | Loader | Notes |
|---|---|---|---|
| `long64` | `bundle/kernel.img` | BIOS (flat) | `lowlc -f flat` emits the boot sector + long-mode transition. Glue concatenated into `kernel.flat.asm`. |
| `multiboot2` | `bundle/kernel.elf` | GRUB | `mb2_entry` shim builds a 4 GiB identity map, enters long mode, calls `kernel_main(info, magic)`. `make iso` builds a rescue ISO. |
| `busybox` | `kernel.elf` + `initramfs.cpio` | GRUB + initramfs | Same as multiboot2, plus a **newc** archive written in pure Python (`--busybox`) and a GRUB `module2` line. |
| `native` | `bundle/lowlboot.img` | **lowlboot** (new) | Two-stage native loader: MBR stage 1 → stage 2 (E820, A20, kernel load) → BIOS-style handoff. |
| `hosted` | `bundle/kernel.hosted` | POSIX ELF | CI self-tests. Console goes to a ring buffer; adapters link `bridge_linux.o`. |

**lowlboot image layout:** `stage1 (512 B) | stage2 (8 sectors) | kernel.img`, with
`KERNEL_LBA = 9`. Stage 2 collects E820 to `0x9000` (count at `0x8FF0`), enables A20, loads
the kernel, and jumps to `0x7C00` with `DL` = boot drive.

## Requirements

| Requirement | Why |
|---|---|
| **Python 3.10+** | The generator. |
| **PyYAML** | Definition parsing and `new` scaffolding. |
| **`lowlc.py`** | The LOWL compiler — separate repo [`amatarazzoconsulting/lowl`](https://github.com/amatarazzoconsulting/lowl). |
| **`nasm`** | Assembles glue, boot shims, and flat/ELF output. |
| **`ld`**, **`cc`** | Linking; `cc` only for hosted adapter bridges. |
| `qemu-system-x86_64` | Bring-up and verification. |
| `grub-mkrescue` + `xorriso` | Optional — ISO creation. |
| static `busybox` | Optional — the `busybox` boot platform. |

`lowlc.py` is located via `--lowlc`, `$LOWLC`, `../lowl/lowlc.py`, `./lowlc.py`, or `$PWD/lowlc.py`.

## Install

```bash
git clone https://github.com/amatarazzoconsulting/gen_lowl_kernel.git
git clone https://github.com/amatarazzoconsulting/lowl.git
cd gen_lowl_kernel
python3 -m pip install pyyaml
sudo apt install nasm qemu-system-x86 xorriso grub-pc-bin   # Debian/Ubuntu
```

## Quick start

```bash
# 1. List discovered templates
python3 gen_lowl.py templates --templates ./templates

# 2. Scaffold a definition
python3 gen_lowl.py new nebula.yaml --profile desktop

# 3. Inspect the generated build without invoking toolchains
python3 gen_lowl.py build nebula.yaml --templates ./templates \
        --lowlc ../lowl/lowlc.py --dry-run

# 4. Real build
python3 gen_lowl.py build nebula.yaml --templates ./templates \
        --lowlc ../lowl/lowlc.py --out out

# 5. Run it
cd out/build && make run
```

Emit-only (no toolchain needed at all):

```bash
python3 gen_lowl.py build nebula.yaml --emit-only --out out
ls out/build/modules/          # every rendered LOWL module
cat out/build/kernel.lowl      # the single translation unit
```

Unit tests and the cross-boot build matrix:

```bash
python3 -m unittest discover -s tests -v
python3 tools/build_matrix.py --definition nebula.yaml \
        --lowlc ../lowl/lowlc.py --out out/build-matrix
```

---

## Examples

Ten worked definitions. Each is complete and passes validation as written.

### 1. Minimal — smallest bootable kernel

```yaml
schema: genlowl/v1
name: tiny
version: 0.1.0
profile: minimal
target: {boot: long64, memory_mb: 16}
kernel: {posix: false, bringup: minimal, paging: false}
display: {server: headless}
```

```bash
python3 gen_lowl.py build tiny.yaml --dry-run
```

### 2. Desktop — NVMe + WiFi + Bluetooth, graphical

```yaml
schema: genlowl/v1
name: aurora
version: 0.4.0
profile: desktop
target: {boot: multiboot2, memory_mb: 256, smp: 2, boot_timeout: 5}
display: {server: ui, fb: {width: 1920, height: 1080, bpp: 32}}
kernel: {posix: true, bringup: full, preempt: true, heap_mb: 16}
net: {enabled: true}
drivers:
  model: native
  devices:
    - {id: nvme0, class: nvme, transport: pcie}
    - {id: wlan0, class: wifi}
    - {id: bt0,   class: bt, transport: uart}
  bt: {uart: "0x2F8"}
```

```bash
python3 gen_lowl.py build aurora.yaml --out out
cd out/build && make iso && qemu-system-x86_64 -m 256 -smp 2 -cdrom ../bundle/kernel.iso
```

### 3. Headless server — GenContainer on the LLVM lane

```yaml
schema: genlowl/v1
name: nebula-srv
version: 1.0.0
profile: server
target: {boot: multiboot2, memory_mb: 512, smp: 4}
execution: {mode: hybrid, default_runtime: llvm}
drivers:
  devices:
    - {id: nvme0, class: nvme, transport: pcie}
services:
  - name: gencontainer
    tier: 2
    caps: [fs.read, fs.write, data.query, net.server]
    exec: vm
    runtime: llvm
  - name: gen_webserver
    tier: 2
    caps: [fs.read, net.server, ipc.send, ipc.recv]
    exec: vm
    runtime: llvm
security:
  quotas: {default: {cpu_pct: 25, mem_mb: 128}}
```

### 4. Robot — EDF scheduling with a watchdog

```yaml
schema: genlowl/v1
name: rover
version: 0.2.0
profile: robot
target: {boot: long64, memory_mb: 64}
kernel: {scheduler: edf, watchdog_ms: 500, tick_hz: 2000}
services:
  - {name: motion_ctrl, tier: 1, caps: [dev.io], priority: 250, deadline_ms: 5, exec: aot}
  - {name: telemetry,   tier: 3, caps: [ai.telemetry, net.client], priority: 50}
```

### 5. Industrial — immutable system tree, revoking dormancy

```yaml
schema: genlowl/v1
name: oven
version: 0.9.0
profile: industrial
security:
  secure_boot: true
  sandbox: {default: confined}
  dormancy: {idle_seconds: 60, action: revoke}
  directories:
    - {path: /system, mask: rx, immutable: true}
    - {path: /data,   mask: rw, quota_mb: 16384}
    - {path: /dev,    mask: rw}
```

### 6. Gaming — AVX, high tick rate, GPU

```yaml
schema: genlowl/v1
name: rig
version: 0.1.0
profile: gaming
target: {simd: avx, memory_mb: 1024, smp: 8}
kernel: {tick_hz: 2000, heap_mb: 64}
drivers:
  devices:
    - {id: gpu0,  class: gpu,  transport: pcie}
    - {id: nvme0, class: nvme, transport: pcie}
```

### 7. LLVM lane — hosted demonstration

```yaml
schema: genlowl/v1
name: lane-llvm
version: 0.1.0
profile: llvm
target: {boot: hosted}
kernel: {implementation: llvm}
execution: {mode: vm, default_runtime: llvm}
```

> `llvm` currently emits a standalone hosted demonstration IR, **not** a translation of the
> generated LOWL modules. `msil` / `jvm` are scaffolds.

### 8. Driver adapters — host-backed devices

```yaml
schema: genlowl/v1
name: adapt
version: 0.1.0
profile: adapters
target: {boot: hosted}
drivers:
  model: hybrid
  devices:
    - {id: ser0,  class: serial, backend: linux_adapter}
    - {id: blk0,  class: block,  backend: linux_adapter}
    - {id: wlan0, class: wifi,   backend: linux_adapter}
```

### 9. Cloud — virtio + busybox initramfs

```yaml
schema: genlowl/v1
name: cloudnode
version: 0.3.0
profile: cloud
target: {boot: busybox, memory_mb: 256}
net: {enabled: true}
drivers:
  devices:
    - {id: vda,  class: block, transport: virtio, mmio: "0xFE000000"}
    - {id: eth0, class: net,   transport: virtio, mmio: "0xFE000200"}
```

```bash
python3 gen_lowl.py build cloudnode.yaml --busybox /bin/busybox-static --out out
cd out/build && make iso
```

### 10. Factory pipeline — native boot, full storage stack

```yaml
schema: genlowl/v1
name: nebula-factory
version: 2.0.0
profile: factory
target: {boot: native, memory_mb: 256, smp: 2}
kernel: {bringup: full, paging: true, heap_mb: 32}
drivers:
  devices:
    - {id: nvme0, class: nvme, transport: pcie}
    - {id: ahci0, class: ahci, transport: pcie}
    - {id: usb0,  class: usb,  transport: pcie}
    - {id: bt0,   class: bt,   transport: uart}
  ahci: {sectors: 2097152}
sources:
  - {name: genetic_cipher, url: "https://github.com/amatarazzoconsulting/genetic_cipher.git"}
factory: {consumer: gen_desktop, image_stage: true}
```

```bash
python3 gen_lowl.py build factory.yaml --out out
qemu-system-x86_64 -m 256 -smp 2 -serial stdio \
  -drive file=out/bundle/lowlboot.img,format=raw
```

---

## Templates

Templates are external files. **There is no embedded fallback**: a missing template is a
hard error naming the expected file.

### Resolution order

1. `--templates DIR`
2. `$GEN_LOWL_TEMPLATES`
3. `<script_dir>/templates`
4. `<cwd>/templates`
5. `<definition_dir>/templates`

### Tree — 58 files

🟢 logic-complete · 🟡 real code, QEMU bring-up pending · 🟠 scaffold+
**NEW** = added in v0.9.0 · *(rewrite)* = replaced with a real implementation.

```text
templates/
├── core/
│   ├── runtime.lowl.tmpl          🟢  memcpy/memset/memcmp, str helpers, panic
│   ├── console.lowl.tmpl          🟢  VGA + 16550 serial, kprint/kprint_hex/dec
│   └── irq.lowl.tmpl              🟢 NEW  request_irq registry, kind-tagged dispatch
├── sched/
│   ├── defs.lowl.tmpl             🟢  Process struct, pools, states
│   ├── code.lowl.tmpl             🟢  spawn/exit/tick, quota + dormancy accounting
│   ├── priority_rr.lowl.tmpl      🟢  round-robin within priority bands
│   ├── edf.lowl.tmpl              🟢  earliest-deadline-first
│   └── watchdog.lowl.tmpl         🟢  deadline miss detection
├── mm/
│   ├── bitmap.lowl.tmpl           🟢 (rewrite) pages, contiguous runs, dma_alloc_pages,
│   │                                    mm_reserve/mm_add_region firmware-map hooks
│   ├── heap.lowl.tmpl             🟢 NEW  kalloc/kfree/krealloc, boundary tags + footers
│   └── paging.lowl.tmpl           🟡 (rewrite) 4-level walker, 2 MiB identity bootstrap,
│                                          map/unmap/translate, mmap_sys, vm_pf
├── security/
│   ├── policy.lowl.tmpl           🟢  capability constants, directory rules, dormancy
│   ├── secboot.lowl.tmpl          🟡  measured/secure boot gate
│   └── sandbox.lowl.tmpl          🟢  confinement defaults
├── drivers/
│   ├── plane.lowl.tmpl            🟢  DeviceDriver base + serial/stub/adapter classes,
│   │                                  registry, probe/start (+ driver_control appended)
│   ├── drvblob.lowl.tmpl          🟡  sealed driver blob loader
│   ├── nvme.lowl.tmpl             🟡 NEW  admin + IO queue pair, identify, PRP1/2/list DMA,
│   │                                    MSI-X, chunked xfer, NvmeDriver
│   ├── ahci.lowl.tmpl             🟠 NEW  port bring-up, CLB/FB/CT, FIS DMA xfer
│   └── xhci.lowl.tmpl             🟠 NEW  DCBAA/ERST/event+cmd rings, port reset
├── fs/
│   ├── vfs.lowl.tmpl              🟢 NEW  INode + FileObj + ops vector, path walk,
│   │                                    open/read/write/close/lseek/stat/fstat/getdents64/
│   │                                    ioctl/dup/pipe
│   ├── ramfs.lowl.tmpl            🟢 (rewrite) 16×4 KiB chunked growable files, real dirs
│   ├── devfs.lowl.tmpl            🟢 NEW  /dev char nodes → driver ids, block nodes → block ids
│   ├── pipe.lowl.tmpl             🟢 NEW  4 KiB rings, cooperative blocking, EPIPE
│   ├── block.lowl.tmpl            🟡 (rewrite) LBA registry, 512e/4Kn translation, bounce
│   │                                    DMA, MBR + GPT partition discovery
│   └── cpio.lowl.tmpl             🟢 NEW  newc initramfs → ramfs
├── runtime/
│   └── host.lowl.tmpl             🟢  runtime bindings, exec_dispatch, vm.exec gate
├── bus/
│   ├── pci.lowl.tmpl              🟢  legacy CF8/CFC enumeration
│   ├── acpi.lowl.tmpl             🟡 NEW  RSDP → XSDT → MCFG (ECAM) + MADT (LAPIC/IOAPIC/topology)
│   ├── pcie.lowl.tmpl             🟡 NEW  ECAM config space, BAR probing, capability walk, MSI-X
│   └── virtio.lowl.tmpl           🟡 (rewrite) legacy-MMIO split virtqueue, blk + net
├── arch/
│   ├── entry.lowl.tmpl            🟡 (rewrite) named exceptions, vm_pf recovery, APIC EOI,
│   │                                    device vector routing
│   ├── cpuid.lowl.tmpl            🟡 NEW  feature detection; rdmsr64/wrmsr64/irq_save/rdtsc64
│   ├── apic.lowl.tmpl             🟡 NEW  LAPIC (MMIO or x2APIC MSR), IOAPIC routing,
│   │                                    PIT-ch2-calibrated LAPIC timer
│   └── smp.lowl.tmpl              🟡 (rewrite) INIT-SIPI-SIPI + glue AP trampoline
├── display/
│   ├── fb.lowl.tmpl               🟢 (rewrite) Multiboot2 framebuffer aware + page mapping
│   └── kms.lowl.tmpl              🟠  mode-setting scaffold
├── input/
│   └── input.lowl.tmpl            🟢  PS/2 scancode ring
├── net/
│   ├── net.lowl.tmpl              🟡 (rewrite) netif registry, Ethernet/ARP/IPv4/ICMP/UDP,
│   │                                    AF_INET dgram, socket syscall dispatch, TLS hook
│   ├── unix.lowl.tmpl             🟢 NEW  AF_UNIX stream/dgram, bind/listen/accept backlog,
│   │                                    socketpair, shutdown, ring buffers
│   ├── wifi.lowl.tmpl             🟡 NEW  802.11 MAC: scan/auth/assoc/RSNA, mgmt frame
│   │                                    build+parse, EAPOL state, 802.11↔802.3 translation
│   └── bt.lowl.tmpl               🟡 NEW  HCI H4 over UART, command/event engine, BR/EDR
│                                          inquiry + LE scan, ACL/L2CAP/ATT
├── personality/
│   └── posix.lowl.tmpl            🟢 (rewrite) Linux x86-64 syscall table
├── service/
│   └── supervisor.lowl.tmpl       🟢  service health + restart accounting
├── main/
│   ├── bare.lowl.tmpl             🟢  bare-metal body (+ net/bt poll in idle loop)
│   ├── hosted.lowl.tmpl           🟢  hosted body
│   └── kernel_main.lowl.tmpl      🟢  entry (+ MB2 args, new init ordering)
├── glue/
│   ├── arch.asm.tmpl              🟢  GDT/IDT/TSS/PIC/PIT/EFER/syscall + ISR stubs
│   │                                  (extended: exceptions 1–20, device vectors)
│   ├── cpu.asm.tmpl               🟡 NEW  rdmsr/wrmsr/cpuid/irq_save/invlpg/cr3/rdtsc
│   │                                  + 16→32→64-bit AP trampoline
│   └── adapter.asm.tmpl           🟢  6-slot driver shim dispatch
├── bridge/
│   ├── linux.c.tmpl               🟢  hosted Linux adapter bridge
│   └── windows.c.tmpl             🟢  hosted Windows adapter bridge
├── link/
│   └── link.ld.tmpl               🟢  Multiboot2 ELF64 link contract
└── boot/
    ├── grub.cfg.tmpl              🟢 (rewrite) tokenized, serial console, module2
    ├── multiboot2_entry.asm.tmpl  🟡  i386 → long-mode shim
    ├── mb2info.lowl.tmpl          🟡 NEW  memory map / framebuffer / module tag parsing
    ├── lowlboot_stage1.asm.tmpl   🟠 NEW  512-byte MBR, INT 13h stage-2 load
    ├── lowlboot_stage2.asm.tmpl   🟠 NEW  E820, A20, kernel load + BIOS-style handoff
    └── busybox/
        └── init.sh.tmpl           🟢 NEW  initramfs /init (mounts, mdev, switch_root)
```

### Token substitution

Each template carries `@@TOKEN@@` placeholders filled by `Emitter.tok()`. **An unresolved
token after substitution is a hard error.**

| Group | Tokens |
|---|---|
| Identity | `NAME` `VERSION` `PROFILE` `TOOLVER` `BOOT` `IMPL` `EXEC` `ENTRY_ATTR` |
| Console | `CONSOLE_MODE` `CONSOLE_SERIAL` |
| Memory | `MM_WORDS` `MM_PAGES` **`HEAP_MB`** |
| Processes | `MAX_PROCS` `KSTACK_SIZE` `KSTACK_BYTES` |
| Scheduling | `SCHED_KIND` `PIT_DIV` **`TICK_HZ`** `WATCHDOG_TICKS` `WATCHDOG_TICK_CALL` |
| Security | `CAP_CONSTS` `CAP_NAME_SWITCH` `MAX_DIRS` `DORMANCY_TICKS` `DORMANCY_ACTION` `DORMANCY_TEST_TICKS` `CPU_QUOTA_TICKS` `MEM_QUOTA_PAGES` `SECBOOT` `SANDBOX_CONF` |
| Drivers | `MAX_DRIVERS` **`BT_UART`** **`AHCI_SECTORS`** |
| Display | `FB_ADDR` `FB_W` `FB_H` `FB_BPP` |
| Net / SMP | `NET_ENABLED` `SMP` |
| Runtime | `SYS_EXEC` `RUNTIME_INIT` |
| Boot | **`KERNEL_MAIN_ARGS`** **`MB2_PARSE`** **`BOOT_TIMEOUT`** **`GRUB_MODULES`** |
| Composition | `INIT_CALLS` `DRIVERS_INIT` `MAIN_BODY` `ARCH_INIT` `DISPLAY_INIT` **`NET_POLL`** |
| lowlboot (build-time) | `STAGE2_SECTORS` `KERNEL_LBA` `KERNEL_SECTORS` |

Bold = new in v0.9.0.

### Editing templates

- Keep generated LOWL inside `lowlc` v2.1.0's implemented subset. Privileged and indirect
  work belongs in NASM glue.
- **Class vtable pointers are only written by `.new()`** — construct driver classes in
  `kernel_main` scope (that is what `DRIVERS_INIT` emits). Static/global class instances
  without a constructor call have no vptr.
- **`mmio_ptr<T>` is not yet volatile** in v2.1. Keep device polling reads inside helper
  functions called per iteration so they are never hoisted.
- Gated-off layers get **weak stubs** appended to the `tables` module so the always-emitted
  modules keep a closed symbol set. If you add a cross-layer call, add its stub to `STUBS`.

## CLI reference

```
gen_lowl.py <command> [options]
```

| Command | Purpose |
|---|---|
| `templates` | Print the resolved templates root and every discovered template. |
| `new FILE` | Scaffold a definition from a profile. |
| `build FILE` | Validate → emit → compile → assemble → link → sources → bundle. |

**`new`**

| Flag | Default | Meaning |
|---|---|---|
| `--profile NAME` | `minimal` | Preset: `minimal` `desktop` `server` `robot` `industrial` `gaming` `llvm` `adapters` `cloud` `factory` |
| `--name NAME` | file stem | Kernel name stamped into the banner. |
| `--force` | off | Overwrite an existing file. |

**`build`**

| Flag | Default | Meaning |
|---|---|---|
| `--templates DIR` | resolution order | Templates root. |
| `--boot MODE` | from YAML | Override: `long64` `hosted` `multiboot2` `busybox` `native`. |
| `--out DIR` | `out` | Bundle + sources destination. |
| `--work DIR` | `<out>/build` | Intermediate build directory. |
| `--lowlc PATH` | auto-discovered | Path to `lowlc.py`. |
| `--ld`, `--cc` | `ld`, `cc` | Toolchain overrides. |
| `--busybox PATH` | — | Static busybox binary; writes `initramfs.cpio` in pure Python. |
| `--dry-run` | off | Print every stage command without executing. |
| `--emit-only` | off | Render templates and write the bundle skeleton; no toolchain. |
| `--no-makefile` | off | Skip generating `build/Makefile`. |

Exit codes: `0` success · `1` toolchain stage failure · `2` definition/template error.

## YAML reference

```yaml
schema: genlowl/v1          # required, exact
name: nebula                # [A-Za-z0-9_.-]+
version: 0.1.0
profile: desktop
```

| Key | Type | Default | Notes |
|---|---|---|---|
| `target.boot` | enum | `long64` | See [Boot platforms](#boot-platforms). |
| `target.memory_mb` | int ≥ 4 | `64` | Drives `MM_PAGES`/`MM_WORDS`. |
| `target.stack` | int | `16384` | Boot stack for `#[entry]`. |
| `target.simd` | enum | `sse` | `sse` \| `avx` \| `avx512`. |
| `target.smp` | int ≥ 1 | `1` | >1 enables INIT-SIPI-SIPI AP bring-up. |
| `target.boot_timeout` | int | `3` | GRUB menu timeout. |
| `target.initramfs` | bool | `false` | Force initramfs on non-busybox boots. |
| `kernel.implementation` | enum | `lowl` | `lowl` \| `llvm` \| `msil` \| `jvm`. |
| `kernel.scheduler` | enum | `priority_rr` | `priority_rr` \| `edf`. |
| `kernel.tick_hz` | int ≥ 1 | `1000` | PIT divisor + LAPIC timer calibration. |
| `kernel.max_procs` | int ≥ 1 | `32` | Process pool + kernel stack pool. |
| `kernel.max_drivers` | int | `16` | Driver plane slots. |
| `kernel.paging` | bool | `true` | Auto-forced `true` for nvme/ahci/usb/pcie. |
| `kernel.posix` | bool | `true` | Emits the syscall personality; implies `net_on`. |
| `kernel.bringup` | enum | `full` | `minimal` \| `full`. `full` enables arch/ACPI/APIC/SMP. |
| `kernel.preempt` | bool | `true` | Quota-driven preemption. |
| `kernel.watchdog_ms` | int | `0` | >0 emits the watchdog module. |
| `kernel.heap_mb` | int ≥ 1 | `8` | Kernel heap arena (contiguous run). |
| `execution.mode` | enum | `aot` | `aot` \| `vm` \| `hybrid`. |
| `execution.default_runtime` | enum | `lowl` | Default lane for services. |
| `display.server` | enum | `headless` | `headless` \| `ui`. |
| `display.fb.{width,height,bpp}` | int | 1920×1080×32 | Overridden by MB2 framebuffer tag when present. |
| `net.enabled` | bool | `false` | Also implied by POSIX, wifi/net classes, or `net.*` caps. |
| `security.secure_boot` | bool | `false` | Secure-boot gate. |
| `security.sandbox.default` | enum | `open` | `open` \| `confined`. |
| `security.dormancy.idle_seconds` | int | `0` | 0 disables dormancy. |
| `security.dormancy.action` | enum | `freeze` | `freeze` \| `throttle` \| `revoke`. |
| `security.quotas.default.{cpu_pct,mem_mb}` | int | 50 / 16 | Per-process defaults. |
| `security.directories[]` | list | `/` rwx | `{path, mask: rwx, immutable, quota_mb}`; longest-prefix wins. |
| `drivers.model` | enum | `native` | `native` \| `hybrid` \| `linux_adapter` \| `windows_adapter`. |
| `drivers.devices[]` | list | `[]` | See below. |
| `drivers.bt.uart` | hex str | `0x2F8` | Bluetooth HCI UART base. |
| `drivers.ahci.sectors` | int | `2097152` | Capacity until IDENTIFY lands. |
| `services[]` | list | `[]` | `{name, tier, uid, priority, deadline_ms, caps[], exec, runtime}`. |
| `sources[]` | list | `[]` | `{name, url, ref}` — git repos resolved into `out/sources/`. |
| `factory` | map | `{}` | Passed through to `bundle/factory.json`. |

## Devices: classes, transports, backends

Each device needs a unique `id` (`[A-Za-z0-9_.-]+`) and a `class`. Driver plane ids are
assigned `1..N` in declaration order.

**Classes**

| Class | Driver | Registers |
|---|---|---|
| `serial` | `SerialDriver` (16550) | `/dev/<id>` char node |
| `nvme` | `NvmeDriver` | block id **64** → `/dev/nvme0n1` + partitions |
| `ahci` | `AhciDriver` | block id **65** → `/dev/sda` |
| `block` | stub / adapter, or virtio | virtio-blk → block id **70** → `/dev/vda` |
| `net` | adapter or virtio-net | netif index |
| `wifi` | `WifiDriver` | netif (kind 3) + `/dev/<id>` |
| `bt` | `BtDriver` | `/dev/<id>`, IRQ 50 |
| `usb` | `XhciDriver` | controller substrate |
| `gpu` | `kms` scaffold | display plane |
| `input` | input module | scancode ring |
| `bus` | enumeration only | — |

**Transports:** `none` · `pci` (legacy CF8/CFC) · `pcie` (ECAM via MCFG) · `virtio`
(legacy MMIO; `mmio` defaults to `0xFE000000 + i*0x200`) · `usb` · `uart`.
`nvme`/`ahci` require `pci`/`pcie`/`none`; `virtio` requires class `block`/`net`/`gpu`/`input`.

**Backends:** `native` (generated LOWL driver) · `linux_adapter` · `windows_adapter`
(6-slot shim through `drv_call`, hosted builds link the C bridge).

**Interrupt vectors:** timer 32 · keyboard 33 · device vectors 40+ · NVMe MSI-X **48** ·
AHCI **49** · Bluetooth **50**.

## Execution modes & runtime lanes

Three execution modes, system-wide and per service: **`aot`**, **`vm`**, **`hybrid`**.

| Lane | Status |
|---|---|
| `lowl` | 🟢 The native compiler path. Production. |
| `llvm` | 🟡 Standalone hosted demonstration IR — **not** a translation of generated LOWL modules. |
| `msil` | 🟠 Scaffold until the runtime substrate is implemented. |
| `jvm` | 🟠 Scaffold until the runtime substrate is implemented. |

`hybrid` combines selected runtime-lane metadata with the LOWL kernel path. The kernel emits
a `runtime_host` module gated by the **`vm.exec`** capability; `exec_dispatch()` routes a
service to its bound lane.

## Driver adapter model

```
DeviceDriver (abstract)
├── SerialDriver          native 16550
├── NvmeDriver            native NVMe
├── AhciDriver            native SATA
├── WifiDriver            native 802.11 MAC (shim optional)
├── BtDriver              native HCI/UART
├── XhciDriver            native USB controller
├── StubDriver            placeholder
├── LinuxAdapterDriver    6-slot shim → bridge_linux.c
└── WindowsAdapterDriver  6-slot shim → bridge_windows.c
```

Slots: `0 probe · 1 start · 2 stop · 3 read · 4 write · 5 control`. `drv_call()` marshals
arguments through LOWL statics, then `call lowl_drv_call` in `glue/adapter.asm`.
`drivers/drvblob` loads sealed blobs (`LOWLDRV1` magic) into a shim table.

## Security model

**Capabilities** — one bit each, checked before every privileged operation:

| Bit | Cap | Bit | Cap | Bit | Cap |
|---|---|---|---|---|---|
| 0 | `fs.read` | 7 | `input.read` | 14 | `ipc.send` |
| 1 | `fs.write` | 8 | `proc.spawn` | 15 | `ipc.recv` |
| 2 | `fs.exec` | 9 | `proc.manage` | 16 | `mem.map` |
| 3 | `net.client` | 10 | `sys.admin` | 17 | `drv.load` |
| 4 | `net.server` | 11 | `crypto.use` | 18 | `vm.exec` |
| 5 | `dev.io` | 12 | `data.query` | | |
| 6 | `fb.map` | 13 | `ai.telemetry` | | |

**Directory rules** — longest-prefix match on the path, `r`/`w`/`x` mask, `immutable`
blocks writes even for uid 0, `quota_mb` caps the subtree.

**Dormancy** — after `idle_seconds`, apply `freeze` (suspend), `throttle` (halve priority),
or `revoke` (clear caps + freeze).

**Quotas** — `cpu_pct` becomes a tick budget; exceeding it demotes the process to READY.
`mem_mb` becomes a page quota enforced by `mm_alloc_for()`.

**Crypto** — `crypto.use` gates the gcgen hooks: TLS record layer (`tls_record_encrypt`)
and WPA2 MIC/PRF (`wifi_crypto_mic`). Both currently return `-ENOSYS` pending the
[genetic_cipher](https://github.com/amatarazzoconsulting/genetic_cipher) bridge.

## POSIX personality

Linux x86-64 syscall numbers, dispatched through `lowl_syscall_entry` (`syscall`/`sysret`):

| # | Call | # | Call | # | Call |
|---|---|---|---|---|---|
| 0 | `read` | 33 | `dup2` | 50 | `listen` |
| 1 | `write` | 35 | `nanosleep` | 53 | `socketpair` |
| 2 | `open` | 39 | `getpid` | 60 | `exit` |
| 3 | `close` | 41 | `socket` | 63 | `uname` |
| 4 | `stat` | 42 | `connect` | 72 | `fcntl` |
| 5 | `fstat` | 43 | `accept` | 217 | `getdents64` |
| 8 | `lseek` | 44 | `sendto` | 228 | `clock_gettime` |
| 9 | `mmap` | 45 | `recvfrom` | 231 | `exit_group` |
| 12 | `brk` | 48 | `shutdown` | 288 | `accept4` |
| 16 | `ioctl` | 49 | `bind` | 293 | `pipe2` |
| 22/24/32 | `pipe`/`sched_yield`/`dup` | | | | |

`AF_UNIX` = 1, `AF_INET` = 2. Inet fds are encoded `1000+idx`; Unix sockets are real VFS
file objects, so `read`/`write`/`close` work on them unchanged.

## Sources

```yaml
sources:
  - {name: genetic_cipher, url: "https://github.com/amatarazzoconsulting/genetic_cipher.git"}
  - {name: lowl, url: "https://github.com/amatarazzoconsulting/lowl.git", ref: main}
```

Cloned shallow into `out/sources/<name>`; re-runs `git pull --ff-only`. Recorded in the
manifest with resolved paths.

## Factory integration

`bundle/factory.json` is the handoff contract:

```json
{
  "kernel_bundle": "/abs/out/bundle",
  "manifest": "/abs/out/bundle/manifest.json",
  "consumed_by": ["gen_desktop.image", "gen_container", "gen_webserver"],
  "factory": {"consumer": "gen_desktop", "image_stage": true}
}
```

`gen_desktop`'s image stage verifies the SHA-384 manifest before assembling the OS image;
`gen_container` and `gen_webserver` consume the policy and lane tables.

## Bundle output

```text
bundle/
├── kernel.img | kernel.elf | kernel.hosted | lowlboot.img
├── initramfs.cpio          # busybox / initramfs boots
├── grub.cfg                # multiboot2 / busybox
├── busybox-init.sh         # the /init that went into the archive
├── manifest.json           # SHA-384 + size of every artifact
├── factory.json            # ecosystem handoff
├── policy/policy.json      # directories, dormancy, quotas, caps
├── tables/services.json    # resolved services
└── lanes/runtime.json      # exec mode + per-service lane bindings
```

## Verification & bring-up

```bash
# Hosted CI self-tests (no QEMU)
python3 gen_lowl.py build ci.yaml --boot hosted --out out && ./out/bundle/kernel.hosted

# Unit tests + cross-boot matrix
python3 -m unittest discover -s tests -v
python3 tools/build_matrix.py --definition nebula.yaml --lowlc ../lowl/lowlc.py --out out/matrix

# NVMe bring-up
qemu-system-x86_64 -m 512 -smp 2 -serial stdio -kernel out/bundle/kernel.elf \
  -drive file=disk.img,if=none,id=n0 -device nvme,drive=n0,serial=deadbeef

# virtio block + net
qemu-system-x86_64 -m 256 -serial stdio -kernel out/bundle/kernel.elf \
  -drive file=disk.img,if=virtio -netdev user,id=e0 -device virtio-net,netdev=e0

# Native lowlboot
qemu-system-x86_64 -m 256 -smp 2 -serial stdio \
  -drive file=out/bundle/lowlboot.img,format=raw
```

Expected serial trace:

```
nebula v0.4.0 (desktop/multiboot2/lowl/aot) gen_lowl 0.9.0
[mm] pages free: 65024
[cpu] apic=1 x2apic=1 nx=1
[acpi] cpus=2 ecam=0xB0000000
[pcie] functions: 7
[apic] up x2=1 timer=…
[smp] online: 2
[nvme] ns1 sectors=… secsz=512 msix=1
[net] up; interfaces: 1
[wifi] mac layer up
[bt] hci up bdaddr=…
[drv] probed: 3
[ok] nebula up
```

## Bring-up notes & known gaps

Honest status — these are the edges, not hidden:

1. **Device vector gates.** `glue/arch.asm` currently installs gates for vectors 40–47.
   NVMe (48), AHCI (49) and BT (50) need `%rep 16` (40–55) in **both** the `ISR_NOERR` and
   `SET_GATE` loops. Polled paths work regardless; the handlers are advisory today.
2. **`mmio_ptr` is not volatile** in lowlc v2.1 — device polling reads are wrapped in helper
   functions so they are never hoisted. A compiler-side volatile fix is the clean solution.
3. **Static class vtables** are only emitted via `.new()`. Driver classes are constructed in
   `kernel_main` scope; VFS/net use kind-tagged dispatch tables until this lands.
4. **AHCI IDENTIFY** (PIO data-in) is pending — capacity comes from `drivers.ahci.sectors`.
5. **xHCI enumeration** is pending — the Bluetooth USB transport returns `-ENOSYS`; use UART.
6. **WPA2 MIC/PRF and TLS records** need the gcgen bridge (`crypto.use` hooks are in place).
7. **TCP and ring-3 ELF execution** are pending. The busybox `/init` is mounted and parsed,
   but userland runs under the VM lane until ring-3 lands.
8. **lowlboot handoff** assumes the `-f flat` boot sector honors a preloaded image at
   `0x7C00` with a valid `DL`; if it re-reads via INT 13h it needs a small `lowl` patch.
9. **Block writes require device-sector alignment** (no read-modify-write yet); unaligned
   reads stage through the bounce buffer.
10. **Async NVMe completion routing** is pending — the submit path polls.

## Roadmap

- [ ] Extend glue device gates to 40–55; wire async NVMe completion routing
- [ ] AHCI IDENTIFY + xHCI device enumeration; Bluetooth USB transport
- [ ] gcgen bridge: AES-256-GCM TLS records, HMAC-SHA-384 WPA2 MIC/PRF
- [ ] TCP state machine; AF_INET stream sockets
- [ ] Ring-3 ELF loader → real busybox userland
- [ ] Read-modify-write for unaligned block writes; page cache
- [ ] `lowl`: volatile `mmio_ptr`, static class vtables → collapse dispatch tables into
      true `file_operations`
- [ ] LLVM as a real backend for generated LOWL modules; MSIL/JVM substrates
- [ ] eBPF/sched_ext-style in-kernel policy tailoring (parity with `gen_kernel`)

## License

MIT — (c) 2026 Anthony Matarazzo. See [LICENSE](LICENSE).

LOWL and `lowlc` are MIT-licensed in [`amatarazzoconsulting/lowl`](https://github.com/amatarazzoconsulting/lowl).
