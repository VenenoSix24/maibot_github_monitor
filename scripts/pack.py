"""一键打包 MaiBot 插件发布压缩包（仅包含运行时必需文件）。"""

from __future__ import annotations

import json
from pathlib import Path
import sys
import zipfile

ROOT = Path(__file__).resolve().parent.parent
REQUIRED_FILES = ("_manifest.json", "plugin.py", "LICENSE", "README.md")


def pack_plugin(output_dir: Path | None = None) -> Path:
    """校验必需文件并按 _manifest.json 版本号生成 github_monitor_v{version}.zip。"""
    for rel in REQUIRED_FILES:
        if not (ROOT / rel).is_file():
            raise FileNotFoundError(f"缺少必需发布文件: {rel}")

    manifest = json.loads((ROOT / "_manifest.json").read_text(encoding="utf-8"))
    version = str(manifest.get("version") or "").strip()
    if not version:
        raise ValueError("_manifest.json 缺少有效的 version 字段")

    include_files = sorted(
        {
            *(ROOT / name for name in REQUIRED_FILES),
            *ROOT.glob("*.py"),
        },
        key=lambda p: p.name,
    )

    dest_dir = output_dir or ROOT
    dest_dir.mkdir(parents=True, exist_ok=True)
    zip_path = dest_dir / f"github_monitor_v{version}.zip"

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for file_path in include_files:
            zf.write(file_path, arcname=file_path.name)

    return zip_path


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    out = pack_plugin(target)
    sys.stdout.write(f"Packed: {out} ({out.stat().st_size} bytes)\n")
