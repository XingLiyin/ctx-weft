"""Record dependencies needed by the frozen desktop runtime."""
import hashlib
import importlib.util
import zipfile
from importlib.machinery import EXTENSION_SUFFIXES
from pathlib import Path
from types import SimpleNamespace

import pytest

script = Path(__file__).resolve().parents[2] / "scripts/build_nuitka_wheel.py"
spec = importlib.util.spec_from_file_location("build_nuitka_wheel", script)
assert spec is not None and spec.loader is not None
builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(builder)


def test_manifest_contains_external_imports_only(tmp_path):
    package = tmp_path / "ctx_weft"
    nested = package / "providers"
    nested.mkdir(parents=True)
    (package / "__init__.py").write_text("from . import providers\n", encoding="utf-8")
    (nested / "worker.py").write_text(
        "import json, asyncio\n"
        "import ctx_weft.providers\n"
        "from ctx_weft.protocols import Task\n"
        "from . import sibling\n"
        "from jinja2 import Environment\n"
        "def lazy():\n    from urllib import request\n",
        encoding="utf-8",
    )
    imports = builder.import_manifest(package)
    assert imports == sorted({
        "json", "asyncio", "jinja2", "jinja2.Environment", "urllib", "urllib.request",
    })


@pytest.mark.parametrize("leaked_source", [False, True])
def test_native_wheel_keeps_data_and_rejects_unexpected_code(tmp_path, monkeypatch, leaked_source):
    pytest.importorskip("wheel")
    binary_name = "ctx_weft" + EXTENSION_SUFFIXES[0]
    source = tmp_path / "source.whl"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("ctx_weft/__init__.py", "")
        archive.writestr("ctx_weft/template.jinja", "template")
        archive.writestr("ctx_weft-0.1.0.data/scripts/build_ctx_weft_nuitka.py", "builder")
        archive.writestr(
            "ctx_weft-0.1.0.dist-info/METADATA",
            "Metadata-Version: 2.1\nName: ctx-weft\nVersion: 0.1.0\n",
        )
        if leaked_source:
            archive.writestr("extra.py", "source")

    def compile_package(command, **kwargs):
        output = Path(next(arg.split("=", 1)[1] for arg in command if arg.startswith("--output-dir=")))
        output.mkdir()
        (output / binary_name).write_bytes(b"native")

    monkeypatch.setattr(builder, "subprocess", SimpleNamespace(run=compile_package))
    work = tmp_path / "work"
    work.mkdir()
    if leaked_source:
        with pytest.raises(ValueError, match="Unexpected code file in native wheel"):
            builder.build_wheel(source, tmp_path / "out", work, 1)
    else:
        result = builder.build_wheel(source, tmp_path / "out", work, 1)
        with zipfile.ZipFile(result) as archive:
            assert archive.read("ctx_weft/template.jinja") == b"template"
            assert binary_name in archive.namelist()
            assert not any(name.endswith((".py", ".pyc")) for name in archive.namelist())
            assert archive.read("ctx_weft-0.1.0.dist-info/ctx_weft_source.sha256").strip().decode() == (
                hashlib.sha256(source.read_bytes()).hexdigest()
            )
