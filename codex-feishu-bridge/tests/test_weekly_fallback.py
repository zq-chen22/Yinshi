from __future__ import annotations

import asyncio
import hashlib
import time
from dataclasses import replace

import pytest

from codex_feishu_bridge import weekly_fallback as standby
from codex_feishu_bridge.config import WeeklyFallbackConfig, _weekly_fallback_config
from codex_feishu_bridge.db import BridgeDB
from codex_feishu_bridge.models import Attachment, ThreadSummary, TurnJob
from codex_feishu_bridge.service import BridgeService, ScheduledMessage
from test_service import FakeCodex, FakeGateway, incoming, make_config, stage


def quota(reset_at, *, used=100, ordinary=False, minutes=10080, **attributes):
    return {
        "ordinaryUsageAllowed": ordinary,
        "rateLimitsByLimitId": {
            "codex": {
                "limitId": "codex",
                "secondary": {"windowDurationMins": minutes, "usedPercent": used, "resetsAt": reset_at},
                **attributes,
            }
        },
    }


@pytest.mark.parametrize("change", [
    {"used": 99}, {"used": True}, {"used": 101}, {"minutes": 300},
    {"ordinary": True}, {"ordinary": None},
    {"credits": {"hasCredits": True, "unlimited": False}},
    {"credits": {"hasCredits": False, "unlimited": True}}, {"credits": {}},
    {"spendControlReached": True}, {"rateLimitReachedType": "workspace_member_usage_limit_reached"},
    {"primary": {"windowDurationMins": 10080, "usedPercent": 100, "resetsAt": 150}},
])
def test_quota_evidence_fails_closed(change):
    assert standby.blocked_week(quota(150, **change), 100) is None


def test_quota_uses_codex_week_with_future_reset_only():
    assert standby.blocked_week(quota(150), 100) == 150
    assert standby.blocked_week(quota(100), 100) is None
    assert standby.blocked_week(quota("150"), 100) is None
    assert standby.blocked_week(quota(100 + standby.WEEK_SECONDS + 1), 100) is None
    assert standby.blocked_week(
        {"ordinaryUsageAllowed": False, "rateLimits": {"limitId": "unrelated"}}, 100,
    ) is None


class LocalCodex(FakeCodex):
    def __init__(self):
        super().__init__()
        self.account_type = "chatgpt"
        self.account_reads = 0
        self.primary_starts = []
        self.rate_limits = quota(int(time.time()) + 1200)

    async def request(self, method, params):
        assert method == "account/read"
        assert params == {"refreshToken": False}
        self.account_reads += 1
        return {"account": {"type": self.account_type}}

    async def start_turn(self, thread_id, inputs, **kwargs):
        self.primary_starts.append((thread_id, inputs, kwargs))
        return {"id": ""}


@pytest.mark.asyncio
async def test_cli_gate_is_read_only_cached_and_rechecks_when_notified():
    codex = LocalCodex()
    gate = standby.QuotaGate()
    answers = await asyncio.gather(*(gate.reset_if_blocked(codex) for _ in range(3)))
    assert answers[0] and answers == [answers[0]] * 3
    assert codex.account_reads == codex.rate_limit_reads == 1
    codex.rate_limits = quota(int(time.time()) + 1200, used=20, ordinary=True)
    gate.invalidate()
    assert await gate.reset_if_blocked(codex) is None
    codex.account_type = "apiKey"
    gate.invalidate()
    assert await gate.reset_if_blocked(codex) is None
    assert codex.rate_limit_reads == 2


def test_configuration_requires_explicit_enable_allowlist_and_bounded_count():
    assert not _weekly_fallback_config({}).enabled
    for invalid in (
        {"enabled": True},
        {"enabled": "false"},
        {"all_chats": "true"},
        {"enabled": True, "all_chats": True, "chat_ids": ["oc_test"]},
        {"chat_ids": ["*"]},
        {"max_turns_per_week": False},
        {"max_turns_per_week": 100},
        {"key": "no inline credentials"},
    ):
        with pytest.raises(ValueError):
            _weekly_fallback_config(invalid)
    assert _weekly_fallback_config({"enabled": True, "chat_ids": ["oc_test"]}).chat_ids == ("oc_test",)
    assert _weekly_fallback_config({"enabled": True, "all_chats": True}).allows_chat("oc_future")
    assert not _weekly_fallback_config({"all_chats": True}).allows_chat("oc_future")


def test_key_requires_private_regular_file(tmp_path):
    file = tmp_path / standby.KEY_FILE
    file.write_text("a-fake-backup-key-for-qa-only", encoding="ascii")
    file.chmod(0o644)
    with pytest.raises(ValueError):
        standby.load_key(file)
    file.chmod(0o600)
    assert standby.load_key(file).startswith("a-fake")
    link = tmp_path / "link"
    link.symlink_to(file)
    with pytest.raises(OSError):
        standby.load_key(link)
    hardlink = tmp_path / "duplicate"
    hardlink.hardlink_to(file)
    with pytest.raises(ValueError):
        standby.load_key(file)


@pytest.fixture
def bridge(tmp_path, monkeypatch):
    config_home = tmp_path / "config"
    config_home.mkdir()
    cfg = make_config(tmp_path, owner_conversation_open_id="ou_conversation_owner")
    cfg.config_path = config_home / "config.toml"
    cwd = tmp_path / "project"
    cwd.mkdir()
    cfg.allowed_workspace_roots = [cwd, cfg.outbox_dir]
    cfg.weekly_fallback = WeeklyFallbackConfig(True, ("oc_thread",), 2)
    db = BridgeDB(cfg.database_path)
    codex = LocalCodex()
    service = BridgeService(cfg, db, codex, FakeGateway())
    db.upsert_thread(ThreadSummary("thread-1", "受控对话", "", str(cwd), 1, 2, "cli"))
    db.bind_chat("thread-1", "oc_thread")
    file = cfg.config_path.parent / standby.KEY_FILE
    file.write_text("a-fake-backup-key-for-qa-only", encoding="ascii")
    file.chmod(0o600)
    dispatched = []

    class FakeBackup:
        def __init__(self, binary, cwd, outbox, home, key, writable, excluded):
            self.stopped = asyncio.Event()
            self.cwd, self.home, self.outbox, self.writable = cwd, home, outbox, writable

        async def run(self, inputs, *, previous, on_thread, message_id, reset_at, on_activity=None):
            dispatched.append((self, message_id, inputs, previous))
            on_thread("separate-native-thread")
            (self.outbox / "deliverable.txt").write_text("generated only", encoding="utf-8")
            return "completed", f"result for {message_id}\n[file]({self.outbox / 'deliverable.txt'})"

    monkeypatch.setattr(standby, "BackupRun", FakeBackup)
    yield service, codex, dispatched
    db.close()


def job_for(service, message):
    return ScheduledMessage(
        stage(service.db, message), service.db.get_binding_by_thread("thread-1"), "",
        message.app_role, message.chat_id,
    )


def drain(service):
    pending = []
    while (item := service.db.claim_outbox("delivery")) is not None:
        pending.append(item)
        service.db.complete_outbox(item.outbox_key)
    return pending


@pytest.mark.asyncio
async def test_host_wide_opt_in_covers_existing_and_later_bound_chats(bridge):
    service, codex, dispatched = bridge
    existing = service.db.get_binding_by_thread("thread-1")
    service.config.weekly_fallback = _weekly_fallback_config(
        {"enabled": True, "all_chats": True, "max_turns_per_week": 4}
    )
    future_workspace = service.config.managed_workspaces_dir / "new-workspace"
    future_workspace.mkdir()
    service.config.allowed_workspace_roots.append(service.config.managed_workspaces_dir)
    for scope, chat in (("thread-1", "oc_thread"), ("thread-future", "oc_future")):
        if scope != existing.thread_id:
            service.db.upsert_thread(ThreadSummary(scope, "新群", "", str(future_workspace), 3, 4, "cli"))
            service.db.bind_chat(scope, chat)
        message = incoming(f"om_test_{scope}", chat_id=chat)
        job = ScheduledMessage(stage(service.db, message), service.db.get_binding_by_thread(scope),
                               "", message.app_role, chat)
        await service._execute_job(scope, job)
    assert len(dispatched) == 2 and not codex.primary_starts
    assert dispatched[0][0].home != dispatched[1][0].home
    texts = {item.receive_id: item.reply_to_message_id for item in drain(service) if item.msg_type == "text"}
    assert texts == {"oc_thread": "om_test_thread-1", "oc_future": "om_test_thread-future"}


@pytest.mark.asyncio
async def test_host_wide_opt_in_does_not_grant_access_to_private_state(bridge):
    service, codex, dispatched = bridge
    service.config.weekly_fallback = _weekly_fallback_config({"enabled": True, "all_chats": True})
    service.config.allowed_workspace_roots.append(service.config.state_dir)
    for scope, cwd in (
        ("thread-inbox", service.config.inbox_dir),
        ("thread-state", service.config.state_dir),
    ):
        chat = f"oc_{scope}"
        service.db.upsert_thread(ThreadSummary(scope, "unsafe working directory", "", str(cwd), 3, 4, "cli"))
        service.db.bind_chat(scope, chat)
        message = incoming(f"om_test_{scope}", chat_id=chat)
        job = ScheduledMessage(stage(service.db, message), service.db.get_binding_by_thread(scope),
                               "", message.app_role, chat)
        assert not await service._try_weekly_fallback(scope, job, service._runtime_settings(scope))
    assert not dispatched and not codex.account_reads


@pytest.mark.asyncio
async def test_same_group_reply_journal_and_idempotency_then_recovers(bridge):
    service, codex, dispatched = bridge
    first = job_for(service, incoming("om_paid_first", text="first task"))
    await service._execute_job("thread-1", first)
    await service._execute_job("thread-1", first)
    second = job_for(service, incoming("om_paid_second", text="next task"))
    await service._execute_job("thread-1", second)
    assert [item[1] for item in dispatched] == ["om_paid_first", "om_paid_second"]
    assert dispatched[0][0].home == dispatched[1][0].home
    assert dispatched[0][3] == "" and dispatched[1][3] == "separate-native-thread"
    assert not codex.primary_starts
    assert not codex.setting_updates
    assert service.db.inbox_state("om_paid_first") == "done"
    replies = drain(service)
    text = [item for item in replies if item.msg_type == "text"]
    assert {item.reply_to_message_id for item in text} == {"om_paid_first", "om_paid_second"}
    assert len(text) == 2
    assert all(item.receive_id == "oc_thread" and standby.LABEL in str(item.content) for item in text)
    assert len([item for item in replies if item.msg_type == "local_file"]) == 2
    log = (dispatched[0][0].cwd / "vibe_log" / "受控对话.md").read_text(encoding="utf-8")
    assert "codex-api" in log and "first task" in log and "next task" in log

    blocked = job_for(service, incoming("om_over_paid_cap"))
    await service._execute_job("thread-1", blocked)
    assert len(dispatched) == 2
    assert codex.primary_starts[-1][2]["client_message_id"] == "om_over_paid_cap"
    assert service.db.group_question("om_over_paid_cap", "oc_thread", "conversation")["model"] != standby.MODEL
    codex.rate_limits = quota(int(time.time()) + 1200, used=1, ordinary=True)
    await service._on_codex_notification({"method": "account/rateLimits/updated"})
    after = job_for(service, incoming("om_after_recovery"))
    await service._execute_job("thread-1", after)
    assert len(dispatched) == 2
    assert codex.primary_starts[-1][2]["client_message_id"] == "om_after_recovery"


@pytest.mark.parametrize("mutation", [
    {"chat_id": "oc_other"}, {"open_id": "ou_other"},
    {"chat_type": "p2p"}, {"text": "API key: do not transmit"},
    {"role": "admin"}, {"tenant_key": ""},
])
@pytest.mark.asyncio
async def test_disallowed_messages_do_not_even_query_quota(bridge, mutation):
    service, codex, dispatched = bridge
    job = job_for(service, incoming("om_ineligible", **mutation))
    assert not await service._try_weekly_fallback("thread-1", job, service._runtime_settings("thread-1"))
    assert not dispatched and not codex.account_reads


@pytest.mark.asyncio
async def test_disabled_attachment_and_quote_are_never_sent(bridge):
    service, codex, dispatched = bridge
    runtime = service._runtime_settings("thread-1")
    image = incoming("om_image")
    image.attachments.append(Attachment("image", "unread", "om_image"))
    for message in (
        image,
        replace(incoming("om_quoted"), parent_id="other-message"),
        replace(incoming("om_augmented"), source_text="actual pre-merge source"),
    ):
        assert not await service._try_weekly_fallback("thread-1", job_for(service, message), runtime)
    service.config.weekly_fallback = WeeklyFallbackConfig()
    plain = job_for(service, incoming("om_disabled"))
    assert not await service._try_weekly_fallback("thread-1", plain, runtime)
    assert not dispatched and not codex.account_reads


@pytest.mark.asyncio
async def test_restart_keeps_durable_result_or_reports_uncertain_without_replay(bridge):
    service, codex, dispatched = bridge
    for message_id, previous_result in [("om_crashed", None), ("om_saved", "saved answer")]:
        job = job_for(service, incoming(message_id))
        context = service._question_context(job, "thread-1", [], selected=("codex", "default", standby.MODEL, standby.EFFORT))
        synthetic = "api:" + hashlib.sha256(message_id.encode()).hexdigest()[:32]
        record = TurnJob(message_id, "thread-1", synthetic, "conversation", "oc_thread", "", "accepted")
        assert service.db.claim_weekly_fallback(record, job.inbox.message, context, int(time.time()) + 1200, 3)
        if previous_result:
            service.db.group_terminal(message_id, {"text": previous_result, "status": "completed"})
    await service._recover_turn_jobs(startup=True)
    await service._recover_turn_jobs(startup=True)
    assert not dispatched and not codex.primary_starts
    replies = {item.reply_to_message_id: str(item.content) for item in drain(service) if item.msg_type == "text"}
    assert standby.UNKNOWN in replies["om_crashed"]
    assert "saved answer" in replies["om_saved"]


@pytest.mark.asyncio
async def test_stop_signals_only_the_standby_and_previously_claimed_primary_is_not_paid(bridge, monkeypatch):
    service, codex, dispatched = bridge
    started = asyncio.Event()

    async def blocking_run(self, *args, **kwargs):
        started.set()
        await self.stopped.wait()
        return "interrupted", "stopped fixture"

    monkeypatch.setattr(standby.BackupRun, "run", blocking_run)
    first = job_for(service, incoming("om_to_stop"))
    pending = asyncio.create_task(service._execute_job("thread-1", first))
    await asyncio.wait_for(started.wait(), timeout=2)
    await service._interrupt_engine(service._current_active_turn("thread-1"))
    await asyncio.wait_for(pending, timeout=2)
    assert not codex.interrupted and not codex.primary_starts
    assert "stopped fixture" in str(drain(service)[0].content)

    retry = job_for(service, incoming("om_retry"))
    retry.inbox.attempts = 2
    await service._execute_job("thread-1", retry)
    assert codex.primary_starts[-1][2]["client_message_id"] == "om_retry"
