#!/usr/bin/env python
"""Produce source, Windows and Linux wheels from a single source wheel."""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sysconfig
import tempfile
import zipfile
from pathlib import Path


def build_release(output_dir: Path) -> None:
    if sysconfig.get_platform() != "win-amd64":
        raise RuntimeError("Building both release wheels requires Windows x64 and Linux Docker")
    root = Path(__file__).resolve().parents[1]
    scripts = root / "scripts"
    with tempfile.TemporaryDirectory(prefix="ctx-weft-release-") as temporary:
        stage = Path(temporary)
        subprocess.run(
            ["uv", "build", "--wheel", "--out-dir", str(stage)], cwd=root, check=True,
        )
        source, = stage.glob("ctx_weft-*-py3-none-any.whl")
        with zipfile.ZipFile(source) as archive:
            helper, = [name for name in archive.namelist() if name.endswith(
                ".data/scripts/build_ctx_weft_nuitka.py"
            )]
            compiler = stage / "build_ctx_weft_nuitka.py"
            compiler.write_bytes(archive.read(helper))
        requirements = stage / "native-build-requirements.txt"
        shutil.copy2(scripts / requirements.name, requirements)
        subprocess.run([
            "uv", "run", "--no-project", "--python", "3.11",
            "--with-requirements", str(requirements),
            "--with", f"ctx-weft[builtin,mcp,skills,llm,sql] @ {source.as_uri()}",
            "python", str(compiler), "--source-wheel", str(source), "--output-dir", str(stage),
        ], check=True, cwd=root)
        linux = stage / "linux"
        subprocess.run([
            "docker", "build", "--platform", "linux/amd64",
            "--file", str(scripts / "Dockerfile.native"),
            "--output", f"type=local,dest={linux}", str(stage),
        ], check=True)
        prefix = source.name.removesuffix("py3-none-any.whl")
        windows_wheel = stage / f"{prefix}cp311-cp311-win_amd64.whl"
        linux_wheel = linux / f"{prefix}cp311-cp311-linux_x86_64.whl"
        wheels = (source, windows_wheel, linux_wheel)
        for wheel in wheels:
            if not wheel.is_file():
                raise RuntimeError(f"Missing release artifact: {wheel.name}")
        output_dir.mkdir(parents=True, exist_ok=True)
        for wheel in wheels:
            shutil.copy2(wheel, output_dir / wheel.name)
            print(output_dir / wheel.name, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=Path(__file__).resolve().parents[1] / "dist" / "release")
    build_release(parser.parse_args().output_dir.resolve())
