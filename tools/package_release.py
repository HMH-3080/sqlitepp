#!/usr/bin/env python3
"""Build a core Sqlite++ release archive for one platform.

Usage:
    python3 tools/package_release.py \
      --version 0.1.0 \
      --platform linux-x86_64 \
      --cli /tmp/sqlpp \
      --lib /tmp/libsqlpp.so \
      --import-lib /tmp/libsqlpp.lib \
      --header include/sqlpp.h \
      --commit "$GITHUB_SHA" \
      --out-dir dist

Linux archive:   sqlpp-<version>-linux-x86_64.tar.gz
Windows archive: sqlpp-<version>-windows-x86_64.zip

The archive is self-contained: CLI, shared library, C ABI header, C examples
and project docs. It prints the archive SHA-256; the release workflow merges
each platform's output into a single SHA256SUMS file.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import shutil
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def copy_file(src: Path, dst: Path, mode: int | None = None) -> None:
    if not src.is_file():
        raise SystemExit(f"missing input file: {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    if mode is not None:
        dst.chmod(mode)


def build_stage(args: argparse.Namespace, stage: Path) -> Path:
    is_windows = args.platform.startswith("windows")
    root = stage / f"sqlpp-{args.version}-{args.platform}"
    (root / "bin").mkdir(parents=True)
    (root / "lib").mkdir(parents=True)
    (root / "include").mkdir(parents=True)
    (root / "examples" / "c").mkdir(parents=True)

    cli_src = Path(args.cli)
    lib_src = Path(args.lib)
    header_src = Path(args.header)
    if is_windows:
        if not cli_src.name.lower().endswith(".exe"):
            raise SystemExit("--cli must be a .exe for windows-x86_64")
        copy_file(cli_src, root / "bin" / "sqlpp.exe")
        # Keep the original DLL name so the import library's references match.
        copy_file(lib_src, root / "bin" / lib_src.name)
        if args.import_lib:
            imp = Path(args.import_lib)
            copy_file(imp, root / "lib" / imp.name)
        else:
            raise SystemExit("--import-lib is required for windows-x86_64")
    else:
        copy_file(cli_src, root / "bin" / "sqlpp", 0o755)
        copy_file(lib_src, root / "lib" / lib_src.name, 0o755)
        if args.import_lib:
            imp = Path(args.import_lib)
            copy_file(imp, root / "lib" / imp.name)

    copy_file(header_src, root / "include" / "sqlpp.h")

    for name in ("README.md", "LICENSE", "CHANGELOG.md", "SECURITY.md"):
        src = ROOT / name
        if src.is_file():
            copy_file(src, root / name)

    examples = ROOT / "examples" / "c"
    if examples.is_dir():
        for src in sorted(examples.glob("*.c")):
            copy_file(src, root / "examples" / "c" / src.name)

    built_date = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    layout = (
        "  bin/sqlpp.exe          CLI (Windows)\n"
        "  bin/libsqlpp.dll       runtime DLL (Windows)\n"
        "  lib/libsqlpp.lib       import library (Windows)\n"
        if is_windows
        else "  bin/sqlpp              CLI (Linux)\n"
        "  lib/libsqlpp.so        shared library (Linux)\n"
    )
    package_info = f"""Sqlite++ {args.version} ({args.platform})
commit: {args.commit or 'unknown'}
built:  {built_date}

Contents:
{layout}  include/sqlpp.h        C ABI header
  examples/c/             C ABI examples
  README.md, LICENSE, CHANGELOG.md, SECURITY.md

Quick check:
  Linux:   ./bin/sqlpp app.db "CREATE TABLE t (x INTEGER); INSERT INTO t VALUES (1); SELECT * FROM t;"
  Windows: .\\bin\\sqlpp.exe app.db "CREATE TABLE t (x INTEGER); INSERT INTO t VALUES (1); SELECT * FROM t;"

C:
  cc -std=c11 -Iinclude examples/c/c_api_example.c -Llib -lsqlpp -Wl,-rpath,$PWD/lib -o c_api_example
  Windows (clang-cl/MSVC-style clang): clang -std=c11 -Iinclude examples/c/c_api_example.c lib/libsqlpp.lib -o c_api_example.exe
  Keep libsqlpp.dll next to the executable or on PATH when linking the DLL.

Sqlite++ uses its own CAT9/WAL v2 file format and is NOT byte-compatible with
SQLite3 database files. It is an early preview; keep backups with .backup /
restore or the backup API.
"""
    (root / "PACKAGE.txt").write_text(package_info, encoding="utf-8")
    return root


def make_archive(root: Path, out_dir: Path, platform: str, version: str) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = f"sqlpp-{version}-{platform}"
    files = sorted(p for p in root.rglob("*") if p.is_file())
    if platform.startswith("windows"):
        archive = out_dir / f"{stem}.zip"
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for path in files:
                arcname = path.relative_to(root.parent).as_posix()
                zf.write(path, arcname)
    else:
        archive = out_dir / f"{stem}.tar.gz"
        with tarfile.open(archive, "w:gz") as tf:
            for path in files:
                arcname = path.relative_to(root.parent).as_posix()
                tf.add(path, arcname=arcname, recursive=False)
    return archive


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True)
    parser.add_argument("--platform", required=True, choices=["linux-x86_64", "windows-x86_64"])
    parser.add_argument("--cli", required=True)
    parser.add_argument("--lib", required=True)
    parser.add_argument("--import-lib", default="")
    parser.add_argument("--header", required=True)
    parser.add_argument("--commit", default="")
    parser.add_argument("--out-dir", default="dist")
    args = parser.parse_args(argv)

    with tempfile.TemporaryDirectory(prefix="sqlpp-release-stage-") as tmp:
        root = build_stage(args, Path(tmp))
        archive = make_archive(root, Path(args.out_dir), args.platform, args.version)
    digest = sha256_file(archive)
    print(f"{digest}  {archive.name}")
    print(f"created {archive} ({archive.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
