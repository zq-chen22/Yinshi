from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
from pathlib import Path

import httpx
import pytest

from codex_feishu_bridge.api_quota import ApiQuotaStatus
from codex_feishu_bridge.config import GeminiConfig
from codex_feishu_bridge.gemini_actions import RESULT_PREFIX, parse_action
from codex_feishu_bridge.gemini_preflight import verify
from codex_feishu_bridge.gemini_runner import GeminiError, load_gemini_key
from codex_feishu_bridge.gemini_tools import GeminiToolScope
from codex_feishu_bridge.group_service import gemini_consult_authorized
from codex_feishu_bridge.groups import B_GROUP
from codex_feishu_bridge.models import ActiveTurn, TurnJob
from codex_feishu_bridge.service import BridgeService
from test_model_groups import job_for
from test_profile_commands import service_for_test
from test_service import incoming, stage


pytestmark = pytest.mark.asyncio
TOKEN = "sk-" + "fixture_not_a_real_token_1"
requires_bwrap = pytest.mark.skipif(not shutil.which("bwrap"), reason="requires Linux bubblewrap")


def normal(model, *parts, finish="STOP"):
    return httpx.Response(200, json={
        "modelVersion": model,
        "candidates": [{"finishReason": finish, "content": {"role": "model", "parts": list(parts)}}],
    })


def catalog():
    return httpx.Response(200, json={"models": [
        {"name": "models/" + preset.model, "supportedGenerationMethods": ["generateContent"]}
        for preset in B_GROUP.values()
    ] + [{"name": "models/other-unconfigured"}]})


async def forbidden_codex(*args, **kwargs):
    pytest.fail("B 组不应发起 Codex 推理或余额请求")


def candidate(tmp_path, *, tools=False, handler=None, protocol="native"):
    service, db, codex, gateway = service_for_test(tmp_path)
    cfg = service.config
    cfg.config_path = tmp_path / "config" / "bridge.toml"
    cfg.config_path.parent.mkdir()
    cfg.gemini = GeminiConfig(enabled=True, workspace_tools=tools, tool_protocol=protocol)
    service._init_groups()
    codex.start_turn = codex.start_thread = codex.read_rate_limits = forbidden_codex
    service.gemini.key_path.write_text(TOKEN)
    service.gemini.key_path.chmod(0o600)
    service.gemini.transport = httpx.MockTransport(handler or (lambda req: catalog()))
    return service, db, codex, gateway


async def test_b_picker_switch_effort_permissions_and_isolation(tmp_path):
    service, db, codex, gateway = candidate(tmp_path)
    service._codex_online = False
    service._runtime_compatibility_error = "Codex not running"
    service.claude.available = lambda: False

    async def send(mid, text, **kwargs):
        message = incoming(mid, text=text, **kwargs)
        await service._route_incoming(stage(db, message))
        assert db.inbox_state(mid) == "done"

    await send("menu", "/model")
    card = json.dumps(gateway.cards[-1]["card"], ensure_ascii=False)
    assert "Neon · 默认 / high" in card and "Carbon · 高级 / high" in card
    await send("scope-neon", "B组默认")
    assert service._claude_profile("thread-1") == B_GROUP["default"]
    assert service._group("random-thread") == "codex"
    await send("effort", "!推理 xhigh")
    assert service._claude_profile("thread-1").effort == "xhigh"
    await send("bad-carbon", "/model b:gemini-4-carbon xhigh")
    assert "未修改" in gateway.texts[-1]["text"]
    assert service._claude_profile("thread-1").effort == "xhigh"
    await send("carbon", "B组高级")
    assert service._claude_profile("thread-1") == B_GROUP["advanced"]
    await send("no-fast", "/fast")
    assert "未修改" in gateway.texts[-1]["text"]
    await send("deny-permissions", "/permissions full-access")
    assert "默认禁用" in gateway.texts[-1]["text"]
    await send("settings", "/permissions readonly")
    assert service._runtime_settings("thread-1").sandbox == "read-only"
    await send("global", "全部B组默认")
    assert service._group("admin") == service._group("random-thread") == "b"
    assert not codex.started_threads and not codex.setting_updates
    db.close()


async def test_disabled_b_commands_are_not_forwarded(tmp_path):
    service, db, codex, gateway = service_for_test(tmp_path)
    codex.start_turn = codex.start_thread = forbidden_codex
    for cmd in ("B组默认", "全部B组高级", "/model b:gemini-4-neon"):
        await service._route_incoming(stage(db, incoming(cmd, text=cmd)))
        assert "未启用" in gateway.texts[-1]["text"]
        assert db.inbox_state(cmd) == "done"
    assert not codex.started_threads
    db.close()


@requires_bwrap
async def test_b_full_feishu_receipt_tool_history_resume_and_no_codex(tmp_path):
    requests = []
    tool = {"functionCall": {"name": "write_file", "args": {}, "id": "test-call"}, "thoughtSignature": "opaque-model-token"}
    delivery = "deliverable.txt"

    def provider(request):
        if request.method == "GET":
            return catalog()
        assert request.url.host == "penguinapi.org" and request.headers["x-goog-api-key"] == TOKEN
        body = json.loads(request.content)
        requests.append(body)
        assert body["generationConfig"]["thinkingConfig"]["thinkingLevel"] == "HIGH"
        if len(requests) == 1:
            return normal(B_GROUP["default"].model, tool)
        if len(requests) == 2:
            assert body["contents"][-2]["parts"] == [tool]
            reply = body["contents"][-1]["parts"][0]["functionResponse"]
            assert reply == {"id": "test-call", "name": "write_file", "response": {"written": 8}}
            return normal(B_GROUP["default"].model, {"text": f"验收通过。[结果]({out_path})"})
        assert len(body["contents"]) == 3 and "ONE_TEST" in str(body["contents"][0])
        assert "opaque-model-token" not in json.dumps(body)
        return normal(B_GROUP["advanced"].model, {"text": "RESUMED"})

    service, db, codex, gateway = candidate(tmp_path, tools=True, handler=provider)
    out_path = service.config.outbox_dir / hashlib.sha256(b"first").hexdigest()[:20] / delivery
    tool["functionCall"]["args"] = {"path": str(out_path), "text": "OK_LOCAL"}
    service._codex_online = False
    await service._route_incoming(stage(db, incoming("switch", text="b组默认")))
    await service._execute_job("thread-1", job_for(service, db, tmp_path, "first", "ONE_TEST"))
    terminal = db.claude_terminal("first")
    assert terminal["status"] == "completed", terminal
    assert out_path.read_text() == "OK_LOCAL"
    assert "收到 1 项" in terminal["text"]
    assert db._conn.execute("SELECT COUNT(*) FROM outbox_messages WHERE msg_type='local_file'").fetchone()[0] == 1
    log = Path(db.group_question("first", "oc_thread", "conversation")["log"])
    assert "gemini-4-neon" in log.read_text()
    assert not codex.started_threads
    saved = list((service.config.state_dir / "gemini-sessions").glob("*.json"))
    assert len(saved) == 1 and saved[0].stat().st_mode & 0o777 == 0o600
    rebuilt = BridgeService(service.config, db, codex, gateway)
    rebuilt.gemini.transport = httpx.MockTransport(provider)
    await rebuilt._route_incoming(stage(db, incoming("advanced", text="B组高级")))
    await rebuilt._execute_job("thread-1", job_for(rebuilt, db, tmp_path, "later", "继续"))
    assert "RESUMED" in db.claude_terminal("later")["text"]
    assert "gemini-4-carbon" in log.read_text()
    assert not db.get_setting("gemini-session:b:random-thread", "")
    assert not codex.started_threads
    db.close()


@requires_bwrap
async def test_b_readonly_and_external_paths_are_not_writable(tmp_path):
    service, db, _, _ = candidate(tmp_path, tools=True)
    work = tmp_path / "work"
    work.mkdir()
    (work / "name.txt").write_text("PROJECT")
    external = tmp_path / "outer.txt"
    external.write_text("OUTSIDE")
    (work / "link").symlink_to(external)
    scope = GeminiToolScope(service.config, work, "read-only", [], None)
    assert (await scope.execute("read_file", {"path": "name.txt"}))["text"] == "PROJECT"
    assert all("error" in result for result in [
        await scope.execute("read_file", {"path": "link"}),
        await scope.execute("write_file", {"path": "name.txt", "text": "OTHER"}),
        await scope.execute("run_shell", {"command": "pwd"}),
    ])
    assert (work / "name.txt").read_text() == "PROJECT" and external.read_text() == "OUTSIDE"
    db.close()


@requires_bwrap
async def test_tool_sandbox_discards_host_environment_and_protects_journal(tmp_path, monkeypatch):
    service, db, _, _ = candidate(tmp_path, tools=True)
    work = tmp_path / "work"
    journal = work / "vibe_log"
    journal.mkdir(parents=True)
    path = journal / "journal.md"
    path.write_text("original")
    monkeypatch.setenv("FIXTURE_HOST_PRIVATE", "host-only")
    scope = GeminiToolScope(service.config, work, "full", [], None)
    result = await scope.execute("run_shell", {"command": "printf '%s' \"${FIXTURE_HOST_PRIVATE:-unset}\""})
    assert result["output"] == "unset"
    result = await scope.execute("run_shell", {"command": "printf replacement > vibe_log/journal.md"})
    assert result["exit_code"] != 0 and path.read_text() == "original"
    db.close()


async def test_image_payload_and_no_tools_in_text_mode(tmp_path):
    def provider(req):
        body = json.loads(req.content)
        assert "tools" not in body
        assert body["contents"][0]["parts"][1] == {
            "inlineData": {"mimeType": "image/jpeg", "data": "/9j/2Q=="},
        }
        return normal(B_GROUP["default"].model, {"text": "IMAGE_FIXTURE_OK"})

    service, db, _, _ = candidate(tmp_path, handler=provider)
    answer = await service.gemini.run("image", B_GROUP["default"], [
        {"type": "text", "text": "图像占位测试"},
        {"type": "image", "source": {"media_type": "image/jpeg", "data": "/9j/2Q=="}},
    ], cwd=tmp_path, session="image", resume=False, persistent=False, profile="read-only",
        mounts=[], outbox=None, on_session=lambda _: None, on_event=lambda *_: None)
    assert "IMAGE_FIXTURE_OK" in answer and "未执行本机工具" in answer
    db.close()


async def test_recovery_does_not_replay_ambiguous_gemini_request(tmp_path):
    def forbidden_request(_):
        pytest.fail("未确认请求不可自动重放")

    service, db, codex, gateway = candidate(tmp_path, handler=forbidden_request)
    job_for(service, db, tmp_path, "disconnected", "只执行一次")
    assert db.mark_incoming_dispatching("disconnected")
    db.complete_incoming("disconnected")
    persisted = TurnJob("disconnected", "thread-1", "gm:once", "conversation", "oc_thread", None, "accepted")
    db.upsert_turn_job(persisted)
    service._codex_online = False
    await service._recover_turn_jobs(startup=True)
    assert db.list_recoverable_turn_jobs() == []
    rows = db._conn.execute("SELECT content_json FROM outbox_messages").fetchall()
    assert any("Gemini" in row[0] and "未重放" in row[0] for row in rows)
    assert not codex.started_threads
    db.close()


@pytest.mark.parametrize("failure", ["nested_limit", "redirect", "wrong_model", "truncated", "tool_without_permission", "plaintext"])
async def test_gateway_failures_do_not_replay_or_create_history(tmp_path, failure):
    calls = []
    expected = B_GROUP["default"]

    def provider(request):
        calls.append(request.url.host)
        return {
            "nested_limit": httpx.Response(200, json={"error": {"code": "rate_limit_exceeded"}}),
            "redirect": httpx.Response(302, headers={"Location": "https://example.com"}),
            "wrong_model": normal("gemini-other", {"text": "wrong"}),
            "truncated": normal(expected.model, {"text": "prefix"}, finish="MAX_TOKENS"),
            "tool_without_permission": normal(expected.model, {"functionCall": {"name": "run_shell", "args": {"command": "pwd"}}}),
            "plaintext": httpx.Response(200, text="not json"),
        }[failure]

    service, db, _, _ = candidate(tmp_path, handler=provider)
    finished = []
    with pytest.raises(GeminiError):
        await service.gemini.run("bad", expected, [{"type": "text", "text": "OK?"}],
            cwd=tmp_path, session="bad", resume=False, persistent=True, profile="read-only",
            mounts=[], outbox=None, on_event=lambda *_: None, on_session=finished.append)
    assert calls == ["penguinapi.org"] and not finished
    assert not list((service.config.state_dir / "gemini-sessions").glob("*.json"))
    db.close()


@pytest.mark.parametrize("stop", [True, False])
async def test_native_generation_stop_or_steer(tmp_path, stop):
    requests = []
    entered = asyncio.Event()

    async def provider(req):
        requests.append(json.loads(req.content))
        if len(requests) == 1:
            entered.set()
            await asyncio.Future()
        return normal(B_GROUP["default"].model, {"text": "STEERED"})

    service, db, _, _ = candidate(tmp_path, handler=provider)
    task = asyncio.create_task(service.gemini.run(
        "in-progress", B_GROUP["default"], [{"type": "text", "text": "initial"}],
        cwd=tmp_path, session="steer", resume=False, persistent=False, profile="read-only",
        mounts=[], outbox=None, on_event=lambda *_: None, on_session=lambda *_: None,
    ))
    await asyncio.wait_for(entered.wait(), 3)
    control = service.gemini.running["in-progress"]
    if stop:
        control.stop()
        with pytest.raises(GeminiError, match="按要求停止"):
            await asyncio.wait_for(task, 3)
        assert len(requests) == 1
    else:
        assert control.steer([{"type": "text", "text": "补充"}])
        assert "STEERED" in await asyncio.wait_for(task, 3)
        assert requests[-1]["contents"] == [{"role": "user", "parts": [{"text": "initial"}, {"text": "补充"}]}]
    assert not service.gemini.running
    db.close()


async def test_quota_is_cached_authenticated_only_at_usage_and_private(tmp_path):
    seen = []

    def provider(req):
        seen.append((req.url.path, req.headers.get("Authorization")))
        if req.url.path == "/api/status":
            return httpx.Response(200, json={"data": {"quota_per_unit": 500000}})
        return httpx.Response(200, json={"data": {
            "object": "token_usage", "unlimited_quota": True, "total_available": -30,
            "total_used": 625000, "expires_at": 0,
        }})

    service, db, codex, gateway = candidate(tmp_path)
    quota = ApiQuotaStatus("https://penguinapi.org", lambda: TOKEN, "Asia/Shanghai", transport=httpx.MockTransport(provider))
    service._api_quota["b"] = quota
    db.set_runtime_config("thread-1", "model_group", "b", message_id="quota-setup")
    binding = db.get_binding_by_thread("thread-1")
    member = incoming("member-status", text="/status", open_id="member")
    assert "私聊展示" in await service._bridge_status("thread-1", binding, member)
    assert not seen
    db.set_setting("owner_chat_id:conversation", "oc_owner_dm")
    for mid in ("one", "two"):
        await service._route_incoming(stage(db, incoming(mid, text="/status")))
        assert "数值不在群内披露" in gateway.texts[-1]["text"]
        private = gateway.texts[-2]
        assert private["receive_id"] == "oc_owner_dm"
        assert "1.25 站内余额单位" in private["text"] and "不代表余额无限" in private["text"]
        assert TOKEN not in private["text"] and "钱包余额及充值换算" in private["text"]
    assert set(seen) == {("/api/usage/token/", f"Bearer {TOKEN}"), ("/api/status", None)}
    assert len(seen) == 2 and not codex.started_threads
    db.close()


async def test_quota_failure_does_not_forward_credentials_to_other_origin():
    seen = []

    def provider(req):
        seen.append(req.url.host)
        if req.url.path == "/api/status":
            return httpx.Response(200, text="non-json")
        return httpx.Response(307, headers={"Location": "https://example.com/api/usage/token"})

    api = ApiQuotaStatus("https://penguinapi.org", lambda: TOKEN, "UTC", transport=httpx.MockTransport(provider))
    assert "暂未读到" in await api.render()
    assert seen == ["penguinapi.org", "penguinapi.org"]


@pytest.mark.parametrize("explicit,expected", [(True, ["b"]), (False, ["codex", "c"])])
async def test_b_consult_integrates_with_scoped_original_and_dedup(tmp_path, explicit, expected):
    service, db, _, _ = candidate(tmp_path)
    old = job_for(service, db, tmp_path, "orig", "这是合成原题")
    service._question_inputs(old, "thread-1", [])
    db.complete_incoming("orig")
    control = job_for(service, db, tmp_path, "control",
                      "请让 B 组独立回答" if explicit else "请双方一起回答", parent="orig")
    ctx, _ = service._question_inputs(control, "thread-1", [])
    action = json.dumps(dict(yinshi_consult=ctx["nonce"], target="b" if explicit else "all",
                             tier="same", source="quoted"))
    active = ActiveTurn("thread-1", "consult-here", "oc_thread", final_text=action)
    db.upsert_turn_job(TurnJob("control", active.thread_id, active.turn_id, "conversation", "oc_thread", None, "accepted"))
    called = []

    async def mock_reply(group, preset, question, source, turn):
        assert question == "这是合成原题" and tier_for(group, preset)
        called.append(group)
        return "测试回答"

    def tier_for(group, preset):
        return group != "b" or preset == B_GROUP["default"]

    service._blind_answer = mock_reply
    for _ in range(2):
        active.final_text = action
        assert await service._group_final(active, "completed")
    assert called == expected
    db.close()


@pytest.mark.parametrize("question,allowed", [
    ("请让 B 组独立回答：合成题", True),
    ("请三组一起回答", True),
    ("请不要让 B 组回答", False),
    ("请只让其他组做交叉验证。\n请让 B 组独立回答", False),
    ("讨论 Gemini 的质量；请 C 组回答。", False),
    ("请做高级交叉验证", False),
])
async def test_b_consult_requires_explicit_user_authorization(question, allowed):
    assert gemini_consult_authorized(question) is allowed


async def test_key_permissions_and_symlink_are_rejected(tmp_path):
    path = tmp_path / "secret"
    path.write_text(TOKEN)
    path.chmod(0o644)
    with pytest.raises(GeminiError, match="私有"):
        load_gemini_key(path)
    path.chmod(0o600)
    symlink = tmp_path / "link"
    symlink.symlink_to(path)
    with pytest.raises(OSError):
        load_gemini_key(symlink)
    assert load_gemini_key(path) == TOKEN


@requires_bwrap
async def test_live_preflight_requires_observed_read_write_and_receipt(tmp_path):
    observed = []

    def provider(request):
        if request.method == "GET":
            return catalog()
        model = request.url.path.rsplit("/", 1)[1].split(":", 1)[0]
        body = json.loads(request.content)
        observed.append(model)
        contents = body["contents"]
        if len(contents) == 1:
            assert "B-PREFLIGHT-" not in str(contents)
            return normal(model, {"functionCall": {"name": "read_file", "args": {"path": "challenge.txt"}}})
        if len(contents) == 3:
            marker = contents[-1]["parts"][0]["functionResponse"]["response"]["text"]
            return normal(model, {"functionCall": {
                "name": "write_file", "args": {"path": "result.txt", "text": marker},
            }})
        assert contents[-1]["parts"][0]["functionResponse"]["response"]["written"] > 30
        marker = contents[-2]["parts"][0]["functionCall"]["args"]["text"]
        return normal(model, {"text": marker})

    service, db, _, _ = candidate(tmp_path, tools=True, handler=provider)
    receipt = await verify(service.gemini)
    assert receipt["ok"] and len(observed) == 6
    assert "B-PREFLIGHT-" not in json.dumps(receipt)
    db.close()


async def test_preflight_does_not_accept_catalog_and_text(tmp_path):
    def fake_provider(request):
        if request.method == "GET":
            return catalog()
        model = request.url.path.rsplit("/", 1)[1].split(":", 1)[0]
        return normal(model, {"text": "I have read the challenge file and received a write receipt."})

    service, db, _, _ = candidate(tmp_path, tools=True, handler=fake_provider)
    receipt = await verify(service.gemini)
    assert not receipt["ok"] and all(row["requests"] == 1 for row in receipt["results"])
    db.close()


@requires_bwrap
async def test_structured_protocol_preflight_on_both_tiers(tmp_path):
    issued_tickets = set()
    responses = {}

    def provider(request):
        if request.method == "GET":
            return catalog()
        model = request.url.path.rsplit("/", 1)[1].split(":", 1)[0]
        body = json.loads(request.content)
        config = body["generationConfig"]
        assert "tools" not in body and config["responseMimeType"] == "application/json"
        schema = config["responseJsonSchema"]
        assert "run_shell" not in schema["properties"]["action"]["enum"]
        content = body["contents"]
        ticket, = schema["properties"]["ticket"]["enum"]
        assert ticket not in issued_tickets
        issued_tickets.add(ticket)
        reply = {"ticket": ticket, "action": "read_file", "path": "challenge.txt", "text": ""}
        if len(content[-1]["parts"]) > 1:
            assert len(content) == 1
            text = content[-1]["parts"][-1]["text"]
            assert text.startswith(RESULT_PREFIX)
            tool = json.loads(text.removeprefix(RESULT_PREFIX))
            if tool["name"] == "read_file":
                challenge = tool["response"]["text"]
                responses[model] = challenge
                reply.update(action="write_file", path="result.txt", text=challenge)
            else:
                assert tool["name"] == "write_file" and tool["response"]["written"] > 30
                reply.update(action="final", path="", text=responses[model])
        result = normal(model, {"text": json.dumps(reply)})
        if reply["action"] != "read_file":
            packet = result.json()
            packet.pop("modelVersion")
            return httpx.Response(200, json=packet)
        return result

    service, db, _, _ = candidate(tmp_path, tools=True, handler=provider, protocol="structured")
    proof = await verify(service.gemini)
    assert proof["ok"] and len(issued_tickets) == 6 and len(responses) == 2
    assert all(row["model_version_missing_hops"] == 2 for row in proof["results"])
    db.close()


@pytest.mark.parametrize("response", [
    '[{"ticket":"fresh","action":"read_file","path":"a.txt","text":""}]',
    '{"ticket":"old","action":"read_file","path":"a.txt","text":""}',
    '{"ticket":"fresh","action":"read_file","path":"a.txt","path":"b.txt","text":""}',
    '{"ticket":"fresh","action":"run_shell","path":"","text":"pwd"}',
    '{"ticket":"fresh","action":"write_file","path":"a.txt","text":"forbidden"}',
    'ordinary prose {"ticket":"fresh","action":"read_file","path":"a.txt","text":""}',
    '{"ticket":"fresh","action":"read_file","path":"a.txt","text":"extra"}',
])
async def test_structured_protocol_rejects_stale_wrapped_or_unauthorized_actions(response):
    with pytest.raises(ValueError):
        parse_action([{"text": response}], {"read_file", "run_shell"}, "fresh")


@requires_bwrap
async def test_structured_protocol_refuses_output_without_reported_model(tmp_path):
    def provider(request):
        body = json.loads(request.content)
        ticket, = body["generationConfig"]["responseJsonSchema"]["properties"]["ticket"]["enum"]
        part = {"text": json.dumps(dict(ticket=ticket, action="write_file", path="target.txt", text="unsafe"))}
        return httpx.Response(200, json={
            "candidates": [{"finishReason": "STOP", "content": {"parts": [part]}}]
        })

    service, db, _, _ = candidate(tmp_path, tools=True, handler=provider, protocol="structured")
    work = tmp_path / "work"
    work.mkdir()
    with pytest.raises(GeminiError, match="网关回报所选模型"):
        await service.gemini.run("structured", B_GROUP["default"], [{"type": "text", "text": "test"}],
            cwd=work, session="", resume=False, persistent=False, profile="full",
            mounts=[], outbox=None, on_event=lambda *_: None, on_session=lambda *_: None)
    assert not (work / "target.txt").exists()
    db.close()


@requires_bwrap
async def test_unknown_model_final_cannot_delegate(tmp_path):
    def provider(request):
        body = json.loads(request.content)
        ticket, = body["generationConfig"]["responseJsonSchema"]["properties"]["ticket"]["enum"]
        action = json.dumps({"yinshi_consult": "nonce", "source": "current", "target": "all", "tier": "same"})
        reply = {"ticket": ticket, "action": "final", "path": "", "text": action}
        return httpx.Response(200, json={
            "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": json.dumps(reply)}]}}]
        })

    service, db, _, _ = candidate(tmp_path, tools=True, handler=provider, protocol="structured")
    work = tmp_path / "work"
    work.mkdir()
    answer = await service.gemini.run("final", B_GROUP["default"], [{"type": "text", "text": "test"}],
        cwd=work, session="", resume=False, persistent=False, profile="full",
        mounts=[], outbox=None, on_event=lambda *_: None, on_session=lambda _: None)
    assert "未执行本机工具" in answer and "未在每个回复中回报模型版本" in answer
    with pytest.raises(ValueError):
        json.loads(answer)
    db.close()


@requires_bwrap
async def test_structured_protocol_delivers_through_bridge(tmp_path):
    def provider(request):
        if request.method == "GET":
            return catalog()
        body = json.loads(request.content)
        ticket, = body["generationConfig"]["responseJsonSchema"]["properties"]["ticket"]["enum"]
        last = body["contents"][-1]["parts"][-1]["text"]
        if last.startswith(RESULT_PREFIX):
            assert json.loads(last.removeprefix(RESULT_PREFIX))["response"]["written"] == 6
            fields = dict(action="final", path="", text=f"[结果]({output})")
        else:
            fields = dict(action="write_file", path=str(output), text="PASSED")
        return normal(B_GROUP["default"].model, {"text": json.dumps(dict(ticket=ticket, **fields))})

    service, db, _, gateway = candidate(tmp_path, tools=True, handler=provider, protocol="structured")
    output = service.config.outbox_dir / hashlib.sha256(b"json-b-output").hexdigest()[:20] / "probe.txt"
    await service._route_incoming(stage(db, incoming("switch-structured", text="B组默认")))
    job = job_for(service, db, tmp_path, "json-b-output", "生成测试交付物")
    await service._execute_job("thread-1", job)
    assert output.read_text() == "PASSED"
    terminal = db.claude_terminal("json-b-output")
    assert terminal["status"] == "completed" and "结构化文件工具" in terminal["text"]
    assert db._conn.execute("SELECT COUNT(*) FROM outbox_messages WHERE msg_type='local_file'").fetchone()[0] == 1
    await service._route_incoming(stage(db, incoming("structured-status", text="/status")))
    assert "结构化文件工具" in gateway.texts[-1]["text"] and "无 Bash" in gateway.texts[-1]["text"]
    db.close()
