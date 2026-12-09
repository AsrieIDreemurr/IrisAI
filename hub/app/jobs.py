"""后台任务：翻译、生图、视频这类要跑一阵的事。事件先存内存并持久化到 data/jobs_history.json，重启后仍可查终态与重放结果。"""
import asyncio
import json
import os
import threading
import time
import uuid

from .config import DATA_DIR

JOBS = {}
_STORE_PATH = os.path.join(DATA_DIR, "jobs_history.json")
_STORE_LOCK = threading.Lock()
_MAX_SAVED = 100
_MAX_EVENTS = 200
_SAVED = {}


def _slim_event(ev):
    """落盘时去掉超大文本块，保留关键元信息与输出路径。"""
    out = {}
    for k, v in (ev or {}).items():
        if isinstance(v, str) and len(v) > 8000:
            out[k] = v[:8000] + "……"
        else:
            out[k] = v
    return out


def _write_saved():
    try:
        os.makedirs(os.path.dirname(_STORE_PATH), exist_ok=True)
        items = sorted(_SAVED.values(), key=lambda x: x.get("started", 0))[-_MAX_SAVED:]
        tmp = _STORE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            json.dump(items, f, ensure_ascii=False)
        os.replace(tmp, _STORE_PATH)
    except OSError:
        pass


def _load_saved():
    try:
        with open(_STORE_PATH, encoding="utf-8") as f:
            items = json.load(f)
    except (OSError, ValueError):
        return
    if not isinstance(items, list):
        return
    changed = False
    for rec in items[-_MAX_SAVED:]:
        if not isinstance(rec, dict) or not rec.get("id"):
            continue
        if rec.get("status") == "running":
            rec["status"] = "interrupted"
            rec["finished"] = time.time()
            rec["error"] = "网页服务重启，任务已中断"
            evs = list(rec.get("events") or [])
            evs.append({"type": "error", "message": rec["error"]})
            rec["events"] = evs[-_MAX_EVENTS:]
            changed = True
        _SAVED[rec["id"]] = rec
    if changed:
        _write_saved()


def _persist(job, status="running", error=""):
    with _STORE_LOCK:
        _SAVED[job.id] = {
            "id": job.id,
            "kind": job.kind,
            "status": status,
            "started": job.t0,
            "finished": None if status == "running" else time.time(),
            "error": error,
            "events": [_slim_event(e) for e in job.events[-_MAX_EVENTS:]],
        }
        if len(_SAVED) > _MAX_SAVED:
            for k in sorted(_SAVED, key=lambda x: _SAVED[x].get("started", 0))[:-_MAX_SAVED]:
                _SAVED.pop(k, None)
        _write_saved()


def get_saved(jid):
    with _STORE_LOCK:
        rec = _SAVED.get(jid)
        return dict(rec) if rec else None


def summary(jid):
    """查询单个任务摘要（优先内存活跃任务，其次磁盘持久记录）。"""
    job = JOBS.get(jid)
    if job:
        status = "running" if not job.done else ("stopped" if job.stopped else (job.error and "error" or "done"))
        return {
            "id": job.id, "kind": job.kind, "status": status, "started": job.t0,
            "finished": job.finished, "error": job.error, "events_count": len(job.events),
            "last_event": job.events[-1] if job.events else None,
        }
    rec = get_saved(jid)
    if not rec:
        return None
    evs = rec.get("events") or []
    return {
        "id": rec["id"], "kind": rec.get("kind", ""), "status": rec.get("status", "done"),
        "started": rec.get("started"), "finished": rec.get("finished"), "error": rec.get("error", ""),
        "events_count": len(evs), "last_event": evs[-1] if evs else None,
    }


_load_saved()


class Job:
    def __init__(self, kind=""):
        self.id = uuid.uuid4().hex[:12]
        self.kind = kind
        self.events, self.done, self.stopped, self.task = [], False, False, None
        self.error, self.finished = "", None
        self.cond = asyncio.Condition()
        self.t0 = time.time()
        JOBS[self.id] = self
        for k in [k for k, j in JOBS.items() if j.done and time.time() - j.t0 > 3600]:
            JOBS.pop(k, None)
        _persist(self, status="running")

    def emit(self, ev):
        self.events.append(ev)
        if ev.get("type") in ("image", "result", "done", "error"):
            _persist(self, status="running" if not self.done else ("error" if ev.get("type") == "error" else "done"),
                     error=str(ev.get("message", "")) if ev.get("type") == "error" else self.error)

        async def notify():
            async with self.cond:
                self.cond.notify_all()
        asyncio.get_running_loop().create_task(notify())

    def run(self, coro_fn):
        """coro_fn(job) 正常结束时自己发 done；出错发 error。"""
        async def go():
            try:
                await coro_fn(self)
            except Exception as e:
                self.error = str(e)[:500] or type(e).__name__
                self.emit({"type": "error", "message": self.error})
            finally:
                self.done = True
                self.finished = time.time()
                st = "stopped" if self.stopped else ("error" if self.error else "done")
                _persist(self, status=st, error=self.error)
                async with self.cond:
                    self.cond.notify_all()
        self.task = asyncio.get_running_loop().create_task(go())
        return self


async def sse(job, start=0):
    i = max(0, start)
    while True:
        while i < len(job.events):
            yield f"id: {i}\ndata: {json.dumps(job.events[i], ensure_ascii=False)}\n\n"
            i += 1
        if job.done:
            return
        async with job.cond:
            try:
                await asyncio.wait_for(job.cond.wait(), 15)
            except asyncio.TimeoutError:
                yield ": ping\n\n"


async def sse_saved(rec, start=0):
    """重放重启前持久化的任务事件并立即结束流。"""
    evs = rec.get("events") or []
    for i in range(max(0, start), len(evs)):
        yield f"id: {i}\ndata: {json.dumps(evs[i], ensure_ascii=False)}\n\n"


def cursor(request, start=0):
    try:
        return max(0, start, int(request.headers.get("last-event-id", "-1")) + 1)
    except ValueError:
        return max(0, start)
