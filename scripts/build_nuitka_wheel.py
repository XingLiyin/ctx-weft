#!/usr/bin/env python
"""Compile a ctx-weft source wheel as one extension package and repack it."""
from __future__ import annotations

import argparse
import ast
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import zipfile
from email.parser import BytesParser
from pathlib import Path


def import_manifest(package: Path) -> list[str]:
    """Record external imports which PyInstaller cannot see in a binary."""
    modules: set[str] = set()
    for source in package.rglob("*.py"):
        for node in ast.walk(ast.parse(source.read_bytes(), filename=str(source))):
            if isinstance(node, ast.Import):
                modules.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                modules.add(node.module)
                modules.update(
                    f"{node.module}.{alias.name}" for alias in node.names if alias.name != "*"
                )
    return sorted(name for name in modules if name.split(".")[0] != package.name)


def build_wheel(source_wheel: Path, output_dir: Path, work: Path, jobs: int) -> Path:
    from packaging.tags import Tag, sys_tags
    from wheel.wheelfile import WheelFile

    unpacked = work / "unpacked"
    source_bytes = source_wheel.read_bytes()
    source_digest = hashlib.sha256(source_bytes).hexdigest()
    with zipfile.ZipFile(io.BytesIO(source_bytes)) as archive:
        archive.extractall(unpacked)
    metadata_path, = unpacked.glob("*.dist-info/METADATA")
    metadata = BytesParser().parsebytes(metadata_path.read_bytes())
    package = unpacked / "ctx_weft"
    if metadata["Name"].replace("_", "-") != "ctx-weft" or not (package / "__init__.py").is_file():
        raise ValueError("The input must be a ctx-weft source wheel")

    imports = import_manifest(package)
    native = work / "native"
    subprocess.run(
        [
            sys.executable, "-m", "nuitka", "--mode=package", "--no-pyi-file",
            "--lto=no", f"--jobs={jobs}", f"--output-dir={native}", package.name,
        ],
        cwd=unpacked,
        check=True,
    )
    binary, = [path for path in native.glob("ctx_weft.*") if path.suffix in {".pyd", ".so"}]
    native_binary = unpacked / binary.name
    shutil.copy2(binary, native_binary)

    # Keep package data and distribution metadata at their original paths.
    for source in package.rglob("*.py"):
        source.unlink()
    for bytecode in package.rglob("*.pyc"):
        bytecode.unlink()
    for helper in unpacked.glob("*.data/scripts/build_ctx_weft_nuitka.py"):
        helper.unlink()
    for path in unpacked.rglob("*"):
        if path.is_file() and path != native_binary and path.suffix.lower() in {
            ".py", ".pyc", ".pyo", ".pyi", ".pyd", ".so",
        }:
            raise ValueError(f"Unexpected code file in native wheel: {path.relative_to(unpacked)}")
    (package / "_nuitka_imports.json").write_text(json.dumps(imports, indent=2), encoding="utf-8")
    python_tag = next(sys_tags())
    platform = sysconfig.get_platform().replace("-", "_").replace(".", "_")
    tag = Tag(python_tag.interpreter, python_tag.abi, platform)
    info = metadata_path.parent
    (info / "ctx_weft_source.sha256").write_text(source_digest + "\n", encoding="ascii")
    (info / "RECORD").unlink(missing_ok=True)
    (info / "WHEEL").write_text(
        "Wheel-Version: 1.0\nGenerator: ctx-weft Nuitka build\n"
        f"Root-Is-Purelib: false\nTag: {tag}\n",
        encoding="utf-8",
    )
    output_dir.mkdir(parents=True, exist_ok=True)
    result = output_dir / f"ctx_weft-{metadata['Version']}-{tag}.whl"
    with WheelFile(result, "w") as archive:
        archive.write_files(str(unpacked))
    return result


def main() -> None:
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-wheel", type=Path)
    parser.add_argument("--output-dir", type=Path, default=root / "dist" / "native")
    parser.add_argument("--work-dir", type=Path, default=Path(tempfile.gettempdir()) / "ctx-weft")
    parser.add_argument("--result-file", type=Path, help="Write the resulting wheel's absolute path")
    parser.add_argument("--jobs", type=int, default=min(os.cpu_count() or 1, 4))
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error("--jobs must be positive")
    args.work_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.work_dir) as temporary:
        work = Path(temporary).resolve()
        source = args.source_wheel
        if source is None:
            subprocess.run([
                "uv", "build", "--wheel", "--project", str(root),
                "--out-dir", str(work / "source"),
            ], check=True)
            source, = (work / "source").glob("*.whl")
        result = build_wheel(source.resolve(), args.output_dir.resolve(), work, args.jobs)
    if args.result_file:
        args.result_file.write_text(str(result), encoding="utf-8")
    print(result, flush=True)


if __name__ == "__main__":
    main()
