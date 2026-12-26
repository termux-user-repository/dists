#!/usr/bin/env python3
"""Optional manual helper to backfill libraries/<component>/*.json from published TUR .debs.

Reads pool/<component>/<pkg>_<ver>_<arch>.deb metadata stubs, downloads the matching
.deb files from https://tur.kcubeterm.com/<Filename>, and generates missing (or forced)
libraries/<component>/<stem>.json files.

Examples:
  # Backfill all packages in a small component:
  ./scripts/backfill_libraries.py --component tur-redroid

  # Backfill specific packages across all arches:
  ./scripts/backfill_libraries.py --packages libtbb openblas

  # Backfill packages up to 50 MB on aarch64 and rebuild dists/tur-packages/libraries-*.json:
  ./scripts/backfill_libraries.py --arch aarch64 --max-size-mb 50 --rebuild-index
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from extract_libraries import cmd_build_index, extract_deb_libraries

BASE_URL = "https://tur.kcubeterm.com"
USER_AGENT = "TUR-Libraries-Backfill/1.0 (+https://github.com/termux-user-repository/dists)"


def parse_pool_stub(stub_path: Path) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in stub_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if ": " in line:
            k, v = line.split(": ", 1)
            fields[k.strip()] = v.strip()
    return fields


def download_file(url: str, dest: Path, timeout: int = 120) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp, open(dest, "wb") as out:
        while True:
            chunk = resp.read(1024 * 1024)
            if not chunk:
                break
            out.write(chunk)


def process_one(
    comp: str,
    stub_path: Path,
    out_path: Path,
    filename_rel: str,
    base_url: str,
) -> tuple[str, bool, str]:
    url = f"{base_url.rstrip('/')}/{filename_rel.lstrip('/')}"
    with tempfile.TemporaryDirectory(prefix="tur-backfill-") as tmpdir:
        deb_file = Path(tmpdir) / stub_path.name
        try:
            download_file(url, deb_file)
            data = extract_deb_libraries(deb_file, comp)
        except (urllib.error.URLError, TimeoutError, OSError, RuntimeError, Exception) as exc:
            return f"{comp}/{stub_path.name}", False, str(exc)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(data, indent=2, sort_keys=False) + "\n", encoding="utf-8")
    return (
        f"{comp}/{stub_path.name}",
        True,
        f"provides={len(data['provides'])}, libraries={len(data['libraries'])}",
    )


def main() -> int:
    repo_root = Path(__file__).resolve().parent.parent
    repo_json = json.loads((repo_root / "repo.json").read_text(encoding="utf-8"))
    all_components = sorted(v["name"] for v in repo_json.values())
    all_arches = ["aarch64", "arm", "i686", "x86_64"]

    parser = argparse.ArgumentParser(description="Backfill TUR libraries/*.json from published .debs")
    parser.add_argument("--component", action="append", choices=all_components, help="Filter component(s)")
    parser.add_argument("--arch", action="append", choices=all_arches + ["all"], help="Filter arch(es)")
    parser.add_argument("--packages", nargs="+", help="Filter exact package name(s)")
    parser.add_argument("--max-size-mb", type=float, default=0.0, help="Skip .debs larger than N MB (0 = no limit)")
    parser.add_argument("--skip-all", action="store_true", help="Skip Architecture: all packages")
    parser.add_argument("--force", action="store_true", help="Overwrite existing libraries/*.json")
    parser.add_argument("--jobs", type=int, default=4, help="Parallel download/extract workers (default: 4)")
    parser.add_argument("--base-url", default=BASE_URL, help=f"Repository base URL (default: {BASE_URL})")
    parser.add_argument("--rebuild-index", action="store_true", help="Also regenerate dists/tur-packages/libraries-*.json")
    args = parser.parse_args()

    components = args.component or all_components
    arch_filter = set(args.arch) if args.arch else None
    pkg_filter = set(args.packages) if args.packages else None
    max_bytes = int(args.max_size_mb * 1024 * 1024) if args.max_size_mb > 0 else 0

    pool_dir = repo_root / "pool"
    libs_dir = repo_root / "libraries"

    tasks: list[tuple[str, Path, Path, str]] = []
    skipped = 0

    for comp in components:
        comp_pool = pool_dir / comp
        if not comp_pool.is_dir():
            continue
        for stub_path in sorted(comp_pool.glob("*.deb")):
            fields = parse_pool_stub(stub_path)
            pkg = fields.get("Package", "")
            arch = fields.get("Architecture", "")
            filename_rel = fields.get("Filename", "")
            size = int(fields.get("Size", "0") or 0)

            if not pkg or not filename_rel:
                continue
            if pkg_filter is not None and pkg not in pkg_filter:
                continue
            if args.skip_all and arch == "all":
                skipped += 1
                continue
            if arch_filter is not None and arch not in arch_filter:
                continue
            if max_bytes and size > max_bytes:
                print(f"SKIP {comp}/{stub_path.name} ({size / 1024 / 1024:.1f} MB > {args.max_size_mb} MB)")
                skipped += 1
                continue

            out_path = libs_dir / comp / (stub_path.stem + ".json")
            if out_path.is_file() and not args.force:
                skipped += 1
                continue

            tasks.append((comp, stub_path, out_path, filename_rel))

    print(f"Queued {len(tasks)} package(s) to backfill (skipped {skipped}).")
    ok_count = 0
    fail_count = 0

    with ThreadPoolExecutor(max_workers=max(1, args.jobs)) as pool:
        futures = [
            pool.submit(process_one, comp, stub, out, fn, args.base_url)
            for comp, stub, out, fn in tasks
        ]
        for fut in as_completed(futures):
            label, ok, detail = fut.result()
            if ok:
                ok_count += 1
                print(f"OK   {label}: {detail}")
            else:
                fail_count += 1
                print(f"FAIL {label}: {detail}", file=sys.stderr)

    print(f"Done: {ok_count} succeeded, {fail_count} failed.")

    if args.rebuild_index:
        idx_args = argparse.Namespace(
            libraries_dir=str(libs_dir),
            dists_suite_dir=str(repo_root / "dists" / "tur-packages"),
            components=all_components,
            arches=all_arches,
        )
        cmd_build_index(idx_args)

    return 1 if fail_count else 0


if __name__ == "__main__":
    raise SystemExit(main())
