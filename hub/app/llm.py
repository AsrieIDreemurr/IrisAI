"""调用 llama-swap：流式对话（带工具调用）、普通请求、ComfyUI 转发。"""
import asyncio
import json
import secrets
import time
from urllib.parse import quote

import httpx

from .config import API_KEY, CFG, M
from . import activity, llmlog

BASE = CFG["llama"]
HEADERS = {"Authorization": "Bearer " + API_KEY}
# 记录每个模型最近一次被调用的时间，用来估算多久后自动卸载
LAST_USED = {}

_client = httpx.AsyncClient(base_url=BASE, headers=HEADERS, timeout=httpx.Timeout(1800, connect=10))
_running = {"t": 0.0, "ids": None}


async def _running_ids(fresh=False):
    """调度器里正在跑（含启动中）的模型，2 秒内复用上次结果；fresh=True 强制现查；查不到返回 None。"""
    if fresh or time.time() - _running["t"] > 2:
        try:
            r = await _client.get("/running", timeout=3)
            ids = {m.get("model") for m in r.json().get("running", [])}
        except (httpx.HTTPError, ValueError):
            ids = None
        _running.update(t=time.time(), ids=ids)
    return _running["ids"]


async def running_ids(fresh=False):
    """返回调度器里正在跑的模型集合；查不到返回 None。"""
    return await _running_ids(fresh=fresh)


async def is_running(model, fresh=False):
    """某模型当前是否在调度器里运行；调度器查不到时返回 None。"""
    ids = await _running_ids(fresh=fresh)
    return None if ids is None else (model in ids)


async def route(model, params):
    """内存吃紧的大模型（big: true 或 fast_fallback: true，如 Qwen4 Seppia）运行时可能已卸掉 CPU 常驻的小活模型。
    只要小活模型当前不在运行、且这类大模型正在跑，就把小活交给它（不开思考），免得又把小模型加载回来挤占内存；
    大模型停了或小模型本就在内存中时保持原样。"""
    fast = CFG["models"].get("fast")
    if model != fast or M.get(fast, {}).get("device") != "cpu":
        return model
    ids = await _running_ids()
    if not ids or fast in ids:
        return model
    for mid in sorted(ids):
        if M.get(mid, {}).get("big") or M.get(mid, {}).get("fast_fallback"):
            params.setdefault("chat_template_kwargs", {"enable_thinking": False})
            return mid
    return model


async def _http_error(model, started, status, text):
    """只补充同一调度器、同一模型、本次请求之后的启动拒绝；无记录时保留原错误。"""
    fallback = f"模型返回错误 {status}：{text[:500]}"
    if (status < 500 or "upstream command exited prematurely" not in text or
            not M.get(model, {}).get("startup_check")):        # 启动器会自己检查并写拒绝原因的模型（模型清单）
        return fallback
    try:
        async with asyncio.timeout(2):
            async with _client.stream("GET", "/logs/stream/" + quote(model, safe="")) as logs:
                if logs.status_code != 200:
                    return fallback
                size = 0
                async for line in logs.aiter_lines():
                    size += len(line)
                    if size > 65536:
                        break
                    _, marker, payload = line.partition("HUB_STARTUP_ERROR ")
                    if not marker:
                        continue
                    try:
                        event = json.loads(payload)
                        when = float(event["time"])
                        reason = event["reason"]
                        if (event["model"] == model and started <= when <= time.time() + 1 and
                                isinstance(reason, str) and reason):
                            return f"模型启动失败：{reason[:500]}"
                    except (ValueError, TypeError, KeyError):
                        continue
    except (httpx.HTTPError, TimeoutError):
        pass
    return fallback


def _maybe_seed(model, body):
    """部分引擎（如 Seppia）不传 seed 时默认固定种子；有随机采样时自动补一个随机 seed。"""
    if M.get(model, {}).get("random_seed") and "seed" not in body:
        temp = body.get("temperature")
        if temp is None or float(temp) > 0:
            body["seed"] = secrets.randbelow(2**31 - 1) + 1


@activity.streaming("模型生成")
async def stream_chat(model, messages, tools=None, think=False, max_tokens=8192, **params):
    """逐块产出 ("content", 文本) / ("think", 文本)；最后产出 ("done", {message, finish, usage, timings})。"""
    model = await route(model, {})      # 流式调用的思考开关由 think 决定，这里只换模型
    body = {"model": model, "messages": messages, "stream": True, "stream_options": {"include_usage": True},
            "max_tokens": max_tokens, "chat_template_kwargs": {"enable_thinking": bool(think)}, **params}
    _maybe_seed(model, body)
    if tools:
        body["tools"] = tools
    started = LAST_USED[model] = time.time()
    content, reasoning, calls, finish, usage, timings = [], [], {}, None, {}, {}
    ended = False
    rec = llmlog.start(llmlog.caller(), model, messages, tools, body)     # 日志页：发了什么、回了什么
    inner = _stream_body(body, model, started, content, reasoning, calls)
    try:
        async for item in inner:
            if item[0] == "meta":
                finish, usage, timings, ended = item[1]
                continue
            yield item
    except BaseException as e:      # 中途被断开（思考到上限、用户停止）也记下已经收到的部分
        cut = isinstance(e, (GeneratorExit, asyncio.CancelledError))
        llmlog.finish(rec, "".join(content), "".join(reasoning), [calls[k] for k in sorted(calls)], finish, usage, timings,
                      error=None if cut else e, status="中断" if cut else None)
        raise
    finally:
        await inner.aclose()        # 马上关掉连接：调用方中途不读了，模型那边要随之停止生成（和拆分前一样）
    if not ended and finish is None:
        err = "模型响应提前结束，未收到完成标记；本次输出可能不完整，请重试。"
        llmlog.finish(rec, "".join(content), "".join(reasoning), [calls[k] for k in sorted(calls)], finish, usage, timings, error=err)
        raise RuntimeError(err)
    LAST_USED[model] = time.time()
    msg = {"role": "assistant", "content": "".join(content)}
    if calls:
        msg["tool_calls"] = [calls[k] for k in sorted(calls)]
        for i, c in enumerate(msg["tool_calls"]):
            c["id"] = c["id"] or f"call_{int(time.time() * 1000)}_{i}"
    llmlog.finish(rec, msg["content"], "".join(reasoning), msg.get("tool_calls"), finish, usage, timings)
    yield "done", {"message": msg, "reasoning": "".join(reasoning), "finish": finish, "usage": usage, "timings": timings}


async def _stream_body(body, model, started, content, reasoning, calls):
    """stream_chat 的读流部分：产出 content / think / tool；最后产出 ("meta", (finish, usage, timings, ended))。"""
    finish, usage, timings, ended = None, {}, {}, False
    async with _client.stream("POST", "/v1/chat/completions", json=body) as r:
        if r.status_code != 200:
            text = (await r.aread()).decode("utf-8", "replace")[:500]
            raise RuntimeError(await _http_error(model, started, r.status_code, text))
        async for line in r.aiter_lines():
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                ended = True
                break
            d = json.loads(data)
            if d.get("error"):        # 生成到一半出错（例如工具参数无法解析），服务端在流里发一条 error
                err = d["error"]
                raise RuntimeError(f"模型返回错误：{err.get('message', err) if isinstance(err, dict) else err}"[:500])
            if d.get("usage"):
                usage = d["usage"]
            if d.get("timings"):
                timings = d["timings"]
            if not d.get("choices"):
                continue
            ch = d["choices"][0]
            delta = ch.get("delta") or {}
            if delta.get("reasoning_content"):
                reasoning.append(delta["reasoning_content"])
                yield "think", delta["reasoning_content"]
            if delta.get("content"):
                content.append(delta["content"])
                yield "content", delta["content"]
            for tc in delta.get("tool_calls") or []:
                slot = calls.setdefault(tc.get("index", 0), {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                if tc.get("id"):
                    slot["id"] = tc["id"]
                fn = tc.get("function") or {}
                slot["function"]["name"] += fn.get("name") or ""
                slot["function"]["arguments"] += fn.get("arguments") or ""
                yield "tool", slot
            if ch.get("finish_reason"):
                finish = ch["finish_reason"]
    yield "meta", (finish, usage, timings, ended)


@activity.tracked("模型请求")
async def complete(model, messages, max_tokens=4096, **params):
    """一次性请求，返回文本。翻译、取标题这类小任务用。"""
    model = await route(model, params)
    body = {"model": model, "messages": messages, "max_tokens": max_tokens, **params}
    _maybe_seed(model, body)
    started = LAST_USED[model] = time.time()
    rec = llmlog.start(llmlog.caller(), model, messages, None, body)
    try:
        r = await _client.post("/v1/chat/completions", json=body)
        LAST_USED[model] = time.time()
        if r.status_code != 200:
            raise RuntimeError(await _http_error(model, started, r.status_code, r.text[:500]))
        d = r.json()
    except BaseException as e:
        cut = isinstance(e, asyncio.CancelledError)
        llmlog.finish(rec, error=None if cut else e, status="中断" if cut else None)
        raise
    m = d["choices"][0]["message"]
    llmlog.finish(rec, m.get("content") or "", m.get("reasoning_content") or "", m.get("tool_calls"), d["choices"][0].get("finish_reason"),
                  d.get("usage"), d.get("timings"))
    return (m.get("content") or "").strip(), d.get("timings", {})


async def get(path, **kw):
    return await _client.get(path, **kw)


async def post(path, **kw):
    return await _client.post(path, **kw)
