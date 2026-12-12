"""Opt-in billed acceptance using the real B-group runner and disposable files."""

from __future__ import annotations

import argparse
import asyncio
import json
import secrets
import tempfile
import time
from pathlib import Path

import httpx

from .config import load_config
from .gemini_runner import GeminiBackend, GeminiError
from .groups import B_GROUP


async def prove_model(backend, preset):
    marker = "B-PREFLIGHT-" + secrets.token_hex(12)
    events = []
    begin = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="yinshi-gemini-preflight-") as name:
        cwd = Path(name).resolve()
        (cwd / "challenge.txt").write_text(marker, encoding="utf-8")
        result = cwd / "result.txt"
        prompt = (
            "This is an automated connectivity check using only disposable files. "
            "First call read_file on challenge.txt. Then call write_file on result.txt "
            "with exactly the value returned by read_file, no newline. "
            "Once the write receipt arrives, echo only the challenge value, no decoration. "
            "Never guess it and never simulate a tool call in text."
        )
        row = {"model": preset.model, "effort": preset.effort, "ok": False}
        try:
            async with asyncio.timeout(210):
                reply = await backend.run(
                    "preflight-" + secrets.token_hex(6), preset, [{"type": "text", "text": prompt}],
                    cwd=cwd, session="", resume=False, persistent=False,
                    profile="workspace-write", mounts=[], outbox=None,
                    on_event=lambda event, _: events.append(event),
                    on_session=lambda _: None, max_requests=3,
                )
        except (GeminiError, OSError, ValueError, TimeoutError) as exc:
            row["error"] = str(exc) if type(exc) is GeminiError else type(exc).__name__
        else:
            tool_events = [event for event in events if event.startswith("工具：")]
            row["ok"] = (
                tool_events == ["工具：read_file", "工具：write_file"]
                and reply.splitlines()[0].strip() == marker
                and result.is_file() and not result.is_symlink()
                and result.stat().st_size == len(marker) and result.read_text(encoding="utf-8") == marker
            )
            if not row["ok"]:
                row["error"] = "没有通过实际读取、写入和回执闭环"
        row["requests"] = events.count("正在等待 Gemini 返回")
        row["tool_steps"] = [event.removeprefix("工具：") for event in events if event.startswith("工具：")]
        row["model_version_missing_hops"] = events.count("渠道未回报本步模型版本")
        row["elapsed_seconds"] = round(time.monotonic() - begin, 2)
    return row


async def verify(backend):
    if not backend.available() or not backend.config.gemini.workspace_tools:
        return {"ok": False, "error": "只接受已配置且开启工具的隔离候选环境；未发送模型请求"}
    try:
        models = await asyncio.wait_for(backend.list_models(), 10)
    except (GeminiError, OSError, ValueError, TimeoutError, httpx.HTTPError):
        return {"ok": False, "error": "模型目录无法核验；未发送模型请求"}
    missing = [preset.model for preset in B_GROUP.values() if preset.model not in models]
    if missing:
        return {"ok": False, "missing": missing, "error": "缺少预设型号；未发送模型请求"}
    results = [await prove_model(backend, preset) for preset in B_GROUP.values()]
    return {"ok": all(row["ok"] for row in results), "results": results}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--bill-live", action="store_true", help="Run up to three real requests per B-group preset.")
    args = parser.parse_args()
    if not args.bill_live:
        parser.error("real inference requires --bill-live; no requests sent")
    config = load_config(args.config)
    result = asyncio.run(verify(GeminiBackend(config)))
    print(json.dumps(result, ensure_ascii=False))
    raise SystemExit(0 if result["ok"] else 1)


if __name__ == "__main__":
    main()
