"""模型清单 config/models.yaml（2026-11-14，见 docs/开源分离方案.md）：读清单、补默认值、生成调度器配置。

网页服务（app/config.py）、scripts/gen_models.py、scripts/download_models.py 都用这里，所以不依赖 app.config（那里会读密钥）。
字段说明见 config/models.example.yaml。
"""
import os
import re

import yaml

ROLES = ("chat", "write", "fast", "ja_zh", "translate", "ocr", "embed", "rerank", "image")
SRV_FLAGS = "--host 127.0.0.1 --port ${PORT} --jinja --no-webui"     # 只监听本机；外部访问一律经过调度器（带密钥）
GPU_FLAGS = "--fit on -fa on"
CPU_FLAGS = "-ngl 0 -t {threads} --no-mmproj-auto"                   # 完全不碰显卡


class ManifestError(ValueError):
    pass


def path_of(config_dir):
    return os.path.join(config_dir, "models.yaml")


def _abs(root, p):
    return os.path.normpath(os.path.join(root, p)).replace("\\", "/")


def load(root, config_dir=None):
    """读清单，补默认值，路径换成绝对路径（正斜杠）。清单不对时抛 ManifestError，说清楚哪一项。"""
    p = path_of(config_dir or os.path.join(root, "config"))
    try:
        with open(p, encoding="utf-8") as f:
            m = yaml.safe_load(f) or {}
    except FileNotFoundError:
        raise ManifestError(f"没有模型清单 {p}：复制 config/models.example.yaml 改成自己的")
    except yaml.YAMLError as e:
        raise ManifestError(f"模型清单格式不对：{e}")
    paths = {k: _abs(root, v) for k, v in (m.get("paths") or {}).items() if v}
    paths.setdefault("models", _abs(root, "models"))
    paths.setdefault("python", _abs(root, "hub/.venv/Scripts/python.exe"))
    sched = {"idle_unload": 900, "health_timeout": 300, "cpu_threads": 8, **(m.get("scheduler") or {})}
    models = {}
    # 网页里添加的模型（设置 → 模型 → 添加）存在旁边的 models.user.yaml，和主清单合在一起用。
    # 这份文件里有一项写错时只跳过那一项、记进 user_errors，不让整个服务起不来
    user, user_errors = {}, []
    try:
        with open(user_path(os.path.dirname(p)), encoding="utf-8") as f:
            user = (yaml.safe_load(f) or {}).get("models") or {}
    except FileNotFoundError:
        pass
    except (yaml.YAMLError, AttributeError) as e:
        user_errors.append(f"models.user.yaml 格式不对：{e}")
    entries = [(mid, e, False) for mid, e in (m.get("models") or {}).items()]
    entries += [(mid, e, True) for mid, e in user.items()]
    for mid, e, is_user in entries:
        if is_user:
            if str(mid) in models:
                user_errors.append(f"{mid}：和主清单里的模型重名，跳过")
                continue
            try:
                models[str(mid)] = _entry(mid, e, paths, is_user=True)
            except ManifestError as err:
                user_errors.append(str(err))
            continue
        models[str(mid)] = _entry(mid, e, paths)
    roles = dict(m.get("roles") or {})
    for r, mid in roles.items():
        if mid not in models:
            raise ManifestError(f"roles.{r} 用的 {mid} 不在 models 里")
    for r in ("chat", "fast"):
        if r not in roles:
            raise ManifestError(f"roles 里至少要有 chat 和 fast（{r} 没写）")
    groups = m.get("download_groups") or {}
    if not isinstance(groups, dict):
        raise ManifestError("download_groups 要写成 组名: {desc, required} 的形式")
    return {"paths": paths, "scheduler": sched, "roles": roles, "models": models, "file": p, "user_errors": user_errors,
            "download_groups": {str(k): dict(v or {}) for k, v in groups.items()}}


def _entry(mid, e, paths, is_user=False):
    """清单里的一个模型：检查、补默认值、路径换成绝对路径。"""
    if not re.fullmatch(r"[\w.\-]+", str(mid)):
        raise ManifestError(f"模型 id 只能用字母、数字、点、下划线、减号：{mid}")
    e = dict(e or {})
    kinds = [k for k in ("llama", "launcher", "comfyui") if e.get(k)]
    if len(kinds) != 1:
        raise ManifestError(f"{mid}：llama、launcher、comfyui 三种启动方式要有且只有一种")
    if is_user and kinds[0] != "llama":
        raise ManifestError(f"{mid}：网页里添加的模型只能用 llama 启动")
    e["kind"] = kinds[0]
    e["user"] = is_user
    e.setdefault("name", mid)
    e.setdefault("title", e["name"])
    e.setdefault("device", "gpu")
    if e["device"] not in ("gpu", "cpu"):
        raise ManifestError(f"{mid}：device 只能是 gpu 或 cpu")
    for k in ("vision", "big", "fast_fallback", "no_tokenize", "startup_check", "unlisted", "random_seed"):
        e[k] = bool(e.get(k))
    e["sampling"] = _sampling(mid, e.get("sampling"))
    if e["kind"] == "llama":
        ll = e["llama"] = dict(e["llama"])
        if not ll.get("model"):
            raise ManifestError(f"{mid}：llama 下要写 model（模型文件，相对 paths.models）")
        if is_user and ll.get("args") and not SAFE_ARGS.fullmatch(str(ll["args"])):
            raise ManifestError(f"{mid}：额外参数里有不允许的字符")
        ll["model_path"] = _abs(paths["models"], ll["model"])
        if ll.get("mmproj"):
            ll["mmproj_path"] = _abs(paths["models"], ll["mmproj"])
    if e["kind"] == "comfyui" and "comfy" not in paths:
        raise ManifestError(f"{mid}：用 ComfyUI 要在 paths 里写 comfy（ComfyUI 本体所在的文件夹）")
    return e


SAMPLING_KEYS = {"temperature", "top_p", "top_k", "min_p", "presence_penalty"}


def _sampling(mid, s):
    """模型自己的采样参数：{think: {...}, nothink: {...}}，没写的那一档用 Agent 的默认值（Qwen3 官方建议）。"""
    if not s:
        return {}
    if not isinstance(s, dict) or set(s) - {"think", "nothink"}:
        raise ManifestError(f"{mid}：sampling 只能写 think 和 nothink 两档")
    out = {}
    for mode, params in s.items():
        if not isinstance(params, dict) or set(params) - SAMPLING_KEYS:
            raise ManifestError(f"{mid}：sampling.{mode} 只能写 {', '.join(sorted(SAMPLING_KEYS))}")
        try:
            out[mode] = {k: (int(v) if k == "top_k" else float(v)) for k, v in params.items()}
        except (TypeError, ValueError):
            raise ManifestError(f"{mid}：sampling.{mode} 的值要是数字")
    return out


# ---------------------------------------------------------------- 网页里添加的模型（2026-11-22）
SAFE_ARGS = re.compile(r"[\w\s.,:=+\-/]*")      # llama-server 的额外参数：只许参数常用的字符，不许引号、管道、重定向


def user_path(config_dir):
    return os.path.join(config_dir, "models.user.yaml")


def read_user(config_dir):
    try:
        with open(user_path(config_dir), encoding="utf-8") as f:
            return (yaml.safe_load(f) or {}).get("models") or {}
    except FileNotFoundError:
        return {}


def write_user(config_dir, models):
    p = user_path(config_dir)
    head = ("# 在网页“设置 → 模型”里添加的模型，和 models.yaml 合在一起用（字段同 models.yaml）。\n"
            "# 可以手改；改完重启服务。删掉某一项等于在网页里移除它（模型文件不动）。\n")
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(head + yaml.safe_dump({"models": models}, allow_unicode=True, sort_keys=False, width=200))
    if os.path.exists(p):
        import shutil
        shutil.copy2(p, p + ".bak")
    os.replace(tmp, p)


def gguf_meta(path):
    """读 GGUF 文件头里的元数据（不读张量）。大数组（词表）只跳过、不保存。读不了返回 None。"""
    import struct
    sizes = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}
    fmts = {0: "<B", 1: "<b", 2: "<H", 3: "<h", 4: "<I", 5: "<i", 6: "<f", 7: "<?", 10: "<Q", 11: "<q", 12: "<d"}
    try:
        with open(path, "rb") as f:
            if f.read(4) != b"GGUF":
                return None
            rd = lambda fmt: struct.unpack(fmt, f.read(struct.calcsize(fmt)))[0]
            rs = lambda: f.read(rd("<Q")).decode("utf-8", "replace")
            ver, _nt, nkv = rd("<I"), rd("<Q"), rd("<Q")
            if ver < 2 or nkv > 100000:
                return None

            def val(t):
                if t in fmts:
                    return rd(fmts[t])
                if t == 8:
                    return rs()
                if t == 9:
                    et, n = rd("<I"), rd("<Q")
                    if et in sizes:
                        f.seek(sizes[et] * n, 1)
                    else:
                        for _ in range(n):
                            val(et)
                    return f"[{n}]"
                raise ValueError(t)
            meta = {}
            for _ in range(nkv):
                k = rs()
                meta[k] = val(rd("<I"))
            return meta
    except (OSError, ValueError, struct.error, MemoryError):
        return None


def describe(path):
    """给网页的模型文件信息：名字、架构、训练时的上下文、是不是看图用的投影文件（mmproj）、向量 / 重排模型。"""
    meta = gguf_meta(path)
    if meta is None:
        return None
    arch = str(meta.get("general.architecture", ""))
    stem = re.sub(r"-\d{5}-of-\d{5}$", "", os.path.splitext(os.path.basename(path))[0])
    name = str(meta.get("general.name") or "").strip()
    if len(name) < 4 or name.lower() in ("model", "hf", "llama", "qwen"):       # 有的转换工具只写个 "Hf"，这时用文件名
        name = stem
    ctx = next((v for k, v in meta.items() if k.endswith(".context_length") and isinstance(v, int)), None)
    low = os.path.basename(path).lower()
    kind = ("mmproj" if arch == "clip" or "mmproj" in low else
            "embed" if "embed" in low or meta.get(f"{arch}.pooling_type") else
            "rerank" if "rerank" in low else "llm")
    return {"name": name, "arch": arch, "ctx_train": ctx, "kind": kind, "size": os.path.getsize(path),
            "quant": str(meta.get("general.file_type", ""))}


def scan(man):
    """paths.models 下面清单里没用到的 GGUF 文件（用户自己放进去的模型）。同一文件夹里的 mmproj 作为它的看图文件。"""
    root = man["paths"]["models"]
    proj_root = os.path.dirname(os.path.dirname(os.path.abspath(man["file"])))
    used = {os.path.normcase(os.path.normpath(p)) for e in man["models"].values() if e["kind"] == "llama"
            for p in (e["llama"].get("model_path"), e["llama"].get("mmproj_path")) if p}
    # launcher 模型（如 Qwen4 Seppia / Heretic）通过 download 或 launcher_args 引用到的 GGUF 也算已登记，避免设置页重复推荐添加
    for e in man["models"].values():
        if e["kind"] != "launcher":
            continue
        for d in e.get("download") or []:
            to, fn = d.get("to"), d.get("file") or ""
            if to and not str(to).startswith("comfy:") and fn.lower().endswith(".gguf"):
                used.add(os.path.normcase(os.path.normpath(os.path.join(root, to, os.path.basename(fn)))))
        largs = str(e.get("launcher_args") or "")
        m = re.search(r"--model\s+([^\s]+)", largs)
        if m:
            mp = m.group(1).strip("\"'")
            used.add(os.path.normcase(os.path.normpath(mp if os.path.isabs(mp) else os.path.join(proj_root, mp))))
    # 默认 Qwen4 Seppia 目录下的主分片与 mmproj（当清单里有 run_qwen4_seppia.py 时自动记为已用）
    if any("run_qwen4_seppia" in str(e.get("launcher") or "") for e in man["models"].values()):
        q4_dir = os.path.join(root, "llm", "Qwen4-35B-A3B-UD-IQ4_XS")
        for fn in ("Qwen4-35B-A3B-UD-IQ4_XS-00001-of-00002.gguf", "mmproj-BF16.gguf"):
            used.add(os.path.normcase(os.path.normpath(os.path.join(q4_dir, fn))))
    found, mmproj = [], {}
    for d, _dirs, files in os.walk(root):
        for fn in sorted(files):
            if not fn.lower().endswith(".gguf"):
                continue
            p = os.path.join(d, fn)
            if os.path.normcase(os.path.normpath(p)) in used:
                continue
            info = describe(p)
            if not info:
                continue
            # 分成几个文件的大模型（-00001-of-00003.gguf）只列第一个，llama.cpp 会自己找后面的
            sp = re.search(r"-(\d{5})-of-(\d{5})\.gguf$", fn, re.I)
            if sp and sp.group(1) != "00001":
                continue
            rel = os.path.relpath(p, root).replace("\\", "/")
            if info["kind"] == "mmproj":
                mmproj.setdefault(d, []).append(rel)
            else:
                found.append({"file": rel, "dir": d, **info})
    for x in found:
        x["mmproj"] = (mmproj.get(x.pop("dir")) or [None])[0]
    return found


def from_legacy(cfg):
    """没有清单、hub.json 里还是旧写法（models / chat_models）时凑一份最小的清单：测试脚本临时建的配置是这种。
    只够网页服务用（不能生成调度配置）。"""
    models = {}
    for c in cfg.get("chat_models") or []:
        models[c["id"]] = {"name": c.get("name") or c["id"], "menu": c.get("note") or True}
    for mid in (cfg.get("models") or {}).values():
        models.setdefault(mid, {"name": mid})
    for mid, e in models.items():
        e.update(kind="legacy", title=e["name"], device="gpu", vision=True, big=False, no_tokenize=False,
                 startup_check=False, unlisted=False, random_seed=False, sampling={})
        e.setdefault("menu", None)
    return {"paths": {}, "scheduler": {"idle_unload": cfg.get("gpu_ttl_seconds", 900)}, "roles": dict(cfg.get("models") or {}),
            "models": models, "file": None}


def command(man, mid):
    """这个模型的启动命令（给调度器，${PORT} 由调度器填）。"""
    e, paths, root = man["models"][mid], man["paths"], None
    if e["kind"] == "llama":
        ll = e["llama"]
        dev = GPU_FLAGS if e["device"] == "gpu" else CPU_FLAGS.format(threads=man["scheduler"]["cpu_threads"])
        parts = [paths["llama_server"], SRV_FLAGS, dev, f"-c {int(ll.get('ctx') or 8192)}", "-m " + ll["model_path"]]
        if ll.get("mmproj_path"):
            parts.append("--mmproj " + ll["mmproj_path"])
        if ll.get("args"):
            parts.append(" ".join(str(ll["args"]).split()))
        if "llama_server" not in paths:
            raise ManifestError("paths 里没写 llama_server（llama.cpp 的 llama-server.exe）")
        return " ".join(parts)
    if e["kind"] == "launcher":
        root = os.path.dirname(os.path.dirname(os.path.abspath(man["file"])))
        py = _abs(root, e["python"]) if e.get("python") else paths["python"]
        extra = (" " + " ".join(str(e["launcher_args"]).split())) if e.get("launcher_args") else ""
        return f"{py} {_abs(root, e['launcher'])} ${{PORT}}{extra}"
    py = paths.get("comfy_python") or _abs(paths["comfy"], "../python_embeded/python.exe")
    # --windows-standalone-build 会顺带启动后打开浏览器，--disable-auto-launch 关掉它，只在后台跑
    return (f"{py} -s {paths['comfy']}/main.py --windows-standalone-build --disable-auto-launch "
            f"--listen 127.0.0.1 --port ${{PORT}}")


def swap_config(man):
    """调度器（llama-swap）配置的内容（dict）。"""
    s = man["scheduler"]
    models, gpu, cpu = {}, [], []
    for mid, e in man["models"].items():
        d = {"name": e["title"], "cmd": command(man, mid)}
        if e["device"] == "cpu":
            d["env"] = ["CUDA_VISIBLE_DEVICES=-1"]
            d["ttl"] = 0
        elif e.get("ttl") is not None:
            d["ttl"] = int(e["ttl"])
        if e.get("check"):
            d["checkEndpoint"] = e["check"]
        if e["unlisted"]:
            d["unlisted"] = True
        models[mid] = d
        (cpu if e["device"] == "cpu" else gpu).append(mid)
    groups = {}
    if gpu:
        groups["gpu"] = {"swap": True, "exclusive": False, "members": gpu}
    if cpu:
        groups["cpu"] = {"persistent": True, "swap": False, "exclusive": False, "members": cpu}
    return {"apiKeys": ["${env.LLAMA_SWAP_KEY}"], "globalTTL": int(s["idle_unload"]), "healthCheckTimeout": int(s["health_timeout"]),
            "models": models, "routing": {"router": {"use": "group", "settings": {"groups": groups}}}}


def swap_yaml(man):
    """生成的配置文件全文：开头说明它是生成的，命令写成折行方便看。"""
    cfg = swap_config(man)
    head = ("# 由 scripts/gen_models.py 按 config/models.yaml 生成，别直接改（下次生成会覆盖）。\n"
            "# 显卡组同一时间只放一个模型，切换时自动卸载上一个；CPU 组常驻内存、不占显存，不会被显卡组挤掉。\n\n")
    out = [head, f"apiKeys:\n  - \"{cfg['apiKeys'][0]}\"\n\n",
           f"globalTTL: {cfg['globalTTL']}\nhealthCheckTimeout: {cfg['healthCheckTimeout']}\n\nmodels:\n"]
    for mid, d in cfg["models"].items():
        out.append(f"  {mid}:\n    name: {_q(d['name'])}\n")
        if "env" in d:
            out.append("    env:\n" + "".join(f"      - {_q(x)}\n" for x in d["env"]))
        out.append("    cmd: >-\n" +"".join(f"      {ln}\n" for ln in _wrap(d["cmd"])))
        for k in ("checkEndpoint", "ttl", "unlisted"):
            if k in d:
                out.append(f"    {k}: {_q(d[k]) if isinstance(d[k], str) else str(d[k]).lower()}\n")
        out.append("\n")
    out.append("routing:\n  router:\n    use: group\n    settings:\n      groups:\n")
    for g, v in cfg["routing"]["router"]["settings"]["groups"].items():
        out.append(f"        {g}:\n")
        for k, val in v.items():
            if k != "members":
                out.append(f"          {k}: {str(val).lower()}\n")
        out.append("          members:\n" + "".join(f"            - {x}\n" for x in v["members"]))
    text = "".join(out)
    if yaml.safe_load(text) != cfg:          # 手写的格式和内容对不上就说明这里有错，别写出坏配置
        raise ManifestError("生成的调度配置和清单对不上（gen 代码的问题）")
    return text


def _q(s):
    return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _wrap(cmd, width=100):
    lines, cur = [], ""
    for tok in cmd.split(" "):
        if cur and len(cur) + 1 + len(tok) > width and not cur.endswith(("-m", "--mmproj", "-c")):
            lines.append(cur)
            cur = tok
        else:
            cur = f"{cur} {tok}" if cur else tok
    return lines + ([cur] if cur else [])


def public(man):
    """给网页的模型信息（不含路径）：设置页的模型表、状态栏的短名字、哪些在 CPU 上。"""
    out = []
    for mid, e in man["models"].items():
        ll = e.get("llama") or {}
        files = [ll.get("model_path"), ll.get("mmproj_path")] if e["kind"] == "llama" else []
        out.append({"id": mid, "name": e["name"], "title": e["title"], "device": e["device"], "menu": e.get("menu"),
                    "roles": [r for r, v in man["roles"].items() if v == mid], "vision": e["vision"],
                    "ctx": e.get("ctx") or ll.get("ctx"), "agent_ctx": e.get("agent_ctx"), "size": e.get("size"), "kind": e["kind"],
                    "files_ok": all(os.path.isfile(f) for f in files if f) if files else None, "unlisted": e["unlisted"],
                    "user": e.get("user", False)})
    return out
