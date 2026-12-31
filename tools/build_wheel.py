#!/usr/bin/env python3
"""Build a platform-specific Python wheel with the native library bundled.

Usage:
    python3 tools/build_wheel.py \
      --version 0.1.0 \
      --platform linux-x86_64 \
      --lib /tmp/libsqlpp.so \
      --out-dir dist

Produces:
    sqlpp-<version>-py3-none-linux_x86_64.whl  (libsqlpp.so inside sqlpp/)
    sqlpp-<version>-py3-none-win_amd64.whl     (libsqlpp.dll inside sqlpp/)

The wheel is pure Python plus the platform's native shared library; it is not
uploaded to PyPI yet and uses Linux's generic linux_x86_64 tag rather than a
manylinux tag until a containerized manylinux build exists.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import re
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

PLATFORMS = {
    "linux-x86_64": ("linux_x86_64", "libsqlpp.so"),
    "windows-x86_64": ("win_amd64", "libsqlpp.dll"),
}

_VERSION_RE = re.compile(r"^(\d+(?:\.\d+)*)(?:-?(a|alpha|b|beta|rc)\.?(\d+))?$")


def wheel_version(version: str) -> str:
    """Normalize a release version to PEP 440 for wheel metadata/filenames."""
    match = _VERSION_RE.fullmatch(version)
    if not match:
        raise SystemExit(f"cannot normalize version {version!r} to a PEP 440 wheel version")
    base, label, pre_number = match.groups()
    if not label:
        return base
    label = {"alpha": "a", "beta": "b"}.get(label, label)
    return f"{base}{label}{pre_number}"


def record_hash(data: bytes) -> str:
    digest = hashlib.sha256(data).digest()
    return "sha256=" + base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True)
    parser.add_argument("--platform", required=True, choices=sorted(PLATFORMS))
    parser.add_argument("--lib", required=True)
    parser.add_argument("--package-dir", default=str(ROOT / "python" / "sqlpp"))
    parser.add_argument("--out-dir", default="dist")
    args = parser.parse_args(argv)

    package_dir = Path(args.package_dir)
    lib_src = Path(args.lib)
    if not (package_dir / "__init__.py").is_file():
        raise SystemExit(f"missing Python package at {package_dir}")
    if not lib_src.is_file():
        raise SystemExit(f"missing native library: {lib_src}")

    plat_tag, lib_name = PLATFORMS[args.platform]
    version = wheel_version(args.version)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    wheel_path = out_dir / f"sqlpp-{version}-py3-none-{plat_tag}.whl"
    dist_info = f"sqlpp-{version}.dist-info"

    readme = (ROOT / "python" / "README.md").read_text(encoding="utf-8") if (ROOT / "python" / "README.md").is_file() else ""
    metadata = f"""Metadata-Version: 2.1
Name: sqlpp
Version: {version}
Summary: Sqlite++ DB-API 2.0 driver with bundled native library
Home-page: https://github.com/HMH-3080/sqlitepp
Download-URL: https://github.com/HMH-3080/sqlitepp/releases
License: Apache-2.0
Requires-Python: >=3.9
Description-Content-Type: text/markdown

{readme}
"""
    wheel_meta = f"""Wheel-Version: 1.0
Generator: sqlpp-build-wheel (tools/build_wheel.py)
Root-Is-Purelib: false
Tag: py3-none-{plat_tag}
"""
    entries: list[tuple[str, bytes, int]] = []
    entries.append(("sqlpp/__init__.py", (package_dir / "__init__.py").read_bytes(), 0o644))
    for src in sorted(package_dir.glob("*.py")):
        if src.name == "__init__.py":
            continue
        entries.append((f"sqlpp/{src.name}", src.read_bytes(), 0o644))
    entries.append((f"sqlpp/{lib_name}", lib_src.read_bytes(), 0o755))
    entries.append((f"{dist_info}/METADATA", metadata.encode("utf-8"), 0o644))
    entries.append((f"{dist_info}/WHEEL", wheel_meta.encode("utf-8"), 0o644))
    entries.append((f"{dist_info}/top_level.txt", b"sqlpp\n", 0o644))
    license_path = ROOT / "LICENSE"
    if license_path.is_file():
        entries.append((f"{dist_info}/licenses/LICENSE", license_path.read_bytes(), 0o644))

    records: list[tuple[str, str, str]] = []
    with zipfile.ZipFile(wheel_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arcname, data, mode in entries:
            info = zipfile.ZipInfo(arcname)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = (mode & 0o777) << 16
            zf.writestr(info, data)
            records.append((arcname, record_hash(data), str(len(data))))
        record_name = f"{dist_info}/RECORD"
        record_lines = [f"{name},{digest},{size}" for name, digest, size in records]
        record_lines.append(f"{record_name},,")
        info = zipfile.ZipInfo(record_name)
        info.compress_type = zipfile.ZIP_DEFLATED
        info.external_attr = 0o644 << 16
        zf.writestr(info, "\n".join(record_lines) + "\n")

    digest = hashlib.sha256(wheel_path.read_bytes()).hexdigest()
    print(f"{digest}  {wheel_path.name}")
    print(f"created {wheel_path} ({wheel_path.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
