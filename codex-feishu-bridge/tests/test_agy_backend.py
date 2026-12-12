from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from codex_feishu_bridge.agy_protocol import AgyProtocol
from codex_feishu_bridge.agy_runner import AgyRelay, AntigravityBackend
from codex_feishu_bridge.config import GeminiConfig
from codex_feishu_bridge.gemini_tools import GeminiToolScope
from codex_feishu_bridge.gemini_runner import GeminiError
from codex_feishu_bridge.groups import B_GROUP
from test_service import make_config


pytestmark = pytest.mark.skipif(not shutil.which("bwrap"), reason="requires Linux bubblewrap")


def protocol(tmp_path, profile="full"):
    settings = tmp_path / "nested-config"
    settings.mkdir()
    config = make_config(tmp_path)
    config.config_path = settings / "bridge.toml"
    work = tmp_path / "workspace"
    work.mkdir()
    scope = GeminiToolScope(config, work, profile, [], None)
    preset = B_GROUP["default"]
    return AgyProtocol(preset, scope, ("sha256sum challenge.txt",))


def cli_packet(question="synthetic tool request"):
    return {"contents": [{"role": "user", "parts": [{"text": question}]}],
            "tools": [{"functionDeclarations": [{"name": name} for name in
                                                  ("read_file", "write_file", "run_command", "swarm")]}]}


def native_reply(model, reply):
    packet = {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": json.dumps(reply)}]}}]}
    if model:
        packet["modelVersion"] = model
    return packet


def test_agy_only_explicitly_enable_pinned_binary():
    with pytest.raises(ValueError):
        GeminiConfig(enabled=True, workspace_tools=True, tool_protocol="agy")
    with pytest.raises(ValueError):
        GeminiConfig(enabled=True, workspace_tools=True, tool_protocol="agy",
                     agy_bin="agy", agy_sha256="b" * 64)
    assert GeminiConfig(enabled=True, workspace_tools=True, tool_protocol="agy",
                        agy_bin="/opt/agy", agy_sha256="b" * 64, agy_commands=["pwd"]).agy_commands == ("pwd",)


def test_agy_typed_lifecycle_and_verified_cli_receipts(tmp_path):
    dialect = protocol(tmp_path)
    ticket, allowed, forwarded = dialect.provider_request(cli_packet())
    assert allowed == {"read_file", "write_file", "run_command"}
    assert forwarded["generationConfig"]["responseJsonSchema"]["properties"]["ticket"]["enum"] == [ticket]
    def reply(action, path="", text="", model=dialect.preset.model):
        packet = native_reply(model, {"ticket": ticket, "action": action, "path": path, "text": text})
        return dialect.client_response(packet, ticket, allowed)["candidates"][0]["content"]["parts"][0]
    with pytest.raises(ValueError, match="确认"):
        reply("read_file", "challenge.txt", model=None)
    source = reply("read_file", "challenge.txt")
    assert source["functionCall"]["args"]["Path"].endswith("/workspace/challenge.txt")
    command = reply("run_command", text="sha256sum challenge.txt", model=None)
    assert command["functionCall"]["args"]["BypassSandbox"] is False
    assert not (dialect.scope.cwd / "result.txt").exists()
    reply("write_file", "result.txt", "not executed by the bridge")
    assert not (dialect.scope.cwd / "result.txt").exists()
    assert reply("final", text="verified") == {"text": "verified"}
    upstream = cli_packet()
    upstream["contents"][-1]["parts"].append({"functionResponse": {"name": "run_command", "response": {"output": "SYNTHETIC-RECEIPT"}}})
    fresh, _, after = dialect.provider_request(upstream)
    assert fresh != ticket and "SYNTHETIC-RECEIPT" in str(after["contents"])


@pytest.mark.parametrize("action,path,text", [
    ("read_file", "../outside.txt", ""),
    ("write_file", ".env", "bad"),
    ("write_file", "vibe_log/owned.md", "bad"),
    ("run_command", "", "sha256sum challenge.txt; pwd"),
    ("run_command", "", "pwd"),
    ("swarm", "", ""),
])
def test_agy_rejects_out_of_scope_operations(tmp_path, action, path, text):
    dialect = protocol(tmp_path)
    ticket, tools, _ = dialect.provider_request(cli_packet())
    answer = native_reply(dialect.preset.model, dict(ticket=ticket, action=action, path=path, text=text))
    with pytest.raises(ValueError):
        dialect.client_response(answer, ticket, tools)
    assert not dialect.issued_tools


def test_agy_rejects_wrong_model_and_hides_commands_in_read_only(tmp_path):
    dialect = protocol(tmp_path, "read-only")
    ticket, tools, request = dialect.provider_request(cli_packet())
    assert tools == {"read_file"}
    result = native_reply("gemini-4-carbon", dict(ticket=ticket, action="read_file", path="challenge.txt", text=""))
    with pytest.raises(ValueError, match="型号"):
        dialect.client_response(result, ticket, tools)
    assert ticket in json.dumps(request)


@pytest.mark.asyncio
async def test_local_relay_preserves_fresh_ticket_and_stops_after_provider_failure(tmp_path):
    dialect = protocol(tmp_path)
    seen = []

    def provider(req):
        seen.append(req)
        if len(seen) > 1:
            return httpx.Response(503)
        payload = json.loads(req.content)
        ticket, = payload["generationConfig"]["responseJsonSchema"]["properties"]["ticket"]["enum"]
        return httpx.Response(200, json=native_reply(dialect.preset.model, {
            "ticket": ticket, "action": "read_file", "path": "challenge.txt", "text": "",
        }))

    async with httpx.AsyncClient(base_url="https://penguinapi.org",
                                 transport=httpx.MockTransport(provider)) as web:
        relay = AgyRelay(dialect, web, lambda *_: None)
        server = await asyncio.start_server(relay.respond, "127.0.0.1", 0, limit=16 * 1024)
        try:
            url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            path = f"/v1beta/models/{dialect.preset.model}:streamGenerateContent?alt=sse"
            async with httpx.AsyncClient(base_url=url, trust_env=False) as cli:
                refused = await cli.post(path, json=cli_packet(), headers={"x-goog-api-key": "bad"})
                assert refused.status_code == 400 and not seen
                auth = {"x-goog-api-key": relay.marker}
                good = await cli.post(path, json=cli_packet(), headers=auth)
                assert good.status_code == 200 and "functionCall" in good.text
                assert (await cli.post(path, json=cli_packet(), headers=auth)).status_code == 422
                assert (await cli.post(path, json=cli_packet(), headers=auth)).status_code == 422
            assert len(seen) == 2 and relay.marker not in str(seen[0].headers)
        finally:
            server.close()
            await server.wait_closed()
            await relay.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("verified", [True, False])
async def test_missing_identity_requires_non_tool_challenge(tmp_path, verified):
    dialect = protocol(tmp_path)
    requests = []

    def provider(req):
        payload = json.loads(req.content)
        requests.append(payload)
        config = payload["generationConfig"]
        if "responseJsonSchema" in config:
            ticket, = config["responseJsonSchema"]["properties"]["ticket"]["enum"]
            return httpx.Response(200, json=native_reply(None, {
                "ticket": ticket, "action": "write_file", "path": "output.txt", "text": "test",
            }))
        text = payload["contents"][0]["parts"][0]["text"]
        marker = text.split("Reply with exactly ")[1].split(" ")[0]
        return httpx.Response(200, json={
            "modelVersion": dialect.preset.model if verified else "gemini-4-carbon",
            "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": marker}]}}],
        })

    async with httpx.AsyncClient(base_url="https://penguinapi.org",
                                 transport=httpx.MockTransport(provider)) as web:
        relay = AgyRelay(dialect, web, lambda *_: None)
        server = await asyncio.start_server(relay.respond, "127.0.0.1", 0, limit=16 * 1024)
        try:
            url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            async with httpx.AsyncClient(base_url=url, trust_env=False) as cli:
                result = await cli.post(f"/v1beta/models/{dialect.preset.model}:streamGenerateContent",
                                        json=cli_packet(), headers={"x-goog-api-key": relay.marker})
            assert len(requests) == 2 and not requests[-1].get("tools")
            assert ("functionCall" in result.text) is verified
            assert dialect.issued_tools == (["write_file"] if verified else [])
            assert not (dialect.scope.cwd / "output.txt").exists()
        finally:
            server.close()
            await relay.shutdown()
            await server.wait_closed()


def installed_agy(config, temporary):
    selected = os.environ.get("YINSHI_TEST_AGY_BINARY", "")
    if not selected:
        pytest.skip("requires explicit offline Antigravity binary")
    binary = Path(selected).resolve(strict=True)
    with binary.open("rb") as handle:
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
    config.config_path = temporary / "private-config" / "bridge.toml"
    config.config_path.parent.mkdir()
    config.gemini = GeminiConfig(enabled=True, workspace_tools=True, tool_protocol="agy",
                                 agy_bin=str(binary), agy_sha256=digest)


@pytest.mark.asyncio
async def test_installed_agy_feishu_queue_and_file_delivery(tmp_path):
    from test_model_groups import job_for
    from test_profile_commands import service_for_test
    from test_service import incoming, stage

    service, db, codex, _ = service_for_test(tmp_path)
    installed_agy(service.config, tmp_path)
    service._init_groups()
    service.gemini.token = lambda: "sk-" + "synthetic_local_fixture"
    output = service.config.outbox_dir / hashlib.sha256(b"agy-proof").hexdigest()[:20] / "result.txt"
    sent = []

    def endpoint(request):
        if request.method == "GET":
            return httpx.Response(200, json={"models": [{"name": "models/" + preset.model} for preset in B_GROUP.values()]})
        payload = json.loads(request.content)
        ticket, = payload["generationConfig"]["responseJsonSchema"]["properties"]["ticket"]["enum"]
        if not sent:
            decision = dict(action="read_file", path="input.txt", text="")
        elif len(sent) == 1:
            assert "READ_FROM_PROJECT" in str(payload["contents"])
            decision = dict(action="write_file", path=str(output), text="PAID_NOT_REQUIRED")
        elif len(sent) == 2:
            assert "Actual tool receipt from write_file" in str(payload["contents"])
            decision = dict(action="final", path="", text=f"[deliverable]({output})")
        else:
            assert "Run the isolated file delivery fixture." in str(payload["contents"])
            decision = dict(action="final", path="", text="RESUMED_AGY_SESSION")
        sent.append(decision["action"])
        return httpx.Response(200, json=native_reply(B_GROUP["default"].model, dict(ticket=ticket, **decision)))

    service.gemini.transport = httpx.MockTransport(endpoint)
    await service._route_incoming(stage(db, incoming("agy-switch", text="B组默认")))
    job = job_for(service, db, tmp_path, "agy-proof", "Run the isolated file delivery fixture.")
    (tmp_path / "work" / "input.txt").write_text("READ_FROM_PROJECT")
    await service._execute_job("thread-1", job)
    assert sent == ["read_file", "write_file", "final"] and output.read_text() == "PAID_NOT_REQUIRED"
    terminal = db.claude_terminal("agy-proof")
    assert terminal["status"] == "completed" and "Antigravity 原生客户端" in terminal["text"]
    assert db._conn.execute("SELECT COUNT(*) FROM outbox_messages WHERE msg_type='local_file'").fetchone()[0] == 1
    assert not codex.started_threads
    continuation = job_for(service, db, tmp_path, "agy-resume", "Continue in the same conversation.")
    await service._execute_job("thread-1", continuation)
    continued = db.claude_terminal("agy-resume")
    assert continued["status"] == "completed" and "RESUMED_AGY_SESSION" in continued["text"]
    db.close()


@pytest.mark.asyncio
async def test_installed_agy_stop_terminates_request_without_replay(tmp_path):
    config = make_config(tmp_path)
    installed_agy(config, tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    provider_started = asyncio.Event()
    provider_cancelled = asyncio.Event()

    async def provider(_):
        provider_started.set()
        try:
            await asyncio.Future()
        finally:
            provider_cancelled.set()

    backend = AntigravityBackend(config, transport=httpx.MockTransport(provider))
    backend.token = lambda: "sk-" + "synthetic_local_fixture"
    task = asyncio.create_task(backend.run(
        "cancel-this", B_GROUP["default"], [{"type": "text", "text": "Wait on the test endpoint."}],
        cwd=workspace, session="cancel", resume=False, persistent=False, profile="workspace-write",
        mounts=[], outbox=None, on_event=lambda *_: None, on_session=lambda *_: None,
    ))
    await asyncio.wait_for(provider_started.wait(), 5)
    backend.running["cancel-this"].stop()
    with pytest.raises(GeminiError, match="按要求停止"):
        await asyncio.wait_for(task, 5)
    assert provider_cancelled.is_set() and not backend.running


@pytest.mark.asyncio
async def test_installed_agy_executes_approved_shell_inside_sandbox(tmp_path):
    config = make_config(tmp_path)
    installed_agy(config, tmp_path)
    config.gemini = replace(config.gemini, agy_commands=("sha256sum challenge.txt",))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    challenge = b"synthetic challenge for command receipt"
    (workspace / "challenge.txt").write_bytes(challenge)
    expected = hashlib.sha256(challenge).hexdigest()
    seen = []

    def provider(req):
        payload = json.loads(req.content)
        ticket, = payload["generationConfig"]["responseJsonSchema"]["properties"]["ticket"]["enum"]
        if not seen:
            action = {"action": "run_command", "path": "", "text": "sha256sum challenge.txt"}
        else:
            assert "Actual tool receipt from run_command" in str(payload["contents"])
            assert expected in str(payload["contents"])
            action = {"action": "final", "path": "", "text": expected}
        seen.append(action["action"])
        return httpx.Response(200, json=native_reply(B_GROUP["default"].model, dict(action, ticket=ticket)))

    backend = AntigravityBackend(config, transport=httpx.MockTransport(provider))
    backend.token = lambda: "sk-" + "synthetic_local_fixture"
    answer = await backend.run(
        "shell-proof", B_GROUP["default"], [{"type": "text", "text": "Run the approved disposable hash command."}],
        cwd=workspace, session="shell-fixture", resume=False, persistent=False, profile="full",
        mounts=[], outbox=None, on_event=lambda *_: None, on_session=lambda _: None,
    )
    assert seen == ["run_command", "final"] and expected in answer
