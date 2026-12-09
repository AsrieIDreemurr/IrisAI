"""run_python 普通模式运行包装器：通过 CPython sys.addaudithook 在运行时拦住动态拼接路径越界写删、读密钥与子进程逃逸。"""
import json
import os
import runpy
import sys


def _norm(p):
    try:
        return os.path.normcase(os.path.realpath(os.fspath(p)))
    except (TypeError, ValueError, OSError):
        return ""


def _under_any(rp, roots):
    if not rp:
        return False
    for r in roots:
        if rp == r or rp.startswith(r + os.sep):
            return True
    return False


def _is_write_open(mode, flags):
    if isinstance(mode, str) and any(c in mode for c in ("w", "a", "x", "+")):
        return True
    if isinstance(flags, int):
        wmask = (
            getattr(os, "O_WRONLY", 1)
            | getattr(os, "O_RDWR", 2)
            | getattr(os, "O_CREAT", 0x100)
            | getattr(os, "O_TRUNC", 0x200)
            | getattr(os, "O_APPEND", 8)
        )
        if flags & wmask:
            return True
    return False


def main():
    raw = os.environ.pop("IRIS_PY_GUARD", "")
    if len(sys.argv) < 2:
        raise SystemExit(2)
    target = os.path.abspath(sys.argv[1])
    script_args = sys.argv[2:]
    if raw:
        cfg = json.loads(raw)
        writable = [_norm(x) for x in cfg.get("writable") or [] if x]
        blocked = {_norm(x) for x in cfg.get("blocked") or [] if x}
        # 加载脚本前把 sys.argv 和 sys.path 还原为直接 python target args 的行为
        sys.argv = [target, *script_args]
        tdir = os.path.dirname(target)
        if sys.path:
            sys.path[0] = tdir
        else:
            sys.path.insert(0, tdir)

        def _guard(event, args):
            if event == "open":
                path, mode, flags = args
                if isinstance(path, int):
                    return
                rp = _norm(path)
                if rp in blocked:
                    raise PermissionError(f"沙箱保护：禁止访问密钥文件 {path}")
                if _is_write_open(mode, flags) and not _under_any(rp, writable):
                    raise PermissionError(f"沙箱保护：禁止写入沙箱与可写授权目录之外的路径 {path}")
            elif event in ("os.remove", "os.rmdir", "os.mkdir", "os.truncate"):
                rp = _norm(args[0])
                if rp in blocked or not _under_any(rp, writable):
                    raise PermissionError(f"沙箱保护：禁止修改沙箱与可写授权目录之外的路径 {args[0]}")
            elif event == "os.rename":
                s, d = _norm(args[0]), _norm(args[1])
                if not (_under_any(s, writable) and _under_any(d, writable)):
                    raise PermissionError(f"沙箱保护：禁止跨出沙箱移动或重命名 {args[0]} -> {args[1]}")
            elif event in ("subprocess.Popen", "os.system", "os.startfile") or event.startswith("winreg."):
                raise PermissionError(f"沙箱保护：普通模式下禁止在 Python 脚本内调用 {event}")

        sys.addaudithook(_guard)
    else:
        sys.argv = [target, *script_args]
        tdir = os.path.dirname(target)
        if sys.path:
            sys.path[0] = tdir
        else:
            sys.path.insert(0, tdir)

    runpy.run_path(target, run_name="__main__")


if __name__ == "__main__":
    main()
