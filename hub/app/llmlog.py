"""模型调用日志（2026-12-05 初版；2026-12-09 重构）：记录每次请求模型发了什么、回了什么。

记录来源：llm.stream_chat / llm.complete（对话、Agent、验收员、标题、翻译、识字、记忆、图像提示词……）和外部调用 API（extapi._lines）。
来源标签按调用栈里的模块和函数名定（LABELS）；外部调用直接传“API · 密钥名”。
存放：最近 MAX_MEM 条常驻内存；同时按天追加到 data/llmlog/日期.jsonl（保留 KEEP_DAYS 天），支持按日期翻看全部 7 天记录。
图片 base64 换成“[图片 N KB]”，工具定义只记名字，其余原样（本机日志，不外传）。设置里 llmlog_enabled=false 时不记。

推送：只推轻量事件（start / done / deleted / cleared），不再逐 token 推送模型实时输出，减少流式期间内存与 DOM 开销。
"""
import asyncio
import collections
import datetime as dt
import glob
import inspect
import json
import os
import re
import threading
import time

from .config import DATA_DIR, load_settings

DIR = os.path.join(DATA_DIR, "llmlog")
KEEP_DAYS = 7
MAX_MEM = 400
MAX_TEXT = 200_000          # 单条消息超过这么多字就截断（防止日志文件被一次超长输入撑爆）
DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

MEM = collections.deque(maxlen=MAX_MEM)
ACTIVE = {}                 # 编号 → 进行中的记录（仅保留请求与开始时间，不缓存流式输出）
SUBS = set()                # 日志页订阅队列（仅推 start / done / deleted / cleared）
_lock = threading.Lock()
_file_lock = threading.Lock()
_day_cache = {}             # 日期 → (mtime_ns, size, [records])
_enabled = (0.0, True)
_last = 0

# (模块, 函数) → 来源标签；只写模块的那条是这个模块的默认标签
LABELS = {
    ("agent", "_stream"): "对话 / Agent", ("agent", "_review"): "验收员", ("agent", "_title"): "标题",
    ("image", "director_turn"): "视频导演", ("image", "h3_video_prompt"): "视频扩写", ("image", "h3_ref_prompt"): "视频扩写",
    ("image", "h3_enhance"): "图片扩写", ("image", None): "图像提示词", ("memory", None): "记忆", ("ocr", "recognize"): "识字", ("ocr", "ask"): "识图问答",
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


# ---------------------------------------------------------------- 轻量事件推送
def subscribe():
    q = asyncio.Queue(maxsize=256)
    SUBS.add(q)
    return q


def unsubscribe(q):
    SUBS.discard(q)


def _emit(ev):
    for q in list(SUBS):
        try:
            q.put_nowait(ev)
        except asyncio.QueueFull:
            pass


def delta(*_a, **_kw):
    """兼容旧调用签名；2026-12-09 起放弃实时流式输出，不再推送逐 token 增量。"""


# ---------------------------------------------------------------- 记录
def _day_of(ts):
    return dt.date.fromtimestamp(ts).isoformat()


def start(src, model, messages, tools=None, params=None):
    """开始一条记录，返回 dict（finish 填入最终结果）；没开日志时返回 None。"""
    if not enabled():
        return None
    global _last
    _last = max(_last + 1, int(time.time() * 1_000_000))     # 微秒时间戳当编号：重启不冲突且可按大小排序
    p = {k: v for k, v in (params or {}).items() if k not in ("messages", "tools", "model", "stream", "stream_options")}
    rec = {"id": _last, "t": time.time(), "src": src, "model": model, "status": "进行中",
           "req": {"messages": clean_messages(messages), "tools": [t.get("function", {}).get("name") for t in tools or []], "params": p},
           "res": {}}
    ACTIVE[rec["id"]] = rec
    _emit({"type": "start", "item": summary(rec)})
    return rec


def finish(rec, content="", reasoning="", tool_calls=None, finish_reason=None, usage=None, timings=None, error=None, status=None):
    if rec is None or rec.get("status") != "进行中":
        return
    ACTIVE.pop(rec["id"], None)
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
    day = _day_of(rec["t"])
    with _lock:
        MEM.append(rec)
    with _file_lock:
        try:
            os.makedirs(DIR, exist_ok=True)
            with open(os.path.join(DIR, day + ".jsonl"), "a", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            _day_cache.pop(day, None)
        except OSError:
            pass
    _emit({"type": "done", "item": summary(rec)})


def summary(r):
    """列表里一行要的：最后一条用户消息开头、回答开头、用时、token、缓存复用与速度。"""
    msgs = (r.get("req") or {}).get("messages") or []
    last = next((m for m in reversed(msgs) if m.get("role") == "user"), None)
    text = last.get("content") if last else ""
    if isinstance(text, list):
        text = " ".join(p.get("text", "") for p in text if isinstance(p, dict))
    res = r.get("res") or {}
    out = res.get("content") or ("→ " + ", ".join(c.get("function", {}).get("name", "") for c in res.get("tool_calls") or []) if res.get("tool_calls") else "")
    u, tm = r.get("usage") or {}, r.get("timings") or {}
    pt = u.get("prompt_tokens") if u.get("prompt_tokens") is not None else tm.get("prompt_n")
    ot = u.get("completion_tokens") if u.get("completion_tokens") is not None else tm.get("predicted_n")
    return {"id": r["id"], "t": r["t"], "src": r["src"], "model": r["model"], "status": r["status"], "ms": r.get("ms"),
            "n_msgs": len(msgs), "in": (text or "")[:140], "out": (out or r.get("error") or "")[:140],
            "prompt_tokens": pt, "out_tokens": ot, "cache_n": tm.get("cache_n"),
            "prompt_n": tm.get("prompt_n"), "tps": round(tm["predicted_per_second"], 1) if tm.get("predicted_per_second") else None,
            "think_chars": len(res.get("reasoning") or "")}


# ---------------------------------------------------------------- 7 天日期与缓存读取
def days():
    """data/llmlog 下现存日期（新在前）。"""
    if not os.path.isdir(DIR):
        return []
    out = []
    for p in glob.glob(os.path.join(DIR, "*.jsonl")):
        name = os.path.splitext(os.path.basename(p))[0]
        if DAY_RE.match(name):
            out.append(name)
    today = dt.date.today().isoformat()
    if ACTIVE and today not in out:
        out.append(today)
    return sorted(out, reverse=True)


def _read_day(day):
    """按日期读对应 jsonl（带 mtime/size 缓存，未变化不重解析）。"""
    if not day or not DAY_RE.match(day):
        return []
    p = os.path.join(DIR, day + ".jsonl")
    with _file_lock:
        try:
            st = os.stat(p)
        except OSError:
            _day_cache.pop(day, None)
            return []
        cached = _day_cache.get(day)
        if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            return cached[2]
        rows = []
        try:
            with open(p, encoding="utf-8") as f:
                for line in f:
                    try:
                        rec = json.loads(line)
                        if isinstance(rec, dict) and "id" in rec:
                            rows.append(rec)
                    except ValueError:
                        pass
        except OSError:
            return []
        _day_cache[day] = (st.st_mtime_ns, st.st_size, rows)
        return rows


def _rows_for(day=None):
    """取得查询基准集合：不指定日期时用内存最近 MAX_MEM 条 + ACTIVE；指定日期时读该日文件（若为今天并入 ACTIVE）。"""
    if day and DAY_RE.match(day):
        rows = list(_read_day(day))
        if day == dt.date.today().isoformat():
            seen = {r["id"] for r in rows}
            rows.extend(r for r in ACTIVE.values() if r["id"] not in seen)
        return rows
    with _lock:
        return list(MEM) + list(ACTIVE.values())


# ---------------------------------------------------------------- 高速短路搜索与聚合统计
def _text_has(val, ql):
    if not val:
        return False
    if isinstance(val, str):
        return ql in val.lower()
    if isinstance(val, list):
        return any(_text_has(x, ql) for x in val)
    if isinstance(val, dict):
        return any(_text_has(v, ql) for v in val.values())
    return ql in str(val).lower()


def _match(r, src=None, model=None, status=None, q=None):
    if src and r.get("src") != src:
        return False
    if model and r.get("model") != model:
        return False
    if status and r.get("status") != status:
        return False
    if not q:
        return True
    ql = q.lower()
    # 先查轻量字段，命中立即返回，避免对超长上下文做整条 json.dumps
    if (ql in str(r.get("src") or "").lower()
            or ql in str(r.get("model") or "").lower()
            or ql in str(r.get("status") or "").lower()
            or ql in str(r.get("error") or "").lower()):
        return True
    res = r.get("res") or {}
    if _text_has(res.get("content"), ql) or _text_has(res.get("reasoning"), ql) or _text_has(res.get("tool_calls"), ql):
        return True
    req = r.get("req") or {}
    if _text_has(req.get("params"), ql) or _text_has(req.get("tools"), ql):
        return True
    for m in req.get("messages") or []:
        if _text_has(m.get("content"), ql) or _text_has(m.get("tool_calls"), ql):
            return True
    return False


def _stats(rows):
    errors = running = prompt_tok = out_tok = cache_n = cache_den = total_ms = 0
    pred_n = pred_ms = 0.0
    for r in rows:
        st = r.get("status")
        if st == "出错":
            errors += 1
        elif st == "进行中":
            running += 1
        if r.get("ms"):
            total_ms += int(r["ms"])
        u, tm = r.get("usage") or {}, r.get("timings") or {}
        pt = u.get("prompt_tokens") if u.get("prompt_tokens") is not None else tm.get("prompt_n")
        ot = u.get("completion_tokens") if u.get("completion_tokens") is not None else tm.get("predicted_n")
        if pt:
            prompt_tok += int(pt)
        if ot:
            out_tok += int(ot)
        cn, pn = tm.get("cache_n"), tm.get("prompt_n")
        if cn is not None and pn is not None and (cn + pn) > 0:
            cache_n += int(cn)
            cache_den += int(cn + pn)
        if tm.get("predicted_n") and tm.get("predicted_ms"):
            pred_n += float(tm["predicted_n"])
            pred_ms += float(tm["predicted_ms"])
    return {
        "matched": len(rows),
        "errors": errors,
        "running": running,
        "prompt_tokens": prompt_tok,
        "out_tokens": out_tok,
        "cache_pct": round(cache_n * 100 / cache_den, 1) if cache_den else None,
        "avg_tps": round(pred_n * 1000 / pred_ms, 1) if pred_ms > 0 else None,
        "total_ms": total_ms,
    }


def listing(limit=100, src=None, model=None, status=None, q=None, before=None, day=None):
    base = _rows_for(day)
    srcs = sorted({r["src"] for r in base if r.get("src")})
    models = sorted({r["model"] for r in base if r.get("model")})
    matched = [r for r in base if _match(r, src, model, status, q)]
    matched.sort(key=lambda r: r["id"], reverse=True)
    st = _stats(matched)
    after = [r for r in matched if r["id"] < before] if before else matched
    page = after[:limit]
    return {
        "items": [summary(r) for r in page],
        "has_more": len(after) > limit,
        "next_before": page[-1]["id"] if len(after) > limit and page else None,
        "sources": srcs,
        "models": models,
        "days": days(),
        "stats": st,
        "enabled": enabled(),
        "total": len(base),
    }


def get(rid, day=None):
    if rid in ACTIVE:
        r = ACTIVE[rid]
        return {**r, "ms": int((time.time() - r["t"]) * 1000)}
    with _lock:
        hit = next((r for r in MEM if r["id"] == rid), None)
    if hit:
        return hit
    # 不在内存最近 400 条里：按日期文件查找（支持翻看 7 天内任意记录）
    cand_days = [day] if (day and DAY_RE.match(day)) else []
    try:
        d_est = _day_of(rid / 1_000_000)
        if d_est not in cand_days:
            cand_days.append(d_est)
    except (OSError, OverflowError, ValueError):
        pass
    for d in cand_days + [x for x in days() if x not in cand_days]:
        hit = next((r for r in _read_day(d) if r["id"] == rid), None)
        if hit:
            return hit
    return None


def export_records(src=None, model=None, status=None, q=None, day=None):
    """返回符合筛选条件的完整记录（新在前），供导出 .jsonl。"""
    matched = [r for r in _rows_for(day) if _match(r, src, model, status, q)]
    matched.sort(key=lambda r: r["id"], reverse=True)
    return matched


# ---------------------------------------------------------------- 精准删除（按日期定位，不锁内存）
def _rewrite_files(ids, target_days=None):
    """只重写可能包含这些编号的日期文件；文件清空时直接移除。"""
    if not ids:
        return
    if target_days:
        paths = [os.path.join(DIR, d + ".jsonl") for d in sorted(set(target_days)) if DAY_RE.match(d)]
    else:
        paths = glob.glob(os.path.join(DIR, "*.jsonl"))
    with _file_lock:
        for p in paths:
            if not os.path.exists(p):
                continue
            day = os.path.splitext(os.path.basename(p))[0]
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
                _day_cache.pop(day, None)
            except OSError:
                pass


def delete(ids, day=None):
    """按编号删（进行中的不删）。精准按日期重写对应文件。返回删了几条。"""
    ids = {i for i in ids if i not in ACTIVE}
    if not ids:
        return 0
    target_days = set()
    if day and DAY_RE.match(day):
        target_days.add(day)
    with _lock:
        kept = []
        removed_mem = 0
        for r in MEM:
            if r["id"] in ids:
                removed_mem += 1
                target_days.add(_day_of(r["t"]))
            else:
                kept.append(r)
        if removed_mem:
            MEM.clear()
            MEM.extend(kept)
    for rid in ids:
        try:
            target_days.add(_day_of(rid / 1_000_000))
        except (OSError, OverflowError, ValueError):
            pass
    _rewrite_files(ids, target_days or None)
    n = max(removed_mem, len(ids)) if (removed_mem or target_days) else 0
    if n:
        _emit({"type": "deleted", "ids": sorted(ids)})
    return n


def delete_matching(src=None, model=None, status=None, q=None, day=None):
    """按筛选条件删；全空且未指定日期时全部清空。返回删了几条。"""
    if not any((src, model, status, q, day)):
        with _lock:
            n = len(MEM)
            MEM.clear()
        with _file_lock:
            for p in glob.glob(os.path.join(DIR, "*.jsonl")):
                try:
                    os.remove(p)
                except OSError:
                    pass
            _day_cache.clear()
        _emit({"type": "cleared"})
        return n
    rows = [r for r in _rows_for(day) if r.get("status") != "进行中" and _match(r, src, model, status, q)]
    if not rows:
        return 0
    ids = {r["id"] for r in rows}
    tdays = {_day_of(r["t"]) for r in rows}
    with _lock:
        kept = [r for r in MEM if r["id"] not in ids]
        MEM.clear()
        MEM.extend(kept)
    _rewrite_files(ids, tdays)
    _emit({"type": "deleted", "ids": sorted(ids)})
    return len(ids)


def clear():
    return delete_matching()


def _load():
    """启动时：清掉超过 KEEP_DAYS 天的旧日志，把最近 MAX_MEM 条读回内存。"""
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
    for p in sorted(glob.glob(os.path.join(DIR, "*.jsonl")))[-KEEP_DAYS:]:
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
