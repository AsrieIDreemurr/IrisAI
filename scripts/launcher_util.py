"""模型启动器公共工具：Windows 作业对象进程树绑定、内存紧张时让 CPU 常驻小模型让位。"""
import ctypes
import json
import subprocess
import sys
import time
import urllib.request
from ctypes import wintypes
from pathlib import Path

import psutil


def kill_with_me(proc):
    """用 Windows 作业对象把子进程树绑在本进程上，本进程退出时子进程一并结束；绑定失败时立刻清理刚拉起的进程树。"""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "hub"))
    from app.winjob import Job
    try:
        return Job(proc.pid).handle
    except Exception:
        try:
            parent = psutil.Process(proc.pid)
            for child in reversed(parent.children(recursive=True)):
                try:
                    child.kill()
                except psutil.Error:
                    pass
            parent.kill()
            proc.wait(timeout=10)
        except (psutil.Error, subprocess.TimeoutExpired):
            pass
        raise


def close_job(job):
    """释放作业对象句柄。"""
    if job:
        ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle(wintypes.HANDLE(job))


def fast_model(root):
    """清单里“小活”角色用的模型（默认 qwen3.5-9b-cpu）；只让 CPU 常驻模型让位。"""
    import yaml
    man = yaml.safe_load((Path(root) / "config/models.yaml").read_text(encoding="utf-8")) or {}
    mid = (man.get("roles") or {}).get("fast")
    return mid if (man.get("models") or {}).get(mid, {}).get("device") == "cpu" else None


def make_room(root, target_gib=20.5):
    """内存不够时先卸掉 CPU 常驻小模型（如 9B）；已卸掉后，大模型运行期间小活由 hub/app/llm.py 的 route() 改派。"""
    root = Path(root)
    try:
        mid = fast_model(root)
        if not mid:
            return None
        base = json.loads((root / "config/hub.json").read_text(encoding="utf-8"))["llama"]
        key = (root / "config/api_key.txt").read_text(encoding="utf-8").strip()
        hdr = {"Authorization": "Bearer " + key}
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(urllib.request.Request(base + "/running", headers=hdr), timeout=5) as r:
            if mid not in [m.get("model") for m in json.load(r).get("running", [])]:
                return None
        req = urllib.request.Request(base + "/api/models/unload/" + mid, data=b"", method="POST", headers=hdr)
        opener.open(req, timeout=30).close()
    except Exception as exc:
        print(f"让小模型让位失败：{exc!r}", flush=True)
        return None
    for _ in range(20):
        time.sleep(0.5)
        if psutil.virtual_memory().available / 2**30 >= target_gib:
            break
    print(f"已卸下 {mid} 给大模型让出内存", flush=True)
    return mid
