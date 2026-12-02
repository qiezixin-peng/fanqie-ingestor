from __future__ import annotations

import importlib
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[4]
SOURCE = Path(__file__).with_name("observe_requests.ts")
OUTPUT = Path(__file__).resolve().parent.parent / "observe_requests.bundle.js"


def main() -> None:
    frida: Any = importlib.import_module("frida")
    compiler = frida.Compiler()
    compiler.on("diagnostics", print)
    bundle = compiler.build(str(SOURCE), project_root=str(Path(__file__).parent))
    OUTPUT.write_text(bundle, encoding="utf-8")
    print(f"Built {OUTPUT.relative_to(ROOT)} ({OUTPUT.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
