"""按实时空闲显存启动 Qwen4-35B-A3B / Seppia；由 llama-swap 调用：python run_qwen4_seppia.py 端口 [选项]。

启动前通过 nvidia-smi 读取 GPU 0 空闲显存，按草稿模式扣除 Windows WDDM 安全余量（Hybrid/DFlash2 留 450 MiB，
MTP 留 580 MiB）后动态计算 --vram-budget，避免 --vram-budget auto 在 Windows 12 GB 显卡上触发共享内存溢出。
默认上下文 256K（262144）、SealKV 2-bit（kv=seal2）、DFlash2(int4) + Suffix 混合草稿（自动挂载 data/seppia_suffix.bin）
与 --prefill-chunk 4096。
"""
import argparse
import datetime as dt
import os
import shutil
import subprocess
import sys
from pathlib import Path

import psutil

from launcher_util import close_job, kill_with_me, make_room
from startup_error import refuse

ROOT = Path(__file__).resolve().parents[1]
MODEL = ROOT / "models/llm/Qwen4-35B-A3B-UD-IQ4_XS/Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002.gguf"
MMPROJ = ROOT / "models/llm/Qwen4-35B-A3B-UD-IQ4_XS/mmproj-BF16.gguf"
DFLASH2 = ROOT / "models/llm/Qwen4-35B-A3B-UD-IQ4_XS/dflash2"
SUFFIX_CORPUS = ROOT / "data/seppia_suffix.bin"
KV_DISK_DIR = ROOT / "data/seppia_kv_disk"
KV_DISK_BUDGET = "8gb"
KV_DISK_MIN_FREE_GIB = 15.0
MODEL_ID = "qwen4-35b-a3b-seppia"
LOG_NAME = "run_qwen4_seppia.log"


def find_seppia():
    """查找本机 Seppia 可执行文件（兼容 bin/seppia-0.5.0 与自动下载安装的 bin/seppia）。"""
    for cand in (
        ROOT / "bin/seppia-0.5.0/bin/seppia.exe",
        ROOT / "bin/seppia/bin/seppia.exe",
        ROOT / "bin/seppia/seppia.exe",
    ):
        if cand.is_file():
            return cand
    bin_dir = ROOT / "bin"
    if bin_dir.is_dir():
        for d in sorted(bin_dir.iterdir(), reverse=True):
            if d.is_dir() and d.name.lower().startswith("seppia"):
                for rel in ("bin/seppia.exe", "seppia.exe"):
                    p = d / rel
                    if p.is_file():
                        return p
                for sub in sorted(d.glob("*/bin/seppia.exe"), reverse=True):
                    if sub.is_file():
                        return sub
    return ROOT / "bin/seppia/bin/seppia.exe"

# Windows WDDM 显存安全余量：实测 draft=int4 留 450 MiB、MTP 留 580 MiB 均零溢出且吃满热专家槽位。
# 1 GB --vram-budget 对应约 1,000 MiB 实际显存增量。
WDDM_RESERVE_BY_DRAFTER = {"hybrid": 450, "dflash2": 450, "mtp": 580}
MIN_VRAM_BUDGET_GB = 6.0
MAX_VRAM_BUDGET_GB = 10.3
MIN_FREE_VRAM_MIB = 6400
# 256K + seal2：锁页专家 16.7 GiB + KV/停放/运行开销 ≈ 18.8–20.1 GiB，另留约 1.5–2 GiB 给系统
MIN_RAM_GIB = 20.5
DEFAULT_CTX = 262144
PREFILL_CHUNK = 4096


def free_vram_mib():
    out = subprocess.check_output(
        ["nvidia-smi", "--id=0", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
        text=True,
        timeout=10,
        creationflags=subprocess.CREATE_NO_WINDOW,
    ).strip()
    return int(out.splitlines()[0].strip())


def compute_budget_gb(free_mib, drafter):
    reserve = WDDM_RESERVE_BY_DRAFTER.get(drafter, 580)
    raw = (free_mib - reserve) / 1000.0
    return round(max(MIN_VRAM_BUDGET_GB, min(MAX_VRAM_BUDGET_GB, raw)), 2)


def resolve_kv_disk(mode):
    """返回启用时的 NVMe KV 停放目录；空间不足或显式 off 时返回 None。"""
    if not mode or str(mode).lower() == "off":
        return None
    target = KV_DISK_DIR if str(mode).lower() == "auto" else (
        Path(mode) if Path(mode).is_absolute() else (ROOT / mode)
    )
    probe = target
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        free_gib = shutil.disk_usage(probe).free / 2**30
    except OSError:
        return None
    if free_gib < KV_DISK_MIN_FREE_GIB:
        return None
    target.mkdir(parents=True, exist_ok=True)
    return target


def build_command(seppia_exe, port, budget_gb, drafter, ctx, model_id=MODEL_ID, model_path=MODEL, kv_disk=None, kv_disk_budget=KV_DISK_BUDGET):
    cmd = [
        str(seppia_exe), "serve", str(model_path),
        "--host", "127.0.0.1",
        "--port", str(port),
        "--model-id", model_id,
        "--quant", "kv=seal2",
        "--embed-host",
        "--vram-budget", f"{budget_gb:.2f}gb",
        "--ctx", str(ctx),
        "--prefill-chunk", str(PREFILL_CHUNK),
        "--no-banner",
    ]
    if kv_disk:
        cmd += ["--kv-disk", str(kv_disk), "--kv-disk-budget", str(kv_disk_budget)]
    if MMPROJ.is_file():
        cmd += ["--vision", str(MMPROJ), "--quant", "vision=int4"]
    if drafter == "hybrid" and (DFLASH2 / "model.safetensors").is_file():
        cmd += ["--drafter", "hybrid", "--drafter-path", str(DFLASH2), "--quant", "draft=int4"]
        if SUFFIX_CORPUS.is_file():
            cmd += ["--suffix-corpus", str(SUFFIX_CORPUS)]
    elif drafter == "dflash2" and (DFLASH2 / "model.safetensors").is_file():
        cmd += ["--drafter", "dflash2", "--drafter-path", str(DFLASH2), "--quant", "draft=int4"]
    else:
        cmd += ["--drafter", "mtp"]
    return cmd


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port", type=int)
    parser.add_argument("--drafter", choices=["hybrid", "dflash2", "mtp"], default="hybrid")
    parser.add_argument("--ctx", type=int, default=DEFAULT_CTX)
    parser.add_argument("--model-id", default=MODEL_ID)
    parser.add_argument("--model", default="")
    parser.add_argument("--kv-disk", default="auto")
    parser.add_argument("--kv-disk-budget", default=KV_DISK_BUDGET)
    args = parser.parse_args()
    port = args.port
    model_id = args.model_id
    ctx = args.ctx
    seppia_exe = find_seppia()
    model_path = (ROOT / args.model) if args.model and not Path(args.model).is_absolute() else (Path(args.model) if args.model else MODEL)
    if not 1 <= port <= 65535:
        parser.error("端口必须在 1–65535 之间")

    if not seppia_exe.is_file() or not model_path.is_file():
        return refuse(ROOT, model_id, LOG_NAME, f"Qwen4 Seppia 不启动：缺少引擎或模型文件：{seppia_exe}；{model_path}")

    avail_ram = psutil.virtual_memory().available / 2**30
    if avail_ram < MIN_RAM_GIB and make_room(ROOT, MIN_RAM_GIB):
        avail_ram = psutil.virtual_memory().available / 2**30
    if avail_ram < MIN_RAM_GIB:
        return refuse(
            ROOT, model_id, LOG_NAME,
            f"Qwen4 Seppia 不启动：可用内存 {avail_ram:.1f} GiB，至少需要 {MIN_RAM_GIB:.1f} GiB（锁页专家与 256K 缓存约占 19–20 GiB）。",
        )

    try:
        free_mib = free_vram_mib()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return refuse(ROOT, model_id, LOG_NAME, f"Qwen4 Seppia 不启动：无法读取 GPU 0 空闲显存：{exc}")
    if free_mib < MIN_FREE_VRAM_MIB:
        return refuse(
            ROOT, model_id, LOG_NAME,
            f"Qwen4 Seppia 不启动：GPU 0 空闲显存 {free_mib} MiB，低于最低要求 {MIN_FREE_VRAM_MIB} MiB。",
        )

    drafter = args.drafter if (args.drafter == "mtp" or (DFLASH2 / "model.safetensors").is_file()) else "mtp"
    budget_gb = compute_budget_gb(free_mib, drafter)
    kv_disk = resolve_kv_disk(args.kv_disk)
    cmd = build_command(seppia_exe, port, budget_gb, drafter, ctx, model_id, model_path, kv_disk, args.kv_disk_budget)

    log_path = ROOT / "logs" / LOG_NAME
    log_path.parent.mkdir(exist_ok=True)
    suffix_note = f"+suffix({SUFFIX_CORPUS.name})" if (drafter == "hybrid" and SUFFIX_CORPUS.is_file()) else ""
    vision_note = "+vision(int4)" if MMPROJ.is_file() else ""
    kvdisk_note = f"+kv-disk({args.kv_disk_budget})" if kv_disk else ""
    line = (
        f"{dt.datetime.now():%F %T} Qwen4 Seppia 启动({model_id})：空闲显存 {free_mib} MiB → 预算 {budget_gb:.2f} GB，"
        f"可用内存 {avail_ram:.1f} GiB，草稿 {drafter}{suffix_note}{vision_note}{kvdisk_note}，上下文 {ctx}，端口 {port}"
    )
    with log_path.open("a", encoding="utf-8", newline="\n") as f:
        f.write(line + "\n")
    print(line, flush=True)

    env = dict(os.environ, CUDA_DEVICE_ORDER="PCI_BUS_ID", CUDA_VISIBLE_DEVICES="0")
    try:
        proc = subprocess.Popen(cmd, cwd=ROOT, env=env, creationflags=subprocess.CREATE_NO_WINDOW)
    except OSError as exc:
        return refuse(ROOT, model_id, LOG_NAME, f"Qwen4 Seppia 不启动：无法创建服务进程：{exc}")
    job = kill_with_me(proc)
    try:
        return proc.wait()
    finally:
        close_job(job)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    raise SystemExit(main())
