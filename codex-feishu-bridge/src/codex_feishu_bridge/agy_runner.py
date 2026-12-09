"""Isolated Antigravity CLI execution with a scoped credential broker."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import re
import secrets
import stat
import tempfile
from pathlib import Path

import httpx

from .agy_protocol import AgyProofRequired, AgyProtocol
from .gemini_runner import GEMINI_EFFORTS, GeminiBackend, GeminiError, GeminiRun
from .gemini_tools import GeminiToolScope
from .groups import SECRET


MAX_PACKET = 2 * 1024 * 1024


class AgyRun(GeminiRun):
    def steer(self, blocks, mounts=()):
        return False


class AgyRelay:
    def __init__(self, dialect, web, on_event):
        self.dialect = dialect
        self.web = web
        self.on_event = on_event
        self.marker = "AIza" + secrets.token_urlsafe(28)
        self.remaining = 13
        self.failure = ""
        self.active = set()
        self._lock = asyncio.Lock()
        self.proof_attempted = False

    async def shutdown(self):
        tasks = list(self.active)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _provider(self, target, payload):
        received = bytearray()
        async with self.web.stream("POST", target, json=payload) as response:
            if response.status_code != 200:
                raise ValueError(f"渠道 HTTP {response.status_code}")
            async for chunk in response.aiter_bytes():
                received.extend(chunk)
                if len(received) > MAX_PACKET:
                    raise ValueError("渠道回执超限")
        return json.loads(received)

    async def _confirm_model(self, target):
        if self.proof_attempted or not self.remaining:
            raise ValueError("当前轮无法核验渠道回报型号")
        self.proof_attempted = True
        self.remaining -= 1
        self.on_event("渠道首次未报型号，正在做无工具型号核验", "")
        marker = "YINSHI-MODEL-" + secrets.token_hex(12)
        result = await self._provider(target, {
            "contents": [{"role": "user", "parts": [{"text": "Reply with exactly " + marker + " and nothing else."}]}],
            "generationConfig": {"maxOutputTokens": 8192, "thinkingConfig": {
                "thinkingLevel": self.dialect.preset.effort.upper(), "includeThoughts": False,
            }},
        })
        if (not isinstance(result, dict) or result.get("error")
                or result.get("modelVersion") != self.dialect.preset.model):
            raise ValueError("无工具核验未取得所选型号回报；未执行待定操作")
        candidates = result.get("candidates") or []
        candidate = candidates[0] if len(candidates) == 1 else {}
        parts = (candidate.get("content") or {}).get("parts", [])
        answer = "".join(part.get("text", "") for part in parts
                         if isinstance(part, dict) and isinstance(part.get("text"), str) and not part.get("thought"))
        if candidate.get("finishReason") != "STOP" or answer.strip() != marker:
            raise ValueError("无工具核验挑战未通过；未执行待定操作")
        self.dialect.reported_match = True

    async def respond(self, reader, writer):
        task = asyncio.current_task()
        self.active.add(task)
        status = 400
        media = "application/json"
        data = b'{"error":"request rejected"}'
        try:
            async with asyncio.timeout(135):
                head = await reader.readuntil(b"\r\n\r\n")
                if len(head) > 16 * 1024:
                    raise ValueError("请求头过大")
                first, *rest = head[:-4].decode("ascii").split("\r\n")
                method, path, _ = first.split(" ")
                headers = {}
                for line in rest:
                    key, value = line.split(":", 1)
                    name = key.lower()
                    if name in headers:
                        raise ValueError("重复请求头")
                    headers[name] = value.strip()
                supported = f"/v1beta/models/{self.dialect.preset.model}:streamGenerateContent"
                if (
                    method != "POST" or path not in (supported, supported + "?alt=sse")
                    or headers.get("x-goog-api-key") != self.marker
                    or "transfer-encoding" in headers
                ):
                    return
                length = int(headers.get("content-length", "0"))
                if not 0 < length <= MAX_PACKET:
                    raise ValueError("通道请求体过大或为空")
                packet = json.loads(await reader.readexactly(length))
                async with self._lock:
                    if self.failure or self.remaining == 0:
                        raise ValueError("当前轮拒绝再次请求")
                    self.remaining -= 1
                    ticket, tools, payload = self.dialect.provider_request(packet)
                    self.on_event("等待 Gemini 结构化工具决策", "")
                    target = f"/v1beta/models/{self.dialect.preset.model}:generateContent"
                    upstream = await self._provider(target, payload)
                    try:
                        result = self.dialect.client_response(upstream, ticket, tools)
                    except AgyProofRequired:
                        await self._confirm_model(target)
                        result = self.dialect.client_response(upstream, ticket, tools)
                    parts = result["candidates"][0]["content"]["parts"]
                    if parts and parts[0].get("functionCall"):
                        self.on_event("Antigravity 工具：" + parts[0]["functionCall"]["name"], "")
                    body = json.dumps(result, ensure_ascii=False).encode()
                    status, media, data = 200, "text/event-stream", b"data: " + body + b"\n\n"
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, httpx.HTTPError, OSError,
                TimeoutError, UnicodeError, ValueError, TypeError, AttributeError, RecursionError) as exc:
            self.failure = str(exc) if type(exc) is ValueError else type(exc).__name__
            status = 422
        finally:
            try:
                if not task.cancelling():
                    with contextlib.suppress(OSError, ConnectionError):
                        header = f"HTTP/1.1 {status} Response\r\nContent-Type: {media}\r\nContent-Length: {len(data)}\r\nConnection: close\r\n\r\n"
                        writer.write(header.encode("ascii") + data)
                        await writer.drain()
            finally:
                writer.close()
                self.active.discard(task)


def _private_dir(path):
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.stat(follow_symlinks=False)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise GeminiError("Antigravity 会话目录不是当前用户的私有目录")
    return path


class AntigravityBackend(GeminiBackend):
    def __init__(self, config, *, transport=None):
        super().__init__(config, transport=transport)
        self.binary = Path(config.gemini.agy_bin)
        self._fingerprint = None

    def available(self):
        if not super().available():
            return False
        try:
            item = self.binary.stat(follow_symlinks=False)
            if not stat.S_ISREG(item.st_mode) or item.st_mode & 0o022 or not os.access(self.binary, os.X_OK):
                return False
            identity = (item.st_dev, item.st_ino, item.st_size, item.st_mtime_ns, item.st_ctime_ns)
            if self._fingerprint and self._fingerprint[0] == identity:
                return self._fingerprint[1]
            with self.binary.open("rb") as binary:
                valid = hashlib.file_digest(binary, "sha256").hexdigest() == self.config.gemini.agy_sha256
            self._fingerprint = (identity, valid)
            return valid
        except OSError:
            return False

    def _command(self, scope, home, relay, port, preset, conversation):
        scope_args = scope._command()
        program = scope_args[:scope_args.index("--chdir")]
        program.remove("--unshare-net")
        program += ["--ro-bind", "/etc/ssl/certs", "/etc/ssl/certs",
                    "--ro-bind", str(self.binary), "/opt/agy",
                    "--bind", str(home), "/agy-home",
                    "--chdir", str(scope.cwd), "--", "/opt/agy",
                    "--input-format", "stream-json", "--output-format", "stream-json", "--sandbox",
                    "--mode", "default", "--print-timeout", "10m", "--model", f"{preset.model}-{preset.effort}"]
        if conversation:
            program += ["--conversation", conversation]
        env = {"HOME": "/agy-home", "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "TERM": "dumb",
               "GEMINI_API_KEY": relay.marker, "GOOGLE_GEMINI_BASE_URL": f"http://127.0.0.1:{port}",
               "XDG_CONFIG_HOME": "/agy-home/.config", "XDG_CACHE_HOME": "/agy-home/.cache"}
        return program, env

    async def run(self, run_id, preset, blocks, *, cwd, session, resume, persistent, profile,
                  mounts, outbox, on_event, on_session, system="", max_requests=13):
        if profile == "blind":
            return await super().run(run_id, preset, blocks, cwd=cwd, session=session, resume=False,
                                     persistent=False, profile=profile, mounts=mounts, outbox=outbox,
                                     on_event=on_event, on_session=on_session, system=system, max_requests=max_requests)
        if not self.available() or preset.effort not in GEMINI_EFFORTS.get(preset.model, ()):
            raise GeminiError("Antigravity 程序、凭据或模型档位未通过本机校验")
        if not 1 <= max_requests <= 13:
            raise GeminiError("Antigravity 请求上限无效")
        if any(block.get("type") != "text" or not isinstance(block.get("text"), str) for block in blocks):
            raise GeminiError("Antigravity 候选当前仅支持文本和授权路径，未发送内联图片")
        question = "\n\n".join([system, *(block["text"] for block in blocks)]).strip()
        if not question or SECRET.search(question):
            raise GeminiError("问题为空或含凭据特征，未发给 Antigravity")
        scope = GeminiToolScope(self.config, cwd, profile, mounts, outbox)
        controller = AgyRun()
        self.running[run_id] = controller
        commands = self.config.gemini.agy_commands if profile == "full" else ()
        try:
            with tempfile.TemporaryDirectory(prefix="yinshi-agy-") as temp:
                if persistent:
                    base = _private_dir(self.config.state_dir / "agy-sessions")
                    root = _private_dir(base / hashlib.sha256(session.encode()).hexdigest())
                else:
                    root = Path(temp)
                home = _private_dir(root / "home")
                settings = _private_dir(_private_dir(home / ".gemini") / "antigravity-cli") / "settings.json"
                policy = {"modelProvider": "gemini", "agentMode": "default", "trustedWorkspaces": [str(scope.cwd)],
                          "permissions": {"allow": [f"command({line})" for line in commands],
                                          "deny": ["read_url(*)", "execute_url(*)", "download_url(*)", "mcp(*)"]}}
                fd, setting_stage = tempfile.mkstemp(prefix="settings-", dir=settings.parent)
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as handle:
                        json.dump(policy, handle, ensure_ascii=False)
                    os.replace(setting_stage, settings)
                finally:
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(setting_stage)
                state = root / "session.json"
                conversation = ""
                if resume:
                    entries = self._load_history(state, scope.cwd)
                    if len(entries) != 1 or not isinstance(entries[0], str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{8,128}", entries[0]):
                        raise GeminiError("无法验证 Antigravity 原生会话，拒绝静默新开")
                    conversation = entries[0]
                dialect = AgyProtocol(preset, scope, commands)
                async with self._client() as web:
                    relay = AgyRelay(dialect, web, on_event)
                    relay.remaining = max_requests
                    server = await asyncio.start_server(relay.respond, "127.0.0.1", 0, limit=16 * 1024)
                    try:
                        port = server.sockets[0].getsockname()[1]
                        argv, env = self._command(scope, home, relay, port, preset, conversation)
                        answer, observed = await controller.wait(self._one(argv, env, question, relay))
                        if conversation and observed != conversation:
                            raise GeminiError("Antigravity 未恢复指定会话，拒绝合并")
                    finally:
                        server.close()
                        await relay.shutdown()
                        await server.wait_closed()
                if persistent:
                    self._store_history(state, scope.cwd, [observed])
                on_session(session)
                report = f"Antigravity 原生客户端；已请求本机工具 {len(dialect.issued_tools)} 次。"
                if dialect.missing_version:
                    report += " 有阶段渠道未回报型号；未自动切换模型。"
                return answer + "\n\n" + report
        finally:
            self.running.pop(run_id, None)

    @staticmethod
    async def _one(argv, env, question, relay):
        proc = await asyncio.create_subprocess_exec(
            *argv, env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=3 * 1024 * 1024,
        )
        try:
            async with asyncio.timeout(615):
                frame = {"event": "user", "message": {"content": question}}
                proc.stdin.write((json.dumps(frame, ensure_ascii=False) + "\n").encode())
                await proc.stdin.drain()
                proc.stdin.close()
                result = None
                while line := await proc.stdout.readline():
                    event = json.loads(line)
                    if isinstance(event, dict) and event.get("event") == "result":
                        result = event.get("result")
                code = await proc.wait()
                if relay.failure:
                    raise GeminiError(f"Antigravity 通道拒绝本轮：{relay.failure}；不重放操作")
                if code or not isinstance(result, dict) or result.get("status") != "SUCCESS":
                    raise GeminiError("Antigravity 未返回成功终态；不重放操作")
                answer, session = result.get("response"), result.get("conversation_id")
                if (not isinstance(answer, str) or not answer.strip() or SECRET.search(answer)
                        or not isinstance(session, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{8,128}", session)):
                    raise GeminiError("Antigravity 的答复或会话标识不可核验")
                return answer, session
        except (TimeoutError, OSError, ValueError) as exc:
            raise GeminiError(f"Antigravity 执行未完成：{type(exc).__name__}；不重放操作") from None
        finally:
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
