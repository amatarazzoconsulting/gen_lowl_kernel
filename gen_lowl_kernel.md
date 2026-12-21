
## Complete manual

The manual is embedded (`gen_lowl manual` prints it) and reproduced here in full:

```
gen_lowl v0.3.0 -- NEBULA OS kernel factory (LOWL / Intel x86-64)
====================================================================
PIPELINE  YAML(genlowl/v1) -> profile merge -> validate -> emit LOWL+glue
          -> lowlc -> nasm -> (ld/cc) -> smoke -> gcgen sign -> bundle/
BOOT LANES
  long64     BIOS stage1 -> protected -> long mode -> kernel_main (nasm -f bin)
  hosted     kernel logic as a Linux process; exit code = self-test failures
  multiboot2 GRUB ELF (experimental; needs 32->64 trampoline in lowlc)
PHASES EMITTED
  A  context switch + preemption; paging + address spaces + mmap
  B  VFS + block layer + ramfs; POSIX read/write/open/close wired to VFS
  C  PCI enumeration + virtio-blk + drvblob adapter loader
  D  net (eth/ARP/IPv4/UDP/TCP-lite) + TLS(genetic_cipher) + secure boot + sandbox
  E  SMP/APIC + KMS framebuffer + service supervisor
VERIFICATION TIERS
  green  base kernel, IDT/SYSCALL glue, adapter dispatch (validated earlier)
  yellow ctx-switch, paging, ramfs, PCI, virtio (real code; QEMU bring-up needed)
  orange full TCP/TLS, NVMe, SMP, KMS (functional-minimal / scaffold)
SUBSYSTEMS & CAPS
  capabilities(u64 mask), directory ACLs(longest-prefix, immutable), quotas,
  dormancy(freeze/throttle/revoke), sandbox(seccomp-like), secure boot(gcgen).
ADAPTERS
  One DeviceDriver vtable; native / linux_adapter / windows_adapter backends.
  Dispatch via 6-slot shim + NASM glue (lowl_drv_call). Hosted uses C bridges
  (bridge_linux.c / bridge_windows.c). Bare-metal uses lowl.drvblob/v1 blobs.
COMMANDS
  new, validate, plan, emit, build, profiles, caps, pack-drvblob, manual, schema
BUILD
  python3 gen_lowl.py build kernel.yaml --boot hosted   # CI self-tests
  python3 gen_lowl.py build kernel.yaml                 # long64 image
  make -C <name>.build run                              # QEMU
BRING-UP (QEMU)
  qemu-system-x86_64 -drive format=raw,file=bundle/kernel.img -serial stdio -m 64
  qemu-system-x86_64 -d int,cpu_reset -no-reboot ...      # debug exceptions
NOTES
  Generated LOWL stays in lowlc v2.1.0 implemented subset. Privileged/indirect
  work is NASM glue resolved against kernel.asm labels; no compiler edits.
```

## YAML input format

Full schema is embedded (`gen_lowl schema` prints it). Key additions over v0.1: `kernel.bringup/preempt/paging/quantum_ms`, `target.smp`, `display.fb`, `fs`, `net`, `build.cc`, and caps `ipc.send/recv`, `mem.map`, `drv.load`. See the `YAML_SCHEMA` block in the file above for every key with inline comments.

## Production usage

```bash
pip install pyyaml
# 1. Scaffold + inspect
python3 gen_lowl.py new aurora.yaml --profile desktop
python3 gen_lowl.py plan aurora.yaml
python3 gen_lowl.py schema            # full YAML reference
python3 gen_lowl.py manual            # full manual

# 2. CI lane (fast, no hardware): builds + runs kernel self-tests
python3 gen_lowl.py build aurora.yaml --boot hosted
#    exit code = number of failed self-tests (0 = pass)

# 3. Bare-metal image (full bring-up: arch glue + phases C/E)
python3 gen_lowl.py build aurora.yaml --boot long64
make -C aurora.build run              # QEMU, serial on stdio

# 4. Adapter backing
python3 gen_lowl.py pack-drvblob driver.bin --base 0x100000 \
    --offsets 0x0,0x40,0x80,0xC0,0x140,0x1C0 -o driver.drvblob

# 5. Signed bundle for gen_desktop image stage
python3 gen_lowl.py build aurora.yaml \
    --set build.sign.tool=gcgen \
    --set 'build.sign.command={base}/gcgen sign {artifact} {output}'
#    bundle/ holds kernel.img, manifest.json (SHA-384), policy/, tables/
```

## Honest bring-up checklist (what to verify per phase in QEMU)

- **A:** confirm timer IRQ0 fires (`irq_ticks` increments), `lowl_ctx_switch` swaps stacks without faulting; then enable CR3 paging and check identity map + a user mapping.
- **B:** `vfs_open/write/read/close` round-trip (already in hosted self-tests); extend to ext2/FAT32 by implementing the `fs.type` readers.
- **C:** `pci_enumerate` prints real vendor IDs under QEMU (`-device virtio-blk-pci`); finish virtio queue setup for actual block I/O.
- **D:** complete the TCP state machine + wire `tls_record_encrypt` to genetic_cipher; make `secboot_verify` actually check gcgen signatures.
- **E:** AP startup (INIT-SIPI-SIPI), IO-APIC routing, KMS modeset, supervisor restart logic.

Two things I'd flag for you: the **orange-tier subsystems are scaffolds, not finished drivers/stacks** — they're structured so you (or the next session) can fill them in against QEMU, and I've been explicit rather than claiming a done OS. And since I couldn't run the sandbox this turn, please run the **hosted lane first** (`--boot hosted`) as the smoke gate before trusting a bare-metal image.

Want me to take one orange-tier item to fully functional next — e.g., finish the **virtio-blk queue** so Phase C does real disk I/O, or complete the **TCP state machine + genetic_cipher TLS** for Phase D?
