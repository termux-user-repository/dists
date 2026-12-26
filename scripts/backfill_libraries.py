#!/usr/bin/env python3
"""Optional manual helper to backfill libraries/<component>/*.json from published TUR .debs.

Reads pool/<component>/<pkg>_<ver>_<arch>.deb metadata stubs, downloads each matching
.deb into a temporary directory (deleted immediately after extraction), and generates
missing (or forced) libraries/<component>/<stem>.json files.

By default, downloads directly from GitHub Releases in the same priority order as
cf-worker.js (tur-dists/<pkg> -> termux-user-repository/dists/<pkg> -> legacy 0.1 tag)
to avoid triggering GitHub rate limits on the Cloudflare Worker edge IP. Pass --base-url
to download from a custom mirror or proxy instead.

Examples:
  # Backfill everything except all-arch data packages and tur-multilib:
  TMPDIR=/var/tmp ./scripts/backfill_libraries.py \\
    --exclude-component tur-multilib --skip-all --jobs 4 --rebuild-index

  # Backfill specific packages across all arches:
  ./scripts/backfill_libraries.py --packages libtbb openblas

  # Use a custom mirror instead of direct GitHub Releases:
  ./scripts/backfill_libraries.py --base-url https://mirror.example.com/tur --skip-all
"""

from __future__ import annotations

import argparse
import http.client
import json
import posixpath
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from extract_libraries import cmd_build_index, extract_deb_libraries

USER_AGENT = "TUR-Libraries-Backfill/1.0 (+https://github.com/termux-user-repository/dists)"
DEB_NAME_SANITIZE_RE = re.compile(r"[^a-zA-Z0-9._+-]+")


def parse_pool_stub(stub_path: Path) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in stub_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if ": " in line:
            k, v = line.split(": ", 1)
            fields[k.strip()] = v.strip()
    return fields


def candidate_urls(filename_rel: str, base_url: str | None) -> list[str]:
    if base_url:
        return [f"{base_url.rstrip('/')}/{filename_rel.lstrip('/')}"]

    deb_name = DEB_NAME_SANITIZE_RE.sub(".", posixpath.basename(filename_rel))
    parts = deb_name.split("_")
    urls: list[str] = []
    if len(parts) >= 2 and parts[0] and parts[1]:
        pkg, ver = parts[0], parts[1]
        urls.append(f"https://github.com/tur-dists/{pkg}/releases/download/{ver}/{deb_name}")
        urls.append(
            f"https://github.com/termux-user-repository/dists/releases/download/{pkg}/{deb_name}"
        )
    urls.append(
        f"https://github.com/termux-user-repository/dists/releases/download/0.1/{deb_name}"
    )
    return urls


def is_retryable_error(exc: BaseException) -> bool:
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in (408, 429) or exc.code >= 500
    return isinstance(
        exc,
        (
            urllib.error.URLError,
            http.client.HTTPException,
            TimeoutError,
            ConnectionError,
            OSError,
        ),
    )


def download_single_url(url: str, dest: Path, retries: int = 3, timeout: int = 120) -> int:
    attempts = max(1, retries)
    last_exc: BaseException | None = None
    for attempt in range(1, attempts + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            written = 0
            with urllib.request.urlopen(req, timeout=timeout) as resp, open(dest, "wb") as out:
                cl_header = resp.headers.get("Content-Length")
                content_length = int(cl_header) if cl_header and cl_header.isdigit() else 0
                while True:
                    chunk = resp.read(1024 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
                    written += len(chunk)
            if content_length > 0 and written != content_length:
                raise OSError(
                    f"truncated download: got {written} bytes, Content-Length={content_length}"
                )
            return written
        except BaseException as exc:
            last_exc = exc
            if dest.exists():
                dest.unlink(missing_ok=True)
            if attempt >= attempts or not is_retryable_error(exc):
                raise
            delay = min(30, 2 ** attempt)
            time.sleep(delay)
    assert last_exc is not None
    raise last_exc


def download_from_candidates(
    urls: list[str],
    dest: Path,
    retries: int = 3,
    timeout: int = 120,
    delay: float = 0.0,
) -> tuple[int, str]:
    last_exc: BaseException | None = None
    for idx, url in enumerate(urls):
        if delay > 0 and idx > 0:
            time.sleep(delay)
        try:
            written = download_single_url(url, dest, retries=retries, timeout=timeout)
            return written, url
        except urllib.error.HTTPError as exc:
            last_exc = exc
            if exc.code == 404:
                continue
            raise
    assert last_exc is not None
    raise last_exc


def format_size(num_bytes: int) -> str:
    if num_bytes >= 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.1f} MB"
    if num_bytes >= 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes} B"


def process_one(
    comp: str,
    stub_path: Path,
    out_path: Path,
    filename_rel: str,
    expected_size: int,
    base_url: str | None,
    retries: int,
    timeout: int,
    delay: float,
) -> tuple[str, bool, int, str]:
    if delay > 0:
        time.sleep(delay)
    urls = candidate_urls(filename_rel, base_url)
    with tempfile.TemporaryDirectory(prefix="tur-backfill-") as tmpdir:
        deb_file = Path(tmpdir) / stub_path.name
        try:
            downloaded, _ = download_from_candidates(
                urls,
                deb_file,
                retries=retries,
                timeout=timeout,
                delay=delay,
            )
            data = extract_deb_libraries(deb_file, comp)
        except Exception as exc:
            return f"{comp}/{stub_path.name}", False, expected_size, str(exc)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(data, indent=2, sort_keys=False) + "\n", encoding="utf-8")
    detail = f"provides={len(data['provides'])}, libraries={len(data['libraries'])}"
    if expected_size > 0 and downloaded != expected_size:
        detail += f" [WARN: remote size {downloaded} != pool Size {expected_size}]"
    return f"{comp}/{stub_path.name}", True, downloaded, detail


def main() -> int:
    repo_root = Path(__file__).resolve().parent.parent
    repo_json = json.loads((repo_root / "repo.json").read_text(encoding="utf-8"))
    all_components = sorted(v["name"] for v in repo_json.values())
    all_arches = ["aarch64", "arm", "i686", "x86_64"]

    parser = argparse.ArgumentParser(description="Backfill TUR libraries/*.json from published .debs")
    parser.add_argument("--component", action="append", choices=all_components, help="Filter component(s)")
    parser.add_argument(
        "--exclude-component",
        action="append",
        choices=all_components,
        default=[],
        help="Exclude component(s) (e.g. --exclude-component tur-multilib)",
    )
    parser.add_argument("--arch", action="append", choices=all_arches + ["all"], help="Filter arch(es)")
    parser.add_argument("--packages", nargs="+", help="Filter exact package name(s)")
    parser.add_argument("--max-size-mb", type=float, default=0.0, help="Skip .debs larger than N MB (0 = no limit)")
    parser.add_argument("--skip-all", action="store_true", help="Skip Architecture: all packages")
    parser.add_argument("--force", action="store_true", help="Overwrite existing libraries/*.json")
    parser.add_argument("--jobs", type=int, default=4, help="Parallel download/extract workers (default: 4)")
    parser.add_argument("--retries", type=int, default=3, help="Download attempts per URL (default: 3)")
    parser.add_argument("--timeout", type=int, default=120, help="Per-read socket timeout in seconds (default: 120)")
    parser.add_argument(
        "--delay",
        type=float,
        default=0.0,
        help="Optional per-request delay in seconds to throttle downloads (default: 0)",
    )
    parser.add_argument(
        "--base-url",
        default=None,
        help="Custom repository mirror/proxy base URL (default: direct GitHub Releases)",
    )
    parser.add_argument("--rebuild-index", action="store_true", help="Also regenerate dists/tur-packages/libraries-*.json")
    args = parser.parse_args()

    excluded = set(args.exclude_component)
    components = [c for c in (args.component or all_components) if c not in excluded]
    arch_filter = set(args.arch) if args.arch else None
    pkg_filter = set(args.packages) if args.packages else None
    max_bytes = int(args.max_size_mb * 1024 * 1024) if args.max_size_mb > 0 else 0

    pool_dir = repo_root / "pool"
    libs_dir = repo_root / "libraries"

    tasks: list[tuple[str, Path, Path, str, int]] = []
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
                print(
                    f"SKIP {comp}/{stub_path.name} ({format_size(size)} > {args.max_size_mb} MB)",
                    flush=True,
                )
                skipped += 1
                continue

            out_path = libs_dir / comp / (stub_path.stem + ".json")
            if out_path.is_file() and not args.force:
                skipped += 1
                continue

            tasks.append((comp, stub_path, out_path, filename_rel, size))

    total = len(tasks)
    total_size = sum(t[4] for t in tasks)
    mode_desc = f"mirror {args.base_url}" if args.base_url else "direct GitHub Releases"
    print(
        f"Queued {total} package(s) ({format_size(total_size)}) via {mode_desc} (skipped {skipped}).",
        flush=True,
    )

    ok_count = 0
    failed: list[tuple[str, str]] = []
    done = 0
    width = max(1, len(str(total)))

    pool = ThreadPoolExecutor(max_workers=max(1, args.jobs))
    interrupted = False
    try:
        futures = [
            pool.submit(
                process_one,
                comp,
                stub,
                out,
                fn,
                size,
                args.base_url,
                args.retries,
                args.timeout,
                args.delay,
            )
            for comp, stub, out, fn, size in tasks
        ]
        for fut in as_completed(futures):
            label, ok, size_bytes, detail = fut.result()
            done += 1
            prefix = f"[{done:>{width}}/{total}]"
            if ok:
                ok_count += 1
                print(f"{prefix} OK   {label} ({format_size(size_bytes)}): {detail}", flush=True)
            else:
                failed.append((label, detail))
                print(
                    f"{prefix} FAIL {label} ({format_size(size_bytes)}): {detail}",
                    file=sys.stderr,
                    flush=True,
                )
    except KeyboardInterrupt:
        interrupted = True
        print("\nInterrupted! Cancelling pending tasks (completed files are kept).", file=sys.stderr, flush=True)
        pool.shutdown(wait=False, cancel_futures=True)
    else:
        pool.shutdown(wait=True)

    print(f"Done: {ok_count} succeeded, {len(failed)} failed.", flush=True)
    if failed:
        print("Failed packages:", file=sys.stderr)
        for label, detail in failed:
            print(f"  - {label}: {detail}", file=sys.stderr)

    if args.rebuild_index and not interrupted:
        idx_args = argparse.Namespace(
            libraries_dir=str(libs_dir),
            dists_suite_dir=str(repo_root / "dists" / "tur-packages"),
            components=all_components,
            arches=all_arches,
        )
        cmd_build_index(idx_args)

    if interrupted:
        return 130
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
