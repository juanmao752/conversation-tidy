#!/usr/bin/env python3
"""Build and verify the six-file conversation-tidy runtime archive."""

import re
import sys
import tempfile
from pathlib import Path
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile


RUNTIME_FILES = (
    ".gitignore",
    "LICENSE",
    "README.md",
    "SKILL.md",
    "config.example.json",
    "scripts/prepare_titles.py",
)
PACKAGE_NAME = "conversation-tidy"


def verify_archive(path):
    """Reject missing, extra or duplicate archive entries."""
    expected = {f"{PACKAGE_NAME}/{name}" for name in RUNTIME_FILES}
    with ZipFile(path) as archive:
        entries = archive.namelist()
        if len(entries) != len(expected) or set(entries) != expected:
            raise ValueError("ZIP 条目不符合白名单：必须恰好包含 6 个运行文件")
        if archive.testzip() is not None:
            raise ValueError("ZIP 文件完整性校验失败")


def pack(root):
    text = (root / "SKILL.md").read_text(encoding="utf-8")
    frontmatter = re.match(r"\A---\n(.*?)\n---(?:\n|$)", text, re.S)
    version = re.search(r"^version: (\d+\.\d+\.\d+)$", frontmatter[1], re.M) if frontmatter else None
    if version is None:
        raise ValueError("SKILL.md 的版本须为 major.minor.patch")
    if any(not (root / name).is_file() for name in RUNTIME_FILES):
        raise ValueError("缺少白名单中的运行文件，打包终止")

    dist = root / "dist"
    dist.mkdir(exist_ok=True)
    output = dist / f"{PACKAGE_NAME}-{version[1]}.zip"
    with tempfile.TemporaryDirectory(prefix="pack-", dir=dist) as temp:
        draft = Path(temp) / output.name
        with ZipFile(draft, "w", compression=ZIP_DEFLATED) as archive:
            for name in RUNTIME_FILES:
                archive.write(root / name, f"{PACKAGE_NAME}/{name}")
        verify_archive(draft)
        draft.replace(output)
    return output


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    root = Path(__file__).resolve().parents[1]
    try:
        output = pack(root)
    except (OSError, ValueError, BadZipFile) as e:
        sys.exit(f"打包失败：{e}")
    root_entries = {name.split("/", 1)[0] for name in RUNTIME_FILES}
    excluded = sum(path.name not in root_entries for path in root.iterdir())
    print(f"已生成并校验 {output}（6 个白名单文件）")
    print(f"根目录其他 {excluded} 项未纳入；仅打包白名单中的路径。")


if __name__ == "__main__":
    main()
