#!/usr/bin/env python3
"""Extract and aggregate shared-library metadata for TUR .deb packages.

Subcommands:
  extract     Inspect a single .deb and emit its per-package libraries JSON.
  prune       Remove orphan libraries/<comp>/*.json whose pool/<comp>/*.deb is gone.
  build-index Aggregate libraries/<comp>/*.json into dists/<suite>/libraries-<arch>.json.
"""

from __future__ import annotations

import argparse
import json
import os
import posixpath
import re
import struct
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1

TERMUX_PREFIX_ABS = "/data/data/com.termux/files/usr"
TERMUX_PREFIX_REL = "data/data/com.termux/files/usr"

# Android NDK / Bionic system libraries shipped by Android (/system/lib(64) or APEX),
# never provided by Termux packages. Note: versioned counterparts (e.g. libEGL.so.1,
# libvulkan.so.1, libz.so.1) are Termux packages and are intentionally NOT listed here.
ANDROID_SYSTEM_LIBS: frozenset[str] = frozenset(
    {
        "libc.so",
        "libm.so",
        "libdl.so",
        "libstdc++.so",
        "liblog.so",
        "libaaudio.so",
        "libamidi.so",
        "libandroid.so",
        "libbinder_ndk.so",
        "libcamera2ndk.so",
        "libEGL.so",
        "libGLESv1_CM.so",
        "libGLESv2.so",
        "libGLESv3.so",
        "libjnigraphics.so",
        "libmediandk.so",
        "libnativehelper.so",
        "libnativewindow.so",
        "libneuralnetworks.so",
        "libOpenMAXAL.so",
        "libOpenSLES.so",
        "libsync.so",
        "libvulkan.so",
    }
)

# Linux glibc / musl runtime libraries and dynamic loaders. An ELF whose DT_NEEDED
# references any of these is a non-Android Linux binary/shared library (e.g. bundled
# desktop Linux prebuilts in Electron/Node/.NET apps or host python*-cross modules).
NON_ANDROID_RUNTIME_LIBS: frozenset[str] = frozenset(
    {
        "libc.so.6",
        "libm.so.6",
        "libdl.so.2",
        "libpthread.so.0",
        "librt.so.1",
        "ld-linux-x86-64.so.2",
        "ld-linux-aarch64.so.1",
        "ld-linux-armhf.so.3",
        "ld-linux.so.2",
    }
)

# ELF constants
ELF_MAGIC = b"\x7fELF"
ET_EXEC = 2
ET_DYN = 3

ARCH_ELF_MACHINES: dict[str, set[int]] = {
    "aarch64": {183},  # EM_AARCH64
    "arm": {40},       # EM_ARM
    "x86_64": {62},    # EM_X86_64
    "i686": {3},       # EM_386
}

SO_NAME_RE = re.compile(r"^.+\.so(?:\.[0-9][0-9A-Za-z._+-]*)?$")
NON_SO_SUFFIXES = (
    ".gz",
    ".bz2",
    ".xz",
    ".zst",
    ".debug",
    ".py",
    ".pyc",
    ".txt",
    ".md",
    ".json",
    ".cmake",
    ".pc",
    ".la",
    ".a",
    ".o",
    ".h",
    ".hpp",
)

NEEDED_RE = re.compile(r"\(NEEDED\)\s+Shared library:\s+\[([^\]]+)\]")
RUNPATH_RE = re.compile(r"\(RUNPATH\)\s+Library runpath:\s+\[([^\]]*)\]")
RPATH_RE = re.compile(r"\(RPATH\)\s+Library rpath:\s+\[([^\]]*)\]")
INTERP_RE = re.compile(r"\[Requesting program interpreter:\s+([^\]]+)\]")


def is_so_filename(name: str) -> bool:
    if not SO_NAME_RE.match(name):
        return False
    lower = name.lower()
    return not any(lower.endswith(suf) for suf in NON_SO_SUFFIXES)


def strip_termux_prefix(tar_path: str) -> str | None:
    norm = tar_path.lstrip("./")
    if norm == TERMUX_PREFIX_REL:
        return ""
    prefix = TERMUX_PREFIX_REL + "/"
    if norm.startswith(prefix):
        return norm[len(prefix):]
    return None


def parse_elf_header(header: bytes) -> tuple[int, int] | None:
    """Return (e_type, e_machine) for little-endian 32/64-bit ELF, else None."""
    if len(header) < 20 or header[:4] != ELF_MAGIC:
        return None
    ei_class = header[4]
    ei_data = header[5]
    if ei_class not in (1, 2) or ei_data != 1:
        return None
    e_type, e_machine = struct.unpack_from("<HH", header, 16)
    return e_type, e_machine


def is_non_android_needed(needed: list[str]) -> bool:
    return any(
        lib in NON_ANDROID_RUNTIME_LIBS
        or lib.startswith(("libc.musl-", "ld-musl-"))
        for lib in needed
    )


def inspect_elf_with_readelf(elf_path: str) -> tuple[str | None, list[str], str | None, str | None]:
    """Return (interp, needed, runpath, rpath) via readelf -l -d -W."""
    proc = subprocess.run(
        ["readelf", "-l", "-d", "-W", elf_path],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return None, [], None, None

    interp: str | None = None
    needed: list[str] = []
    runpath: str | None = None
    rpath: str | None = None

    for line in proc.stdout.splitlines():
        if interp is None:
            m = INTERP_RE.search(line)
            if m:
                interp = m.group(1).strip()
                continue
        m = NEEDED_RE.search(line)
        if m:
            needed.append(m.group(1).strip())
            continue
        if runpath is None:
            m = RUNPATH_RE.search(line)
            if m:
                runpath = m.group(1)
                continue
        if rpath is None:
            m = RPATH_RE.search(line)
            if m:
                rpath = m.group(1)
                continue

    return interp, needed, runpath, rpath


def expand_search_paths(raw_rpath: str | None, elf_rel_path: str) -> list[str]:
    """Expand DT_RUNPATH/DT_RPATH ($ORIGIN) into normalized paths relative to $PREFIX."""
    elf_dir_abs = posixpath.dirname(f"{TERMUX_PREFIX_ABS}/{elf_rel_path}")
    paths: list[str] = []

    if raw_rpath:
        for entry in raw_rpath.split(":"):
            entry = entry.strip()
            if not entry:
                continue
            expanded = entry.replace("${ORIGIN}", elf_dir_abs).replace("$ORIGIN", elf_dir_abs)
            if not expanded.startswith("/"):
                expanded = posixpath.join(elf_dir_abs, expanded)
            norm = posixpath.normpath(expanded)
            if norm == TERMUX_PREFIX_ABS:
                rel = "."
            elif norm.startswith(TERMUX_PREFIX_ABS + "/"):
                rel = norm[len(TERMUX_PREFIX_ABS) + 1:]
            else:
                rel = norm
            if rel not in paths:
                paths.append(rel)

    if not paths:
        # Fallback for shared libraries/plugins without explicit RUNPATH:
        # Termux executables load them with $PREFIX/lib in their search path.
        paths.append("lib")

    return paths


def read_deb_control(deb_path: Path) -> tuple[str, str, str]:
    proc = subprocess.run(
        [
            "dpkg-deb",
            "--show",
            "--showformat=${Package}\n${Version}\n${Architecture}\n",
            str(deb_path),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=True,
    )
    lines = proc.stdout.splitlines()
    if len(lines) < 3:
        raise RuntimeError(f"Unexpected dpkg-deb output for {deb_path}: {proc.stdout!r}")
    return lines[0].strip(), lines[1].strip(), lines[2].strip()


def extract_deb_libraries(deb_path: Path, component: str) -> dict[str, Any]:
    package, version, architecture = read_deb_control(deb_path)

    allowed_machines: set[int] = set(ARCH_ELF_MACHINES.get(architecture, set()))

    provides: set[str] = set()
    # Collect raw (soname, tuple(paths)) across all matching ELFs before filtering
    # out libraries provided by this package itself.
    raw_needed: list[tuple[str, tuple[str, ...]]] = []

    proc = subprocess.Popen(
        ["dpkg-deb", "--fsys-tarfile", str(deb_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdout is not None

    with tempfile.TemporaryDirectory(prefix="tur-libs-") as tmpdir:
        tmp_elf = os.path.join(tmpdir, "elf")
        try:
            with tarfile.open(fileobj=proc.stdout, mode="r|") as tf:
                for member in tf:
                    rel = strip_termux_prefix(member.name)
                    if not rel:
                        continue
                    base = posixpath.basename(rel)

                    if member.issym() or member.islnk():
                        if is_so_filename(base):
                            provides.add(rel)
                        continue

                    if not member.isfile():
                        continue

                    fobj = tf.extractfile(member)
                    if fobj is None:
                        continue

                    header = fobj.read(64)
                    elf_info = parse_elf_header(header)
                    if elf_info is None:
                        continue

                    e_type, e_machine = elf_info
                    is_so_elf = is_so_filename(base) and e_type == ET_DYN

                    if architecture == "all":
                        if is_so_elf:
                            provides.add(rel)
                        continue
                    if e_type not in (ET_EXEC, ET_DYN):
                        continue
                    if e_machine not in allowed_machines:
                        if is_so_elf:
                            provides.add(rel)
                        continue
                    if rel.startswith("glibc/"):
                        continue

                    # Stream remaining bytes to a single reusable temp file so even
                    # large ELFs do not consume large amounts of RAM.
                    with open(tmp_elf, "wb") as out:
                        out.write(header)
                        while True:
                            chunk = fobj.read(1024 * 1024)
                            if not chunk:
                                break
                            out.write(chunk)

                    interp, needed, runpath, rpath = inspect_elf_with_readelf(tmp_elf)
                    os.unlink(tmp_elf)

                    # Skip non-Android binaries and shared libraries (e.g. Linux glibc/musl
                    # prebuilts bundled in Electron/Node/.NET apps or host cross-build modules).
                    if interp is not None and not interp.startswith("/system/bin/linker"):
                        continue
                    if is_non_android_needed(needed):
                        continue

                    if is_so_elf:
                        provides.add(rel)

                    if not needed:
                        continue

                    effective_rpath = runpath if runpath is not None else rpath
                    search_paths = expand_search_paths(effective_rpath, rel)

                    for raw_lib in needed:
                        if not raw_lib:
                            continue
                        if raw_lib.startswith(("/system/", "/apex/")):
                            continue
                        if raw_lib.startswith(TERMUX_PREFIX_ABS + "/"):
                            lib_rel = posixpath.normpath(
                                raw_lib[len(TERMUX_PREFIX_ABS) + 1:]
                            )
                            lib_dir = posixpath.dirname(lib_rel) or "."
                            soname = posixpath.basename(lib_rel)
                            lib_paths = (lib_dir,)
                        else:
                            soname = raw_lib
                            lib_paths = tuple(search_paths)

                        if soname in ANDROID_SYSTEM_LIBS:
                            continue
                        raw_needed.append((soname, lib_paths))
        finally:
            proc.stdout.close()
            stderr_out = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
            if proc.stderr:
                proc.stderr.close()
            rc = proc.wait()
            if rc != 0:
                raise RuntimeError(
                    f"dpkg-deb --fsys-tarfile failed for {deb_path} (exit {rc}): {stderr_out}"
                )

    # Filter out any library provided by this package itself (covers bundled
    # private libs loaded via LD_LIBRARY_PATH wrappers such as firefox/chromium/jdk).
    self_provided_names = {posixpath.basename(p) for p in provides}

    # Group path-sets by soname, keeping only minimal sets: if ELF A searches
    # ["lib"] and ELF B searches ["lib", "lib/foo"], satisfying ["lib"]
    # strictly satisfies both, so the superset entry is redundant.
    by_soname: dict[str, dict[frozenset[str], tuple[str, ...]]] = {}
    for soname, lib_paths in raw_needed:
        if soname in self_provided_names:
            continue
        pset = frozenset(lib_paths)
        bucket = by_soname.setdefault(soname, {})
        if pset not in bucket:
            bucket[pset] = lib_paths

    libraries: list[dict[str, Any]] = []
    for soname in sorted(by_soname):
        bucket = by_soname[soname]
        minimal_sets = [
            pset
            for pset in bucket
            if not any(other < pset for other in bucket)
        ]
        ordered_tuples = sorted(
            (bucket[pset] for pset in minimal_sets),
            key=lambda t: (len(t), t),
        )
        for lib_paths in ordered_tuples:
            libraries.append({"soname": soname, "paths": list(lib_paths)})

    return {
        "package": package,
        "version": version,
        "architecture": architecture,
        "component": component,
        "provides": sorted(provides),
        "libraries": libraries,
    }


def cmd_extract(args: argparse.Namespace) -> int:
    data = extract_deb_libraries(Path(args.deb), args.component)
    payload = json.dumps(data, indent=2, sort_keys=False) + "\n"
    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(payload, encoding="utf-8")
    else:
        sys.stdout.write(payload)
    return 0


def cmd_prune(args: argparse.Namespace) -> int:
    pool_dir = Path(args.pool_dir)
    libs_dir = Path(args.libraries_dir)
    removed = 0
    for comp in args.components:
        comp_libs = libs_dir / comp
        if not comp_libs.is_dir():
            continue
        comp_pool = pool_dir / comp
        for json_file in sorted(comp_libs.glob("*.json")):
            expected_deb = comp_pool / (json_file.stem + ".deb")
            if not expected_deb.is_file():
                print(f"Removing orphan library metadata: {comp}/{json_file.name}")
                json_file.unlink()
                removed += 1
    print(f"Pruned {removed} orphan library metadata file(s).")
    return 0


def dpkg_version_gt(ver_a: str, ver_b: str) -> bool:
    if ver_a == ver_b:
        return False
    proc = subprocess.run(
        ["dpkg", "--compare-versions", ver_a, "gt", ver_b],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return proc.returncode == 0


def cmd_build_index(args: argparse.Namespace) -> int:
    libs_dir = Path(args.libraries_dir)
    dists_suite_dir = Path(args.dists_suite_dir)
    dists_suite_dir.mkdir(parents=True, exist_ok=True)

    for arch in args.arches:
        packages: dict[str, dict[str, Any]] = {}
        for comp in sorted(args.components):
            comp_libs = libs_dir / comp
            if not comp_libs.is_dir():
                continue
            matched = sorted(
                list(comp_libs.glob(f"*_{arch}.json")) + list(comp_libs.glob("*_all.json")),
                key=lambda p: p.name,
            )
            for json_file in matched:
                entry = json.loads(json_file.read_text(encoding="utf-8"))
                pkg_name = entry["package"]
                if pkg_name in packages:
                    existing = packages[pkg_name]
                    if dpkg_version_gt(entry["version"], existing["version"]):
                        print(
                            f"INFO: duplicate package '{pkg_name}' ({arch}): "
                            f"keeping {comp} {entry['version']} over {existing['component']} {existing['version']}",
                            file=sys.stderr,
                        )
                    else:
                        print(
                            f"INFO: duplicate package '{pkg_name}' ({arch}): "
                            f"keeping {existing['component']} {existing['version']} over {comp} {entry['version']}",
                            file=sys.stderr,
                        )
                        continue
                packages[pkg_name] = {
                    "version": entry["version"],
                    "architecture": entry["architecture"],
                    "component": entry["component"],
                    "provides": entry.get("provides", []),
                    "libraries": entry.get("libraries", []),
                }

        ordered_packages = {k: packages[k] for k in sorted(packages)}
        index = {
            "schema_version": SCHEMA_VERSION,
            "architecture": arch,
            "packages": ordered_packages,
        }
        out_file = dists_suite_dir / f"libraries-{arch}.json"
        out_file.write_text(
            json.dumps(index, indent=2, sort_keys=False) + "\n",
            encoding="utf-8",
        )
        print(f"libraries-{arch}.json: {len(ordered_packages)} indexed package(s)")

    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="TUR per-package shared library metadata tool")
    sub = parser.add_subparsers(dest="command", required=True)

    p_ext = sub.add_parser("extract", help="Extract library metadata from a single .deb")
    p_ext.add_argument("deb", help="Path to .deb package")
    p_ext.add_argument("--component", required=True, help="TUR component name (e.g. tur)")
    p_ext.add_argument("-o", "--output", help="Output JSON path (defaults to stdout)")
    p_ext.set_defaults(func=cmd_extract)

    p_prune = sub.add_parser("prune", help="Remove orphan libraries/*.json without matching pool/*.deb")
    p_prune.add_argument("--pool-dir", required=True)
    p_prune.add_argument("--libraries-dir", required=True)
    p_prune.add_argument("--components", nargs="+", required=True)
    p_prune.set_defaults(func=cmd_prune)

    p_idx = sub.add_parser("build-index", help="Build dists/<suite>/libraries-<arch>.json")
    p_idx.add_argument("--libraries-dir", required=True)
    p_idx.add_argument("--dists-suite-dir", required=True)
    p_idx.add_argument("--components", nargs="+", required=True)
    p_idx.add_argument("--arches", nargs="+", required=True)
    p_idx.set_defaults(func=cmd_build_index)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
