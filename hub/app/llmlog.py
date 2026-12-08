"""模型调用日志（2026-12-05 用户要的）：每次请求模型时，发了什么、模型回了什么。

记录来源：llm.stream_chat / llm.complete（对话、Agent、验收员、标题、翻译、识字、记忆、图像提示词……）和外部调用 API（extapi._lines）。
来源标签按调用栈里的模块和函数名定（LABELS）；外部调用直接传“API · 密钥名”。
存放：最近 MAX_MEM 条在内存里（日志页直接读）；同时按天追加到 data/llmlog/日期.jsonl，重启后读回最近的。保留 KEEP_DAYS 天。
图片的 base64 换成“[图片 N KB]”，工具定义只记名字，其余原样（这是本机自己的日志，不外传）。设置里 llmlog_enabled=false 时不记。

实时（同日第二版）：开始时就放进 ACTIVE、推一条 start；生成中的回答 / 思考攒 FLUSH_S 秒推一次 delta；结束推 done。
日志页用 /api/llmlog/events（SSE）订阅。删除：按编号删，或按筛选条件删（内存和日志文件一起）。
全部在网页服务的事件循环线程里调用（llm、extapi 都是 async），推送用 asyncio.Queue。
"""
import asyncio
import collections
import datetime as dt
import glob
import inspect
import json
import os
import threading
import time

from .config import DATA_DIR, load_settings

DIR = os.path.join(DATA_DIR, "llmlog")
KEEP_DAYS = 7
MAX_MEM = 400
MAX_TEXT = 200_000          # 单条消息超过这么多字就截断（防止日志文件被一次超长输入撑爆）
FLUSH_S = 0.15              # 生成中的文字攒多久推一次
MEM = collections.deque(maxlen=MAX_MEM)
ACTIVE = {}                 # 编号 → 还在进行的记录
SUBS = set()                # 日志页的订阅（asyncio.Queue）
_lock = threading.Lock()
_enabled = (0.0, True)
_last = 0
PRIVATE = ("_c", "_r", "_pend", "_sched")

# (模块, 函数) → 来源标签；只写模块的那条是这个模块的默认标签
LABELS = {
    ("agent", "_stream"): "对话 / Agent", ("agent", "_review"): "验收员", ("agent", "_title"): "标题",
    ("image", "director_turn"): "视频导演", ("image", "h3_video_prompt"): "视频扩写", ("image", "h3_ref_prompt"): "视频扩写",
    ("image", "h3_enhance"): "图片扩写",("image", None): "图像提示词", ("memory", None): "记忆", ("ocr", "recognize"): "识字", ("ocr", "ask"): "识图问答",
    ("translate", None): "翻译", ("server", "_warm_lite"): "预热", ("server", "persona_petlines_make"): "桌宠台词",
}


def enabled():
    global _enabled
    t, v = _enabled
    if time.time() - t > 5:             # 设置最多 5 秒读一次
        v = load_settings().get("llmlog_enabled", True) is not False
        _enabled = (time.time(), v)
    return v


def caller():
    """沿调用栈找第一个不在 llm.py / llmlog.py / activity.py 里的帧，按模块和函数名给来源标签。"""
    for f in inspect.stack(0)[2:12]:
        mod = os.path.splitext(os.path.basename(f.filename))[0]
        # asyncio 自己的帧（asyncio.wait_for 包着调用时是 tasks.wait_for）也跳过，接着往上找真正的调用者（2026-12-05 导演被标成 tasks.wait_for）
        if mod in ("llm", "llmlog", "activity", "contextlib") or mod.startswith("_") or os.sep + "asyncio" + os.sep in f.filename:
            continue
        return LABELS.get((mod, f.function)) or LABELS.get((mod, None)) or f"{mod}.{f.function}"
    return "其他"


def _clip(s):
    return s if len(s) <= MAX_TEXT else s[:MAX_TEXT] + f"\n……（日志里截断，原文共 {len(s)} 字）"


def _clean_content(c):
    if isinstance(c, str):
        return _clip(c)
    if isinstance(c, list):
        out = []
        for part in c:
            if not isinstance(part, dict):
                out.append(part)
            elif part.get("type") == "image_url":
                url = (part.get("image_url") or {}).get("url", "")
                out.append({"type": "text", "text": f"[图片 {len(url) * 3 // 4 // 1024} KB]" if url.startswith("data:") else f"[图片 {url[:200]}]"})
            elif part.get("type") == "text":
                out.append({"type": "text", "text": _clip(part.get("text") or "")})
            else:
                out.append({"type": part.get("type"), "text": "[" + str(part.get("type")) + "]"})
        return out
    return c


def clean_messages(msgs):
    out = []
    for m in msgs or []:
        m2 = {k: v for k, v in m.items() if k != "content"}
        m2["content"] = _clean_content(m.get("content"))
        out.append(m2)
    return out


# ---------------------------------------------------------------- 推送
def subscribe():
    q = asyncio.Queue(maxsize=5000)
    SUBS.add(q)
    return q


def unsubscribe(q):
    SUBS.discard(q)


def _emit(ev):
    for q in list(SUBS):
        try:
            q.put_nowait(ev)
        except asyncio.QueueFull:       # 页面卡住读不动：丢掉这条，页面下次重新取列表就对上了
            pass


def _flush(rec):
    rec["_sched"] = False
    pend = rec.pop("_pend", None)
    if pend:
        for kind, parts in pend.items():
            if parts:
                _emit({"type": "delta", "id": rec["id"], "kind": kind, "text": "".join(parts)})


def delta(rec, kind, text):
    """生成中：kind 是 content 或 think。攒一会儿再推，免得每个 token 推一次。"""
    if rec is None or not text:
        return
    (rec["_c"] if kind == "content" else rec["_r"]).append(text)
    if not SUBS:
        return
    rec.setdefault("_pend", {"content": [], "think": []})[kind].append(text)
    if not rec.get("_sched"):
        try:
            asyncio.get_running_loop().call_later(FLUSH_S, _flush, rec)
            rec["_sched"] = True
        except RuntimeError:
            _flush(rec)


# ---------------------------------------------------------------- 记录
def start(src, model, messages, tools=None, params=None):
    """开始一条记录，返回 dict（之后 delta 推进度、finish 填结果）；没开日志时返回 None。"""
    if not enabled():
        return None
    global _last
    _last = max(_last + 1, int(time.time() * 1_000_000))     # 微秒时间戳当编号：重启后也不会和文件里的重复，还能按大小比先后
    p = {k: v for k, v in (params or {}).items() if k not in ("messages", "tools", "model", "stream", "stream_options")}
    rec = {"id": _last, "t": time.time(), "src": src, "model": model, "status": "进行中",
           "req": {"messages": clean_messages(messages), "tools": [t.get("function", {}).get("name") for t in tools or []], "params": p},
           "res": {}, "_c": [], "_r": []}
    ACTIVE[rec["id"]] = rec
    _emit({"type": "start", "item": summary(rec)})
    return rec


def finish(rec, content="", reasoning="", tool_calls=None, finish_reason=None, usage=None, timings=None, error=None, status=None):
    if rec is None or rec.get("status") != "进行中":
        return
    _flush(rec)
    ACTIVE.pop(rec["id"], None)
    for k in PRIVATE:
        rec.pop(k, None)
    rec["ms"] = int((time.time() - rec["t"]) * 1000)
    rec["res"] = {"content": _clip(content or ""), "reasoning": _clip(reasoning or ""), "tool_calls": tool_calls or [],
                  "finish": finish_reason}
    rec["usage"] = usage or {}
    tm = timings or {}
    rec["timings"] = {k: tm[k] for k in ("prompt_n", "cache_n", "prompt_ms", "predicted_n", "predicted_ms",
                                         "prompt_per_second", "predicted_per_second") if k in tm}
    rec["status"] = status or ("出错" if error else "完成")
    if error:
        rec["error"] = str(error)[:1000]
    with _lock:
        MEM.append(rec)
        try:
            os.makedirs(DIR, exist_ok=True)
            with open(os.path.join(DIR, dt.date.fromtimestamp(rec["t"]).isoformat() + ".jsonl"), "a", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError:
            pass
    _emit({"type": "done", "item": summary(rec)})


def _view(r):
    """进行中的记录：把已经收到的回答、思考拼进 res，去掉内部字段。"""
    if r.get("status") != "进行中":
        return r
    out = {k: v for k, v in r.items() if k not in PRIVATE}
    out["res"] = {"content": "".join(r.get("_c") or []), "reasoning": "".join(r.get("_r") or []), "tool_calls": [], "finish": None}
    out["ms"] = int((time.time() - r["t"]) * 1000)
    return out


def summary(r):
    """列表里一行要的：最后一条用户消息开头、回答开头、用时、token。"""
    r = _view(r)
    last = next((m for m in reversed(r["req"]["messages"]) if m.get("role") == "user"), None)
    text = last.get("content") if last else ""
    if isinstance(text, list):
        text = " ".join(p.get("text", "") for p in text if isinstance(p, dict))
    res = r.get("res") or {}
    out = res.get("content") or ("→ " + ", ".join(c.get("function", {}).get("name", "") for c in res.get("tool_calls") or []) if res.get("tool_calls") else "")
    u, tm = r.get("usage") or {}, r.get("timings") or {}
    return {"id": r["id"], "t": r["t"], "src": r["src"], "model": r["model"], "status": r["status"], "ms": r.get("ms"),
            "n_msgs": len(r["req"]["messages"]), "in": (text or "")[:140], "out": (out or r.get("error") or "")[:140],
            "prompt_tokens": u.get("prompt_tokens") or tm.get("prompt_n"), "out_tokens": u.get("completion_tokens") or tm.get("predicted_n"),
            "cache_n": tm.get("cache_n"), "think_chars": len(res.get("reasoning") or "")}


def _match(r, src, q):
    if src and r["src"] != src:
        return False
    return not q or q.lower() in json.dumps(_view(r), ensure_ascii=False).lower()


def listing(limit=200, src=None, q=None, before=None):
    with _lock:
        rows = list(MEM) + list(ACTIVE.values())
        srcs = sorted({r["src"] for r in rows})
    rows.sort(key=lambda r: r["id"], reverse=True)
    if before:
        rows = [r for r in rows if r["id"] < before]
    rows = [r for r in rows if _match(r, src, q)]
    return {"items": [summary(r) for r in rows[:limit]], "sources": srcs, "enabled": enabled(), "total": len(MEM) + len(ACTIVE)}


def get(rid):
    if rid in ACTIVE:
        return _view(ACTIVE[rid])
    with _lock:
        return next((r for r in MEM if r["id"] == rid), None)


# ---------------------------------------------------------------- 删除
def _rewrite_files(ids):
    """把这些编号从日志文件里去掉（重写文件；文件里一条都不剩就删掉）。"""
    for p in glob.glob(os.path.join(DIR, "*.jsonl")):
        try:
            with open(p, encoding="utf-8") as f:
                lines = f.readlines()
            keep = []
            for line in lines:
                try:
                    if json.loads(line).get("id") in ids:
                        continue
                except ValueError:
                    pass
                keep.append(line)
            if len(keep) == len(lines):
                continue
            if keep:
                tmp = p + ".tmp"
                with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                    f.writelines(keep)
                os.replace(tmp, p)
            else:
                os.remove(p)
        except OSError:
            pass


def delete(ids):
    """按编号删（进行中的不删）。返回删了几条。"""
    ids = set(ids)
    with _lock:
        before = len(MEM)
        kept = [r for r in MEM if r["id"] not in ids]
        MEM.clear()
        MEM.extend(kept)
        n = before - len(MEM)
        _rewrite_files(ids)
    if n:
        _emit({"type": "deleted", "ids": sorted(ids)})
    return n


def delete_matching(src=None, q=None):
    """按日志页的筛选（来源、搜索词）删；都不给就全部清空。返回删了几条。"""
    if not src and not q:
        with _lock:
            n = len(MEM)
            MEM.clear()
            for p in glob.glob(os.path.join(DIR, "*.jsonl")):
                try:
                    os.remove(p)
                except OSError:
                    pass
        _emit({"type": "cleared"})
        return n
    with _lock:
        ids = [r["id"] for r in MEM if _match(r, src, q)]
    return delete(ids)


def clear():
    return delete_matching()


def _load():
    """启动时：删掉超过 KEEP_DAYS 天的日志文件，把最近的读回内存。"""
    if not os.path.isdir(DIR):
        return
    cut = (dt.date.today() - dt.timedelta(days=KEEP_DAYS)).isoformat()
    for p in sorted(glob.glob(os.path.join(DIR, "*.jsonl"))):
        if os.path.basename(p)[:10] < cut:
            try:
                os.remove(p)
            except OSError:
                pass
    tail = collections.deque(maxlen=MAX_MEM)
    for p in sorted(glob.glob(os.path.join(DIR, "*.jsonl")))[-2:]:
        try:
            with open(p, encoding="utf-8") as f:
                for line in f:
                    try:
                        tail.append(json.loads(line))
                    except ValueError:
                        pass
        except OSError:
            pass
    MEM.extend(tail)


_load()
