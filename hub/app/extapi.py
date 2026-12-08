"""外部调用 API（2026-11-23 用户要的）：让本机（可选局域网）的其他程序像调用 OpenAI 一样调用这里的对话模型。

    POST /v1/chat/completions    GET /v1/models        Authorization: Bearer <密钥>

- 每个调用方一把密钥（设置页新建，完整密钥只显示一次，这里只存 SHA-256）。每把密钥可以停用、限定模型、放开局域网、设默认参数。
- 调用方能传的参数见 PASS；没传的用这把密钥的默认值。思考档位和对话页一样四档：think_mode，
  或者 OpenAI 的 reasoning_effort（none / minimal = 不思考，low = 短，medium = 自动，high = 长），
  或者 llama.cpp 的 chat_template_kwargs.enable_thinking。
- 思考到了档位上限：断开这次生成，把已经想的内容附在请求末尾，再关掉思考重新请求一次，让模型接着直接答（和对话页同一个做法）。
- 每次调用记进活动表（重启服务会等它结束），每把密钥记调用次数、token 数、最近使用时间；不记内容。
"""
import asyncio
import collections
import hashlib
import hmac
import json
import os
import re
import secrets
import time
import uuid

from . import activity, image, llm, llmlog, ocr
from .config import CFG, DATA_DIR, M, load_settings

PATH = os.path.join(DATA_DIR, "api_clients.json")
PASS = ("temperature", "top_p", "top_k", "min_p", "max_tokens", "presence_penalty", "frequency_penalty", "repeat_penalty",
        "stop", "seed", "response_format", "tools", "tool_choice", "logit_bias", "n_probs")
DEFAULT_KEYS = ("model", "think_mode", "temperature", "top_p", "top_k", "min_p", "max_tokens", "presence_penalty", "repeat_penalty",
                "image_model", "video_model")
LOOP_LINES = 12          # 连续这么多行去掉数字后完全一样（每行至少 6 个字），就当输出陷进了重复循环，提前结束
THINK = {"off": None, "short": 1500, "auto": 0, "long": 16000}         # 0 = 按模型清单的 think_limit（没写就 8000）
EFFORT = {"none": "off", "minimal": "off", "low": "short", "medium": "auto", "high": "long"}
MAX_TOKENS = 32768
_lock = asyncio.Lock()


# ---------------------------------------------------------------- 密钥
# 文件：{"paused": 总开关（true = 所有外部调用暂时关闭）, "clients": [每把密钥]}
CAPS = ("chat", "image", "video")       # 每把密钥能用的功能；旧密钥没写的算全开


class Paused(PermissionError):
    """总开关关着。"""


def _read():
    try:
        with open(PATH, encoding="utf-8") as f:
            d = json.load(f)
            return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _load():
    return _read().get("clients") or []


def _write(d):
    tmp = PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, PATH)


def _save(clients):
    _write({**_read(), "clients": clients})


def paused():
    return bool(_read().get("paused"))


def set_paused(v):
    _write({**_read(), "paused": bool(v)})


def _hash(key):
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def public(c):
    """给网页看的：不含哈希。"""
    return {k: v for k, v in c.items() if k != "hash"}


def listing():
    return [public(c) for c in _load()]


def create(name):
    key = "iris-" + secrets.token_urlsafe(30)
    c = {"id": uuid.uuid4().hex[:10], "name": (" ".join(str(name or "").split())[:40] or "未命名"), "hash": _hash(key),
         "tail": key[-4:], "created": time.time(), "enabled": True, "lan": False, "models": [], "defaults": {},
         "caps": {k: True for k in CAPS},
         "calls": 0, "tokens": 0, "last": None}
    clients = _load()
    clients.append(c)
    _save(clients)
    return public(c), key


def rotate(cid):
    clients = _load()
    c = next((x for x in clients if x["id"] == cid), None)
    if not c:
        raise KeyError(cid)
    key = "iris-" + secrets.token_urlsafe(30)
    c["hash"], c["tail"] = _hash(key), key[-4:]
    _save(clients)
    return public(c), key


def update(cid, patch):
    clients = _load()
    c = next((x for x in clients if x["id"] == cid), None)
    if not c:
        raise KeyError(cid)
    if "name" in patch:
        c["name"] = " ".join(str(patch["name"] or "").split())[:40] or c["name"]
    for k in ("enabled", "lan"):
        if k in patch:
            c[k] = bool(patch[k])
    if "models" in patch:
        ids = {m["id"] for m in CFG["chat_models"]}
        c["models"] = [m for m in (patch["models"] or []) if m in ids]
    if "defaults" in patch:
        c["defaults"] = clean_defaults(patch["defaults"] or {})
    if isinstance(patch.get("caps"), dict):
        c["caps"] = {k: bool(patch["caps"].get(k, caps(c)[k])) for k in CAPS}
    _save(clients)
    return public(c)


def caps(c):
    return {k: bool((c.get("caps") or {}).get(k, True)) for k in CAPS}


def delete(cid):
    clients = _load()
    if not any(x["id"] == cid for x in clients):
        raise KeyError(cid)
    _save([x for x in clients if x["id"] != cid])


def clean_defaults(d):
    """默认参数：只留认得的、范围合理的；空的去掉（= 用模型自己的默认）。"""
    rng = {"temperature": (0, 2), "top_p": (0, 1), "top_k": (0, 200), "min_p": (0, 1), "max_tokens": (1, MAX_TOKENS),
           "presence_penalty": (-2, 2), "repeat_penalty": (0.5, 2)}
    out = {}
    for k in DEFAULT_KEYS:
        v = d.get(k)
        if v in (None, ""):
            continue
        if k == "model":
            if v in {m["id"] for m in CFG["chat_models"]}:
                out[k] = v
        elif k == "image_model":
            if v in image.MODELS:
                out[k] = v
        elif k == "video_model":
            if v in image.VIDEO_MODELS:
                out[k] = v
        elif k == "think_mode":
            if v in THINK:
                out[k] = v
        else:
            try:
                v = float(v)
            except (TypeError, ValueError):
                continue
            lo, hi = rng[k]
            v = max(lo, min(hi, v))
            out[k] = int(v) if k in ("top_k", "max_tokens") else round(v, 3)
    return out


def check(auth_header, local, need=None):
    """认密钥：返回调用方记录；不对抛 PermissionError（带给调用方看的原因），总开关关着抛 Paused。
    need：要用的功能（chat / image / video），这把密钥没开就拒绝。"""
    key = (auth_header or "").removeprefix("Bearer ").strip()
    if not key:
        raise PermissionError("缺少密钥：请求头要带 Authorization: Bearer <密钥>（在设置 → 外部调用 API 里新建）")
    d = _read()
    if d.get("paused"):
        raise Paused("外部调用已暂时关闭（设置 → 外部调用 API 的总开关）")
    h = _hash(key)
    c = next((x for x in d.get("clients") or [] if hmac.compare_digest(x["hash"], h)), None)
    if not c:
        raise PermissionError("密钥不对")
    if not c.get("enabled", True):
        raise PermissionError("这把密钥已停用")
    if not local and not c.get("lan"):
        raise PermissionError("这把密钥只允许本机调用（可在设置里打开“允许局域网”）")
    if need and not caps(c).get(need):
        raise PermissionError({"chat": "这把密钥没开对话", "image": "这把密钥没开图片", "video": "这把密钥没开视频"}[need])
    return c


async def _count(cid, tokens):
    async with _lock:
        clients = _load()
        for c in clients:
            if c["id"] == cid:
                c["calls"] = c.get("calls", 0) + 1
                c["tokens"] = c.get("tokens", 0) + int(tokens or 0)
                c["last"] = time.time()
        _save(clients)


# ---------------------------------------------------------------- 模型和参数
def models_for(c):
    allowed = set(c.get("models") or [])
    return [m for m in CFG["chat_models"] if not allowed or m["id"] in allowed]


def resolve_model(c, name):
    ms = models_for(c)
    ids = [m["id"] for m in ms]
    if name in ids:
        return name
    if name in (None, "", "default", "auto"):
        for cand in ((c.get("defaults") or {}).get("model"), load_settings().get("default_model")):
            if cand in ids:
                return cand
        if ids:
            return ids[0]
    raise LookupError(f"没有这个模型或这把密钥不能用它：{name}。可用：{', '.join(ids) or '无'}")


def build(c, body):
    """合成发给调度器的请求体，返回 (模型, 请求体, 思考上限或 None)。"""
    model = resolve_model(c, body.get("model"))
    d = c.get("defaults") or {}
    req = {k: d[k] for k in DEFAULT_KEYS if k in d and k not in ("model", "think_mode", "image_model", "video_model")}
    req.update({k: body[k] for k in PASS if k in body and body[k] is not None})
    if "max_completion_tokens" in body and "max_tokens" not in body:      # OpenAI 新写法
        req["max_tokens"] = body["max_completion_tokens"]
    req["max_tokens"] = max(1, min(int(req.get("max_tokens") or 8192), MAX_TOKENS))
    mode = body.get("think_mode")
    if mode not in THINK and body.get("reasoning_effort") in EFFORT:
        mode = EFFORT[body["reasoning_effort"]]
    ctk = body.get("chat_template_kwargs") if isinstance(body.get("chat_template_kwargs"), dict) else {}
    if mode not in THINK and "enable_thinking" in ctk:
        mode = "auto" if ctk["enable_thinking"] else "off"
    msgs = body.get("messages") or []
    if mode not in THINK and msgs and isinstance(msgs[-1], dict) and msgs[-1].get("role") == "assistant":
        # 最后一条是助手预填（如 {"narrative": "），模型要直接接着写，思考插不进去；调用方没明说就不思考，
        # 也不再把思考额度加到 max_tokens 上（2026-12-06 幻想乡沙盒：预填 + 默认开思考，max_tokens 变成 16192）
        mode = "off"
    if mode not in THINK:
        mode = d.get("think_mode") or "auto"
    limit = THINK[mode]
    if limit == 0:
        limit = int((M.get(model) or {}).get("think_limit") or 8000)
    req.update(model=model, messages=body.get("messages") or [], chat_template_kwargs={**ctk, "enable_thinking": limit is not None})
    if limit is not None:
        # 调用方的 max_tokens 一般指“回答”多长（酒馆默认 300），llama.cpp 却把思考也算进去：想完 300 token 正文就没了（11-23 接酒馆实测）。
        # 思考另有字数上限（到了就截断接着答），这里把思考的额度加上去，调用方给的数只管正文
        req["max_tokens"] = min(req["max_tokens"] + limit, MAX_TOKENS + limit)
    if (M.get(model) or {}).get("random_seed") and "seed" not in req:
        temp = req.get("temperature")
        if temp is None or float(temp) > 0:
            req["seed"] = secrets.randbelow(2**31 - 1) + 1
    return model, req, limit, mode


def _carry(req, reasoning):
    """思考到了上限：关掉思考，把已经想的附在末尾再请求一次。"""
    r = dict(req)
    r["messages"] = list(req["messages"]) + [{"role": "user", "content":
                    "<系统提醒>你刚才的思考到了字数上限，下面是你已经想到的内容。不要从头再想，基于它直接给出回答。\n<已有思考>\n"
                    + reasoning[-6000:] + "\n</已有思考></系统提醒>"}]
    r["chat_template_kwargs"] = {**req.get("chat_template_kwargs", {}), "enable_thinking": False}
    return r


async def _lines(req, src="API"):
    """向调度器发流式请求，逐行产出 SSE 的 data 内容（字符串）；出错抛 RuntimeError（带调度器返回的原因）。
    同时记进模型调用日志（app/llmlog.py），来源写“API · 密钥名”。"""
    rec = llmlog.start(src, req.get("model"), req.get("messages"), req.get("tools"), req)
    content, reasoning, calls, finish, usage, timings = [], [], {}, None, {}, {}
    line_buf, recent = "", collections.deque(maxlen=LOOP_LINES)
    try:
        async with llm._client.stream("POST", "/v1/chat/completions", json={**req, "stream": True,
                                                                             "stream_options": {"include_usage": True}}) as r:
            if r.status_code != 200:
                text = (await r.aread()).decode("utf-8", "replace")[:500]
                raise RuntimeError(f"模型返回 {r.status_code}：{text}")
            async for line in r.aiter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":            # 调用方读到 [DONE] 就会关掉这个生成器：先按“完成”记下，免得被当成中断
                    llmlog.finish(rec, "".join(content), "".join(reasoning), [calls[k] for k in sorted(calls)], finish, usage, timings)
                    rec = None
                elif rec is not None:
                    try:
                        d = json.loads(data)
                        usage, timings = d.get("usage") or usage, d.get("timings") or timings
                        ch = d["choices"][0] if d.get("choices") else {}
                        delta = ch.get("delta") or {}
                        content.append(delta.get("content") or "")
                        reasoning.append(delta.get("reasoning_content") or "")
                        llmlog.delta(rec, "content", delta.get("content"))       # 日志页实时显示
                        llmlog.delta(rec, "think", delta.get("reasoning_content"))
                        for tc in delta.get("tool_calls") or []:
                            slot = calls.setdefault(tc.get("index", 0), {"type": "function", "function": {"name": "", "arguments": ""}})
                            fn = tc.get("function") or {}
                            slot["function"]["name"] += fn.get("name") or ""
                            slot["function"]["arguments"] += fn.get("arguments") or ""
                        finish = ch.get("finish_reason") or finish
                        line_buf += delta.get("content") or ""
                        if "\n" in line_buf:
                            *done_lines, line_buf = line_buf.split("\n")
                            for ln in done_lines:
                                norm = re.sub(r"\d+", "#", ln.strip())
                                if len(norm) >= 6:
                                    recent.append(norm)
                    except (ValueError, KeyError, IndexError, TypeError):
                        pass
                yield data
                if rec is not None and len(recent) == LOOP_LINES and len(set(recent)) == 1:
                    # 输出陷进重复循环（12-07 幻想乡沙盒：Gemma 一行一行写 "abstain_…_alt_46": true、_47、_48… 直到写满上限，
                    # 白等一两分钟）。补一个“因长度结束”的收尾块和 [DONE]，断开上游让模型停下；内容交给调用方自己处理
                    llmlog.finish(rec, "".join(content), "".join(reasoning), [calls[k] for k in sorted(calls)], "length", usage, timings,
                                  error=f"输出陷进重复循环（连续 {LOOP_LINES} 行只差数字），已提前结束")
                    rec = None
                    yield json.dumps({"choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]})
                    yield "[DONE]"
                    return
    except BaseException as e:
        cut = isinstance(e, (GeneratorExit, asyncio.CancelledError))
        llmlog.finish(rec, "".join(content), "".join(reasoning), [calls[k] for k in sorted(calls)], finish, usage, timings,
                      error=None if cut else e, status="中断" if cut else None)
        raise
    llmlog.finish(rec, "".join(content), "".join(reasoning), [calls[k] for k in sorted(calls)], finish, usage, timings)


async def stream(c, req, limit):
    """流式：把调度器的 SSE 原样转给调用方；思考到上限时断开，换成不思考的第二次请求接着转。最后发 [DONE]。"""
    model = req["model"]
    tokens = 0
    with activity.work("外部调用", c["name"]):
        llm.LAST_USED[model] = time.time()
        try:
            async for chunk in _stream_body(req, limit, "API · " + c["name"]):
                if isinstance(chunk, int):
                    tokens += chunk
                else:
                    yield chunk
        except (RuntimeError, OSError) as e:         # 已经开始回传了，只能在流里发一条错误（OpenAI 的写法）
            yield "data: " + json.dumps({"error": {"message": str(e)[:500], "type": "server_error"}}, ensure_ascii=False) + "\n\n"
        llm.LAST_USED[model] = time.time()
        yield "data: [DONE]\n\n"
    await _count(c["id"], tokens)


async def _stream_body(req, limit, src="API"):
    """stream 的主体：产出要转发的 SSE 文本；token 数以 int 产出。"""
    for attempt in (0, 1):
        reasoning, cut = [], False
        it = _lines(req, src)
        async for data in it:
            if data == "[DONE]":
                break
            try:
                d = json.loads(data)
            except ValueError:
                continue
            if d.get("usage"):
                yield int(d["usage"].get("total_tokens") or 0)
            delta = (d["choices"][0].get("delta") or {}) if d.get("choices") else {}
            if delta.get("reasoning_content"):
                reasoning.append(delta["reasoning_content"])
                if attempt == 0 and limit and sum(map(len, reasoning)) > limit:
                    cut = True
                    break
            if attempt == 1 and delta.get("role") and not delta.get("content") and not delta.get("reasoning_content"):
                continue                     # 第二次请求开头那条只有 role 的块不再发
            yield f"data: {data}\n\n"
        await it.aclose()                    # 中途 break（思考到上限）时马上断开上游，模型那边随之停止
        if not cut:
            break
        req = _carry(req, "".join(reasoning))


async def complete(c, req, limit):
    """非流式：内部照样流式（好在思考到上限时截断），拼成 OpenAI 的整块回答。"""
    model = req["model"]
    with activity.work("外部调用", c["name"]):
        llm.LAST_USED[model] = time.time()
        for attempt in (0, 1):
            content, reasoning, calls, finish, usage, cut = [], [], {}, None, {}, False
            it = _lines(req, "API · " + c["name"])
            async for data in it:
                if data == "[DONE]":
                    break
                try:
                    d = json.loads(data)
                except ValueError:
                    continue
                if d.get("error"):
                    err = d["error"]
                    raise RuntimeError(str(err.get("message", err) if isinstance(err, dict) else err)[:500])
                if d.get("usage"):
                    usage = d["usage"]
                if not d.get("choices"):
                    continue
                ch = d["choices"][0]
                delta = ch.get("delta") or {}
                if delta.get("reasoning_content"):
                    reasoning.append(delta["reasoning_content"])
                    if attempt == 0 and limit and sum(map(len, reasoning)) > limit:
                        cut = True
                        break
                if delta.get("content"):
                    content.append(delta["content"])
                for tc in delta.get("tool_calls") or []:
                    slot = calls.setdefault(tc.get("index", 0), {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                    slot["id"] = tc.get("id") or slot["id"]
                    fn = tc.get("function") or {}
                    slot["function"]["name"] += fn.get("name") or ""
                    slot["function"]["arguments"] += fn.get("arguments") or ""
                if ch.get("finish_reason"):
                    finish = ch["finish_reason"]
            await it.aclose()             # 中途 break（思考到上限）时马上断开上游，模型那边随之停止
            if not cut:
                break
            first_reasoning = "".join(reasoning)
            req = _carry(req, first_reasoning)
        llm.LAST_USED[model] = time.time()
    msg = {"role": "assistant", "content": "".join(content)}
    think = "".join(reasoning) if not cut else ""
    if attempt == 1:
        think = first_reasoning
    if think:
        msg["reasoning_content"] = think
    if calls:
        msg["tool_calls"] = [calls[k] for k in sorted(calls)]
        for i, tc in enumerate(msg["tool_calls"]):
            tc["id"] = tc["id"] or f"call_{int(time.time() * 1000)}_{i}"
    await _count(c["id"], usage.get("total_tokens"))
    return {"id": "chatcmpl-" + uuid.uuid4().hex[:24], "object": "chat.completion", "created": int(time.time()), "model": model,
            "choices": [{"index": 0, "message": msg, "finish_reason": finish or "stop"}], "usage": usage}


# ---------------------------------------------------------------- 图片、视频（2026-11-23）
# 照 OpenAI 的格式：
#   POST /v1/images/generations   {prompt, model?, n?, size?, response_format?: b64_json | url, seed?, steps?, cfg?, loras?, enhance?}
#   POST /v1/images/edits         表单：image（文件）、prompt；或 JSON：{image: data URL / base64, prompt}（Qwen-Image 改图）
#   POST /v1/videos               {prompt, model?, seconds?, size?, seed?, steps?, enhance?, loras?, input_reference?, images?: [{image, role}]}
#                                 → 视频任务；GET /v1/videos/{id} 查进度，GET /v1/videos/{id}/content 取 mp4
# 任务和网页上的一样走 image.start_job（ComfyUI 排队、记进活动表），文件存到 沙箱\图片（视频）\外部调用。
# model 不认识（比如客户端写死的 gpt-image-1、sora-2）就用这把密钥的默认、再没有就用第一个能用的，不报错。
OUT_FOLDER = "外部调用"
OUTPUTS = {}          # 取文件的令牌 → (路径, 过期时间)；response_format=url 时给出 /v1/outputs/<令牌>，不用密钥也能取，24 小时有效
VIDEOS = {}           # 视频任务 id → {job, client, model, prompt, seconds, size, created}
OUTPUT_TTL = 24 * 3600


def _avail_images():
    image.refresh_user_models()
    ok = image.available()
    return [k for k in image.MODELS if ok.get(k)]


def _avail_videos():
    ok = image.video_available()
    return [k for k in image.VIDEO_MODELS if ok.get(k)]


def pick_media_model(c, name, kind):
    """kind：image / video。按 请求里写的 → 这把密钥的默认 → 内置首选 → 第一个能用的。"""
    ids = _avail_images() if kind == "image" else _avail_videos()
    if not ids:
        raise LookupError("没有可用的" + ("图片" if kind == "image" else "视频") + "模型（模型文件还没下载？）")
    pref = (c.get("defaults") or {}).get(kind + "_model")
    for cand in (name, pref, "h3img" if kind == "image" else "h3"):
        if cand in ids:
            return cand
    return ids[0]


def media_models():
    """给 /v1/models?type=image|video 和设置页用。"""
    return ([{"id": k, "name": image.MODELS[k]["name"], "type": "image"} for k in _avail_images()],
            [{"id": k, "name": image.VIDEO_MODELS[k]["name"], "type": "video"} for k in _avail_videos()])


def _size(v):
    """OpenAI 的 size：1024x1024、1536x1024、auto。认得的原样给（image 里会按模型取整、限范围），auto / 空用模型默认。"""
    v = str(v or "").lower().replace("*", "x").strip()
    if v in ("", "auto"):
        return None
    parts = v.split("x")
    if len(parts) == 2 and all(p.isdigit() for p in parts):
        return parts[0] + "x" + parts[1]
    return v if v in ("portrait", "landscape", "square", "tall", "wide") else None


def _bytes(v):
    """data URL、纯 base64 或 bytes → 图片字节（已按识字的规矩检查、缩小）。"""
    if isinstance(v, (bytes, bytearray)):
        data = bytes(v)
    else:
        s = str(v or "")
        if s.startswith("data:"):
            data = ocr.from_data_url(s)
        else:
            import base64
            data = base64.b64decode(s, validate=False)
    return ocr.prepare(data)


def _token(path):
    now = time.time()
    for k in [k for k, (_, exp) in OUTPUTS.items() if exp < now]:
        OUTPUTS.pop(k, None)
    t = secrets.token_urlsafe(18) + os.path.splitext(path)[1]
    OUTPUTS[t] = (path, now + OUTPUT_TTL)
    return t


def output_path(token):
    p, exp = OUTPUTS.get(token, (None, 0))
    return p if p and exp > time.time() and os.path.exists(p) else None


async def _job(c, body, data, label):
    """提交一个和网页一样的图像任务，等它跑完。返回 (图片 / 视频事件列表, 错误, 扩写后的提示词)。"""
    rec = _media_rec(c, body, label)
    with activity.work("外部调用", c["name"] + " · " + label):
        job = image.start_job({**body, "folder": OUT_FOLDER}, data)
        await job.task
    outs = [e for e in job.events if e.get("type") == "image"]
    err = next((e.get("message") for e in job.events if e.get("type") == "error"), None)
    revised = next((e.get("text") for e in job.events if e.get("type") == "tags"), None)
    _media_done(rec, job)
    return outs, err, revised


def _media_rec(c, body, label):
    """图片、视频请求也记进模型调用日志：输入是提示词和参数，输出是生成的文件。"""
    params = {k: v for k, v in body.items() if k not in ("prompt", "text", "folder") and v is not None}
    return llmlog.start("API · " + c["name"], f"{body.get('model') or label}（{label}）",
                        [{"role": "user", "content": body.get("prompt") or body.get("text") or ""}], None, params)


def _media_done(rec, job):
    outs = [e.get("path", "") for e in job.events if e.get("type") == "image"]
    err = next((e.get("message") for e in job.events if e.get("type") == "error"), None)
    revised = next((e.get("text") for e in job.events if e.get("type") == "tags"), None)
    llmlog.finish(rec, "\n".join(outs), ("扩写后的提示词：\n" + revised) if revised else "", error=err)


def _image_result(outs, revised, fmt, base_url):
    import base64
    data = []
    for e in outs:
        item = {"url": f"{base_url}/v1/outputs/{_token(e['path'])}"} if fmt == "url" else \
            {"b64_json": base64.b64encode(open(e["path"], "rb").read()).decode()}
        if revised:
            item["revised_prompt"] = revised
        data.append(item)
    return {"created": int(time.time()), "data": data, "output_format": "png"}


def _loras(body, arch):
    ls = body.get("loras")
    if not ls:
        return None
    image.pick_loras(ls, arch)               # 文件不在、类型不对：ValueError，提交前就报
    return ls


async def images_generate(c, body, base_url):
    prompt = str(body.get("prompt") or "").strip()
    if not prompt:
        raise ValueError("prompt 是空的")
    model = pick_media_model(c, body.get("model"), "image")
    n = max(1, min(int(body.get("n") or 1), 8))
    job = {"kind": "t2i", "prompt": prompt, "model": model, "size": _size(body.get("size")) or "portrait", "count": n,
           "seed": body.get("seed"), "steps": body.get("steps"), "cfg": body.get("cfg"), "enhance": body.get("enhance", True),
           "loras": _loras(body, image.MODELS[model]["kind"]), "preset": body.get("preset")}
    outs, err, revised = await _job(c, job, None, "图片")
    if not outs:
        raise RuntimeError(err or "没有生成出图片")
    await _count(c["id"], 0)
    return {**_image_result(outs, revised, body.get("response_format"), base_url), "model": model}


async def images_edit(c, img, prompt, body, base_url):
    if not str(prompt or "").strip():
        raise ValueError("prompt 是空的：写一句要怎么改")
    if not img:
        raise ValueError("缺少要改的图片（image）")
    data = _bytes(img)
    outs, err, _ = await _job(c, {"kind": "edit", "instruction": str(prompt).strip(), "seed": body.get("seed")}, data, "改图")
    if not outs:
        raise RuntimeError(err or "没有改出图片")
    await _count(c["id"], 0)
    return {**_image_result(outs, None, body.get("response_format"), base_url), "model": "qwen-image-edit"}


def video_create(c, body, files=()):
    """提交视频任务，马上返回任务对象（和 OpenAI 的 video 对象同样的字段）。"""
    prompt = str(body.get("prompt") or "").strip()
    if not prompt:
        raise ValueError("prompt 是空的")
    model = pick_media_model(c, body.get("model"), "video")
    refs = []
    for x in body.get("images") or []:          # 扩展：多张图，用途 first / last / ref（和网页一样）
        if isinstance(x, dict) and x.get("image"):
            refs.append((_bytes(x["image"]), x.get("role") if x.get("role") in ("first", "last", "ref") else "ref"))
    first = files[0] if files else body.get("input_reference")
    if first:                                     # OpenAI 的 input_reference：当首帧
        if isinstance(first, dict):
            first = first.get("image_url") or first.get("url") or first.get("image")
        refs.insert(0, (_bytes(first), "first"))
    roles = [r for _, r in refs]
    if len(refs) > image.MAX_REFS or roles.count("first") > 1 or roles.count("last") > 1:
        raise ValueError(f"图片最多 {image.MAX_REFS} 张，首帧、尾帧各最多一张")
    try:
        secs = max(1, min(int(float(body.get("seconds") or 5)), 20))
    except (TypeError, ValueError):
        secs = 5
    vbody = {"kind": "video", "prompt": prompt, "model": model, "size": _size(body.get("size")) or "landscape", "secs": secs,
             "seed": body.get("seed"), "steps": body.get("steps"), "enhance": body.get("enhance", True),
             "loras": _loras(body, image.VIDEO_MODELS[model]["arch"]),
             "shift_video": body.get("shift_video"), "shift_audio": body.get("shift_audio"), "folder": OUT_FOLDER}
    vid = "video_" + uuid.uuid4().hex[:20]
    job = image.start_job(vbody, refs or None)
    VIDEOS[vid] = {"job": job, "client": c["id"], "model": model, "prompt": prompt, "seconds": secs, "size": vbody["size"],
                   "created": int(time.time())}
    asyncio.get_running_loop().create_task(_count_when_done(c, job, _media_rec(c, vbody, "视频")))
    for k in [k for k, v in VIDEOS.items() if v["job"].done and time.time() - v["created"] > OUTPUT_TTL]:
        VIDEOS.pop(k, None)
    return video_obj(vid)


async def _count_when_done(c, job, rec=None):
    with activity.work("外部调用", "视频"):
        await job.task
    _media_done(rec, job)
    await _count(c["id"], 0)


def video_obj(vid):
    v = VIDEOS[vid]
    job = v["job"]
    out = next((e for e in job.events if e.get("type") == "image"), None)
    err = next((e.get("message") for e in job.events if e.get("type") == "error"), None)
    started = any(e.get("type") == "start" for e in job.events)
    if job.done:
        status = "completed" if out else "failed"
    else:
        status = "in_progress" if started else "queued"
    progress = 100 if out else 0
    if status == "in_progress":                    # 按“生成中，约 N 秒”估进度，最多 99
        est = None
        for e in job.events:
            t = e.get("text") or ""
            if e.get("type") == "status" and "约" in t and "秒" in t:
                try:
                    est = (float(t.split("约", 1)[1].split("秒", 1)[0].strip()), job.t0)
                except ValueError:
                    pass
        if est:
            progress = max(1, min(99, int((time.time() - est[1]) / max(est[0], 1) * 100)))
    o = {"id": vid, "object": "video", "model": v["model"], "status": status, "progress": progress, "created_at": v["created"],
         "seconds": str(v["seconds"]), "size": v["size"], "prompt": v["prompt"]}
    if out:
        o["completed_at"] = int(time.time())
        o["size"] = out.get("size", v["size"]).replace("×", "x")
    if status == "failed":
        o["error"] = {"code": "generation_failed", "message": err or "生成失败"}
    return o


def video_for(c, vid):
    v = VIDEOS.get(vid)
    if not v or v["client"] != c["id"]:
        raise KeyError(vid)
    return v


def video_path(c, vid):
    v = video_for(c, vid)
    out = next((e for e in v["job"].events if e.get("type") == "image"), None)
    return out["path"] if out and os.path.exists(out["path"]) else None
