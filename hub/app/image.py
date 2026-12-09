"""图像：ComfyUI 工作流（文生图、改图、放大、视频）、中文描述转标签、画风预设。
网页的生图模块和 Agent 的 generate_image 工具共用。ComfyUI 由调度器按需启动（/comfyui/ 转发）。
"""
import asyncio
import datetime as dt
import json
import logging
import os
import random
import re
import time
import uuid

from . import llm
from .config import CFG, COMFY_DIR, DATA_DIR, M, ROLES, SANDBOX
from .jobs import JOBS, Job
from .paths import display

OUT_DIR = os.path.join(SANDBOX, "图片")
VIDEO_DIR = os.path.join(SANDBOX, "视频")
PRESETS_PATH = os.path.join(DATA_DIR, "image_presets.json")
HISTORY_PATH = os.path.join(DATA_DIR, "images.jsonl")

# 文生图模型。参数按各自作者的推荐：NoobAI 只能用 euler；Anima 官方模板 30 步、CFG 4、euler、simple
SDXL_NEG = ("worst quality, old, early, low quality, lowres, signature, username, logo, bad hands, mutated hands, "
            "extra digits, fewer digits, bad anatomy, jpeg artifacts, watermark, text")
ANIMA_NEG = "worst quality, low quality, score_1, score_2, score_3, blurry, jpeg artifacts, sepia"
MODELS = {
    "noobai": {"name": "NoobAI-XL Vpred 1.0", "kind": "sdxl", "file": "NoobAI-XL-Vpred-v1.0.safetensors", "ztsnr": True,
               "steps": 28, "cfg": 4.5, "sampler": "euler", "scheduler": "normal",
               "quality": "masterpiece, best quality, newest, absurdres, highres, ", "neg": SDXL_NEG, "artist": "artist:{}"},
    "anima29": {"name": "Anima 2.9B（暗场景备选）", "kind": "anima", "file": "Anima-2.9B-preview-v1_int8_convrot.safetensors",
                "steps": 30, "cfg": 4.0, "sampler": "euler", "scheduler": "sgm_uniform",
                "quality": "masterpiece, best quality, score_7, ", "neg": ANIMA_NEG, "artist": "@{}"},
    # Qwen-Image 2.1 Turbo：和改图同一个模型，8 步、CFG 1。直接写自然语言（中文也行），不转标签；写实、画面里的中文字比较好
    "qwen21": {"name": "Qwen-Image 2.1", "kind": "qwen", "file": "qwen_image_2.1_turbo_int8_convrot.safetensors",
               "steps": 8, "cfg": 1.0, "sampler": "euler", "scheduler": "simple", "quality": "", "neg": "", "artist": "{} 的画风"},
    # MiniMax H3 Image（11-10 发布，要 ComfyUI v0.45 以上）：33B，写实、海报、画面里的文字都强；6 步、CFG 1。
    # 文本编码器和 H3 视频是同一个文件；按 2048×2048 的面积调的，所以出 400 万像素左右的图
    "h3img": {"name": "H3 Image", "kind": "h3img", "file": "minimax_h3_image_pruned_int8_convrot.safetensors",
              "steps": 6, "cfg": 1.0, "sampler": "euler", "scheduler": "simple", "quality": "", "neg": "", "artist": "in the style of {}"},
}
H3IMG_TE, H3IMG_VAE = "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors", "minimax_h3_image_vae_fp16.safetensors"
QWEN_TE, QWEN_VAE = "qwen3vl_8b_int8_convrot.safetensors", "qwen_image_2.1_vae_bf16.safetensors"
SIZES = {"square": (1024, 1024), "portrait": (832, 1216), "landscape": (1216, 832), "tall": (768, 1344), "wide": (1344, 768)}
UPSCALER = "RealESRGAN_x4plus_anime_6B.pth"
IPA_CLIP = "CLIP-ViT-H-14-laion2B-s32B-b79K.safetensors"
IPA_NOOB = "ip_adapter_Noobtest_800000.bin"
COMFY_MODELS = os.path.join(COMFY_DIR, "models")      # hub.json 的 comfy_dir

# 视频：MiniMax H3（11-22 盲测胜出；自带声音）。两个模型共用文本编码器和两个 VAE。
# 用时是 832×576、5 秒的实测（RTX 4070 Ti 12 GB），10 秒大约 2.5 倍。加速 LoRA 不再算一个模型，和用户自己的 LoRA 一样在 LoRA 里选。
H3_UNET = "minimax_h3_fl2va_pruned_int8_convrot.safetensors"
H3_SHARED = [("text_encoders", "qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors"), ("vae", "minimax_h3_video_vae_fp16.safetensors"),
             ("vae", "minimax_h3_audio_vae_fp32.safetensors")]
H3_TURBO = "minimax_h3_fl2v_turbo_8step_v1.0_comfyui_bf16.safetensors"
VIDEO_MODELS = {
    "h3": {"name": "H3", "unet": H3_UNET, "arch": "h3", "steps": 20, "secs": 155, "shift": (12.0, 3.0)},
    "fasth3": {"name": "FastH3", "unet": "fastvideo_fasth3_8step_v2_pruned_int8_convrot.safetensors",
               "arch": "h3", "steps": 8, "fast": True, "secs": 80, "shift": (10.0, 3.0)},
}
LEGACY_VIDEO = {"h3turbo": ("h3", H3_TURBO)}         # 11-22 的“H3 加速”= H3 + 加速 LoRA（历史记录和旧请求还会用这个名字）
# 已知的 LoRA：选了它，默认步数跟着改（用户在步数里填了数就按填的）
# shift：(画面, 声音)，训练时用的值（官方规格表：Turbo 8 步 v1.0 是 12 / 3，768p 版是 6 / 3）
KNOWN_LORAS = {H3_TURBO: {"title": "H3 加速", "steps": 6, "secs": 65, "shift": (12.0, 3.0)}}
TUNE_PATH = os.path.join(DATA_DIR, "image_tune.json")
# 用户在滑块上“设为默认”的值（2026-11-22）：
#   model：{模型 id: {secs, steps, shift_video, shift_audio, cfg}}（图片、视频模型都在这里，各用各的字段）
#   lora：{LoRA 文件名: {strength, steps, shift_video, shift_audio, cfg}}（步数这些不写就是跟随模型）
SHIFT_RANGE = (0.5, 30.0)
TUNE_FIELDS = {"strength": (-2.0, 2.0, float), "secs": (1, 20, int), "steps": (1, 100, int),
               "shift_video": (*SHIFT_RANGE, float), "shift_audio": (*SHIFT_RANGE, float), "cfg": (0.0, 30.0, float)}


def load_tune():
    try:
        d = json.load(open(TUNE_PATH, encoding="utf-8"))
    except (OSError, ValueError):
        d = {}
    return {"model": d.get("model") or {}, "lora": d.get("lora") or {}}


def save_tune(scope, key, values):
    """scope 是 model 或 lora；values 为 None 时删掉（回到内置默认）。不认识的字段、超出范围的值报 ValueError。"""
    if scope not in ("model", "lora"):
        raise ValueError("scope 不对")
    d = load_tune()
    if values is None:
        d[scope].pop(key, None)
    else:
        clean = {}
        for k, v in dict(values).items():
            if k not in TUNE_FIELDS or v is None or (scope == "model" and k == "strength"):
                continue
            lo, hi, kind = TUNE_FIELDS[k]
            v = kind(v)
            if not lo <= v <= hi:
                raise ValueError(f"{k} 超出范围")
            clean[k] = round(v, 2) if kind is float else v
        d[scope][key] = clean
    tmp = TUNE_PATH + ".tmp"
    json.dump(d, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    os.replace(tmp, TUNE_PATH)
    return d
VIDEO_SIZES = {"landscape": (832, 576), "wide": (864, 480), "portrait": (576, 832), "tall": (480, 864), "square": (704, 704)}
VIDEO_EXT = {".mp4", ".webm", ".mov", ".mkv"}


def model_dirs():
    """ComfyUI 找模型的文件夹：自己的 models，加上 extra_model_paths.yaml 里的（例如 F 盘）。返回 {类别: [文件夹...]}。"""
    out = {cat: [os.path.join(COMFY_MODELS, cat)] for cat in ("checkpoints", "diffusion_models", "text_encoders", "vae", "loras", "clip_vision", "ipadapter")}
    try:
        import yaml
        extra = yaml.safe_load(open(os.path.join(COMFY_DIR, "extra_model_paths.yaml"), encoding="utf-8")) or {}
    except (OSError, ValueError, ImportError):
        extra = {}
    for sec in extra.values():
        if not isinstance(sec, dict):
            continue
        base = sec.get("base_path", "")
        for cat, sub in sec.items():
            if cat in out and isinstance(sub, str):
                out[cat] += [os.path.join(base, x.strip()) for x in sub.splitlines() if x.strip()]
    return out


def has_model(cat, name, dirs=None):
    return any(os.path.exists(os.path.join(d, name)) for d in (dirs or model_dirs()).get(cat, []))


def style_ref_available(dirs=None):
    d = dirs or model_dirs()
    return has_model("clip_vision", IPA_CLIP, d) and has_model("ipadapter", IPA_NOOB, d)


def video_available():
    dirs = model_dirs()
    shared = all(has_model(c, n, dirs) for c, n in H3_SHARED)
    return {k: shared and has_model("diffusion_models", m["unet"], dirs) for k, m in VIDEO_MODELS.items()}


# ---------------------------------------------------------------- LoRA
# 用户把 LoRA 放进 ComfyUI 的 loras 文件夹（可以分子文件夹），这里列出来。名字用 ComfyUI 的写法：相对 loras 文件夹的路径（Windows 上是反斜杠）。
# 是给哪种模型的，看文件头里的键名和元数据：SDXL（NoobAI 能用）、Anima、H3；SD1.5 的用不了；看不出来的标成“未识别”，哪里都列出来。
LORA_EXT = (".safetensors", ".sft")
ARCH_NAME = {"sdxl": "SDXL", "anima": "Anima", "h3": "H3", "h3img": "H3 Image", "qwen": "Qwen-Image", "sd15": "SD1.5", "": "未识别"}
_lora_cache = {}       # 路径 → (修改时间, 大小, 信息)


# ---------------------------------------------------------------- 自己放的底模（2026-11-22）
# ComfyUI 的 checkpoints 文件夹（含 extra_model_paths.yaml 配的）里，除了内置的 NoobAI，其他 SDXL 底模
# （Illustrious、Pony、各种融合模型）自动出现在模型列表里，id 是 "ck:文件名"。看文件头分 v-pred 和普通（eps）两种。
BUILTIN = set(MODELS)
_ckpt_cache = {}


def _ckpt_info(path):
    """读 safetensors 文件头：{arch: sdxl / sd15 / "", vpred}。读不了返回 None。"""
    try:
        st = os.stat(path)
        c = _ckpt_cache.get(path)
        if c and c[0] == st.st_mtime and c[1] == st.st_size:
            return c[2]
        with open(path, "rb") as f:
            n = int.from_bytes(f.read(8), "little")
            if not 2 <= n < 64 * 2**20:
                return None
            head = json.loads(f.read(n))
    except (OSError, ValueError):
        return None
    meta = head.pop("__metadata__", None) or {}
    keys = head.keys()
    arch = ("sdxl" if any(k.startswith("conditioner.embedders.1.") for k in keys) else
            "sd15" if any(k.startswith("cond_stage_model.") for k in keys) else "")
    pred = str(meta.get("modelspec.prediction_type", "")).lower()
    info = {"arch": arch, "vpred": "v_pred" in head or pred.startswith("v"), "ztsnr": "ztsnr" in head}
    _ckpt_cache[path] = (st.st_mtime, st.st_size, info)
    return info


def refresh_user_models():
    """重新扫一遍 checkpoints 文件夹，更新 MODELS 里 "ck:" 开头的项。返回认不出、没加进来的文件 [(名字, 原因)]。"""
    known = {m["file"] for k, m in MODELS.items() if k in BUILTIN}
    found, skipped = {}, []
    for d in model_dirs()["checkpoints"]:
        if not os.path.isdir(d):
            continue
        for base, _dirs, files in os.walk(d):
            for fn in sorted(files):
                if not fn.lower().endswith(".safetensors"):
                    continue
                rel = os.path.relpath(os.path.join(base, fn), d)
                if rel in known or "ck:" + rel in found:
                    continue
                info = _ckpt_info(os.path.join(base, fn))
                if not info or info["arch"] != "sdxl":
                    skipped.append((rel, "SD1.5 底模不支持" if info and info["arch"] == "sd15" else "认不出是哪种模型"))
                    continue
                v = info["vpred"]
                found["ck:" + rel] = {"name": os.path.splitext(fn)[0], "kind": "sdxl", "file": rel, "vpred": v, "ztsnr": info.get("ztsnr", False), "user": True,
                                      "steps": 28, "cfg": 4.5 if v else 5.5, "sampler": "euler" if v else "euler_ancestral",
                                      "scheduler": "normal", "quality": "masterpiece, best quality, ", "neg": SDXL_NEG, "artist": "{}"}
    for k in [k for k in MODELS if k not in BUILTIN and k not in found]:
        del MODELS[k]
    MODELS.update(found)
    return skipped


def ckpt_dir():
    """让用户放底模的文件夹：和 LoRA 一样，extra_model_paths.yaml 里配的第一个，没有就是 ComfyUI 自己的。"""
    ds = model_dirs()["checkpoints"]
    return next((os.path.normpath(d) for d in ds[1:] if os.path.isdir(d)), os.path.normpath(ds[0]))


def lora_dir():
    """让用户放 LoRA 的文件夹：extra_model_paths.yaml 里配的第一个（大模型都在那），没有就是 ComfyUI 自己的。"""
    ds = model_dirs()["loras"]
    return next((os.path.normpath(d) for d in ds[1:] if os.path.isdir(d)), os.path.normpath(ds[0]))


def _guess_arch(keys, meta):
    m = " ".join(str(meta.get(k, "")) for k in ("ss_base_model_version", "modelspec.architecture", "base_model", "ss_sd_model_name",
                                                 "ss_architecture", "ss_network_module", "modelspec.implementation")).lower()
    ks = " ".join(keys[:400])
    # H3 Image 和 H3 视频的 DiT 结构几乎一样，键名分不开：看元数据（Seedreamstyle 写的是 MiniMax-H3-Image/lora、minimaxh3image）
    if re.search(r"h3[-_ ]?image|minimaxh3image|minimax_image", m):
        return "h3img"
    if "minimax" in m or "h3" in m.split() or ".qkv_proj." in ks or "_qkv_proj" in ks:
        return "h3"
    if "qwen" in m or "img_mlp" in ks or "txt_mlp" in ks or "img_mod" in ks:
        return "qwen"
    if "anima" in m or "cosmos" in m or "llm_adapter" in ks or ("self_attn" in ks and "cross_attn" in ks and "blocks" in ks):
        return "anima"
    if "sdxl" in m or "stable-diffusion-xl" in m or "lora_te2_" in ks or "lora_te1_" in ks or "text_encoder_2" in ks:
        return "sdxl"
    if "sd_v1" in m or "stable-diffusion-v1" in m or "lora_te_text_model" in ks:
        return "sd15"
    if "input_blocks" in ks or "down_blocks" in ks:
        return "sdxl"          # 没有文本编码器部分的 UNet LoRA，按 SDXL 算（SD1.5 的一般都带文本编码器）
    return ""


def _triggers(path, meta):
    """触发词：作者写的（modelspec.trigger_phrase、Civitai 的 .civitai.info / A1111 的 .json 旁边文件），没有就用训练标签里最常见的几个。"""
    out = []
    t = meta.get("modelspec.trigger_phrase")
    if t:
        out += [x.strip() for x in str(t).split(",")]
    # 有的作者把触发词写在示例提示词开头（Seedreamstyle 的 modelspec.description 以 "seedreamstyle. " 开头）
    lead = re.match(r"([a-z][a-z0-9_]{3,40})\.\s", str(meta.get("modelspec.description", "")))
    if not out and lead:
        out.append(lead.group(1) + ".")
    stem = os.path.splitext(path)[0]
    for side, key in ((stem + ".civitai.info", "trainedWords"), (stem + ".json", "activation text")):
        try:
            v = json.load(open(side, encoding="utf-8")).get(key)
        except (OSError, ValueError, AttributeError):
            continue
        out += [x.strip() for w in (v if isinstance(v, list) else [v]) if isinstance(w, str) for x in w.split(",")]
    if not out and meta.get("ss_tag_frequency"):
        try:
            freq = {}
            for tags in json.loads(meta["ss_tag_frequency"]).values():
                for k, n in tags.items():
                    freq[k.strip()] = freq.get(k.strip(), 0) + n
            out = sorted(freq, key=lambda k: -freq[k])[:5]
        except (ValueError, AttributeError):
            pass
    seen = []
    for x in out:
        if x and x not in seen:
            seen.append(x)
    return seen[:8]


def lora_info(path):
    """读 safetensors 文件头（只读开头几十 KB），返回 {arch, triggers}。读不了返回 None。"""
    try:
        st = os.stat(path)
        c = _lora_cache.get(path)
        if c and c[0] == st.st_mtime and c[1] == st.st_size:
            return c[2]
        with open(path, "rb") as f:
            n = int.from_bytes(f.read(8), "little")
            if not 2 <= n < 64 * 2**20:
                return None
            head = json.loads(f.read(n))
    except (OSError, ValueError):
        return None
    meta = head.pop("__metadata__", None) or {}
    info = {"arch": _guess_arch(list(head), meta), "triggers": _triggers(path, meta)}
    _lora_cache[path] = (st.st_mtime, st.st_size, info)
    return info


def loras():
    """所有 LoRA：[{name, title, arch, arch_name, size_mb, triggers, steps?, note?}]。同名的只算一次（ComfyUI 也是用先找到的那个）。"""
    out, seen = [], set()
    for d in model_dirs()["loras"]:
        if not os.path.isdir(d):
            continue
        for cur, dirs, files in os.walk(d):
            dirs[:] = sorted(x for x in dirs if not x.startswith("."))
            for f in sorted(files):
                if not f.lower().endswith(LORA_EXT):
                    continue
                p = os.path.join(cur, f)
                name = os.path.relpath(p, d)
                if name in seen:
                    continue
                seen.add(name)
                inf = lora_info(p)
                if inf is None:
                    continue
                k = KNOWN_LORAS.get(name, {})
                out.append({"name": name, "title": k.get("title") or os.path.splitext(name)[0], "arch": inf["arch"],
                            "arch_name": ARCH_NAME.get(inf["arch"], inf["arch"]), "size_mb": round(os.path.getsize(p) / 2**20),
                            "triggers": inf["triggers"], **{x: k[x] for x in ("steps", "note", "shift") if x in k}})
    return out


def pick_loras(items, arch):
    """网页传来的 [{name, strength}] → 检查过的 [(名字, 强度)]。文件不在、类型对不上就报错（未识别的放行）。最多 6 个。"""
    if not items:
        return []
    have = {x["name"]: x for x in loras()}
    out = []
    for it in items[:6]:
        name = (it or {}).get("name") if isinstance(it, dict) else None
        if not name:
            continue
        x = have.get(name)
        if not x:
            raise ValueError(f"找不到这个 LoRA：{name}")
        if x["arch"] and x["arch"] != arch:
            raise ValueError(f"{x['title']} 是 {x['arch_name']} 的 LoRA，这个模型用不了")
        try:
            s = float(it.get("strength", 1.0))
        except (TypeError, ValueError):
            s = 1.0
        out.append((name, max(-2.0, min(2.0, s))))
    return out


def _num(v, lo, hi, kind=int):
    """网页填的步数、CFG：空的或不对就返回 None（用默认）。"""
    try:
        v = kind(v)
    except (TypeError, ValueError):
        return None
    return v if lo <= v <= hi else None


def parse_size(size, table, default, lo, hi, step):
    """尺寸：预设的名字（table 里的），或者自定义的“宽x高”（按 step 取整，限制在 lo～hi）。返回 (宽, 高)。"""
    if size in table:
        return table[size]
    m = re.fullmatch(r"\s*(\d+)\s*[x×*]\s*(\d+)\s*", str(size or ""))
    if not m:
        return table[default]
    r = lambda n: min(hi, max(lo, round(int(n) / step) * step))
    return r(m.group(1)), r(m.group(2))


def video_frames(sec):
    """H3 的帧数要是 17k+5（24 帧/秒）：5 秒 → 124 帧。"""
    a = max(5, round(sec * 24))
    return a + (5 - a % 17) % 17


def available():
    """下载好的模型。Anima 系还要文本编码器和 VAE。"""
    out = {}
    for k, m in MODELS.items():
        sub = "checkpoints" if m["kind"] == "sdxl" else "diffusion_models"
        ok = has_model(sub, m["file"]) if m.get("user") else os.path.exists(os.path.join(COMFY_MODELS, sub, m["file"]))
        if m["kind"] == "h3img":
            dirs = model_dirs()
            ok = (has_model("diffusion_models", m["file"], dirs) and has_model("text_encoders", H3IMG_TE, dirs)
                  and has_model("vae", H3IMG_VAE, dirs))
        if m["kind"] == "qwen":
            dirs = model_dirs()
            ok = (has_model("diffusion_models", m["file"], dirs) and has_model("text_encoders", QWEN_TE, dirs)
                  and has_model("vae", QWEN_VAE, dirs))
        if m["kind"] == "anima":
            ok = ok and os.path.exists(os.path.join(COMFY_MODELS, "text_encoders", "qwen_3_06b_base.safetensors"))                 and os.path.exists(os.path.join(COMFY_MODELS, "vae", "qwen_image_vae.safetensors"))
        out[k] = ok
    return out


# ---------------------------------------------------------------- 中文描述转标签
TAG_SYS = """把用户对画面的描述改写成二次元生图模型的提示词。
- 输出英文 Danbooru 标签，小写，逗号分隔，按“人数（1girl、2girls、1boy）, 角色, 作品, 画面内容, 动作, 服装, 场景, 光影, 构图”的顺序。
- 只写描述里有的内容，可以补足画面需要的常见标签（例如 solo、looking at viewer、upper body），不要加画质词。
- 用户写的英文标签、画师名原样保留。
- 只输出提示词本身，不要解释。"""


def has_chinese(text):
    return bool(re.search(r"[一-鿿]", text or ""))


# ---------------------------------------------------------------- H3 Image 提示词扩写（2026-11-22）
# 官方的扩写模板（MiniMaxAI/MiniMax-H3-Image-PE 的 prompt/t2i）许可没写清楚，不放进仓库：
# 第一次用时从 Hugging Face 下载到 data\h3img_pe，按官方 manifest.json 里的 SHA-256 校验。扩写交给常驻内存的 9B，不占显卡。
PE_BASE = "https://huggingface.co/MiniMaxAI/MiniMax-H3-Image-PE/resolve/main/prompt/t2i/"
PE_FILES = {"system_prompt.txt": "818ab3f652ec36b3b489b55c29f072f87e14af703cd11a4f3bff75f423d0beac",
            "task_prompt.txt": "890213ad61e143bbd5b7906a802430296e82ca5c61ba16df717dcef5477bbcf4"}
PE_DIR = os.path.join(DATA_DIR, "h3img_pe")
PE_SCHEMA = {"type": "object", "properties": {"expanded_caption": {"type": "string"}, "aspect_ratio": {"type": "string"}},
             "required": ["expanded_caption", "aspect_ratio"], "additionalProperties": False}


async def _pe_templates():
    import hashlib
    out = {}
    os.makedirs(PE_DIR, exist_ok=True)
    for name, sha in PE_FILES.items():
        p = os.path.join(PE_DIR, name)
        data = open(p, "rb").read() if os.path.exists(p) else b""
        if hashlib.sha256(data).hexdigest() != sha:
            # 用系统的 curl（走 Windows 证书库）：有的机器上代理、安全软件换了证书，Python 自带的证书校验通不过（模型下载也是这么做的）
            proc = await asyncio.create_subprocess_exec("curl", "-sSL", "--max-time", "60", PE_BASE + name,
                                                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                                                        creationflags=0x08000000)
            data, _err = await proc.communicate()
            if proc.returncode or hashlib.sha256(data).hexdigest() != sha:
                raise RuntimeError("扩写模板下载失败或校验不对")
            with open(p, "wb") as f:
                f.write(data)
        out[name] = data.decode("utf-8")
    return out


async def h3_enhance(text, model=None):
    """用官方模板把用户的描述扩写成详细的英文描述。出任何问题都退回原文（不影响出图）。"""
    try:
        t = await _pe_templates()
        m = model or await _fast_or_hot_gpu(own=0)
        msgs = [{"role": "system", "content": t["system_prompt.txt"]}, {"role": "user", "content": t["task_prompt.txt"].format(text)}]
        rf = {"type": "json_schema", "json_schema": {"name": "caption", "schema": PE_SCHEMA}}
        try:
            out, _ = await asyncio.wait_for(llm.complete(m, msgs, max_tokens=1500, temperature=0.7, top_p=0.95,
                                                         response_format=rf, **NO_THINK), 240)
        except Exception:
            if m == CFG["models"]["fast"]:
                raise
            out, _ = await asyncio.wait_for(llm.complete(m, msgs, max_tokens=1500, temperature=0.7, top_p=0.95, **NO_THINK), 240)
        cap = json.loads(out[out.find("{"):out.rfind("}") + 1]).get("expanded_caption", "").strip()
        return cap if len(cap) > len(text) / 2 else text
    except Exception as e:
        logging.getLogger("hub").warning("H3 Image 扩写失败，用原文：%s", e)
        return text


# ---------------------------------------------------------------- H3 视频提示词（2026-11-22）
# 官方写法指南（MiniMaxAI/MiniMax-H3 的 docs/VIDEO_PROMPT_WRITING_GUIDE_base_en.md）：英文；三段
#   integrated_multimodal_description: [Shot 1] ... [Shot 2] At 00:03.500, the camera cuts to ...
#   overall_soundscape: ...      non_diegetic_music: ...
# 有首帧图时第一行是固定的对齐说明。指南同样用时下载、按下面的 SHA-256 校验（2026-11-22 的版本）。
# 镜头切分和切换时间由程序算（模型算时间不可靠），9B 只写每个镜头的内容和两段声音；最后由程序拼成官方格式。
VGUIDE_URL = "https://huggingface.co/MiniMaxAI/MiniMax-H3/resolve/main/docs/VIDEO_PROMPT_WRITING_GUIDE_base_en.md"
VGUIDE_SHA = "2cfebc096a6e08370f288d468d90b60f7f9bcb938f94bf090816e910e48e75fc"
I2VA_LINE = "For the target video, at 0.00 seconds into the target video, <Picture 1> (from [Shot 1]) is fully referenced."
# 参考图（2026-11-22）：图可以是首帧、尾帧，也可以只当参考（人物、场景、画风）。有“参考”的图就走官方的全参考模式
# （ComfyUI 的 MiniMaxH3ReferenceToVideo，提示词是六段式，见 docs/VIDEO_PROMPT_WRITING_GUIDE_ref_en.md），首尾帧再用 AddGuide 钉住；
# 只有首帧、尾帧时照旧走 I2VA / FL2VA / L2VA。用户在描述里用 <图1>、[图2]、@图3、<Picture 1> 指代第几张图。
RGUIDE_URL = "https://huggingface.co/MiniMaxAI/MiniMax-H3/resolve/main/docs/VIDEO_PROMPT_WRITING_GUIDE_ref_en.md"
RGUIDE_SHA = "1e574f356716ad55612247ffb7bbccbcdb484ad96599d63c7dca1af186b1fab7"
MAX_REFS = 9                               # 节点最多 9 张参考图
PIC_RE = re.compile(r"[<\[【]\s*(?:图片?|picture|pic|image|img)\s*(\d+)\s*[>\]】]|@\s*(?:图片?|picture|pic|image|img)\s*(\d+)", re.I)


def norm_pics(text, remap=None):
    """把描述里的 <图1>、[图片2]、@图3、[Picture 4] 统一成官方的 <Picture N>；remap：{用户写的编号: 实际编号}，对不上的去掉尖括号留原文。"""
    def rep(m):
        k = int(m.group(1) or m.group(2))
        k = remap.get(k) if remap is not None else k
        return f"<Picture {k}>" if k else m.group(0).strip("<>[]【】@ ")
    return PIC_RE.sub(rep, text)


def align_line(keys, dur, n):
    """只有首帧、尾帧时第一行的固定对齐说明（官方指南 2.1）。keys：("first",)、("last",)、("first", "last")。"""
    if keys == ("first",):
        return I2VA_LINE
    if keys == ("last",):
        return (f"How the reference pictures align with the target video — <Picture 1> (from [Shot {n}]) aligns with the "
                f"{dur:.2f}-second mark of the target video.")
    return ("How the reference pictures align with the target video — Picture 1 (from Shot 1) aligns with the 0.00-second mark of the "
            f"target video; Picture 2 (from Shot {n}) aligns with the {dur:.2f}-second mark of the target video.")
# 镜头标记：[镜头2]、【镜头2 3秒】、[shot2]、[Shot 2, 3s]、[SHOT 2: 3s]、[shot 2 at 3.5s]、[Shot 2 @ 3 sec]
SHOT_RE = re.compile(r"^\s*[\[【]\s*(?:镜头|shot)\s*(\d+)\s*(?:(?:[,，:：@]|\bat\b|从)?\s*(\d+(?:\.\d+)?)\s*(?:秒|s|secs?|seconds?)?\s*(?:开始|起)?)?\s*[\]】]\s*[:：.]?\s*",
                     re.I | re.M)
CUT_VERBS = ("the camera cuts to", "the shot cuts to", "the shot transitions to", "the shot changes to", "the shot switches to",
             "the camera cross-dissolves", "the shot fades", "the shot wipes")


def parse_shots(raw):
    """[(开始秒数或 None, 内容)]。没写镜头标记就是一个镜头；第一个标记前面的文字算进第一个镜头。"""
    marks = list(SHOT_RE.finditer(raw))
    if len(marks) < 2:
        return [(None, SHOT_RE.sub("", raw, count=1).strip())]
    out, head = [], raw[:marks[0].start()].strip()
    for i, m in enumerate(marks):
        text = raw[m.end():marks[i + 1].start() if i + 1 < len(marks) else len(raw)].strip()
        out.append((float(m.group(2)) if m.group(2) else None, text))
    if head:
        out[0] = (out[0][0], (head + " " + out[0][1]).strip())
    return [x for x in out if x[1]] or [(None, raw)]


def shot_times(shots, dur):
    """每个镜头的开始时间：写了的照用（要递增、在片长内、离前后至少 1 秒），其余在相邻两个已知时间之间平均分。"""
    n = len(shots)
    t = [0.0] + [s for s, _ in shots[1:]]
    known = [0] + [i for i in range(1, n) if t[i] is not None and 1 <= t[i] <= dur - 1]
    last = 0.0
    for i in known[1:]:                      # 不递增的当作没写
        if t[i] < last + 1:
            known.remove(i)
        else:
            last = t[i]
    t = [t[i] if i in known else None for i in range(n)]
    anchors = known + [n]
    for a, b in zip(anchors, anchors[1:]):
        end = t[b] if b < n else dur
        for i in range(a + 1, b):
            t[i] = t[a] + (end - t[a]) * (i - a) / (b - a)
    t = [round(x * 2) / 2 for x in t]        # 取到 0.5 秒
    if any(b - a < 1 for a, b in zip(t, t[1:] + [dur])):     # 有镜头不到 1 秒：写的时间不合理，整体平均分
        t = [round(dur * i / n * 2) / 2 for i in range(n)]
    return t


def script_secs(raw, cur):
    """片长 cur 秒装不下脚本里写的镜头开始时间（shot_times 要求离片尾至少 1 秒，否则整体平均分）时，返回要多长：
    最后一个开始时间 + 一个镜头的平均长度（至少 1.5 秒），向上取整，最多 20。装得下或没写时间返回 None。
    （2026-12-05：脚本按 10 秒排、片长 5 秒，镜头被悄悄压缩，四个季节只拍出三个）"""
    starts = [s for s, _ in parse_shots(raw) if s is not None]
    if not starts or max(starts) <= video_frames(cur) / 24 - 1:
        return None
    last = max(starts)
    n = len(parse_shots(raw))
    gap = max(1.5, last / max(1, n - 1))
    return int(min(20, -(-(last + gap) // 1)))


def _ts(sec):
    return f"{int(sec // 60):02d}:{sec % 60:06.3f}"


NO_SUBS = " No subtitles or captions appear on screen."


def _join_shots(texts, times):
    """拼成 [Shot 1] … [Shot 2] At 时间, the camera cuts to …。有台词时末尾加一句“不要字幕”：
    H3 碰到中文台词会自己烧一行乱码字幕（11-22 实测，<d> 标签也挡不住）。"""
    out = _join_shots_raw(texts, times)
    return out + NO_SUBS if "<d>" in out and "subtitle" not in out.lower() else out


def _join_shots_raw(texts, times):
    parts = []
    for i, (txt, t) in enumerate(zip(texts, times)):
        # 模型有时自己加 [Shot N]、At 00:04.000（11-22 实测），去掉，时间以程序算的为准
        # 时间有时写成 0.00.000（11-22 实测），冒号和点都认
        txt = re.sub(r"^\s*(?:\[Shot\s*\d+\]\s*)?(?:At\s+\d{1,2}[:.]\d{2}(?:\.\d+)?\s*,?\s*)?", "", txt.strip(), flags=re.I)
        # 正文中间也会冒出 [Shot 1] At 00:00.000,（参考图模式 11-22 实测），一并去掉
        txt = re.sub(r"\s*\[Shot\s*\d+\]\s*(?:At\s+\d{1,2}[:.]\d{2}(?:\.\d+)?\s*,?\s*)?", " ", txt, flags=re.I).strip()
        if i == 0:
            parts.append(f"[Shot 1] {txt[:1].upper() + txt[1:]}")
            continue
        low = txt.lower()
        if low.startswith(CUT_VERBS):
            txt = txt[0].lower() + txt[1:]
        else:
            txt = "the camera cuts to " + (txt[0].lower() + txt[1:] if txt[:1].isupper() and not txt[1:2].isupper() else txt)
        parts.append(f"[Shot {i + 1}] At {_ts(t)}, {txt}")
    return " ".join(parts)


async def _vguide(url=VGUIDE_URL, sha=VGUIDE_SHA):
    import hashlib
    p = os.path.join(PE_DIR, url.rsplit("/", 1)[-1])
    os.makedirs(PE_DIR, exist_ok=True)
    data = open(p, "rb").read() if os.path.exists(p) else b""
    if hashlib.sha256(data).hexdigest() != sha:
        proc = await asyncio.create_subprocess_exec("curl", "-sSL", "--max-time", "60", url, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.PIPE, creationflags=0x08000000)
        data, _err = await proc.communicate()
        if proc.returncode or hashlib.sha256(data).hexdigest() != sha:
            raise RuntimeError("视频写法指南下载失败或校验不对（官方可能更新了，要改 VGUIDE_SHA）")
        with open(p, "wb") as f:
            f.write(data)
    return data.decode("utf-8")


VTASK = """You rewrite a user's video idea into a MiniMax H3 prompt, following the guide above exactly.
Mode: {mode}. Video duration: {dur:.2f} seconds. Number of shots: {n} (fixed; do not add or merge shots).
{shots}
Write in English. Keep on-screen text verbatim in its original language inside English double quotes. Spoken lines go in <d>[Language] original words</d> with speaker IDs (S1), (S2); keep the user's words verbatim, do not translate them.
Output plain text only, exactly in this layout, one paragraph per label, nothing else:
{labels}
SOUNDSCAPE: 1-4 sentences of ambience and action sounds (no dialogue)
MUSIC: 1-3 sentences of score, or N/A if the idea implies none
SHOT 1 starts with the style and initial composition{anchor}. Every later SHOT must start with a cut phrase such as "the camera cuts to" (no timestamp and no [Shot N] label; the program adds them)."""


def _lang(s):
    if re.search(r"[぀-ヿ]", s):
        return "Japanese"
    if re.search(r"[가-힣]", s):
        return "Korean"
    if re.search(r"[一-鿿]", s):
        return "Chinese"
    return "English"


QUOTE_RE = re.compile(r"[“\"「『](.+?)[”\"」』]")
SPEECH_RE = re.compile(r"(说|喊|问|唱|道|叫|讲|念|答|嘀咕|低语|喃喃|回应|\b(?:say|says|said|ask|asks|asked|shout|shouts|shouted|sing|sings|sang|"
                       r"yell|yells|yelled|whisper|whispers|whispered|reply|replies|replied|call|calls|called|cry|cries|cried))"
                       r"\s*(?:着|了|道|out)?\s*[:：,，]?\s*$", re.I)


VISIBLE_RE = re.compile(r"(写着|写的是|标着|印着|显示|刻着|招牌|标语|字幕|\b(?:reads?|reading|written|labeled|labelled|printed|says on|sign|signboard|banner|text))\s*[:：,，]?\s*$", re.I)


def _is_speech(before):
    """引号前面的文字（最多 14 个字）判断这段引号是台词还是画面上的字：说话的动词、或者紧挨着冒号（smiling: "…"）算台词；
    reads、写着这类算画面文字。"""
    if VISIBLE_RE.search(before):
        return False
    return bool(SPEECH_RE.search(before) or re.search(r"[:：]\s*$", before))


def _speech_tags(src):
    """“说/喊/问…”后面引号里的台词换成 <d>[语言] 原文</d>；别的引号（画面上的字）不动。"""
    def rep(m):
        if not _is_speech(src[:m.start()][-14:]):
            return m.group(0)
        pad = "" if m.start() == 0 or src[m.start() - 1].isspace() or src[m.start() - 1] in "：，（" else " "
        return f"{pad}<d>[{_lang(m.group(1))}] {m.group(1)}</d>"
    return QUOTE_RE.sub(rep, src)


def _keep_quotes(text, src):
    """用户在这个镜头里写的引号原文（台词、画面上的字）一律保留原文：9B 常把台词翻成英文、
    还会抄指南例子里的“营业中”“欢迎光临”（11-22 实测）。按出现顺序把模型写的 <d>…</d> 和画面文字的引号内容换成原文，
    语言标签按原文改；模型漏写的补在后面。"""
    speech, visible = [], []
    for m in QUOTE_RE.finditer(src):
        (speech if _is_speech(src[:m.start()][-14:]) else visible).append(m.group(1))
    if speech:
        blocks = list(re.finditer(r"<d>.*?</d>", text, re.S))
        for blk, q in reversed(list(zip(blocks, speech))):
            text = text[:blk.start()] + f"<d>[{_lang(q)}] {q}</d>" + text[blk.end():]
        for q in speech[len(blocks):]:
            text += f" The speaker (S1) says: <d>[{_lang(q)}] {q}</d>"
    if visible:
        spans = [m.span() for m in re.finditer(r"<d>.*?</d>", text, re.S)]
        outside = [m for m in re.finditer(r"\"([^\"]+)\"", text) if not any(a <= m.start() < b for a, b in spans)]
        for m, q in reversed(list(zip(outside, visible))):
            text = text[:m.start()] + f'"{q}"' + text[m.end():]
        for q in visible[len(outside):]:
            if q not in text:             # 模型已经当台词写进 <d> 的不再补成画面文字
                text += f' Visible text reads "{q}".'
    return text


KEY_MODE = {(): ("T2VA (text only)", ""),
            ("first",): ("I2VA (the first frame is given as <Picture 1>)",
                         ", anchored on <Picture 1> (keep its subjects, clothing, colors and layout)"),
            ("last",): ("L2VA (the last frame is given as <Picture 1>; infer a plausible opening and land exactly on it at the end)", ""),
            ("first", "last"): ("FL2VA (<Picture 1> is the first frame, <Picture 2> the last frame; describe the path between them)",
                                ", anchored on <Picture 1>")}


async def h3_video_prompt(raw, dur, keys=(), enhance=True, writer=None):
    """返回交给 H3 的提示词。已经是官方格式（有 integrated_multimodal_description）的原样用；
    不扩写时：单镜头原样，多镜头把 [镜头N] 换成官方的 [Shot N] At 时间, the camera cuts to …；扩写失败也退回这个。
    keys：给了哪些关键帧图，()、("first",)、("last",)、("first", "last")。"""
    if "integrated_multimodal_description" in raw:
        return raw
    keys = tuple(keys)
    first_frame = bool(keys)
    mode, anchor = KEY_MODE[keys]
    shots = parse_shots(raw)
    times = shot_times(shots, dur)
    # 不扩写时也把台词包进 <d>：留在引号里会被当成画面上的字，烧成一行乱码字幕（11-22 实测）
    spoken = [_speech_tags(t) for _, t in shots]
    plain = (_speech_tags(shots[0][1]) if len(shots) == 1
             else "integrated_multimodal_description: " + _join_shots(spoken, times))
    if len(shots) == 1 and "<d>" in plain:
        plain += NO_SUBS
    head = align_line(keys, dur, len(shots)) + "\n\n" if first_frame else ""
    if (first_frame and plain != raw) or keys not in ((), ("first",)):      # 尾帧必须有对齐说明，不然模型当成首帧
        plain = head + plain
    if not enhance:
        return plain
    try:
        guide = await _vguide()
        # 引号里的原文（台词、招牌上的字）换成占位符 ⟦Q1⟧，让模型原样抄；最后程序换回原文。9B 常把中文台词翻成英文（11-22 实测）
        desc = "\n".join(f"Shot {i + 1} (starts at {t:.2f}s): {txt}" for i, ((_, txt), t) in enumerate(zip(shots, times)))
        task = VTASK.format(mode=mode, dur=dur, n=len(shots), shots="User's idea, by shot:\n" + desc,
                            labels="\n".join(f"SHOT {i + 1}: ..." for i in range(len(shots))), anchor=anchor)
        # 不用 JSON：9B 在 JSON 字符串里写招牌文字的双引号不会转义，语法约束会把字符串截断（11-22 实测）。按标签分段的纯文本更稳
        lab = r"^[\s*#>-]*(SHOT\s*\d+|SOUNDSCAPE|OVERALL[_ ]SOUNDSCAPE|MUSIC|NON[_ ]DIEGETIC[_ ]MUSIC)\s*\**\s*[:：.\-—]\s*"
        for attempt in range(2):          # 9B 偶尔漏段（11-22 服务里实测一次），重试一次
            out, _ = await asyncio.wait_for(llm.complete(writer or CFG["models"]["fast"], [{"role": "system", "content": guide},
                                                                                          {"role": "user", "content": task}],
                                                         max_tokens=2000, temperature=0.6, top_p=0.95, **NO_THINK), 300)
            parts = {}
            for k, v in re.findall(lab + r"(.*?)(?=" + lab.replace("(SHOT", "(?:SHOT") + r"|\Z)", out, re.S | re.M | re.I):
                k = k.upper().replace(" ", "").replace("_", "")
                parts[{"OVERALLSOUNDSCAPE": "SOUNDSCAPE", "NONDIEGETICMUSIC": "MUSIC"}.get(k, k)] = v.strip()
            texts = [parts.get(f"SHOT{i + 1}", "") for i in range(len(shots))]
            if all(texts) and parts.get("SOUNDSCAPE"):          # 环境声空着不能写 N/A（官方说 N/A 是全程静音）
                break
            logging.getLogger("hub").warning("H3 视频提示词扩写缺段落（第 %d 次），开头：%s", attempt + 1, out[:200].replace("\n", " | "))
        else:
            raise ValueError("扩写结果缺段落")
        d = {"overall_soundscape": parts.get("SOUNDSCAPE", ""), "non_diegetic_music": parts.get("MUSIC", "")}
        texts = [_keep_quotes(t, src) for t, (_, src) in zip(texts, shots)]
        body = (f"integrated_multimodal_description: {_join_shots(texts, times)}\n\n"
                f"overall_soundscape: {str(d['overall_soundscape']).strip() or 'N/A'}\n\n"
                f"non_diegetic_music: {str(d['non_diegetic_music']).strip() or 'N/A'}")
        return head + body
    except Exception as e:
        logging.getLogger("hub").warning("H3 视频提示词扩写失败，用原文：%s", e)
        return plain


RTASK = """You rewrite a user's video idea into a MiniMax H3 full-reference prompt, following the guide above exactly.
Video duration: {dur:.2f} seconds. Number of shots: {n} (fixed; do not add or merge shots).
Reference pictures (you cannot see them; rely only on the user's words, and never invent details the user did not give):
{pics}
User's idea, by shot:
{shots}
Use the labels <Picture N> exactly as numbered above. Define every person, animal, object, place or style the user takes from a picture as a <Subject N>.
The model sees the pictures itself, so never state hair, clothing, colors, lighting, weather or time of day that the user did not write: say "as shown in <Picture N>" instead (for example "<Subject 1> is the girl in <Picture 1>, keeping her face, hairstyle, outfit and colors"). Only describe what the user asked to add or change.
A picture marked as a reference image is not a frame of the video: never write that a shot begins from, ends on or matches it; bring its content in through its <Subject N>.
Unless the user names a style, STYLE is: "The target video keeps the visual style, color palette, lighting and time of day of the reference pictures."
Write in English. Keep on-screen text verbatim in its original language inside English double quotes. Spoken lines go in <d>[Language] original words</d> with speaker IDs (S1), (S2); keep the user's words verbatim, do not translate them.
Output plain text only, exactly in this layout, nothing else:
SUBJECTS: one line per <Subject N> or standalone <Picture N> (subject_definitions)
SUMMARY: one paragraph beginning with {tasks}
RETENTION: one line per label (retention_analysis)
STYLE: one or two sentences of overall visual style
{labels}
SOUNDSCAPE: 1-4 sentences of ambience and action sounds (no dialogue)
MUSIC: 1-3 sentences of score, or N/A if the idea implies none
Every SHOT after SHOT 1 must start with a cut phrase such as "the shot cuts to" (no timestamp and no [Shot N] label; the program adds them)."""

ROLE_DESC = {"first": "the first frame of [Shot 1]", "last": "the last frame of [Shot {n}]", "ref": "a reference image (subject, scene or style)"}


async def h3_ref_prompt(raw, dur, roles, enhance=True, writer=None):
    """全参考模式的提示词：roles 是每张图的用途（"first" / "last" / "ref"），顺序就是 <Picture N> 的编号。
    不扩写或扩写失败时：首尾帧写一句 subject_definitions，正文是 detailed_description（多镜头照样换成官方格式）。"""
    if "detailed_description" in raw:
        return raw
    shots = parse_shots(raw)
    times = shot_times(shots, dur)
    n = len(shots)
    fixed = [f"<Picture {i + 1}> is {ROLE_DESC[r].format(n=n)}." for i, r in enumerate(roles) if r != "ref"]
    spoken = [_speech_tags(t) for _, t in shots]
    body = _join_shots(spoken, times) if n > 1 else spoken[0] + (NO_SUBS if "<d>" in spoken[0] else "")
    plain = (f"subject_definitions:\n" + "\n".join(fixed) + "\n\n" if fixed else "") + "detailed_description:\n" + body
    if not enhance:
        return plain
    try:
        guide = await _vguide(RGUIDE_URL, RGUIDE_SHA)
        tasks = " + ".join((["keyframe completion"] if fixed else []) + ["reference generation"])
        task = RTASK.format(dur=dur, n=n, pics="\n".join(f"<Picture {i + 1}>: {ROLE_DESC[r].format(n=n)}" for i, r in enumerate(roles)),
                            shots="\n".join(f"Shot {i + 1} (starts at {t:.2f}s): {txt}" for i, ((_, txt), t) in enumerate(zip(shots, times))),
                            tasks=f'"[{tasks}]"', labels="\n".join(f"SHOT {i + 1}: ..." for i in range(n)))
        lab = r"^[\s*#>-]*(SHOT\s*\d+|SUBJECTS|SUBJECT[_ ]DEFINITIONS|SUMMARY|RETENTION|RETENTION[_ ]ANALYSIS|STYLE|SOUNDSCAPE|OVERALL[_ ]SOUNDSCAPE|MUSIC|NON[_ ]DIEGETIC[_ ]MUSIC)\s*\**\s*[:：.\-—]\s*"
        alias = {"SUBJECTDEFINITIONS": "SUBJECTS", "RETENTIONANALYSIS": "RETENTION", "OVERALLSOUNDSCAPE": "SOUNDSCAPE", "NONDIEGETICMUSIC": "MUSIC"}
        for attempt in range(2):
            out, _ = await asyncio.wait_for(llm.complete(writer or CFG["models"]["fast"], [{"role": "system", "content": guide},
                                                                                          {"role": "user", "content": task}],
                                                         max_tokens=2500, temperature=0.6, top_p=0.95, **NO_THINK), 400)
            parts = {}
            for k, v in re.findall(lab + r"(.*?)(?=" + lab.replace("(SHOT", "(?:SHOT") + r"|\Z)", out, re.S | re.M | re.I):
                k = k.upper().replace(" ", "").replace("_", "")
                parts[alias.get(k, k)] = v.strip()
            texts = [parts.get(f"SHOT{i + 1}", "") for i in range(n)]
            if all(texts) and parts.get("SUBJECTS") and parts.get("SOUNDSCAPE"):
                break
            logging.getLogger("hub").warning("H3 参考图提示词扩写缺段落（第 %d 次），开头：%s", attempt + 1, out[:200].replace("\n", " | "))
        else:
            raise ValueError("扩写结果缺段落")
        subj = parts["SUBJECTS"]
        for i, r in enumerate(roles):              # 模型漏掉的图补一行；首尾帧的用途以程序为准
            if f"<Picture {i + 1}>" not in subj:
                subj += f"\n<Picture {i + 1}> is {ROLE_DESC[r].format(n=n) if r != 'ref' else 'a reference image for the target video'}."
        summ = parts.get("SUMMARY", "")
        if not summ.startswith("["):
            summ = f"[{tasks}] {summ}".strip()
        texts = [_keep_quotes(t, src) for t, (_, src) in zip(texts, shots)]
        style = parts.get("STYLE", "")
        # 模型常把风格句在第一个镜头里再写一遍（11-22 实测），去掉开头那句
        first = re.sub(r"^\s*(?:\[Shot\s*1\]\s*)?", "", texts[0])
        lead = re.match(r"[^.]*\bstyle\b[^.]*\breference pictures?\b[^.]*\.\s*", first, re.I)
        if lead and style and len(first) > lead.end() + 20:
            texts[0] = first[lead.end():]
        return (f"subject_definitions:\n{subj}\n\nsummary:\n{summ}\n\nretention_analysis:\n{parts.get('RETENTION', '')}\n\n"
                f"detailed_description:\n{style}\n{_join_shots(texts, times)}\n\n"
                f"overall_soundscape:\n{parts.get('SOUNDSCAPE') or 'N/A'}\n\nnon_diegetic_music:\n{parts.get('MUSIC') or 'N/A'}")
    except Exception as e:
        logging.getLogger("hub").warning("H3 参考图提示词扩写失败，用原文：%s", e)
        return plain


# ---------------------------------------------------------------- 视频导演（2026-12-05）
# 视频页侧栏：选一个本地对话模型当导演，多轮对话打磨 [镜头N 秒数] 分镜脚本（中文想法写中文），每轮改好的脚本写回描述框；
# 生成时“扩写”也用同一个模型（writer）。显卡上的模型和 ComfyUI 抢显卡：另一个出图任务在跑时不用它（调度器换模型会关掉 ComfyUI）。
NO_THINK = {"chat_template_kwargs": {"enable_thinking": False}}


def writers():
    """能当导演、扩写的模型：常驻小模型在前，然后是对话菜单里的模型。"""
    fast = CFG["models"]["fast"]
    ids = [fast] + [m["id"] for m in CFG["chat_models"] if m["id"] != fast]
    return [{"id": k, "name": M[k]["name"], "gpu": M[k].get("device") != "cpu"} for k in ids if k in M]


def writer_model(mid):
    return mid if mid and any(w["id"] == mid for w in writers()) else CFG["models"]["fast"]


def writer_name(mid):
    return M.get(mid, {}).get("name", mid)


def gpu_clash(mid, own=0):
    """mid 在显卡上，而且除了自己（own 个）还有出图 / 视频任务没完成。"""
    return M.get(mid, {}).get("device") != "cpu" and sum(1 for j in list(JOBS.values()) if j.kind == "image" and not j.done) > own


async def _fast_or_hot_gpu(own=0):
    """默认走 CPU 常驻小模型；若 ComfyUI 尚未占显卡且显卡上已有对话模型在跑，则借用该热显卡模型（1–3 秒 vs CPU 9B 8–30 秒），不增加换模。"""
    fast = CFG["models"]["fast"]
    if M.get(fast, {}).get("device") != "cpu":
        return fast
    ids = await llm.running_ids(fresh=True) or set()
    if ROLES.get("image", "comfyui_auto") in ids:
        return fast
    hot = next((w["id"] for w in writers() if w["gpu"] and w["id"] in ids and not gpu_clash(w["id"], own=own)), None)
    return hot or fast


DIRECTOR_SYS = """你是短视频导演，和用户一起打磨一段 MiniMax H3 视频的分镜脚本。H3 一次生成一段带声音的视频：画面、人物台词、环境声和配乐都由它生成。
用户会说想法、提修改意见或者问问题。每次回复分两部分：
1. 先用一两句话回应：说明你改了什么、为什么，或者回答问题、给建议。像和合作者聊天，简短，不要复述整个脚本。
2. 要改脚本时，接着输出改好的完整脚本（所有镜头都写出来，不是只写改动的部分），用 <分镜> 和 </分镜> 包起来。只是聊天、回答问题、不需要改时，不要输出这个块。

脚本格式：每个镜头一段，以镜头标记开头。第一个镜头从 0 秒开始，后面的镜头在标记里写从第几秒开始：
{m1} ……
{m2} ……
秒数要递增，每个镜头至少 1 秒。

每个镜头写清：
- 景别和运镜：特写、近景、中景、全景；固定机位、缓慢推近、拉远、跟拍、环绕、手持晃动等。
- 主体：人物第一次出现时写清大致年龄、外貌、发型、服装和颜色；后面的镜头保持一致，不要换装。
- 动作和表情：具体、连贯，能在这个镜头的时长里做完。
- 场景、光线、时间和氛围。
- 声音：这个镜头里能听到的环境声、动作声。
- 台词：写成 人物（语气）说：“原话”。用用户的语言；每秒最多约 4 个汉字或 2.5 个英文单词，不要塞太满；没有台词就不写。
- 画面里要出现的文字：只有用户要求时才写，写成 写着“……”。不要自己加标题、字幕、水印这类文字，H3 会把它们真的画出来。
镜头 1 开头先写一句整体风格（例如 写实电影感、日系动画、黏土定格动画）。需要配乐时在镜头 1 末尾写 配乐：……；不需要就不写。

规则：
- 用户写明的内容（人物、台词、动作、风格、镜头安排）照用；改脚本时只改用户要改的地方和必须跟着改的地方，其余原样保留。
- 镜头数、切换次数、切换时间点：用户说了就严格照做，哪怕每个镜头只有一秒多。用户要“切换 N 次镜头”“分 N 个镜头”，就写 N 个独立镜头，用镜头标记切开；不要合并成一个长镜头，也不要在一个镜头里用“渐变、自然过渡”代替切换。
- 每次都以用户消息里附的“当前脚本”为准：用户可能自己手改过。
- 不要在脚本里写旁白、画面比例、时长、分辨率这些说明。
{pics}

这次的条件：{shape}画面，当前片长设置 {secs} 秒（实际 {dur:.1f} 秒）。用户没说镜头数时，建议 {hint}镜头（一个连贯的长镜头更好时可以只用 1 个）；用户说了就按用户的。
片长：用户想要别的长度（1–20 秒）时，按用户的长度排镜头，并在 <分镜> 块里第一行单独写“片长：N 秒”（N 是整数），页面会跟着改片长；用户没提长度就按当前片长排，不写这一行。所有镜头的开始时间都要在片长以内。{lang}"""

PIC_RULES = {"first": "<图{i}> 是首帧：镜头 1 以“从 <图{i}> 的画面开始”开头，人物、场景的外观以图为准，写“图中的……”，不要另外描述外貌、服装、颜色，只写接下来的动作、运镜和声音。",
             "last": "最后一个镜头要自然地落到 <图{i}>（尾帧）的画面上，结尾的人物、场景以图为准。",
             "ref": "<图{i}> 是参考图（人物、场景或画风），不是视频里的某一帧。用 <图{i}> 指代其中的人物或场景，例如“<图{i}> 里的女孩”；她的长相、发型、服装、颜色一个字都不要写，以图为准。"}
SCRIPT_RE = re.compile(r"<\s*分镜\s*>(.*?)(?:<\s*/\s*分镜\s*>|\Z)", re.S)


# 写歪的镜头标记：[镜头内 8.5秒]、【镜头 3：5 秒】、[Shot three 4s]（2026-12-05 Gemma 实测写出过 [镜头内 8.5秒]）
# 标记里还夹过别的字：[镜头1 写实电影感 0秒]（12-05 Gemma），这些字挪进镜头正文
LOOSE_MARK = re.compile(r"^[ \t]*[\[【][ \t]*(镜头|shot)([^\]】\n]{0,24})[\]】][ \t]*[:：]?[ \t]*", re.I | re.M)
SEC_IN_MARK = re.compile(r"(\d+(?:\.\d+)?)\s*(?:秒|s\b|secs?\b|seconds?\b)", re.I)


def renumber(s):
    """镜头标记统一成 [镜头N 秒数] / [Shot N Xs]，按出现顺序重新编号；秒数取标记里带“秒 / s”的数字，第一个镜头不写秒数。
    标记里别的字（编号、秒数、分隔符以外的）放回正文开头。"""
    k = 0

    def rep(m):
        nonlocal k
        k += 1
        en = m.group(1).lower() == "shot"
        sec = SEC_IN_MARK.search(m.group(2))
        extra = SEC_IN_MARK.sub("", m.group(2))
        extra = re.sub(r"^\s*(?:\d+|[一二三四五六七八九十]+|one|two|three|four|five|six|seven|eight|nine|ten)?\s*|[,，:：@、]|\bat\b|从|开始|起", " ", extra, flags=re.I).strip()
        extra = re.sub(r"\s+", " ", extra)
        if len(extra) < 2:              # [镜头内 8.5秒] 的“内”这种单字残留是错字，丢掉
            extra = ""
        if k == 1 or not sec:
            mark = f"[Shot {k}] " if en else f"[镜头{k}] "
        else:
            mark = f"[Shot {k} {sec.group(1)}s] " if en else f"[镜头{k} {sec.group(1)}秒] "
        return mark + (extra + "。" if extra and not en else extra + ". " if extra else "")
    return LOOSE_MARK.sub(rep, s)


def retime(s, secs):
    """按片长 secs 算出程序实际会用的切换时间（shot_times：写了的照用，不合理的重新平均分），写回脚本的镜头标记，
    让描述框里看到的时间就是生成时用的。（12-05 9B 写过 1.3、1.3、1.4 秒这种不递增的时间）"""
    marks = list(SHOT_RE.finditer(s))
    shots = parse_shots(s)
    if len(marks) < 2 or len(marks) != len(shots):
        return s
    times = shot_times(shots, video_frames(secs) / 24)
    out, last = [], 0
    for i, m in enumerate(marks):
        en = "shot" in m.group(0).lower()
        t = f"{times[i]:g}"
        mark = (f"[Shot {i + 1}] " if en else f"[镜头{i + 1}] ") if i == 0 else (f"[Shot {i + 1} {t}s] " if en else f"[镜头{i + 1} {t}秒] ")
        out.append(s[last:m.start()] + mark)
        last = m.end()
    return "".join(out) + s[last:]


def clean_script(s):
    s = re.sub(r"^\s*```\w*\s*$", "", s, flags=re.M)
    s = re.sub(r"\*\*|__", "", s).strip()
    # 第一个镜头：标准标记和写歪的标记取最靠前的（12-05：[镜头1 写实电影感 0秒] 认不出，镜头 1 整段被当成了开场白）
    found = [m for m in (SHOT_RE.search(s), LOOSE_MARK.search(s)) if m]
    first = min(found, key=lambda m: m.start()) if found else None
    head = ""
    if first and first.start() > 0:
        head, s = s[:first.start()].strip(), s[first.start():]
        # 开场白（“好的，改好了：”）去掉；正文（“写实电影感，……”，12-05 9B 就写在标记前面）挪进镜头 1 开头，不能丢
        if re.search(r"[:：]\s*$", head) or re.match(r"(好的|好|没问题|以下|这是|下面|当然|OK|Sure|Here)", head, re.I):
            head = ""
    s = renumber(re.sub(r"\n{3,}", "\n\n", s).strip())
    if head:
        s = re.sub(r"^(\[[^\]\n]+\])\s*", lambda m: m.group(1) + " " + head + " ", s, count=1)
    return s


def director_messages(msgs, script, secs=5, roles=(), size="landscape"):
    """多轮导演对话的消息：系统提示带上片长、画面、图的用途；历史里导演那几轮只留说明（脚本只附最新一份，省上下文）；
    最后一条用户消息后面附上描述框里当前的脚本（用户可能手改过）。msgs：[{role: user|assistant, text, updated}]。"""
    msgs = [m for m in msgs if m.get("role") in ("user", "assistant") and str(m.get("text") or "").strip()][-24:]
    if not msgs or msgs[-1]["role"] != "user":
        raise ValueError("先说一句想法或要改的地方")
    secs = max(1, min(int(secs or 5), 20))
    dur = video_frames(secs) / 24
    first_user = next(m["text"] for m in msgs if m["role"] == "user")
    en = _lang(first_user + (script or "")) == "English"
    m1, m2 = ("[Shot 1]", "[Shot 2 3s]") if en else ("[镜头1]", "[镜头2 3秒]")
    roles = [r for r in roles if r in PIC_RULES][:MAX_REFS]
    pics = ("- 你看不到这些图，只知道它们的用途：\n" + "\n".join("  - " + PIC_RULES[r].format(i=i + 1) for i, r in enumerate(roles))) if roles else ""
    w, h = parse_size(size, VIDEO_SIZES, "landscape", 256, 1280, 32)
    shape = "横屏" if w > h * 1.1 else "竖屏" if h > w * 1.1 else "方形"
    hint = "1 个" if dur <= 4.5 else "1–2 个" if dur <= 7.5 else "2–4 个" if dur <= 12.5 else "3–6 个"
    out = [{"role": "system", "content": DIRECTOR_SYS.format(m1=m1, m2=m2, pics=pics, dur=dur, secs=secs, shape=shape, hint=hint,
                                                              lang="脚本用英文写。" if en else "")}]
    for i, m in enumerate(msgs):
        text = str(m["text"]).strip()[:4000]
        if m["role"] == "assistant" and m.get("updated"):
            text += "\n（这一轮更新了脚本）"
        if i == len(msgs) - 1:
            cur = (script or "").strip()[:8000]
            text += "\n\n当前脚本（描述框里的，以这份为准）：\n" + (cur or "（还没有，按想法写第一版）")
        out.append({"role": m["role"], "content": text})
    return out


def start_director(body):
    """视频导演的一轮：后台任务，推 delta {text}（导演说的话，边写边推）和 result {note, script, name}；script 为 None 表示没改脚本。"""
    model = writer_model(body.get("model"))
    if gpu_clash(model):
        raise ValueError(f"正在出图或生成视频，{writer_name(model)}要用显卡，会把它挤掉。换成常驻小模型，或者等生成完")
    body_secs = max(1, min(int(body.get("secs") or 5), 20))
    messages = director_messages(body.get("messages") or [], body.get("script") or "", body_secs,
                                 body.get("roles") or [], body.get("size") or "landscape")

    async def director_turn(job):      # 函数名给日志页认来源（llmlog.LABELS）
        job.emit({"type": "start", "name": writer_name(model)})
        parts = []
        async for kind, val in llm.stream_chat(model, messages, think=False, max_tokens=3000, temperature=0.6, top_p=0.95):
            if job.stopped:
                break
            if kind == "content":
                parts.append(val)
                job.emit({"type": "delta", "text": val})
        full = "".join(parts)
        m = SCRIPT_RE.search(full)
        block = m.group(1) if m else ""
        # 导演定的片长：块里单独一行“片长：N 秒”，取出来交给页面改片长，脚本里不留
        want = re.search(r"^[ \t]*(?:片长|时长|总时长|duration)[ \t]*[:：][ \t]*(\d+(?:\.\d+)?)[ \t]*(?:秒|s|seconds?)?[ \t]*$", block, re.I | re.M)
        if want:
            block = block[:want.start()] + block[want.end():]
        script = clean_script(block) if m else None
        note = (full[:m.start()] + full[m.end():]).strip() if m else full.strip()
        if script is not None and len(script) < 10:
            script = None
        new_secs = None
        if script:
            if want:
                new_secs = max(1, min(round(float(want.group(1))), 20))
            need = script_secs(script, new_secs or body_secs)     # 镜头排到了片长外面（导演没写片长或写短了）：按镜头时间算需要多长
            if need:
                new_secs = need
            if new_secs == body_secs:
                new_secs = None
            script = retime(script, new_secs or body_secs)     # 写回生成时真正会用的切换时间
        job.emit({"type": "result", "note": note or ("已更新脚本" if script else ""), "script": script, "name": writer_name(model),
                  "secs": new_secs, "stopped": job.stopped})
        job.emit({"type": "done"})
    return Job("视频导演").run(director_turn)


async def to_tags(text, kind="sdxl", model=None):
    extra = "\n- 最后可以加一句简短的英文自然语言描述整体画面。" if kind == "anima" else ""
    m = model or await _fast_or_hot_gpu(own=0)
    out, _ = await llm.complete(m, [{"role": "system", "content": TAG_SYS + extra}, {"role": "user", "content": text}],
                                max_tokens=400, temperature=0.3, **NO_THINK)
    return out.strip().strip("`").strip()


# ---------------------------------------------------------------- 画风预设
def load_presets():
    try:
        return json.load(open(PRESETS_PATH, encoding="utf-8"))
    except (OSError, ValueError):
        return []


def save_presets(items):
    tmp = PRESETS_PATH + ".tmp"
    json.dump(items, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    os.replace(tmp, PRESETS_PATH)


def artists(names, model):
    """画师名列表 → 各模型的写法。名字里的括号要转义，否则 ComfyUI 当成权重。"""
    fmt = MODELS[model]["artist"]
    return ", ".join(fmt.format(n.strip().replace("(", r"\(").replace(")", r"\)")) for n in names if n.strip())


def compose(prompt, model, preset=None):
    """拼出正面、负面提示词：画质词 + 预设的画风 + 用户的内容。"""
    m = MODELS[model]
    pos, neg = m["quality"], m["neg"]
    if preset:
        style = ", ".join(x for x in [artists(preset.get("artists") or [], model), preset.get("style", "")] if x)
        if style:
            pos += style + ", "
        if preset.get("negative"):
            neg += ", " + preset["negative"]
    pos += prompt
    return pos, neg


# ---------------------------------------------------------------- 工作流
def _hires_size(w, h):
    return max(64, round(w * 1.5 / 64) * 64), max(64, round(h * 1.5 / 64) * 64)


def _add_hires(wf, mdl, pos, neg, vae, w, h, seed, cfg, sampler, scheduler, steps=14, denoise=0.40):
    """在 14:VAEDecode 后接 1.5 倍 RealESRGAN 放大 + 低重绘二次采样，并将 15:SaveImage 改接精修结果。"""
    hw, hh = _hires_size(w, h)
    wf.update({
        "20": {"class_type": "UpscaleModelLoader", "inputs": {"model_name": UPSCALER}},
        "21": {"class_type": "ImageUpscaleWithModel", "inputs": {"upscale_model": ["20", 0], "image": ["14", 0]}},
        "22": {"class_type": "ImageScale", "inputs": {"image": ["21", 0], "upscale_method": "lanczos", "width": hw, "height": hh, "crop": "disabled"}},
        "23": {"class_type": "VAEEncode", "inputs": {"pixels": ["22", 0], "vae": vae}},
        "24": {"class_type": "KSampler", "inputs": {"model": mdl, "positive": pos, "negative": neg, "latent_image": ["23", 0],
                                                    "seed": seed, "steps": steps, "cfg": cfg, "sampler_name": sampler, "scheduler": scheduler, "denoise": denoise}},
        "25": {"class_type": "VAEDecode", "inputs": {"samples": ["24", 0], "vae": vae}},
    })
    wf["15"]["inputs"]["images"] = ["25", 0]
    return wf


def wf_t2i(model, pos, neg, w, h, seed, prefix, lora_list=(), steps=None, cfg=None, hires=False,
           style_img=None, style_weight=0.85, style_mode="precise"):
    """lora_list：[(名字, 强度)]，模型和文本编码器都套上（LoraLoader）。steps、cfg 不给就按模型默认；
    hires 开启 1.5× 二次精绘（H3 Image 除外）；style_img 为 ComfyUI 已上传参考图名（SDXL 走 NoobAI IP-Adapter 风格剥离，H3 Image 走纯视觉参考）。"""
    m = MODELS[model]
    use_cfg = cfg if cfg is not None else m["cfg"]
    if m["kind"] == "h3img":        # H3 Image：和 ComfyUI 官方模板一样，条件节点同时给出空 latent；负面用清零的条件（CFG 1 时用不上）
        mdl = ["1", 0]
        load = {"1": {"class_type": "UNETLoader", "inputs": {"unet_name": m["file"], "weight_dtype": "default"}},
                "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": H3IMG_TE, "type": "minimax", "device": "default"}},
                "3": {"class_type": "VAELoader", "inputs": {"vae_name": H3IMG_VAE}}}
        for i, (name, st) in enumerate(lora_list):
            load[str(40 + i)] = {"class_type": "LoraLoaderModelOnly", "inputs": {"model": mdl, "lora_name": name, "strength_model": st}}
            mdl = [str(40 + i), 0]
        cond = {"clip": ["2", 0], "vae": ["3", 0], "prompt": pos, "width": w, "height": h}
        if style_img:
            # 风格参考模式：不给条件节点传 vae，仅通过 Qwen3-VL 视觉编码参考光影/材质而不锁原图布局
            load["50"] = {"class_type": "LoadImage", "inputs": {"image": style_img}}
            cond.pop("vae", None)
            cond["images.image_0"] = ["50", 0]
            if "<Picture 1>" not in pos:
                cond["prompt"] = ("Adopt ONLY the rendering style, lighting, color palette, and material textures from <Picture 1> "
                                  "(do not copy the character, face, or pose). ") + pos
        return {**load,
                "10": {"class_type": "MiniMaxH3ImageConditioning", "inputs": cond},
                "11": {"class_type": "ConditioningZeroOut", "inputs": {"conditioning": ["10", 0]}},
                "13": {"class_type": "KSampler", "inputs": {"model": mdl, "positive": ["10", 0], "negative": ["11", 0], "latent_image": ["10", 1],
                                                            "seed": seed, "steps": steps or m["steps"], "cfg": use_cfg,
                                                            "sampler_name": m["sampler"], "scheduler": m["scheduler"], "denoise": 1.0}},
                "14": {"class_type": "VAEDecode", "inputs": {"samples": ["13", 0], "vae": ["3", 0]}},
                "15": {"class_type": "SaveImage", "inputs": {"images": ["14", 0], "filename_prefix": prefix}}}
    if m["kind"] == "qwen":         # Qwen-Image 2.1：不接参考图的 TextEncodeQwenImage21 + 空 latent（和 ComfyUI 的文生图模板一样）
        load = {"1": {"class_type": "UNETLoader", "inputs": {"unet_name": m["file"], "weight_dtype": "default"}},
                "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": QWEN_TE, "type": "qwen_image", "device": "default"}},
                "3": {"class_type": "VAELoader", "inputs": {"vae_name": QWEN_VAE}}}
        mdl, clip, vae = ["1", 0], ["2", 0], ["3", 0]
        for i, (name, st) in enumerate(lora_list):
            load[str(40 + i)] = {"class_type": "LoraLoader", "inputs": {"model": mdl, "clip": clip, "lora_name": name,
                                                                      "strength_model": st, "strength_clip": st}}
            mdl, clip = [str(40 + i), 0], [str(40 + i), 1]
        wf = {**load,
              "10": {"class_type": "TextEncodeQwenImage21", "inputs": {"clip": clip, "prompt": pos, "negative_prompt": neg, "resolution": 1024}},
              "12": {"class_type": "EmptyLatentImage", "inputs": {"width": w, "height": h, "batch_size": 1}},
              "13": {"class_type": "KSampler", "inputs": {"model": mdl, "positive": ["10", 0], "negative": ["10", 1], "latent_image": ["12", 0],
                                                          "seed": seed, "steps": steps or m["steps"], "cfg": use_cfg,
                                                          "sampler_name": m["sampler"], "scheduler": m["scheduler"], "denoise": 1.0}},
              "14": {"class_type": "VAEDecode", "inputs": {"samples": ["13", 0], "vae": vae}},
              "15": {"class_type": "SaveImage", "inputs": {"images": ["14", 0], "filename_prefix": prefix}}}
        return _add_hires(wf, mdl, ["10", 0], ["10", 1], vae, w, h, seed, use_cfg, m["sampler"], m["scheduler"], steps=4, denoise=0.40) if hires else wf
    if m["kind"] == "sdxl":
        ztsnr = bool(m.get("ztsnr"))
        load = {"1": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": m["file"]}},
                "2": {"class_type": "ModelSamplingDiscrete", "inputs": {"model": ["1", 0], "sampling": "v_prediction", "zsnr": ztsnr}}}
        mdl, clip, vae = ["2", 0], ["1", 1], ["1", 2]
        if not m.get("vpred", True):        # 普通（eps）SDXL 底模：不套 v-prediction
            del load["2"]
            mdl = ["1", 0]
        elif ztsnr:                         # V-pred + ztsnr 底模（如 NoobAI-XL Vpred 1.0）：配 RescaleCFG 防过曝烧色并释放暗房动态范围
            load["3"] = {"class_type": "RescaleCFG", "inputs": {"model": mdl, "multiplier": 0.7}}
            mdl = ["3", 0]
    else:
        load = {"1": {"class_type": "UNETLoader", "inputs": {"unet_name": m["file"], "weight_dtype": "default"}},
                "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": "qwen_3_06b_base.safetensors", "type": "stable_diffusion", "device": "default"}},
                "3": {"class_type": "VAELoader", "inputs": {"vae_name": "qwen_image_vae.safetensors"}}}
        mdl, clip, vae = ["1", 0], ["2", 0], ["3", 0]
    for i, (name, st) in enumerate(lora_list):
        load[str(40 + i)] = {"class_type": "LoraLoader", "inputs": {"model": mdl, "clip": clip, "lora_name": name,
                                                                  "strength_model": st, "strength_clip": st}}
        mdl, clip = [str(40 + i), 0], [str(40 + i), 1]
    if style_img and m["kind"] == "sdxl":
        precise = style_mode != "standard"
        load["50"] = {"class_type": "LoadImage", "inputs": {"image": style_img}}
        load["51"] = {"class_type": "CLIPVisionLoader", "inputs": {"clip_name": IPA_CLIP}}
        load["52"] = {"class_type": "IPAdapterModelLoader", "inputs": {"ipadapter_file": IPA_NOOB}}
        load["53"] = {"class_type": "IPAdapterAdvanced", "inputs": {
            "model": mdl, "ipadapter": ["52", 0], "image": ["50", 0], "clip_vision": ["51", 0],
            "weight": float(style_weight), "weight_type": "style transfer precise" if precise else "style transfer",
            "combine_embeds": "concat", "start_at": 0.0, "end_at": 1.0, "embeds_scaling": "K+V" if precise else "V only",
        }}
        mdl = ["53", 0]
    wf = {**load,
          "10": {"class_type": "CLIPTextEncode", "inputs": {"clip": clip, "text": pos}},
          "11": {"class_type": "CLIPTextEncode", "inputs": {"clip": clip, "text": neg}},
          "12": {"class_type": "EmptyLatentImage", "inputs": {"width": w, "height": h, "batch_size": 1}},
          "13": {"class_type": "KSampler", "inputs": {"model": mdl, "positive": ["10", 0], "negative": ["11", 0], "latent_image": ["12", 0],
                                                      "seed": seed, "steps": steps or m["steps"], "cfg": use_cfg, "sampler_name": m["sampler"],
                                                      "scheduler": m["scheduler"], "denoise": 1.0}},
          "14": {"class_type": "VAEDecode", "inputs": {"samples": ["13", 0], "vae": vae}},
          "15": {"class_type": "SaveImage", "inputs": {"images": ["14", 0], "filename_prefix": prefix}}}
    return _add_hires(wf, mdl, ["10", 0], ["11", 0], vae, w, h, seed, use_cfg, m["sampler"], m["scheduler"], steps=14, denoise=0.40) if hires else wf


def wf_edit(image_name, instruction, seed, prefix):
    """Qwen-Image 2.1 Turbo 改图：8 步，CFG 1。指令里用 <image1> 指代原图。"""
    if "<image1>" not in instruction:
        instruction = "修改<image1>：" + instruction
    return {"1": {"class_type": "UNETLoader", "inputs": {"unet_name": "qwen_image_2.1_turbo_int8_convrot.safetensors", "weight_dtype": "default"}},
            "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": "qwen3vl_8b_int8_convrot.safetensors", "type": "qwen_image", "device": "default"}},
            "3": {"class_type": "VAELoader", "inputs": {"vae_name": "qwen_image_2.1_vae_bf16.safetensors"}},
            "9": {"class_type": "LoadImage", "inputs": {"image": image_name}},
            "4": {"class_type": "TextEncodeQwenImage21", "inputs": {"clip": ["2", 0], "vae": ["3", 0], "images.image_1": ["9", 0],
                                                                  "prompt": instruction, "negative_prompt": "", "resolution": 1024}},
            "6": {"class_type": "KSampler", "inputs": {"model": ["1", 0], "positive": ["4", 0], "negative": ["4", 1], "latent_image": ["4", 2],
                                                       "seed": seed, "steps": 8, "cfg": 1.0, "sampler_name": "euler", "scheduler": "simple", "denoise": 1.0}},
            "7": {"class_type": "VAEDecode", "inputs": {"samples": ["6", 0], "vae": ["3", 0]}},
            "8": {"class_type": "SaveImage", "inputs": {"images": ["7", 0], "filename_prefix": prefix}}}


def wf_upscale(image_name, scale, prefix):
    """RealESRGAN 动漫模型放大 4 倍；要 2 倍时再缩一半（比直接 2 倍模型清楚）。"""
    wf = {"1": {"class_type": "LoadImage", "inputs": {"image": image_name}},
          "2": {"class_type": "UpscaleModelLoader", "inputs": {"model_name": UPSCALER}},
          "3": {"class_type": "ImageUpscaleWithModel", "inputs": {"upscale_model": ["2", 0], "image": ["1", 0]}}}
    last = ["3", 0]
    if scale != 4:
        wf["4"] = {"class_type": "ImageScaleBy", "inputs": {"image": ["3", 0], "upscale_method": "lanczos", "scale_by": scale / 4}}
        last = ["4", 0]
    wf["5"] = {"class_type": "SaveImage", "inputs": {"images": last, "filename_prefix": prefix}}
    return wf


def wf_video(model, prompt, w, h, frames, seed, prefix, images=(), lora_list=(), steps=None, shift=None):
    """H3 文生视频 / 图生视频。和 scripts\\video_bakeoff.py 的 wf_h3 一样。lora_list：[(名字, 强度)]，只套模型。
    images：[(ComfyUI 里的文件名, 用途)]，用途是 "first" / "last" / "ref"，顺序就是提示词里的 <Picture N>。
    有 "ref" 就用 MiniMaxH3ReferenceToVideo（所有图都当参考图给文本编码器和模型），首尾帧再用 MiniMaxH3AddGuide 钉在第一帧 / 最后一帧；
    没有就用 MiniMaxH3ImageToVideo 的 first_frame / last_frame。旧的调用直接传一个文件名，当首帧。"""
    if isinstance(images, str):
        images = [(images, "first")]
    images = list(images or [])
    m = VIDEO_MODELS[model]
    cond = {"clip": ["2", 0], "vae": ["3", 0], "prompt": prompt, "width": w, "height": h, "length": frames}
    n = {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": m["unet"], "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": H3_SHARED[0][1], "type": "minimax", "device": "default"}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": H3_SHARED[1][1]}},
        "4": {"class_type": "VAELoader", "inputs": {"vae_name": H3_SHARED[2][1]}},
        "6": {"class_type": "RandomNoise", "inputs": {"noise_seed": seed}},
        "7": {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "res_multistep"}},
    }
    for i, (name, _role) in enumerate(images):
        n[str(20 + i)] = {"class_type": "LoadImage", "inputs": {"image": name}}
    positive = ["5", 0]
    if any(r == "ref" for _, r in images):
        cond.update({"audio_vae": ["4", 0], "ref_image_size": "match"})
        for i in range(len(images)):
            cond[f"ref_images.ref_image_{i}"] = [str(20 + i), 0]
        n["5"] = {"class_type": "MiniMaxH3ReferenceToVideo", "inputs": cond}
        for i, (_name, role) in enumerate(images):
            if role in ("first", "last"):
                n[str(60 + i)] = {"class_type": "MiniMaxH3AddGuide", "inputs": {"positive": positive, "latent": ["5", 1], "vae": ["3", 0],
                                                                                "image": [str(20 + i), 0], "frame_idx": 0 if role == "first" else -1}}
                positive = [str(60 + i), 0]
    else:
        for i, (_name, role) in enumerate(images):
            cond[{"first": "first_frame", "last": "last_frame"}[role]] = [str(20 + i), 0]
        n["5"] = {"class_type": "MiniMaxH3ImageToVideo", "inputs": cond}
    mdl = ["1", 0]
    for i, (name, st) in enumerate(lora_list):
        n[str(40 + i)] = {"class_type": "LoraLoaderModelOnly", "inputs": {"model": mdl, "lora_name": name, "strength_model": st}}
        mdl = [str(40 + i), 0]
    # shift：(画面, 声音)。给了就加 MiniMaxH3SigmaShift；不给时 H3 用模型自带的 12 / 3，FastH3 用模板的 10 / 3
    sv, sa = shift or m.get("shift") or (12.0, 3.0)
    if shift or m.get("fast"):
        n["31"] = {"class_type": "MiniMaxH3SigmaShift", "inputs": {"model": mdl, "shift_video": float(sv), "shift_audio": float(sa)}}
        mdl = ["31", 0]
    use_steps = steps or m["steps"]
    if m.get("fast"):                     # FastH3：模板里的注意力后端 + 视频稀疏注意力（VSA）
        n["32"] = {"class_type": "ModelAttentionBackend", "inputs": {"model": mdl, "attention": "comfy kitchen attention"}}
        n["33"] = {"class_type": "BlockSparseAttention", "inputs": {"model": ["32", 0], "selection": "vsa", "selection.keep_percent": 10.0,
                                                                    "start_percent": 0.2, "end_percent": 1.0, "dense_blocks": "", "min_tokens": 12288,
                                                                    "extra_tokens": 256, "sink_conditioning": "exact_kv_and_rows", "verbose": False}}
        mdl = ["33", 0]
    else:                                 # H3（2026-12-09 消融实测）：仅开稠密 INT8 注意力（采样快 1.68× 且局部细节/抖动与原版一致）；Sol-Attn/EasyCache/Sol-VAE 均会降细节或引入表面抖动，不启用
        n["32"] = {"class_type": "ModelAttentionBackend", "inputs": {"model": mdl, "attention": "comfy kitchen attention"}}
        mdl = ["32", 0]
    n.update({
        "8": {"class_type": "BasicScheduler", "inputs": {"model": mdl, "scheduler": "simple", "steps": use_steps, "denoise": 1.0}},
        "9": {"class_type": "BasicGuider", "inputs": {"model": mdl, "conditioning": positive}},
        "10": {"class_type": "SamplerCustomAdvanced", "inputs": {"noise": ["6", 0], "guider": ["9", 0], "sampler": ["7", 0], "sigmas": ["8", 0],
                                                                 "latent_image": ["5", 1]}},
        "11": {"class_type": "VAEDecode", "inputs": {"samples": ["10", 0], "vae": ["3", 0]}},
        "12": {"class_type": "VAEDecodeAudio", "inputs": {"samples": ["10", 0], "vae": ["4", 0]}},
        "13": {"class_type": "CreateVideo", "inputs": {"images": ["11", 0], "audio": ["12", 0], "fps": 24.0}},
        "14": {"class_type": "SaveVideo", "inputs": {"video": ["13", 0], "filename_prefix": prefix, "format": "auto", "codec": "auto"}},
    })
    return n


# ---------------------------------------------------------------- 和 ComfyUI 通信
def _touch():
    llm.LAST_USED[ROLES.get("image", "comfyui_auto")] = time.time()


async def start_comfy():
    _touch()
    await llm.get("/comfyui/", timeout=300)          # 调度器收到请求才启动 ComfyUI


async def upload(data, name):
    _touch()
    r = await llm.post("/comfyui/api/upload/image", files={"image": (name, data, "image/png")}, data={"overwrite": "true"})
    if r.status_code != 200:
        raise RuntimeError(f"图片传给 ComfyUI 失败：{r.text[:200]}")
    return r.json()["name"]


async def _comfy_still_up():
    """轮询 ComfyUI 历史或队列前先查调度器：已被其他显卡模型换下时绝不再打 /comfyui/，免得把游戏或对话模型挤下显卡。"""
    up = await llm.is_running(ROLES.get("image", "comfyui_auto"), fresh=True)
    if up is False:
        raise RuntimeError("ComfyUI 已被其他显卡模型换下或已停止，本次生成已中止（未重新拉起 ComfyUI 以免打断当前模型）")


async def run_wf(wf, stop=None, limit=600):
    """提交工作流，等它跑完，返回生成的图片（或视频）字节列表。limit 是最多等几秒。"""
    await start_comfy()
    if stop and stop():
        return []
    r = await llm.post("/comfyui/api/prompt", json={"prompt": wf, "client_id": uuid.uuid4().hex})
    if r.status_code != 200:
        raise RuntimeError(f"ComfyUI 拒绝了这个任务：{r.text[:300]}")
    pid = r.json()["prompt_id"]
    cancel_sent = False
    for _ in range(limit * 2):
        await _comfy_still_up()
        h = (await llm.get(f"/comfyui/api/history/{pid}")).json()
        if pid in h and h[pid].get("status", {}).get("completed") is not None:
            break
        if stop and stop() and not cancel_sent:
            # interrupt 是全局操作，不能用来停止某个 Job。只删除自己的排队项；
            # 已在执行的单张等完成后丢弃，活动表在此期间仍显示忙。
            await _comfy_still_up()
            r = await llm.post("/comfyui/api/queue", json={"delete": [pid]})
            r.raise_for_status()
            cancel_sent = True
        if cancel_sent:
            await _comfy_still_up()
            queue = await llm.get("/comfyui/api/queue")
            queue.raise_for_status()
            active = queue.json()
            if not any(len(item) > 1 and item[1] == pid for key in ("queue_running", "queue_pending") for item in active.get(key, [])):
                return []
        await asyncio.sleep(0.5)
    else:
        raise RuntimeError(f"生成超时（{limit // 60} 分钟）")
    st = h[pid].get("status", {})
    if stop and stop():
        return []
    if st.get("status_str") == "error":
        msg = next((m[1].get("exception_message", "") for m in st.get("messages", []) if m[0] == "execution_error"), "")
        raise RuntimeError("ComfyUI 出错：" + (msg or "未知错误")[:300])
    out = []
    for o in h[pid]["outputs"].values():
        for img in o.get("images", []) + o.get("videos", []):
            await _comfy_still_up()
            data = (await llm.get("/comfyui/api/view", params={"filename": img["filename"], "subfolder": img["subfolder"], "type": "output"})).content
            out.append(data)
    _touch()
    return out


BAD_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def out_dir(folder=None, base=OUT_DIR):
    """生成结果存到哪：沙箱\\图片 下的子文件夹（相对路径，可以多层，不存在就建），不填就是 沙箱\\图片。视频的 base 是 沙箱\\视频。"""
    parts = [x.strip() for x in re.split(r"[\\/]+", (folder or "").strip()) if x.strip()]
    for x in parts:
        if x in (".", "..") or x.startswith(".") or BAD_NAME.search(x):
            raise ValueError(f"文件夹名不能用：{x}")
    d = os.path.join(base, *parts)
    os.makedirs(d, exist_ok=True)
    return d


def folders(base=OUT_DIR):
    """沙箱\\图片 下的所有子文件夹（相对路径），给网页的“存到”下拉用。"""
    out = []
    for cur, dirs, _ in os.walk(base):
        dirs[:] = sorted(x for x in dirs if not x.startswith("."))
        out += [os.path.relpath(os.path.join(cur, x), base) for x in dirs]
    return out


def relocate(src, dst):
    """文件或文件夹从 src 移到 dst 后，把历史记录里的路径跟着改掉（图库靠它显示）。"""
    try:
        lines = open(HISTORY_PATH, encoding="utf-8").read().splitlines()
    except OSError:
        return 0
    s, n, out = os.path.normcase(src), 0, []
    for line in lines:
        try:
            r = json.loads(line)
        except ValueError:
            out.append(line)
            continue
        p = r.get("path", "")
        if os.path.normcase(p) == s or os.path.normcase(p).startswith(s.rstrip(os.sep) + os.sep):
            r["path"] = dst + p[len(src):]
            r["show"] = display(r["path"])
            n += 1
        out.append(json.dumps(r, ensure_ascii=False))
    if n:
        tmp = HISTORY_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("\n".join(out) + "\n")
        os.replace(tmp, HISTORY_PATH)
    return n


def save_image(data, tag="", folder=None, base=OUT_DIR, ext=".png"):
    d = out_dir(folder, base)
    name = dt.datetime.now().strftime("%Y%m%d-%H%M%S") + (f"-{tag}" if tag else "")
    p = os.path.join(d, name + ext)
    k = 2
    while os.path.exists(p):
        p = os.path.join(d, f"{name}-{k}{ext}")
        k += 1
    with open(p, "wb") as f:
        f.write(data)
    return p


def log_history(rec):
    with open(HISTORY_PATH, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def history(n=300):
    try:
        lines = open(HISTORY_PATH, encoding="utf-8").read().splitlines()[-n * 2:]
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            rec = json.loads(line)
            if isinstance(rec, dict):
                out.append(rec)
        except ValueError:
            continue
    return [r for r in out if os.path.exists(r.get("path", ""))][-n:][::-1]


# ---------------------------------------------------------------- 对外：生成、改图、放大
async def generate(prompt, model=None, size="portrait", count=1, seed=None, preset_id=None, emit=None, stop=None, folder=None,
                   lora=None, steps=None, cfg=None, enhance=True, hires=False, style_data=None, style_weight=0.85, style_mode="precise"):
    """返回 [(路径, 种子)]。prompt 有中文时先让 9B 转成标签。lora：[{name, strength}]；steps、cfg 空着就按模型默认。
    H3 Image：enhance 为真时先用官方扩写模板让 9B 扩写成详细的英文描述（失败就用原文）。"""
    preset = next((p for p in load_presets() if p["id"] == preset_id), None) if preset_id else None
    model = model or (preset or {}).get("model") or "noobai"
    out_dir(folder)          # 文件夹名不对的话，开始前就报错
    if model not in MODELS:
        refresh_user_models()          # 刚放进去的底模
    if model not in MODELS:
        raise ValueError(f"没有这个模型：{model}")
    ll = pick_loras(lora, MODELS[model]["kind"])
    steps, cfg = _num(steps, 1, 100), _num(cfg, 0.0, 30.0, float)
    raw = prompt.strip()
    if not raw:
        raise ValueError("提示词是空的")
    tags = raw
    kind = MODELS[model]["kind"]
    sw = max(0.1, min(float(style_weight if style_weight is not None else 0.85), 1.5))
    sm = "standard" if style_mode == "standard" else "precise"
    if style_data:
        if kind not in ("sdxl", "h3img"):
            raise ValueError("当前模型暂不支持风格参考图，请切到 NoobAI-XL 或 H3 Image")
        if kind == "sdxl" and not style_ref_available():
            raise ValueError("缺少风格参考所需权重（CLIP-ViT-H 或 NoobAI IP-Adapter）")
    if kind == "h3img":
        if enhance:
            enhancer = await _fast_or_hot_gpu(own=1)
            if emit:
                emit({"type": "status", "text": f"正在扩写提示词（{writer_name(enhancer)}）"})
            tags = await h3_enhance(raw, enhancer)
            if tags != raw:
                if emit:
                    emit({"type": "tags", "text": tags, "label": "expand"})
    elif has_chinese(raw) and kind != "qwen":     # Qwen-Image 直接读中文，不转标签
        tagger = await _fast_or_hot_gpu(own=1)
        if emit:
            emit({"type": "status", "text": f"正在把描述转成标签（{writer_name(tagger)}）"})
        tags = await to_tags(raw, kind, tagger)
        if emit:
            emit({"type": "tags", "text": tags})
    pos, neg = compose(tags, model, preset)
    if kind == "h3img":       # 按 2048×2048 的面积调的：预设尺寸按边长放大一倍（约 400 万像素），自定义按 32 取整、最大 4096
        w, h = (lambda wh: (wh[0] * 2, wh[1] * 2))(SIZES[size]) if size in SIZES else parse_size(size, SIZES, "portrait", 1024, 4096, 32)
    else:
        w, h = parse_size(size, SIZES, "portrait", 512, 2048, 64)
    use_hires = bool(hires) and kind != "h3img"
    out_w, out_h = _hires_size(w, h) if use_hires else (w, h)
    base = seed if isinstance(seed, int) and seed >= 0 else random.randint(1, 2**31 - 1)
    sref_note = (f" · 风格参考 {sw:g}" if kind == "sdxl" else " · 风格参考") if style_data else ""
    if emit:
        emit({"type": "start", "n": count, "model": MODELS[model]["name"] + lora_note(ll) + sref_note + (" · 高清精绘" if use_hires else ""),
              "positive": pos, "negative": neg, "size": f"{out_w}×{out_h}"})
    # 扩写/转标签后再传参考图给 ComfyUI，避免提前拉起 ComfyUI 挤掉热显卡对话模型
    style_name = await upload(style_data, f"hub_style_{uuid.uuid4().hex[:8]}.png") if style_data else None
    out = []
    for i in range(count):
        if stop and stop():
            break
        t0 = time.time()
        s = base + i
        imgs = await run_wf(wf_t2i(model, pos, neg, w, h, s, "hub/t2i", ll, steps, cfg, hires=use_hires,
                                   style_img=style_name, style_weight=sw, style_mode=sm), stop)
        if not imgs:
            break
        p = save_image(imgs[0], str(s), folder)
        rec = {"path": p, "show": display(p), "kind": "t2i", "model": model, "prompt": raw, "tags": tags, "positive": pos, "negative": neg,
               "seed": s, "size": f"{out_w}×{out_h}", "sizekey": size, "preset": preset["name"] if preset else "", "secs": round(time.time() - t0, 1), "time": time.time(),
               **({"hires": True} if use_hires else {}),
               **({"style_ref": True, "style_weight": round(sw, 2), "style_mode": sm} if style_data else {}),
               **lora_rec(ll, steps, cfg)}
        log_history(rec)
        out.append((p, s))
        if emit:
            emit({"type": "image", "i": i, **rec})
    return out


async def edit(data, instruction, seed=None, emit=None, stop=None, folder=None):
    out_dir(folder)
    t0 = time.time()
    name = await upload(data, f"hub_edit_{uuid.uuid4().hex[:8]}.png")
    s = seed if isinstance(seed, int) and seed >= 0 else random.randint(1, 2**31 - 1)
    if emit:
        emit({"type": "start", "n": 1, "model": "Qwen-Image 2.1 Turbo"})
    imgs = await run_wf(wf_edit(name, instruction, s, "hub/edit"), stop)
    if not imgs and stop and stop():
        return None
    if not imgs:
        raise RuntimeError("改图任务没有返回图片")
    p = save_image(imgs[0], "改图", folder)
    rec = {"path": p, "show": display(p), "kind": "edit", "model": "qwen-image", "prompt": instruction, "seed": s,
           "secs": round(time.time() - t0, 1), "time": time.time()}
    log_history(rec)
    if emit:
        emit({"type": "image", "i": 0, **rec})
    return p


async def upscale(data, scale=2, emit=None, stop=None, folder=None):
    out_dir(folder)
    t0 = time.time()
    name = await upload(data, f"hub_up_{uuid.uuid4().hex[:8]}.png")
    if emit:
        emit({"type": "start", "n": 1, "model": "RealESRGAN 动漫"})
    imgs = await run_wf(wf_upscale(name, scale, "hub/up"), stop)
    if not imgs and stop and stop():
        return None
    if not imgs:
        raise RuntimeError("放大任务没有返回图片")
    p = save_image(imgs[0], f"放大{scale}x", folder)
    rec = {"path": p, "show": display(p), "kind": "upscale", "model": "realesrgan", "prompt": f"放大 {scale} 倍",
           "secs": round(time.time() - t0, 1), "time": time.time()}
    log_history(rec)
    if emit:
        emit({"type": "image", "i": 0, **rec})
    return p


def lora_note(ll):
    """状态行里显示用：“ · LoRA：甲 0.8、乙”。"""
    if not ll:
        return ""
    t = {x["name"]: x["title"] for x in loras()}
    return " · LoRA：" + "、".join(t.get(n, n) + ("" if s == 1 else f" {s:g}") for n, s in ll)


def lora_rec(ll, steps, cfg=None):
    """历史记录里存的 LoRA、步数、CFG（“同参数”要用）。没用的不写。"""
    out = {}
    if ll:
        out["loras"] = [{"name": n, "strength": s} for n, s in ll]
    if steps:
        out["steps"] = steps
    if cfg is not None:
        out["cfg"] = cfg
    return out


async def video(prompt, model=None, size="landscape", secs=5, seed=None, data=None, emit=None, stop=None, folder=None, lora=None, steps=None,
                enhance=True, shift_video=None, shift_audio=None, refs=None, writer=None):
    """H3 生成一段带声音的视频，给了 data（首帧图）就是图生视频。返回路径。
    refs：[(图片字节, 用途)]，用途 "first" / "last" / "ref"，顺序就是描述里的 <图N>；给了 refs 就不看 data。
    提示词：enhance 为真时按官方写法指南扩写成三段式英文（见 h3_video_prompt）；多镜头用 [镜头1]、[镜头2] 分行写。
    lora：[{name, strength}]；steps 空着就按模型默认，选了已知的加速 LoRA 就按它的步数。"""
    model = model or "h3"
    if model in LEGACY_VIDEO:              # 旧的“H3 加速”：H3 + 加速 LoRA
        model, extra = LEGACY_VIDEO[model]
        if not any(isinstance(x, dict) and x.get("name") == extra for x in (lora or [])):
            lora = [{"name": extra, "strength": 1.0}] + list(lora or [])
    if model not in VIDEO_MODELS:
        raise ValueError(f"没有这个视频模型：{model}")
    ll = pick_loras(lora, VIDEO_MODELS[model]["arch"])
    steps = _num(steps, 1, 100)
    known = [KNOWN_LORAS[n] for n, _ in ll if n in KNOWN_LORAS and KNOWN_LORAS[n].get("steps")]
    # shift：给了哪个用哪个，另一个按 已知 LoRA → 模型 的默认补上；都没给就不加节点（用模型自带的）
    sv, sa = _num(shift_video, *SHIFT_RANGE, float), _num(shift_audio, *SHIFT_RANGE, float)
    base_shift = next((k["shift"] for k in known if k.get("shift")), None) or VIDEO_MODELS[model].get("shift") or (12.0, 3.0)
    shift = (sv if sv is not None else base_shift[0], sa if sa is not None else base_shift[1]) if sv is not None or sa is not None else None
    out_dir(folder, VIDEO_DIR)
    raw = prompt.strip()
    if not raw:
        raise ValueError("提示词是空的")
    secs = max(1, min(int(secs or 5), 20))
    w, h = parse_size(size, VIDEO_SIZES, "landscape", 256, 1280, 32)
    s = seed if isinstance(seed, int) and seed >= 0 else random.randint(1, 2**31 - 1)
    m = VIDEO_MODELS[model]
    t0 = time.time()
    refs = list(refs or ([(data, "first")] if data else []))
    roles = [r for _, r in refs]
    if len(refs) > MAX_REFS or roles.count("first") > 1 or roles.count("last") > 1 or any(r not in ROLE_DESC for r in roles):
        raise ValueError(f"参考图最多 {MAX_REFS} 张，首帧、尾帧各最多一张")
    full = "ref" in roles                  # 有参考图：全参考模式，编号照用户的顺序
    if not full:                           # 只有首尾帧：节点里首帧是 Picture 1、尾帧在后面，用户写的编号跟着换
        order = sorted(range(len(refs)), key=lambda i: roles[i] != "first")
        refs, remap = [refs[i] for i in order], {i + 1: k + 1 for k, i in enumerate(order)}
        roles = [r for _, r in refs]
    else:
        remap = {i + 1: i + 1 for i in range(len(refs))}
    text = norm_pics(raw, remap)
    use = steps or min([k["steps"] for k in known] or [m["steps"]])
    # 预计用时：选了加速 LoRA、步数没改，用它的实测；否则按步数比例估
    base = known[0]["secs"] if known and not steps and model == "h3" else m["secs"] * use / m["steps"]
    est = round(base * (secs / 5) ** 1.32 * (w * h) / (832 * 576))      # 10 秒实测约 2.5 倍
    if emit:
        emit({"type": "start", "n": 1, "model": f"{m['name']}{lora_note(ll)} · {use} 步" + (f" · shift {shift[0]:g}/{shift[1]:g}" if shift else ""),
              "size": f"{w}×{h} · {secs} 秒"})
    frames = video_frames(secs)
    shots = parse_shots(text)
    need = script_secs(text, secs)
    if need and emit:      # 脚本按更长的片子排的：明说，不悄悄压缩
        emit({"type": "status", "text": f"注意：脚本里的镜头排到了 {need} 秒的片子，现在片长只有 {secs} 秒，镜头时间按 {secs} 秒重新平均分配"})
    writer = writer_model(writer)
    if enhance and writer == CFG["models"]["fast"]:
        writer = await _fast_or_hot_gpu(own=1)
    if enhance and gpu_clash(writer, own=1):       # 另一个出图任务正用着 ComfyUI：显卡上的模型会把它挤掉，这次改用常驻小模型
        writer = CFG["models"]["fast"]
        if emit:
            emit({"type": "status", "text": "另一个任务正在用显卡，这次扩写改用常驻小模型"})
    if enhance and emit:
        emit({"type": "status", "text": f"正在按官方写法扩写提示词（{writer_name(writer)}）"})
    final = (await h3_ref_prompt(text, frames / 24, roles, enhance, writer) if full
             else await h3_video_prompt(text, frames / 24, tuple(roles), enhance, writer))
    if final != raw:
        if emit:
            emit({"type": "tags", "text": final, "label": "expand"})
    if emit:
        emit({"type": "status", "text": f"生成中，约 {est} 秒" + (f"（{len(shots)} 个镜头）" if len(shots) > 1 else "")})
    # 扩写完成后再传图给 ComfyUI：避免显卡扩写模型先把 ComfyUI 挤下显卡又二次启动
    names = [(await upload(d, f"hub_vid_{uuid.uuid4().hex[:8]}.png"), role) for d, role in refs]
    vids = await run_wf(wf_video(model, final, w, h, frames, s, "hub/video", names, ll, use, shift), stop, limit=3600)
    if not vids and stop and stop():
        return None
    if not vids:
        raise RuntimeError("视频任务没有返回文件")
    p = save_image(vids[0], str(s), folder, VIDEO_DIR, ".mp4")
    rec = {"path": p, "show": display(p), "kind": "video", "model": model, "prompt": raw, "seed": s, "size": f"{w}×{h}",
           **({"positive": final} if final != raw else {}), **({"shots": len(shots)} if len(shots) > 1 else {}),
           **({"shift_video": shift[0], "shift_audio": shift[1]} if shift else {}),
           "sizekey": size, "length": secs, "first_frame": "first" in roles, **({"refs": roles} if roles else {}), "secs": round(time.time() - t0, 1), "time": time.time(),
           **lora_rec(ll, steps)}
    log_history(rec)
    if emit:
        emit({"type": "image", "i": 0, **rec})
    return p


def start_job(body, data=None):
    kind = body.get("kind") or "t2i"

    async def go(job):
        kw = dict(emit=job.emit, stop=lambda: job.stopped, folder=body.get("folder") or None)
        if kind == "edit":
            await edit(data, body.get("instruction") or "", body.get("seed"), **kw)
        elif kind == "upscale":
            await upscale(data, int(body.get("scale") or 2), **kw)
        elif kind == "video":
            await video(body.get("prompt") or "", body.get("model"), body.get("size") or "landscape", int(body.get("secs") or 5),
                        body.get("seed"), None if isinstance(data, list) else data, lora=body.get("loras"), steps=body.get("steps"), enhance=body.get("enhance", True),
                        shift_video=body.get("shift_video"), shift_audio=body.get("shift_audio"),
                        refs=data if isinstance(data, list) else None, writer=body.get("writer"), **kw)
        else:
            sref = body.get("style_ref") if isinstance(body.get("style_ref"), dict) else {}
            await generate(body.get("prompt") or "", body.get("model"), body.get("size") or "portrait",
                           max(1, min(int(body.get("count") or 1), 16)), body.get("seed"), body.get("preset"),
                           lora=body.get("loras"), steps=body.get("steps"), cfg=body.get("cfg"), enhance=body.get("enhance", True),
                           hires=bool(body.get("hires")), style_data=data,
                           style_weight=sref.get("weight", body.get("style_weight", 0.85)),
                           style_mode=sref.get("mode", body.get("style_mode", "precise")), **kw)
        job.emit({"type": "done", "secs": round(time.time() - job.t0, 1), "stopped": job.stopped})
    return Job("image").run(go)
