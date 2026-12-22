#!/usr/bin/env python3
"""打包可重现的 memlog OSS 发布产物：

- dist/memlog-<version>.tar.gz  （确定性 tar + gzip mtime=0，内含 update-manifest.json）
- dist/SHA256SUMS.txt
- dist/update-meta.json

同一输入目录与参数多次运行，生成的 tar.gz 字节与 SHA-256 完全一致。
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import os
import sys
import tarfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import importlib.util

_spec = importlib.util.spec_from_file_location("make_manifest", HERE / "make-manifest.py")
assert _spec and _spec.loader
_mm = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mm)


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def package_release(
    root: Path,
    out_dir: Path,
    version: str,
    *,
    repo: str = _mm.DEFAULT_REPO,
    runtime_version: int = _mm.DEFAULT_RUNTIME_VERSION,
    schema_version: int = _mm.DEFAULT_SCHEMA_VERSION,
    min_python: str = _mm.DEFAULT_MIN_PYTHON,
    min_macos: str = _mm.DEFAULT_MIN_MACOS,
    release_notes_url: str | None = None,
) -> dict:
    root = root.resolve()
    out_dir = out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    clean_version = version.strip().lstrip("vV")
    manifest = _mm.build_manifest(
        root,
        clean_version,
        repo=repo,
        runtime_version=runtime_version,
        schema_version=schema_version,
        min_python=min_python,
        min_macos=min_macos,
    )
    manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")

    asset_name = f"memlog-{clean_version}.tar.gz"
    archive_path = out_dir / asset_name
    top_prefix = f"memlog-{clean_version}"

    # 确定性 tar.gz：固定顺序、mtime=0、uid/gid=0、uname/gname=""、gzip mtime=0
    with archive_path.open("wb") as raw_f:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw_f, mtime=0, compresslevel=9) as gz_f:
            with tarfile.open(fileobj=gz_f, mode="w", format=tarfile.PAX_FORMAT) as tf:
                for rel in sorted(manifest["files"]):
                    src = root / rel
                    data = src.read_bytes()
                    info = tarfile.TarInfo(name=f"{top_prefix}/{rel}")
                    info.size = len(data)
                    info.mtime = 0
                    info.uid = 0
                    info.gid = 0
                    info.uname = ""
                    info.gname = ""
                    info.mode = 0o755 if os.access(src, os.X_OK) else 0o644
                    tf.addfile(info, io.BytesIO(data))

                m_info = tarfile.TarInfo(name=f"{top_prefix}/update-manifest.json")
                m_info.size = len(manifest_bytes)
                m_info.mtime = 0
                m_info.uid = 0
                m_info.gid = 0
                m_info.uname = ""
                m_info.gname = ""
                m_info.mode = 0o644
                tf.addfile(m_info, io.BytesIO(manifest_bytes))

    sha256 = _file_sha256(archive_path)
    sums_path = out_dir / "SHA256SUMS.txt"
    sums_path.write_text(f"{sha256}  {asset_name}\n", encoding="utf-8")

    notes_url = release_notes_url or f"https://github.com/{repo}/releases/tag/v{clean_version}"
    meta = {
        "format_version": _mm.MANIFEST_FORMAT_VERSION,
        "repo": repo,
        "version": clean_version,
        "min_python": min_python,
        "min_macos": min_macos,
        "runtime_version": int(runtime_version),
        "schema_version": int(schema_version),
        "asset_name": asset_name,
        "sha256": sha256,
        "release_notes_url": notes_url,
    }
    meta_path = out_dir / "update-meta.json"
    meta_path.write_text(json.dumps(meta, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")

    return {
        "archive": str(archive_path),
        "sha256sums": str(sums_path),
        "meta_path": str(meta_path),
        "meta": meta,
        "manifest": manifest,
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="打包可重现的 memlog OSS Release 产物")
    p.add_argument("--root", type=Path, default=Path("."))
    p.add_argument("--out-dir", type=Path, default=Path("dist"))
    p.add_argument("--version", help="版本号（默认读根目录 VERSION）")
    p.add_argument("--repo", default=_mm.DEFAULT_REPO)
    p.add_argument("--runtime-version", type=int, default=_mm.DEFAULT_RUNTIME_VERSION)
    p.add_argument("--schema-version", type=int, default=_mm.DEFAULT_SCHEMA_VERSION)
    p.add_argument("--min-python", default=_mm.DEFAULT_MIN_PYTHON)
    p.add_argument("--min-macos", default=_mm.DEFAULT_MIN_MACOS)
    p.add_argument("--release-notes-url")
    args = p.parse_args(argv)

    root = args.root.resolve()
    version = args.version
    if not version:
        vf = root / "VERSION"
        if not vf.is_file():
            raise SystemExit("缺少 --version 且根目录没有 VERSION 文件")
        version = vf.read_text(encoding="utf-8").strip()

    res = package_release(
        root,
        args.out_dir,
        version,
        repo=args.repo,
        runtime_version=args.runtime_version,
        schema_version=args.schema_version,
        min_python=args.min_python,
        min_macos=args.min_macos,
        release_notes_url=args.release_notes_url,
    )
    print(json.dumps(res["meta"], indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
