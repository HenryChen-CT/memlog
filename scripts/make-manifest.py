#!/usr/bin/env python3
"""生成可重现的 update-manifest.json（仅用于 OSS 公开版发版与本地校验）。

记录版本号、可信仓库名、运行环境/依赖/数据库兼容代际，以及全部官方受管文件的 SHA-256 哈希。
不纳入 .git/、.venv/、bin/、__pycache__/、dist/、update-manifest.json 自身等非受管目录或构建产物。
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

MANIFEST_FORMAT_VERSION = 1
DEFAULT_REPO = "HenryChen-CT/memlog"
DEFAULT_RUNTIME_VERSION = 1
DEFAULT_SCHEMA_VERSION = 1
DEFAULT_MIN_PYTHON = "3.12"
DEFAULT_MIN_MACOS = "14.0"

IGNORED_DIRS = {
    ".git",
    ".venv",
    ".pytest_cache",
    ".mypy_cache",
    "__pycache__",
    "bin",
    "build",
    "dist",
    "memlog.egg-info",
}
IGNORED_FILES = {
    ".DS_Store",
    "update-manifest.json",
}
# 官方受管路径前缀或顶层文件：清单只管这些；用户自定义 plugins/<custom>/ 不在其中
MANAGED_TOP_FILES = {
    "VERSION",
    "pyproject.toml",
    "README.md",
    "README.en.md",
    "AGENTS.md",
    "AGENT_INSTALL.md",
    "CHANGELOG.md",
    "CLAUDE.md",
    "LICENSE",
    ".gitignore",
}
MANAGED_TOP_DIRS = {
    "memlog",
    "plugins",
    "sensors",
    "launchd",
    "scripts",
    "tests",
    "docs",
    ".github",
}


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def is_managed_rel(rel: Path) -> bool:
    parts = rel.parts
    if not parts:
        return False
    if any(p in IGNORED_DIRS or p.startswith(".memlog-update") for p in parts):
        return False
    if parts[-1] in IGNORED_FILES or parts[-1].endswith(".pyc"):
        return False
    if len(parts) == 1:
        return parts[0] in MANAGED_TOP_FILES
    return parts[0] in MANAGED_TOP_DIRS


def collect_managed_hashes(root: Path) -> dict[str, str]:
    root = root.resolve()
    hashes: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        rel = path.relative_to(root)
        if not is_managed_rel(rel):
            continue
        hashes[rel.as_posix()] = file_sha256(path)
    return hashes


def collect_builtin_plugins(files: dict[str, str]) -> list[str]:
    plugins = set()
    for rel in files:
        parts = Path(rel).parts
        if len(parts) >= 2 and parts[0] == "plugins":
            plugins.add(parts[1])
    return sorted(plugins)


def build_manifest(
    root: Path,
    version: str,
    *,
    repo: str = DEFAULT_REPO,
    runtime_version: int = DEFAULT_RUNTIME_VERSION,
    schema_version: int = DEFAULT_SCHEMA_VERSION,
    min_python: str = DEFAULT_MIN_PYTHON,
    min_macos: str = DEFAULT_MIN_MACOS,
) -> dict:
    files = collect_managed_hashes(root)
    return {
        "format_version": MANIFEST_FORMAT_VERSION,
        "repo": repo.strip(),
        "version": version.strip().lstrip("vV"),
        "runtime_version": int(runtime_version),
        "schema_version": int(schema_version),
        "min_python": min_python.strip(),
        "min_macos": min_macos.strip(),
        "builtin_plugins": collect_builtin_plugins(files),
        "files": files,
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="生成 memlog OSS update-manifest.json")
    p.add_argument("--root", type=Path, default=Path("."), help="仓库根目录")
    p.add_argument("--version", help="版本号（默认读根目录 VERSION）")
    p.add_argument("--repo", default=DEFAULT_REPO)
    p.add_argument("--runtime-version", type=int, default=DEFAULT_RUNTIME_VERSION)
    p.add_argument("--schema-version", type=int, default=DEFAULT_SCHEMA_VERSION)
    p.add_argument("--min-python", default=DEFAULT_MIN_PYTHON)
    p.add_argument("--min-macos", default=DEFAULT_MIN_MACOS)
    p.add_argument("--output", type=Path, default=Path("update-manifest.json"))
    args = p.parse_args(argv)

    root = args.root.resolve()
    version = args.version
    if not version:
        vf = root / "VERSION"
        if not vf.is_file():
            raise SystemExit("缺少 --version 且根目录没有 VERSION 文件")
        version = vf.read_text(encoding="utf-8").strip()

    manifest = build_manifest(
        root,
        version,
        repo=args.repo,
        runtime_version=args.runtime_version,
        schema_version=args.schema_version,
        min_python=args.min_python,
        min_macos=args.min_macos,
    )
    out = args.output if args.output.is_absolute() else root / args.output
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
