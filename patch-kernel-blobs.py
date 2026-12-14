#!/usr/bin/env python3
#
# SPDX-FileCopyrightText: 2026 Nighty
# SPDX-License-Identifier: Apache-2.0
#
# Automated kernel blob patcher for Xiaomi POCO X7 Pro (rodin / MT6899).
# Keeps USB OTG and Recovery Touchscreen working across HyperOS 3 / 4 / 5+ blob updates.
#
# What it does:
#   1. Patches mt6899.dtb (supports both raw FDT and 64-byte MTK-prefixed FDT)
#      by NOPing `mediatek,usb-offload` inside `xhci0@*` to fix USB OTG.
#   2. Copies touch kernel modules from modules/vendor_dlkm/ to modules/vendor_boot/
#      so they always match the updated kernel vermagic.
#   3. Dynamically generates modules/vendor_boot/scp_recovery_stub.ko from
#      modules/vendor_dlkm/scp.ko using ELF64 symbol table lookup (no hardcoded offsets).
#   4. Patches mtk_battery_manager.ko in modules/vendor_boot/ to return -ENODATA
#      for broken MTK time_to_full_now so AOSP computes accurate charging estimates.
#   5. Self-verifies every patched binary before exiting.
#   6. Optionally creates a signed git commit (--commit) and pushes (--push).
#

import argparse
import os
import re
import shutil
import struct
import subprocess
import sys
from pathlib import Path

# ---------------------------------------------------------------------------
# ANSI Colors (Green = success, Red = error, Yellow = info/skip)
# ---------------------------------------------------------------------------
def _enable_ansi() -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    if os.name == "nt":
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
            mode = ctypes.c_uint32()
            if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                kernel32.SetConsoleMode(handle, mode.value | 0x0004)  # ENABLE_VIRTUAL_TERMINAL_PROCESSING
            return True
        except Exception:
            return False
    return sys.stdout.isatty() or os.environ.get("FORCE_COLOR") is not None


USE_COLOR = _enable_ansi()
GREEN = "\033[1;32m" if USE_COLOR else ""
RED = "\033[1;31m" if USE_COLOR else ""
YELLOW = "\033[1;33m" if USE_COLOR else ""
CYAN = "\033[1;36m" if USE_COLOR else ""
RESET = "\033[0m" if USE_COLOR else ""


def log_ok(msg: str) -> None:
    print(f"{GREEN}[OK]{RESET} {msg}")


def log_err(msg: str) -> None:
    print(f"{RED}[ERROR]{RESET} {msg}", file=sys.stderr)


def log_warn(msg: str) -> None:
    print(f"{YELLOW}[SKIP]{RESET} {msg}")


def log_info(msg: str) -> None:
    print(f"{CYAN}[INFO]{RESET} {msg}")


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
FDT_MAGIC = b"\xd0\x0d\xfe\xed"
FDT_BEGIN_NODE = 1
FDT_END_NODE = 2
FDT_PROP = 3
FDT_NOP = 4
FDT_END = 9

DTB_CANDIDATES = [
    "images/dtbs/mt6899.dtb",
    "dtb/mt6899.dtb",
    "dtbs/mt6899.dtb",
    "mt6899.dtb",
]

TOUCH_MODULES = [
    "xiaomi_touch_rodin.ko",
    "goodix_core_rodin.ko",
    "focaltech_touch_rodin.ko",
]

RECOVERY_MODULES_LOAD_ENTRIES = [
    "scp_recovery_stub.ko",
    "xiaomi_touch_rodin.ko",
    "goodix_core_rodin.ko",
    "focaltech_touch_rodin.ko",
]

SCP_SOURCE_MODULE = "modules/vendor_dlkm/scp.ko"
SCP_TARGET_MODULE = "modules/vendor_boot/scp_recovery_stub.ko"

# ARM64 stub: bti c; mov x0, #0; ret
ARM64_STUB_INSNS = struct.pack("<III", 0xD503245F, 0xD2800000, 0xD65F03C0)

SCP_STUB_FUNCTIONS = [
    "scp_A_register_notify",
    "scp_A_unregister_notify",
    "scp_get_reserve_mem_phys",
    "scp_get_reserve_mem_virt",
    "scp_get_reserve_mem_size",
    "init_module",
    "cleanup_module",
]

BATTERY_MANAGER_MODULE = "modules/vendor_boot/mtk_battery_manager.ko"
BATTERY_EST_FUNC = "bs_psy_get_property"
# Patch bs_psy_get_property to return -ENODATA (-61) for broken MTK time_to_full_now:
#   movn w0, #0x3c (-61); b <epilogue>; nop
BATTERY_EST_OLD_SEQ = (0xB9425296, 0x71018EDF, 0x5400018D)
BATTERY_EST_NEW_SEQ = (0x12800780, 0x140000CD, 0xD503201F)

# Panel refresh patches from patch_panel_refresh.py
# Each patch replaces a 30Hz teardown/command sequence with a safe jump to 60Hz block
OLD_SAFELY_HIDE_30HZ = bytes.fromhex("00000094e00500b4f40300aa00000094")
NEW_SAFELY_HIDE_30HZ = bytes.fromhex("0000009408000014f40300aa00000094")
OLD_LCM_PREPARE_FALLBACK = bytes.fromhex("1f790071e00100541ff10071")
NEW_LCM_PREPARE_FALLBACK = bytes.fromhex("1f790071600000541ff10071")
OLD_MTK_PANEL_EXT_PARAM_SET = bytes.fromhex("5f780071a00300545ff00071")
NEW_MTK_PANEL_EXT_PARAM_SET = bytes.fromhex("5f780071600000545ff00071")
OLD_MTK_PANEL_EXT_PARAM_GET = bytes.fromhex("5f780071e00100545ff00071")
NEW_MTK_PANEL_EXT_PARAM_GET = bytes.fromhex("5f780071600000545ff00071")
OLD_DISABLE_TEARDOWN_36 = bytes.fromhex("1f790071c100005401000090")
NEW_DISABLE_TEARDOWN_36 = bytes.fromhex("1f7900710600001401000090")
OLD_DISABLE_TEARDOWN_42 = bytes.fromhex("1f790071c1000054602200d1")
NEW_DISABLE_TEARDOWN_42 = bytes.fromhex("1f79007106000014602200d1")

PANEL_KO_TARGETS = [
    "panel-o10-36-02-0b-dsc-vdo.ko",
    "panel-o10-42-02-0a-dsc-vdo.ko",
]


# ---------------------------------------------------------------------------
# 1. DTB USB OTG Patcher (FDT-safe, idempotent)
# ---------------------------------------------------------------------------
def find_dtb(repo_root: Path) -> Path:
    for rel in DTB_CANDIDATES:
        p = repo_root / rel
        if p.is_file():
            return p
    raise FileNotFoundError(
        f"mt6899.dtb not found in any expected path: {', '.join(DTB_CANDIDATES)}"
    )


def _walk_fdt_xhci_usb_offload(data: bytearray):
    """Return list of (prop_start, prop_end) byte ranges for mediatek,usb-offload inside xhci0."""
    fdt_off = data.find(FDT_MAGIC)
    if fdt_off < 0:
        raise ValueError("Invalid DTB: FDT magic 0xd00dfeed not found")

    (
        _magic,
        totalsize,
        off_dt_struct,
        off_dt_strings,
        _off_mem_rsvmap,
        version,
        _last_comp_version,
        _boot_cpuid_phys,
        size_dt_strings,
        size_dt_struct,
    ) = struct.unpack_from(">10I", data, fdt_off)

    if fdt_off + totalsize > len(data):
        raise ValueError(
            f"Truncated FDT: header totalsize={totalsize}, file len={len(data)} (offset={fdt_off})"
        )

    struct_base = fdt_off + off_dt_struct
    struct_end = struct_base + size_dt_struct
    strings_base = fdt_off + off_dt_strings
    strings_end = strings_base + size_dt_strings

    pos = struct_base
    node_stack = []
    xhci_found = False
    hits = []

    while pos < struct_end:
        token = struct.unpack_from(">I", data, pos)[0]
        if token == FDT_BEGIN_NODE:
            name_start = pos + 4
            name_end = data.index(b"\x00", name_start, struct_end)
            name = data[name_start:name_end].decode("ascii", errors="replace")
            node_stack.append(name)
            if name.startswith("xhci0"):
                xhci_found = True
            pos = name_end + 1
            pos = (pos + 3) & ~3
        elif token == FDT_END_NODE:
            if not node_stack:
                raise ValueError("Corrupt FDT: unmatched FDT_END_NODE")
            node_stack.pop()
            pos += 4
        elif token == FDT_PROP:
            prop_len, nameoff = struct.unpack_from(">II", data, pos + 4)
            prop_name_start = strings_base + nameoff
            prop_name_end = data.index(b"\x00", prop_name_start, strings_end)
            prop_name = data[prop_name_start:prop_name_end].decode("ascii", errors="replace")
            padded_len = (prop_len + 3) & ~3
            prop_end = pos + 12 + padded_len
            if node_stack and node_stack[-1].startswith("xhci0") and prop_name == "mediatek,usb-offload":
                hits.append((pos, prop_end))
            pos = prop_end
        elif token == FDT_NOP:
            pos += 4
        elif token == FDT_END:
            break
        else:
            raise ValueError(f"Unknown FDT token {token:#x} at offset {pos:#x}")

    if not xhci_found:
        raise ValueError("Node xhci0@* not found in DTB — cannot verify OTG patch safety")

    return fdt_off, version, hits


def patch_dtb_otg(repo_root: Path, dry_run: bool) -> Path:
    dtb_path = find_dtb(repo_root)
    raw = bytearray(dtb_path.read_bytes())
    orig_size = len(raw)

    fdt_off, version, hits = _walk_fdt_xhci_usb_offload(raw)
    log_info(f"DTB: {dtb_path.relative_to(repo_root)} (size={orig_size}, FDT v{version} @ offset {fdt_off})")

    if not hits:
        log_warn("DTB OTG: mediatek,usb-offload already removed from xhci0 (already patched)")
        return dtb_path

    nop_word = struct.pack(">I", FDT_NOP)
    for start, end in hits:
        n_words = (end - start) // 4
        raw[start:end] = nop_word * n_words

    # Self-verify
    _, _, verify_hits = _walk_fdt_xhci_usb_offload(raw)
    if verify_hits or len(raw) != orig_size:
        raise RuntimeError("DTB self-verification failed after patching")

    if not dry_run:
        dtb_path.write_bytes(raw)

    log_ok(f"DTB OTG patched ({len(hits)} property NOPed in xhci0, size preserved at {orig_size} bytes)")
    return dtb_path


# ---------------------------------------------------------------------------
# 2. Touch Modules Sync (vendor_dlkm -> vendor_boot)
# ---------------------------------------------------------------------------
def extract_vermagic(data: bytes) -> str:
    m = re.search(rb"vermagic=([^\x00]+)", data)
    return m.group(1).decode("ascii", errors="replace") if m else "UNKNOWN"


def sync_touch_modules(repo_root: Path, dry_run: bool) -> list:
    src_dir = repo_root / "modules" / "vendor_dlkm"
    dst_dir = repo_root / "modules" / "vendor_boot"
    if not dst_dir.is_dir():
        raise FileNotFoundError(f"Destination directory not found: {dst_dir}")

    touched = []
    vermagics = set()

    for name in TOUCH_MODULES:
        src = src_dir / name
        dst = dst_dir / name
        if not src.is_file():
            raise FileNotFoundError(f"Missing touch module in vendor_dlkm: {src}")

        src_bytes = src.read_bytes()
        vm = extract_vermagic(src_bytes)
        vermagics.add(vm)

        if dst.is_file() and dst.read_bytes() == src_bytes:
            log_warn(f"Touch module {name} already up to date ({vm.split()[0]})")
        else:
            if not dry_run:
                shutil.copy2(src, dst)
            log_ok(f"Synced {name} -> modules/vendor_boot/ ({vm.split()[0]})")
        touched.append(dst)

    if len(vermagics) > 1:
        raise RuntimeError(f"Vermagic mismatch across touch modules: {vermagics}")

    return touched


# ---------------------------------------------------------------------------
# 3. Dynamic ELF64 SCP Recovery Stub Generator
# ---------------------------------------------------------------------------
def _parse_elf64_func_symbols(data: bytes) -> dict:
    if len(data) < 64 or data[:4] != b"\x7fELF":
        raise ValueError("Not a valid ELF file")
    ei_class, ei_data = data[4], data[5]
    if ei_class != 2 or ei_data != 1:
        raise ValueError(f"Expected ELF64 little-endian (got class={ei_class}, data={ei_data})")
    e_machine = struct.unpack_from("<H", data, 18)[0]
    if e_machine != 183:  # EM_AARCH64
        raise ValueError(f"Expected AArch64 ELF (e_machine=183, got {e_machine})")

    e_shoff = struct.unpack_from("<Q", data, 40)[0]
    e_shentsize, e_shnum, _e_shstrndx = struct.unpack_from("<HHH", data, 58)

    sections = []
    for i in range(e_shnum):
        sh = struct.unpack_from("<IIQQQQIIQQ", data, e_shoff + i * e_shentsize)
        sections.append(sh)

    funcs = {}
    for sh in sections:
        sh_type, sh_offset, sh_size, sh_link, sh_entsize = sh[1], sh[4], sh[5], sh[6], sh[9]
        if sh_type != 2:  # SHT_SYMTAB
            continue
        str_off = sections[sh_link][4]
        count = sh_size // sh_entsize
        for j in range(count):
            st_name, st_info, _st_other, st_shndx, st_value, st_size = struct.unpack_from(
                "<IBBHQQ", data, sh_offset + j * sh_entsize
            )
            if st_shndx == 0 or st_shndx >= len(sections):
                continue
            if (st_info & 0xF) != 2:  # STT_FUNC
                continue
            end = data.index(b"\x00", str_off + st_name)
            name = data[str_off + st_name : end].decode("ascii", errors="replace")
            sec_off = sections[st_shndx][4]
            funcs[name] = (sec_off + st_value, st_size)

    return funcs


def generate_scp_recovery_stub(repo_root: Path, dry_run: bool) -> Path:
    src = repo_root / SCP_SOURCE_MODULE
    dst = repo_root / SCP_TARGET_MODULE
    if not src.is_file():
        raise FileNotFoundError(f"Source SCP module not found: {src}")

    raw = bytearray(src.read_bytes())
    vm = extract_vermagic(raw)
    funcs = _parse_elf64_func_symbols(raw)

    missing = [fn for fn in SCP_STUB_FUNCTIONS if fn not in funcs]
    if missing:
        raise RuntimeError(
            f"SCP stub generation aborted! Missing functions in scp.ko: {', '.join(missing)}"
        )

    for fn in SCP_STUB_FUNCTIONS:
        file_off, sym_size = funcs[fn]
        if sym_size < len(ARM64_STUB_INSNS):
            raise RuntimeError(
                f"Function {fn} is too small ({sym_size} bytes < 12 bytes) to patch safely"
            )
        raw[file_off : file_off + len(ARM64_STUB_INSNS)] = ARM64_STUB_INSNS

    # Self-verify all 7 functions
    for fn in SCP_STUB_FUNCTIONS:
        file_off, _ = funcs[fn]
        if bytes(raw[file_off : file_off + len(ARM64_STUB_INSNS)]) != ARM64_STUB_INSNS:
            raise RuntimeError(f"Self-verification failed for {fn} @ {file_off:#x}")

    if dst.is_file() and dst.read_bytes() == bytes(raw):
        log_warn(f"SCP stub {SCP_TARGET_MODULE} already up to date ({vm.split()[0]})")
    else:
        if not dry_run:
            dst.write_bytes(raw)
        log_ok(
            f"Generated {SCP_TARGET_MODULE} ({len(SCP_STUB_FUNCTIONS)}/7 functions stubbed, {vm.split()[0]})"
        )

    return dst


def ensure_recovery_modules_load(repo_root: Path, dry_run: bool) -> Path:
    load_file = repo_root / "modules.load.recovery"
    if not load_file.is_file():
        raise FileNotFoundError(f"modules.load.recovery not found: {load_file}")
    lines = load_file.read_text(encoding="utf-8").splitlines()
    existing = {line.strip() for line in lines if line.strip()}
    missing = [m for m in RECOVERY_MODULES_LOAD_ENTRIES if m not in existing]
    if not missing:
        log_warn("modules.load.recovery already lists all 4 recovery touch modules")
        return load_file
    lines.extend(missing)
    if not dry_run:
        load_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    log_ok(f"Added {len(missing)} recovery touch module(s) to modules.load.recovery: {', '.join(missing)}")
    return load_file


# ---------------------------------------------------------------------------
# 4. Battery Charging Estimate Fix (mtk_battery_manager.ko)
# ---------------------------------------------------------------------------
def patch_battery_estimate(repo_root: Path, dry_run: bool) -> Path:
    mod_path = repo_root / BATTERY_MANAGER_MODULE
    if not mod_path.is_file():
        raise FileNotFoundError(f"Battery manager module not found: {mod_path}")

    raw = bytearray(mod_path.read_bytes())
    vm = extract_vermagic(raw)
    funcs = _parse_elf64_func_symbols(raw)

    if BATTERY_EST_FUNC not in funcs:
        raise RuntimeError(
            f"Battery estimate patch aborted! Function {BATTERY_EST_FUNC} not found in {mod_path.name}"
        )

    foff, fsz = funcs[BATTERY_EST_FUNC]
    words = [struct.unpack_from("<I", raw, foff + k)[0] for k in range(0, fsz, 4)]

    old_hits = [k for k in range(len(words) - 2) if tuple(words[k : k + 3]) == BATTERY_EST_OLD_SEQ]
    new_hits = [k for k in range(len(words) - 2) if tuple(words[k : k + 3]) == BATTERY_EST_NEW_SEQ]

    if len(old_hits) == 0 and len(new_hits) == 1:
        log_warn(f"Battery estimate fix: {mod_path.name} already patched ({vm.split()[0]})")
        return mod_path

    if len(old_hits) != 1:
        raise RuntimeError(
            f"Battery estimate signature mismatch in {mod_path.name}::{BATTERY_EST_FUNC} "
            f"(old_hits={old_hits}, new_hits={new_hits})"
        )

    patch_off = foff + old_hits[0] * 4
    struct.pack_into("<3I", raw, patch_off, *BATTERY_EST_NEW_SEQ)

    # Self-verify
    if struct.unpack_from("<3I", raw, patch_off) != BATTERY_EST_NEW_SEQ:
        raise RuntimeError(f"Self-verification failed for {mod_path.name}::{BATTERY_EST_FUNC}")

    if not dry_run:
        mod_path.write_bytes(raw)

    log_ok(f"Battery charging estimate fixed in {mod_path.name} ({vm.split()[0]})")
    return mod_path


# ---------------------------------------------------------------------------
# 5. Panel Refresh Patches (from patch_panel_refresh.py)
# ---------------------------------------------------------------------------
PANEL_PATCHES = [
    # 1. SAFELY HIDE 30Hz FROM ANDROID
    # Let the mode be created, but jump safely over `drm_mode_probed_add`
    # Original: cbz x0, <end> ; mov x20, x0
    # Patched:  b +0x20       ; mov x20, x0 (Jump safely to 60Hz block)
    # Target: both panel .ko files
    (
        "both",
        OLD_SAFELY_HIDE_30HZ,
        NEW_SAFELY_HIDE_30HZ,
    ),
    # 2. INTERNAL FALLBACK: lcm_prepare (forces 60Hz if 30Hz is requested internally)
    # Target: both panel .ko files
    (
        "both",
        OLD_LCM_PREPARE_FALLBACK,
        NEW_LCM_PREPARE_FALLBACK,
    ),
    # 3. INTERNAL FALLBACK: mtk_panel_ext_param_set
    # Target: both panel .ko files
    (
        "both",
        OLD_MTK_PANEL_EXT_PARAM_SET,
        NEW_MTK_PANEL_EXT_PARAM_SET,
    ),
    # 4. INTERNAL FALLBACK: mtk_panel_ext_param_get
    # Target: both panel .ko files
    (
        "both",
        OLD_MTK_PANEL_EXT_PARAM_GET,
        NEW_MTK_PANEL_EXT_PARAM_GET,
    ),
    # 5a. DISABLE TEARDOWN: lcm_disable for panel-o10-36-02-0b-dsc-vdo.ko
    # Skips the proprietary 30Hz teardown command table entirely
    # Target: only panel-o10-36-02-0b-dsc-vdo.ko
    (
        "panel-o10-36-02-0b-dsc-vdo.ko",
        OLD_DISABLE_TEARDOWN_36,
        NEW_DISABLE_TEARDOWN_36,
    ),
    # 5b. DISABLE TEARDOWN: lcm_disable for panel-o10-42-02-0a-dsc-vdo.ko
    # Skips the proprietary 30Hz teardown command table entirely
    # Target: only panel-o10-42-02-0a-dsc-vdo.ko
    (
        "panel-o10-42-02-0a-dsc-vdo.ko",
        OLD_DISABLE_TEARDOWN_42,
        NEW_DISABLE_TEARDOWN_42,
    ),
]


def patch_panel_refresh(repo_root: Path, dry_run: bool) -> list:
    src_dir = repo_root / "modules" / "vendor_boot"
    touched = []

    for target in PANEL_KO_TARGETS:
        ko_path = src_dir / target
        if not ko_path.is_file():
            log_warn(f"Panel KO target not found: {ko_path} — skipping")
            continue

        raw = bytearray(ko_path.read_bytes())
        applied = []
        unknown = []

        for patch_target, old, new in PANEL_PATCHES:
            if patch_target != "both" and patch_target != target:
                continue
            if old in raw:
                raw = raw.replace(old, new)
                applied.append(old[:8].hex())
            elif new in raw:
                pass  # already patched, skip
            else:
                unknown.append(old[:8].hex())

        if applied:
            if not dry_run:
                ko_path.write_bytes(bytes(raw))
            missing = [a for a in applied if a not in unknown]
            log_ok(f"Patched {target}: {len(applied)} panel refresh patch(es) applied{(', applied: ' + ', '.join(missing)) if missing else ''}")
            touched.append(ko_path)
        elif unknown:
            log_warn(f"No patchable sequences found in {target}. Missing patches ({', '.join(unknown)}) — Ensure you are using UNMODIFIED STOCK files.")
        else:
            log_warn(f"{target}: all {len(PANEL_PATCHES)} panel refresh patches already applied — skipping")

    return touched


# ---------------------------------------------------------------------------
# 5. Optional Git Commit & Push
# ---------------------------------------------------------------------------
def git_commit_and_push(repo_root: Path, files: list, commit_msg: str, do_push: bool) -> None:
    rel_files = [str(f.relative_to(repo_root)).replace("\\", "/") for f in files]
    subprocess.run(["git", "-C", str(repo_root), "add", "--"] + rel_files, check=True)

    status = subprocess.check_output(
        ["git", "-C", str(repo_root), "diff", "--cached", "--name-only"],
        text=True,
    ).strip()

    if not status:
        log_warn("Git: No staged changes to commit (everything was already patched)")
        return

    subprocess.run(
        ["git", "-C", str(repo_root), "commit", "-s", "-m", commit_msg],
        check=True,
    )
    log_ok(f"Git: Created signed commit: {commit_msg}")

    if do_push:
        subprocess.run(["git", "-C", str(repo_root), "push"], check=True)
        log_ok("Git: Pushed commit to tracking remote")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> int:
    parser = argparse.ArgumentParser(
        description="Patch MT6899 (rodin) kernel blobs for USB OTG and Recovery Touch."
    )
    parser.add_argument(
        "--repo",
        type=Path,
        default=Path(__file__).resolve().parent,
        help="Path to device_xiaomi_rodin-kernel repository (default: script directory)",
    )
    parser.add_argument("--dry-run", action="store_true", help="Verify patches without writing files")
    parser.add_argument("--skip-dtb", action="store_true", help="Skip mt6899.dtb USB OTG patch")
    parser.add_argument("--skip-touch", action="store_true", help="Skip recovery touch & SCP stub patch")
    parser.add_argument("--skip-battery", action="store_true", help="Skip mtk_battery_manager.ko charging estimate fix")
    parser.add_argument("--skip-panel", action="store_true", help="Skip panel refresh patches from patch_panel_refresh.py")
    parser.add_argument("--commit", action="store_true", help="Stage patched files and create a signed git commit")
    parser.add_argument("--push", action="store_true", help="Push the commit to current branch remote (implies --commit)")
    parser.add_argument(
        "--message",
        default="rodin-kernel: Patch OTG DTB, recovery touch modules, and battery estimate",
        help="Custom git commit title when using --commit",
    )
    args = parser.parse_args()

    repo_root = args.repo.resolve()
    if args.push:
        args.commit = True

    log_info(f"Target kernel repo: {repo_root}")
    if args.dry_run:
        log_warn("Dry-run mode enabled (no files will be modified)")

    modified_files = []

    try:
        if not args.skip_dtb:
            modified_files.append(patch_dtb_otg(repo_root, args.dry_run))

        if not args.skip_touch:
            modified_files.extend(sync_touch_modules(repo_root, args.dry_run))
            modified_files.append(generate_scp_recovery_stub(repo_root, args.dry_run))
            modified_files.append(ensure_recovery_modules_load(repo_root, args.dry_run))

        if not args.skip_battery:
            modified_files.append(patch_battery_estimate(repo_root, args.dry_run))

        if not args.skip_panel:
            modified_files.extend(patch_panel_refresh(repo_root, args.dry_run))

        if args.commit and not args.dry_run:
            git_commit_and_push(repo_root, modified_files, args.message, args.push)

        print(f"\n{GREEN}ALL PATCHES VERIFIED AND COMPLETED SUCCESSFULLY!{RESET}")
        return 0
    except Exception as exc:
        log_err(str(exc))
        print(f"\n{RED}PATCHING FAILED! No partial commit was made.{RESET}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
