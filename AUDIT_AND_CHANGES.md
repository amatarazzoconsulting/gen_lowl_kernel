# gen_lowl_kernel v0.6.0 — implementation and verification report

## Scope

This update is limited to `gen_lowl_kernel`. It does not modify the LOWL compiler. The supplied `lowlc.py` is used as a dependency to compile generated source.

## Implemented changes

1. **Long64 flat image integration**
   - Architecture glue is inserted before LOWL's `image_end` padding marker.
   - This corrects a serious prior defect: the stage-1 BIOS loader computes `IMAGE_SECTORS` from `image_start..image_end`; glue appended after `image_end` was present in the file but never loaded by stage 1.
   - Glue section and external declarations are removed for the flat-image single translation unit.

2. **Multiboot2 boot and linker contract**
   - Added `templates/boot/multiboot2_entry.asm.tmpl`.
   - Emits a Multiboot2 header with checksum and end tag.
   - Adds a 32-bit protected-mode entry, 4 GiB identity map using 2 MiB pages, PAE/EFER long-mode enablement, a 64-bit GDT, stack, and call to `kernel_main`.
   - LOWL kernel and architecture glue are assembled as one ELF64 translation unit.
   - Linker script now has `ENTRY(mb2_entry)`, keeps `.multiboot` first, and aligns loadable sections.
   - Build-time ELF validation checks ELF64/x86-64, Multiboot2 magic within the first 32 KiB, checksum, end tag, and nonzero entry point. If `grub-file` is available, it is also invoked.

3. **Configuration-driven module selection**
   - Headless display omits framebuffer and KMS modules.
   - Non-headless display selects the framebuffer provider.
   - GPU plus non-headless display selects KMS.
   - Block devices select the block layer.
   - `transport: virtio` selects the VirtIO template.
   - Network enablement, network devices, or `net.*` service capabilities select the network module and its initialization.
   - Only RAMFS is accepted as a filesystem type; unsupported ext2/FAT32 selections are rejected.
   - Manifest records the selected filesystem, display, network state, devices, transports, and module hashes.

4. **Build matrix**
   - Added `tools/build_matrix.py`.
   - Covers hosted minimal, long64 minimal, long64 full with device selections, Multiboot2 minimal, a headless robotics profile, and Multiboot2 full with device selections.
   - The matrix always emits and compiles generated LOWL; it links when NASM and `ld` are available and can request QEMU tests.

5. **Artifact and boot-test reports**
   - Added long64 image validation: sector alignment and `0xAA55` BIOS signature.
   - Added Multiboot2 ELF validation.
   - Builds write `bundle/build-report.json` and `bundle/boot-test.json`.
   - Artifact paths, byte sizes, SHA-384 hashes, tool versions, definition hash, and template hashes are recorded.
   - `SOURCE_DATE_EPOCH` pins the manifest generation time for reproducible metadata.
   - QEMU test requires the serial ready marker `[ok] NAME up`; unavailable QEMU is recorded as unavailable, not passed.

## Tests run in this environment

- Python syntax checks: passed.
- Unit tests: **21 passed**.
- Build matrix: **6/6 rows emitted and compiled by LOWL with `--strict`**.
- Long64 full-device generated source: LOWL compiled; architecture glue composition inspected and confirmed to be before `image_end`.
- Multiboot2 full-device generated source: LOWL compiled; bootstrap and glue composition inspected.
- Headless robotics profile: LOWL compiled with the separate input module and network service selection.
- Reproducibility check: two emits with the same `SOURCE_DATE_EPOCH` produced identical `kernel.lowl`, `manifest.json`, `definition.yaml`, and security policy hashes.

## External-tool limitation

This execution environment does not contain NASM, `qemu-system-x86_64`, `grub-file`, or `grub-mkrescue`. An attempted package-index refresh timed out. Therefore:

- No actual NASM flat image was produced here.
- No ELF64 Multiboot2 kernel was assembled or linked here.
- No QEMU boot was performed here.
- No GRUB validation or ISO boot was performed here.

The build matrix correctly marks all six rows `compile-only` because NASM is missing. This is not a successful link or boot result. The build and report paths are implemented, but the final hardware/emulator verification remains pending an environment with NASM, GNU ld, and QEMU.

## Remaining implementation limitations

- RAMFS is the only supported filesystem; its existing implementation remains a small prototype.
- Native non-serial devices still bind `StubDriver`; selected modules do not imply working hardware I/O.
- VirtIO block operations, network socket operations/TLS, KMS modesetting, and SMP AP startup remain scaffolds.
- `ui`, legacy `cppux`, `wayland`, and `x11` select the kernel framebuffer provider; the corresponding user-space display server is not generated.
- LLVM/MSIL/JVM lanes are demonstration/runtime scaffolds, not alternate native kernel backends.

These limitations are surfaced in warnings and the manifest rather than described as completed functionality.
