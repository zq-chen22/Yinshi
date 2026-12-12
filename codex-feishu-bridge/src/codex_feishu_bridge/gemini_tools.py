"""Workspace-only host tools for Gemini; the HTTP token never enters a child."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
from pathlib import Path

from .groups import SECRET


MAX_RESULT = 24 * 1024
TOOL_NAMES = {
    "read_file": ("Read a UTF-8 file. Paths are relative to the project or absolute allowed paths.", {"path": "string"}),
    "list_dir": ("List a directory in the authorized project.", {"path": "string"}),
    "write_file": ("Write UTF-8 content to a project file or the current delivery directory.", {"path": "string", "text": "string"}),
    "run_shell": ("Run a shell command inside the project sandbox. No network or host credentials.", {"command": "string"}),
}

_WORKER = r"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

job = json.load(sys.stdin)
tool, args = job["tool"], job["args"]
if tool == "run_shell":
    process = subprocess.Popen(
        ["/bin/sh", "-c", args["command"]], stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )
    data = process.stdout.read(job["limit"] + 1)
    if len(data) > job["limit"]:
        process.kill()
    code = process.wait()
    result = {"exit_code": code, "truncated": len(data) > job["limit"],
              "output": data[:job["limit"]].decode("utf-8", errors="replace")}
else:
    path = Path(args["path"])
    if tool == "read_file":
        if not path.is_file():
            raise ValueError("not a regular file")
        with path.open("rb") as stream:
            data = stream.read(job["limit"] + 1)
        result = {"text": data[:job["limit"]].decode("utf-8", errors="replace"),
                  "truncated": len(data) > job["limit"]}
    elif tool == "list_dir":
        from itertools import islice
        names = [entry.name for entry in islice(path.iterdir(), 101)]
        result = {"entries": sorted(names[:100]), "truncated": len(names) > 100}
    else:
        if path.exists() and not path.is_file():
            raise ValueError("not a regular file")
        mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".yinshi-write-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(args["text"])
                os.fchmod(stream.fileno(), mode)
            os.replace(tmp, path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        result = {"written": len(args["text"].encode())}
print(json.dumps(result, ensure_ascii=False))
"""


class GeminiToolScope:
    def __init__(self, config, cwd, profile, mounts, outbox):
        self.config = config
        self.cwd = Path(cwd).resolve(strict=True)
        self.writable = profile in {"workspace-write", "full"}
        self.names = {"list_dir", "read_file"}
        if self.writable:
            self.names.add("write_file")
        if profile == "full":
            self.names.add("run_shell")
        self.bwrap = shutil.which("bwrap")
        if not self.bwrap:
            raise ValueError("Gemini 本机工具需要 bubblewrap，不会降级为不隔离运行")
        state = config.state_dir.resolve()
        managed = config.managed_workspaces_dir.resolve()
        private = [p.resolve() for p in (
            Path.home() / ".ssh", Path.home() / ".codex", Path.home() / ".claude",
            Path.home() / ".aws", Path.home() / ".gnupg", config.config_path.parent,
        )]
        if (
            not self.cwd.is_dir()
            or any(path.is_relative_to(self.cwd) or self.cwd.is_relative_to(path) for path in private)
            or state.is_relative_to(self.cwd)
            or (
                self.cwd.is_relative_to(state)
                and not self.cwd.is_relative_to(managed)
                and self.cwd != config.admin_scratch_dir.resolve()
            )
        ):
            raise ValueError("Gemini 工具仅接受独立项目工作目录，不能挂载宿主私有目录")
        self.outbox = None
        if outbox is not None:
            delivery = Path(outbox).resolve(strict=True)
            if delivery != outbox or delivery.parent != config.outbox_dir.resolve() or not delivery.is_dir():
                raise ValueError("Gemini 交付目录不属于当前任务的专用目录")
            self.outbox = delivery
        self.mounts = set()
        self.add_mounts(mounts)

    def add_mounts(self, mounts):
        for source in mounts:
            path = Path(source)
            if (
                not path.is_file()
                or path.resolve(strict=True) != path
                or not path.is_relative_to(self.config.inbox_dir.resolve())
            ):
                raise ValueError("Gemini 附件不属于桥的隔离目录")
            self.mounts.add(path)

    def declaration(self):
        return [
            {"name": name, "description": TOOL_NAMES[name][0],
             "parameters": {"type": "OBJECT", "properties": {key: {"type": kind.upper()} for key, kind in TOOL_NAMES[name][1].items()},
                            "required": list(TOOL_NAMES[name][1])}}
            for name in sorted(self.names)
        ]

    def _path(self, raw, *, write):
        path = (self.cwd / raw).resolve()
        roofs = [self.cwd] + ([self.outbox] if self.outbox else [])
        if not (any(path.is_relative_to(root) for root in roofs) or (not write and path in self.mounts)):
            raise ValueError("目标不在此项目、其隔离附件或本轮交付目录内")
        if any(part in (".ssh", ".codex", ".claude", ".gnupg", ".aws", ".gemini") or part.startswith(".env") for part in path.parts):
            raise ValueError("不能把凭据目录或环境文件交给 Gemini")
        if write and path.is_relative_to(self.cwd / "vibe_log"):
            raise ValueError("共用日志由飞书桥串行追加；工具不得写入")
        return str(path)

    def _command(self):
        cmd = [
            self.bwrap, "--die-with-parent", "--unshare-pid", "--unshare-net", "--new-session",
            "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp", "--dir", "/tmp/home",
            "--ro-bind", "/usr", "/usr",
        ]
        for name in ("/bin", "/lib", "/lib64", "/sbin"):
            if os.path.islink(name):
                cmd += ["--symlink", os.readlink(name), name]
            elif os.path.isdir(name):
                cmd += ["--ro-bind", name, name]
        mount_mode = "--bind" if self.writable else "--ro-bind"
        cmd += [mount_mode, str(self.cwd), str(self.cwd)]
        journal = self.cwd / "vibe_log"
        if journal.is_dir() and not journal.is_symlink():
            cmd += ["--ro-bind", str(journal), str(journal)]
        for file in sorted(self.mounts):
            cmd += ["--ro-bind", str(file), str(file)]
        if self.outbox:
            cmd += [mount_mode, str(self.outbox), str(self.outbox)]
        return [*cmd, "--chdir", str(self.cwd), "--", "/usr/bin/python3", "-I", "-B", "-c", _WORKER]

    async def execute(self, name: str, args: dict) -> dict:
        if (
            name not in self.names
            or not isinstance(args, dict)
            or set(args) != set(TOOL_NAMES[name][1])
            or any(not isinstance(value, str) or "\x00" in value or SECRET.search(value) for value in args.values())
            or sum(len(value.encode()) for value in args.values()) > 128 * 1024
        ):
            return {"error": "工具参数不合法、有凭据特征或不在本轮权限内"}
        validated = dict(args)
        if "path" in args:
            try:
                validated["path"] = self._path(args["path"], write=name == "write_file")
            except (OSError, ValueError) as exc:
                return {"error": str(exc) if isinstance(exc, ValueError) else "项目路径不可见"}
        proc = await asyncio.create_subprocess_exec(
            *self._command(), stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            env={"PATH": "/usr/bin:/bin", "HOME": "/tmp/home", "LANG": "C.UTF-8"},
        )
        try:
            async with asyncio.timeout(45):
                data = json.dumps({"tool": name, "args": validated, "limit": MAX_RESULT}).encode()
                proc.stdin.write(data)
                try:
                    await proc.stdin.drain()
                finally:
                    proc.stdin.close()
                result = bytearray()
                while chunk := await proc.stdout.read(16384):
                    result.extend(chunk)
                    if len(result) > 180 * 1024:
                        return {"error": "工具回执超限；未向模型转发"}
                if await proc.wait():
                    return {"error": "隔离工具未正常完成；不自动重复操作"}
                if SECRET.search(result.decode("utf-8", "replace")):
                    return {"error": "工具输出含凭据特征，未外发"}
                return json.loads(result)
        except TimeoutError:
            return {"error": "工具超时；不自动重复操作"}
        except (ValueError, OSError):
            return {"error": "未取得可解析的工具回执；不自动重复操作"}
        finally:
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
