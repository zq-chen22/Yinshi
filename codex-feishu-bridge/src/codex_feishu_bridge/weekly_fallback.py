from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import time
from pathlib import Path

from .codex_client import CodexAppServer, extract_agent_messages
from .groups import FORMULA_RULE, SECRET
from .models import ActiveTurn, TurnJob

PREFIX = "api:"
LABEL = "Codex · 4Router 备用"
MODEL = "gpt-6.2-sol"
EFFORT = "low"
WEEK_SECONDS = 7 * 86400
KEY_FILE = "weekly-fallback-4router.key"
KEY_ENV = "YINSHI_BACKUP_KEY"
PROFILE = "yinshi-backup"
PROVIDER = "yinshi_backup"
UNKNOWN = "备用任务的结果无法确认。为避免重复操作或计费，未自动重放；请先核对工作区。"


def blocked_week(raw: dict, now: float) -> int | None:
    if raw.get("ordinaryUsageAllowed") is not False:
        return None
    buckets = raw.get("rateLimitsByLimitId")
    main = buckets.get("codex") if isinstance(buckets, dict) and "codex" in buckets else raw.get("rateLimits")
    if not isinstance(main, dict) or main.get("limitId") not in (None, "codex"):
        return None
    if main.get("rateLimitReachedType") not in (None, "rate_limit_reached"):
        return None
    if main.get("spendControlReached") not in (None, False):
        return None
    credits = main.get("credits")
    if credits is not None and (
        not isinstance(credits, dict) or credits.get("hasCredits") is not False
        or credits.get("unlimited") is not False
    ):
        return None
    weeks = [
        window for name in ("primary", "secondary")
        if isinstance(window := main.get(name), dict)
        and window.get("windowDurationMins") == 10080
    ]
    if len(weeks) != 1:
        return None
    reset = weeks[0].get("resetsAt")
    if weeks[0].get("usedPercent") == 100 and type(reset) is int and now < reset <= now + WEEK_SECONDS:
        return reset
    return None


class QuotaGate:
    def __init__(self):
        self._lock = asyncio.Lock()
        self._expires = 0.0
        self._reset: int | None = None
        self._generation = 0

    def invalidate(self):
        self._generation += 1
        self._expires = 0.0
        self._reset = None

    async def reset_if_blocked(self, codex) -> int | None:
        async with self._lock:
            if time.monotonic() < self._expires:
                return self._reset if self._reset and self._reset > time.time() else None
            generation = self._generation
            self._reset = None
            try:
                async with asyncio.timeout(8):
                    account = (await codex.request("account/read", {"refreshToken": False})).get("account")
                    if isinstance(account, dict) and account.get("type") == "chatgpt":
                        quota = await codex.read_rate_limits()
                        if generation == self._generation:
                            self._reset = blocked_week(quota, time.time())
            except (TimeoutError, OSError, RuntimeError, ValueError, AttributeError):
                pass
            ttl = min(20, self._reset - time.time()) if self._reset else 20
            self._expires = time.monotonic() + max(0, ttl)
            return self._reset


def load_key(path: Path) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if (
            not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_uid != os.getuid() or info.st_nlink != 1 or not 0 < info.st_size <= 4096
        ):
            raise ValueError("备用凭据需要由当前用户独占的 0600 普通文件")
        key = handle.read(4097).decode("ascii").strip()
        if not re.fullmatch(r"[A-Za-z0-9._-]{20,512}", key):
            raise ValueError("备用凭据格式无效")
        return key


def private_dir(path: Path) -> Path:
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700 or info.st_uid != os.getuid():
        raise ValueError("备用会话目录不安全")
    return path


def native_config(cwd: Path, outbox: Path, runtime: Path, writable: bool, excluded: tuple[Path, ...]) -> str:
    access = "write" if writable else "read"
    exclusions = "\n".join(f'{json.dumps(str(path))} = "deny"' for path in dict.fromkeys(excluded))
    return f"""model_provider = "{PROVIDER}"
default_permissions = "{PROFILE}"
approval_policy = "never"
web_search = "disabled"
cli_auth_credentials_store = "file"

[shell_environment_policy]
inherit = "none"
exclude = ["{KEY_ENV}"]

[projects.{json.dumps(str(cwd))}]
trust_level = "untrusted"

[permissions.{PROFILE}.filesystem]
":minimal" = "read"
{json.dumps(str(runtime))} = "read"
{json.dumps(str(cwd))} = "{access}"
{json.dumps(str(cwd / ".git"))} = "read"
{json.dumps(str(outbox))} = "{access}"
{exclusions}

[permissions.{PROFILE}.filesystem.":workspace_roots"]
"**/.env" = "deny"
"**/.env.*" = "deny"

[permissions.{PROFILE}.network]
enabled = false

[model_providers.{PROVIDER}]
name = "4Router"
base_url = "https://4router.net/v1"
env_key = "{KEY_ENV}"
wire_api = "responses"
requires_openai_auth = false
request_max_retries = 0
stream_max_retries = 0
"""


class BackupRun:
    def __init__(self, binary, cwd, outbox, home, key, writable, excluded):
        self.home = home
        self.cwd = cwd
        self.key = key
        self.sandbox_type = "workspaceWrite" if writable else "readOnly"
        self.stopped = asyncio.Event()
        self.finished = asyncio.Event()
        self.thread_id = ""
        self.turn_id = ""
        self.on_activity = None
        self.terminals: dict[str, dict] = {}
        self.answers: dict[str, str] = {}
        executable = shutil.which(binary)
        if not executable:
            raise ValueError("找不到已固定的 Codex CLI")
        executable = Path(executable).resolve()
        package_root = Path.home() / ".codex" / "packages" / "standalone" / "releases"
        runtime = (
            executable.parent.parent
            if executable.parent.name == "bin" and executable.parent.parent.parent == package_root
            else executable
        )
        codex_home = private_dir(home / "codex")
        config = codex_home / "config.toml"
        with tempfile.NamedTemporaryFile(dir=codex_home, mode="w", encoding="utf-8", delete=False) as handle:
            handle.write(native_config(cwd, outbox, runtime, writable, excluded))
        Path(handle.name).replace(config)
        self.server = CodexAppServer(
            str(executable), cwd=cwd, inherit_environment=False, log_stderr=False,
            env={
                "HOME": str(home), "CODEX_HOME": str(codex_home), "PATH": "/usr/local/bin:/usr/bin:/bin",
                "LANG": "C.UTF-8", KEY_ENV: key,
            },
            request_timeout=30,
        )
        self.server.add_notification_handler(self.notify)
        self.server.set_server_request_handler(self.handle_request)

    async def handle_request(self, event):
        rpc_id = str(event["id"])
        if event.get("method") == "currentTime/read":
            await self.server.respond_server_request(rpc_id, {"currentTimeAt": int(time.time())})
        else:
            await self.server.respond_server_error(rpc_id, -32601, "Standby does not allow this request")

    async def notify(self, event):
        params = event.get("params") or {}
        method = event.get("method")
        if params.get("threadId") != self.thread_id:
            return
        if method == "turn/completed":
            turn = params["turn"]
            self.terminals[turn["id"]] = turn
            if turn["id"] == self.turn_id:
                self.finished.set()
        if method == "item/completed":
            item = params["item"]
            if item.get("type") == "agentMessage" and item.get("phase") == "final_answer":
                self.answers[params["turnId"]] = str(item.get("text") or "")
        if self.on_activity and params.get("turnId") == self.turn_id and method.startswith("item/"):
            self.on_activity()

    async def run(self, inputs, *, previous, on_thread, message_id, reset_at, on_activity=None):
        tasks = set()
        self.on_activity = on_activity
        try:
            if self.stopped.is_set():
                return "interrupted", "备用任务已在启动前停止。"
            await self.server.start()
            params = {
                "cwd": str(self.cwd), "approvalPolicy": "never",
                "model": MODEL, "modelProvider": PROVIDER,
            }
            response = await self.server.request(
                "thread/resume" if previous else "thread/start",
                dict(params, threadId=previous, excludeTurns=True) if previous else params,
            )
            if (
                response.get("modelProvider") != PROVIDER or response.get("approvalPolicy") != "never"
                or response.get("cwd") != str(self.cwd)
            ):
                raise ValueError("备用线程未使用指定渠道")
            provenance = response.get("activePermissionProfile")
            if not isinstance(provenance, dict) or provenance.get("id") != PROFILE:
                raise ValueError("备用线程权限配置不匹配")
            sandbox = response.get("sandbox") or {}
            if sandbox.get("type") != self.sandbox_type or sandbox.get("networkAccess") is not False:
                raise ValueError("备用线程沙箱不可验证")
            self.thread_id = response["thread"]["id"]
            if previous and self.thread_id != previous:
                raise ValueError("备用线程恢复返回了不同标识")
            if self.stopped.is_set():
                return "interrupted", "备用任务已在提交前停止。"
            if time.time() >= reset_at:
                return "interrupted", "原周额度窗口已到期，未提交至备用渠道。下一条消息将重新核对。"
            reply = await self.server.request(
                "turn/start",
                {
                    "threadId": self.thread_id, "input": inputs, "effort": EFFORT,
                    "clientUserMessageId": message_id,
                },
            )
            self.turn_id = reply["turn"]["id"]
            if self.turn_id in self.terminals:
                self.finished.set()
            tasks = {
                asyncio.create_task(self.finished.wait()),
                asyncio.create_task(self.server.wait_closed()),
                asyncio.create_task(self.stopped.wait()),
            }
            await asyncio.wait(tasks, timeout=1800, return_when=asyncio.FIRST_COMPLETED)
            turn = self.terminals.get(self.turn_id)
            if turn is None:
                with contextlib.suppress(OSError, RuntimeError, TimeoutError):
                    async with asyncio.timeout(8):
                        await self.server.interrupt_turn(self.thread_id, self.turn_id)
                return ("interrupted" if self.stopped.is_set() else "failed"), UNKNOWN
            status = turn.get("status")
            if status != "completed":
                return ("interrupted" if status == "interrupted" else "failed"), UNKNOWN
            _, final = extract_agent_messages(turn)
            answer = final[-1] if final else self.answers.get(self.turn_id, "")
            if not answer:
                history = await self.server.list_turns(self.thread_id, limit=1, items_view="full")
                for persisted in history.get("data", []):
                    if persisted.get("id") == self.turn_id:
                        _, final = extract_agent_messages(persisted)
                        if final:
                            answer = final[-1]
            if not answer:
                return "failed", UNKNOWN
            on_thread(self.thread_id)
            return "completed", answer.replace(self.key, "[已隐藏备用凭据]")
        except (OSError, RuntimeError, TimeoutError, ValueError, KeyError, TypeError):
            return "failed", UNKNOWN
        finally:
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            await self.server.close()


class WeeklyFallbackService:
    def _init_weekly_fallback(self):
        self._weekly_quota = QuotaGate()
        self._backup_runs: dict[str, BackupRun] = {}

    async def _try_weekly_fallback(self, scope, job, runtime):
        message = job.inbox.message
        options = self.config.weekly_fallback
        if (
            not options.allows_chat(message.chat_id)
            or job.inbox.attempts > 1
            or message.app_role != "conversation" or message.chat_type != "group"
            or not message.sender_open_id or message.sender_open_id != self._owner("conversation")
            or not self._authorized(message) or message.attachments or message.parent_id
            or message.message_type != "text" or not message.text.strip() or SECRET.search(message.text)
            or re.search(r"(?i)(?:\b(?:password|secret|token|api[_ -]?key)|密码|密钥)\s*[:=：]", message.text)
            or (message.source_text is not None and message.source_text.strip() != message.text.strip())
        ):
            return False
        binding = self.db.get_binding_by_thread(scope)
        if (
            not job.binding or not binding or binding.sync_state != "ready" or not binding.active
            or binding.chat_id != message.chat_id or binding.cwd != job.binding.cwd
            or binding.app_role != message.app_role
        ):
            return False
        cwd = Path(binding.cwd).resolve()
        if not cwd.is_dir() or not self._allowed_workspace(cwd):
            return False
        actual_home = Path.home()
        state = self.config.state_dir.resolve()
        managed = self.config.managed_workspaces_dir.resolve()
        protected = (
            self.config.config_path.parent.resolve(),
            self.config.inbox_dir.resolve(),
            self.config.outbox_dir.resolve(),
            (state / "weekly-fallback-native").resolve(),
            actual_home / ".codex", actual_home / ".ssh", actual_home / ".claude", actual_home / ".config",
        )
        if (
            actual_home.is_relative_to(cwd) or state.is_relative_to(cwd)
            or (cwd.is_relative_to(state) and not cwd.is_relative_to(managed))
            or any(cwd.is_relative_to(path) or path.is_relative_to(cwd) for path in protected)
        ):
            return False
        key_path = self.config.config_path.parent / KEY_FILE
        try:
            key = load_key(key_path)
        except (OSError, ValueError):
            return False
        reset = await self._weekly_quota.reset_if_blocked(self.codex)
        if not reset or self._group(scope) != "codex":
            return False
        identity = hashlib.sha256(
            json.dumps([scope, binding.chat_id, message.sender_open_id, message.tenant_key, str(cwd), reset]).encode()
        ).hexdigest()[:32]
        session_key = f"weekly-fallback:thread:{identity}"
        digest = hashlib.sha256(message.message_id.encode()).hexdigest()
        turn_id = PREFIX + digest[:32]
        outbox = self.config.outbox_dir / digest[:20]
        try:
            base = private_dir(self.config.state_dir / "weekly-fallback-native")
            home = private_dir(base / identity)
            private_dir(outbox)
            excluded = (
                Path("/proc"), Path("/sys"), actual_home / ".codex" / "auth.json",
                actual_home / ".codex" / "sessions", actual_home / ".codex" / "archived_sessions",
                actual_home / ".ssh",
                actual_home / ".claude", actual_home / ".config", actual_home / ".local" / "share" / "keyrings",
                self.config.config_path.parent, self.config.inbox_dir, base,
            )
            run = BackupRun(
                self.config.codex_bin, cwd, outbox, home, key, runtime.sandbox != "read-only", excluded,
            )
        except (OSError, ValueError):
            return False
        chosen = ("codex", self._group_level(scope), MODEL, EFFORT)
        prompt = {"type": "text", "text": message.text.strip(), "text_elements": []}
        ctx = self._question_context(job, scope, [prompt], selected=chosen)
        guide = {
            "type": "text",
            "text": (
                f"本轮走独立 4Router 备用会话，不含原订阅对话历史。{FORMULA_RULE}"
                f"遵守授权工作区内的项目规则，按需阅读本主题日志 {ctx['log']}；不要直接修改共享日志。"
                f"若有新交付物，请仅写入 {outbox} 并在答复中链接；不得复制旧文件或凭据。"
                "不要访问凭据、使用外部工具代答，或输出代理转发指令。"
            ),
            "text_elements": [],
        }
        record = TurnJob(message.message_id, scope, turn_id, message.app_role, message.chat_id,
                         job.progress_message_id, "accepted")
        if not self.db.claim_weekly_fallback(record, message, ctx, reset, options.max_turns_per_week):
            return False
        active = ActiveTurn(scope, turn_id, message.chat_id, message.app_role, job.progress_message_id)
        active.current_operation = "订阅周额度耗尽；本轮使用单独计费的 4Router 备用渠道"
        self._backup_runs[turn_id] = run
        self._register_active(active)

        def mark_activity():
            active.last_event_monotonic = time.monotonic()

        task = asyncio.create_task(run.run(
            [prompt, guide], previous=self.db.get_setting(session_key, "") or "",
            on_thread=lambda thread: self.db.set_setting(session_key, thread),
            message_id=message.message_id, reset_at=reset, on_activity=mark_activity,
        ))
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=60)
                if not task.done():
                    self.db.renew_thread_lease(scope, self.worker_id, ttl_seconds=300)
            status, answer = await task
        except Exception:
            status, answer = "failed", UNKNOWN
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            self._backup_runs.pop(turn_id, None)
        await self._finish_weekly_fallback(record, active, status, answer)
        return True

    async def _finish_weekly_fallback(self, job, active, status, answer):
        terminal = self.db.group_terminal(job.message_id, {"status": status, "text": answer})
        active.final_text = f"【{LABEL} · {MODEL}】\n" + terminal["text"]
        await self._finalize_turn(active, {"id": job.turn_id, "items": [], "status": terminal["status"]})

    async def _recover_weekly_fallback(self, job):
        if job.turn_id in self._backup_runs or job.turn_id in self._completed_turns:
            return
        active = self._active_by_turn.get(job.turn_id) or ActiveTurn(
            job.thread_id, job.turn_id, job.chat_id, job.app_role, job.progress_message_id,
        )
        self._register_active(active)
        await self._finish_weekly_fallback(job, active, "interrupted", UNKNOWN)
