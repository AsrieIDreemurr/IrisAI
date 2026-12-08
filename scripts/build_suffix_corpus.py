"""重建 Seppia Tier-2 后缀语料库（data/seppia_suffix.bin）。

收录本机项目代码、脚本、规范/提示词、文档与《幻想乡沙盒》MOD 协议/测试用例，
自动跳过 .venv、缓存、私人记忆与密钥文件，并对疑似令牌脱敏后交给 seppia suffix-build 索引。
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from run_qwen4_seppia import MODEL, SUFFIX_CORPUS, find_seppia

ROOT = Path(__file__).resolve().parents[1]
ALLOW_EXT = {".py", ".js", ".css", ".html", ".json", ".yaml", ".yml", ".md", ".txt", ".gd", ".ps1"}
SKIP_DIRS = {".venv", "__pycache__", ".git", "vendor", "node_modules", ".运行", ".历史", ".回收站", "记忆", "截图"}
REDACT_RE = re.compile(r"(?:iris-[A-Za-z0-9_\-]{12,}|hf_[A-Za-z0-9]{12,}|sk-[A-Za-z0-9_\-]{16,})")

SOURCES = [
    ROOT / "hub",
    ROOT / "scripts",
    ROOT / "docs",
    ROOT / "knowledge/规范",
    ROOT / "knowledge/系统提示词",
    ROOT / "tools/thsandbox_mod",
]


def collect(stage):
    files, redactions = 0, 0

    def add_file(p, rel):
        nonlocal files, redactions
        try:
            if p.stat().st_size > 2 * 1024 * 1024:
                return
            text = p.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return
        cleaned, n = REDACT_RE.subn("<REDACTED>", text)
        redactions += n
        dst = stage / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(cleaned, encoding="utf-8", newline="\n")
        files += 1

    for src in SOURCES:
        if not src.exists():
            continue
        for cur, dirs, names in os.walk(src):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
            for name in names:
                p = Path(cur) / name
                if p.suffix.lower() in ALLOW_EXT:
                    add_file(p, p.relative_to(ROOT))

    for p in sorted((ROOT / "config").glob("*.example.*")):
        if p.is_file():
            add_file(p, p.relative_to(ROOT))

    return files, redactions


def main():
    seppia = find_seppia()
    if not seppia.is_file() or not MODEL.is_file():
        print(f"缺少 Seppia 或模型文件：{seppia} / {MODEL}", file=sys.stderr)
        return 1
    SUFFIX_CORPUS.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="seppia_suffix_") as tmp:
        stage = Path(tmp)
        files, redactions = collect(stage)
        print(f"已收集 {files} 个文本文件（额外脱敏 {redactions} 处），开始构建 {SUFFIX_CORPUS} ...", flush=True)
        out_tmp = SUFFIX_CORPUS.with_suffix(".bin.tmp")
        cmd = [str(seppia), "suffix-build", str(MODEL), "--input", str(stage), "--out", str(out_tmp), "--stats"]
        r = subprocess.run(cmd, cwd=ROOT)
        if r.returncode != 0 or not out_tmp.is_file():
            return r.returncode or 1
        os.replace(out_tmp, SUFFIX_CORPUS)
        print(f"构建完成：{SUFFIX_CORPUS}（{SUFFIX_CORPUS.stat().st_size / 2**20:.2f} MiB）", flush=True)
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
