from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import struct
import subprocess
import tempfile
import tomllib


def package_path(root: Path, relative: str) -> Path:
    if not isinstance(relative, str) or not relative or "\\" in relative:
        raise ValueError("invalid runtime package path")
    parts = PurePosixPath(relative)
    if parts.is_absolute() or ".." in parts.parts:
        raise ValueError("runtime package path escapes package")
    result = root / relative
    if not result.resolve().is_relative_to(root.resolve()):
        raise ValueError("runtime package symlink escapes package")
    return result


def package_layout(root: Path, expected_version: str | None = None) -> tuple[dict, dict[str, Path]]:
    manifest_path = package_path(root, "codex-package.json")
    manifest = json.loads(manifest_path.read_text())
    if type(manifest.get("layoutVersion")) is not int or manifest["layoutVersion"] != 1:
        raise ValueError("unsupported standalone layout; update the deployment validator first")
    if manifest.get("variant") != "codex" or manifest.get("entrypoint") != "bin/codex":
        raise ValueError("expected a full Codex CLI package")
    if not isinstance(manifest.get("version"), str) or not manifest["version"]:
        raise ValueError("runtime package version is missing")
    if expected_version is not None and manifest["version"] != expected_version:
        raise ValueError("runtime package version differs from release")
    if not isinstance(manifest.get("target"), str) or "linux" not in manifest["target"]:
        raise ValueError("this systemd fleet validator requires a Linux runtime package")
    resources = package_path(root, manifest.get("resourcesDir", ""))
    command_path = package_path(root, manifest.get("pathDir", ""))
    required = {
        "cli": package_path(root, manifest["entrypoint"]),
        "code_mode_host": package_path(root, "bin/codex-code-mode-host"),
        "sandbox_helper": resources / "bwrap",
        "ripgrep": command_path / "rg",
    }
    for name, path in required.items():
        package_path(root, path.relative_to(root).as_posix())
        if not path.is_file() or not os.access(path, os.X_OK) or path.stat().st_size == 0:
            raise ValueError("missing or non-executable runtime component: " + name)
    return manifest, required


def fingerprint(root: Path) -> dict[str, str]:
    files = {}
    for path in sorted(root.rglob("*")):
        package_path(root, path.relative_to(root).as_posix())
        if path.is_file():
            checksum = hashlib.sha256()
            with path.open("rb") as handle:
                for block in iter(lambda: handle.read(1024 * 1024), b""):
                    checksum.update(block)
            files[path.relative_to(root).as_posix()] = checksum.hexdigest()
    return files


async def host_probe(host: Path, environment: dict[str, str]) -> None:
    process = await asyncio.create_subprocess_exec(str(host), "--listen", "stdio://", stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, env=environment)

    async def send(value: dict) -> None:
        payload = json.dumps(value).encode()
        process.stdin.write(struct.pack("<I", len(payload)) + payload)
        await process.stdin.drain()

    async def receive() -> dict:
        length = struct.unpack("<I", await process.stdout.readexactly(4))[0]
        if not 0 < length <= 1024 * 1024:
            raise ValueError("invalid code-mode IPC frame")
        return json.loads(await process.stdout.readexactly(length))

    try:
        await send({"type": "connection/hello", "supportedVersions": [1], "requiredCapabilities": [], "optionalCapabilities": []})
        hello = await receive()
        if hello.get("type") != "connection/ready" or hello.get("selectedVersion") != 1:
            raise ValueError("code-mode IPC handshake failed")
        await send({"type": "operation/request", "id": 1, "request": {"method": "session/open", "sessionId": "runtime-smoke"}})
        opened = await receive()
        if opened.get("result", {}).get("value", {}).get("type") != "session/ready":
            raise ValueError("code-mode session open failed")
        nonce = "yinshi-runtime-tool-probe"
        tool = {"name": "runtime_probe", "tool_name": {"name": "runtime_probe", "namespace": None}, "description": "Offline deployment self-test", "kind": "function", "input_schema": {"type": "object", "properties": {"nonce": {"type": "string"}}, "required": ["nonce"], "additionalProperties": False}, "output_schema": None}
        await send({"type": "operation/request", "id": 2, "request": {"method": "session/execute", "sessionId": "runtime-smoke", "request": {"tool_call_id": "offline-deployment-smoke", "enabled_tools": [tool], "source": 'text(6 * 7); text((await tools.runtime_probe({nonce: "' + nonce + '"})).value);', "yield_time_ms": 10000, "max_output_tokens": 100}}})
        callbacks = 0
        for frame_index in range(16):
            frame = await receive()
            if frame.get("type") == "delegate/request":
                request = frame.get("request", {})
                invocation = request.get("invocation", {})
                if request.get("type") != "tool/invoke" or invocation.get("tool_name") != tool["tool_name"] or invocation.get("input") != {"nonce": nonce}:
                    raise ValueError("unexpected code-mode probe delegate")
                callbacks += 1
                await send({"type": "delegate/response", "id": frame["id"], "result": {"status": "ok", "value": {"type": "tool/result", "result": {"value": nonce}}}})
            elif frame.get("type") == "execute/initialResponse":
                result = frame.get("result", {})
                output = result.get("value", {}).get("Result", {})
                text = [item.get("text") for item in output.get("content_items", []) if item.get("type") == "input_text"]
                if result.get("status") != "ok" or output.get("error_text") or callbacks != 1 or text != ["42", nonce]:
                    raise ValueError("code-mode JavaScript/tool roundtrip failed")
                return
            elif frame.get("result", {}).get("status") == "error":
                raise ValueError("code-mode execution operation failed")
        raise ValueError("code-mode probe returned too many frames")
    finally:
        if process.returncode is None:
            try:
                process.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(process.wait(), 2)
            except TimeoutError:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await process.wait()


def _varint(value: int) -> bytes:
    digits = bytearray()
    while value >= 128:
        digits.append((value & 127) | 128)
        value >>= 7
    return bytes(digits) + bytes((value,))


def _proto(*fields: tuple[int, bytes | int]) -> bytes:
    result = bytearray()
    for number, value in fields:
        if isinstance(value, bytes):
            result += _varint(number << 3 | 2) + _varint(len(value)) + value
        else:
            result += _varint(number << 3) + _varint(value)
    return bytes(result)


def _proto_fields(message: bytes) -> dict:
    cursor = 0

    def varint():
        nonlocal cursor
        result = 0
        for shift in range(0, 70, 7):
            if cursor >= len(message):
                break
            digit = message[cursor]
            cursor += 1
            result |= (digit & 127) << shift
            if digit < 128:
                return result
        raise ValueError("invalid gRPC probe protobuf varint")

    fields = {}
    while cursor < len(message):
        key = varint()
        number, wire = key >> 3, key & 7
        if not number or wire not in (0, 1, 2, 5):
            raise ValueError("unexpected gRPC probe protobuf field")
        if wire == 0:
            value = varint()
        else:
            size = varint() if wire == 2 else (8 if wire == 1 else 4)
            if cursor + size > len(message):
                raise ValueError("truncated gRPC probe protobuf field")
            value = message[cursor:cursor + size]
            cursor += size
        fields.setdefault(number, []).append(value)
    return fields


class _GrpcStdioProbe:
    def __init__(self, process):
        self.process = process
        self.buffers = {}
        self.stream = -1

    @staticmethod
    def frame(kind, flags, stream, payload=b""):
        return len(payload).to_bytes(3, "big") + bytes((kind, flags)) + struct.pack(">I", stream) + payload

    async def request(self, method, message):
        self.stream += 2
        stream = self.stream
        path = b"/codex.code_mode.v1.CodeModeHost/" + method
        headers = b"".join(
            b"\x00" + bytes((len(name),)) + name + bytes((len(value),)) + value
            for name, value in (
                (b":method", b"POST"), (b":scheme", b"http"), (b":path", path),
                (b":authority", b"localhost"), (b"te", b"trailers"), (b"content-type", b"application/grpc"),
            )
        )
        self.buffers[stream] = bytearray()
        self.process.stdin.write(self.frame(1, 4, stream, headers))
        self.process.stdin.write(self.frame(0, 1, stream, b"\x00" + struct.pack(">I", len(message)) + message))
        await self.process.stdin.drain()
        return stream

    async def next_message(self, stream):
        buffer = self.buffers[stream]
        for _frame in range(128):
            if len(buffer) >= 5:
                length = int.from_bytes(buffer[1:5], "big")
                if buffer[0] or length > 65536:
                    raise ValueError("invalid gRPC probe message")
                if len(buffer) >= length + 5:
                    payload = bytes(buffer[5:length + 5])
                    del buffer[:length + 5]
                    return _proto_fields(payload)
            header = await self.process.stdout.readexactly(9)
            length = int.from_bytes(header[:3], "big")
            kind, flags = header[3:5]
            incoming = int.from_bytes(header[5:9], "big") & 0x7fffffff
            if length > 65536:
                raise ValueError("oversized gRPC probe HTTP/2 frame")
            payload = await self.process.stdout.readexactly(length)
            if kind == 4 and not flags & 1:
                self.process.stdin.write(self.frame(4, 1, 0))
                await self.process.stdin.drain()
            elif kind == 6 and not flags & 1:
                self.process.stdin.write(self.frame(6, 1, 0, payload))
                await self.process.stdin.drain()
            elif kind == 7 or (kind == 3 and incoming == stream):
                raise ValueError("code-mode gRPC probe stream reset")
            elif kind == 0 and incoming in self.buffers:
                if flags & 8 or len(self.buffers[incoming]) + length > 65541:
                    raise ValueError("unexpected code-mode gRPC DATA frame")
                self.buffers[incoming].extend(payload)
        raise ValueError("code-mode gRPC probe returned too many frames")


async def grpc_host_probe(host: Path, environment: dict[str, str]) -> None:
    process = await asyncio.create_subprocess_exec(
        str(host), "--listen", "grpc+stdio://", stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, env=environment,
    )
    try:
        client = _GrpcStdioProbe(process)
        process.stdin.write(b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n" + client.frame(4, 0, 0))
        session = await client.request(b"OpenSession", b"")
        opened = _proto_fields((await client.next_message(session))[1][0])
        sid = opened[1][0]
        if not sid:
            raise ValueError("empty code-mode gRPC session ID")
        subscription = await client.request(b"SubscribeToToolCalls", _proto((1, sid), (4, 1)))
        if 11 not in await client.next_message(subscription):
            raise ValueError("code-mode gRPC tool subscription did not start")
        nonce = b"yinshi-runtime-tool-probe"
        tool_name = _proto((1, b"runtime_probe"))
        tool = _proto(
            (1, b"runtime_probe"), (2, tool_name), (4, 1),
            (5, b'{"type":"object","properties":{"nonce":{"type":"string"}},"required":["nonce"]}'),
        )
        source = b'text(6*7); text((await tools.runtime_probe({nonce:"' + nonce + b'"})).value);'
        execution = await client.request(b"Execute", _proto(
            (1, sid), (2, b"runtime-smoke"), (3, b"offline-smoke"), (4, source),
            (5, tool), (6, 8000), (7, 100),
        ))
        if 1 not in await client.next_message(execution):
            raise ValueError("code-mode gRPC execution did not start")
        callback = await client.next_message(subscription)
        while 11 in callback:
            callback = await client.next_message(subscription)
        if (callback[1] != [sid] or callback[2] != [b"runtime-smoke"]
                or _proto_fields(callback[6][0]).get(1) != [b"runtime_probe"]
                or json.loads(callback[8][0]) != {"nonce": nonce.decode()}):
            raise ValueError("unexpected code-mode gRPC tool callback")
        completion = await client.request(b"CompleteToolCall", _proto(
            (1, sid), (2, callback[4][0]), (3, _proto((1, json.dumps({"value": nonce.decode()}).encode()))),
        ))
        await client.next_message(completion)
        outcome = _proto_fields((await client.next_message(execution))[2][0])
        texts = [_proto_fields(_proto_fields(item)[1][0])[1][0] for item in outcome.get(2, [])]
        if 5 not in outcome or _proto_fields(outcome[5][0]).get(1) or texts != [b"42", nonce]:
            raise ValueError("code-mode gRPC JavaScript/tool roundtrip failed")
    finally:
        if process.returncode is None:
            process.kill()
        await process.wait()


def check_package(root: Path, expected_version: str | None = None, *, probe: bool = True, hashes: bool = True) -> dict:
    root = root.resolve()
    manifest, required = package_layout(root, expected_version)
    if probe:
        with tempfile.TemporaryDirectory(prefix="codex-runtime-smoke-") as temporary:
            environment = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": temporary, "CODEX_HOME": str(Path(temporary) / "codex")}
            Path(environment["CODEX_HOME"]).mkdir()
            version = subprocess.check_output([str(required["cli"]), "--version"], env=environment, stderr=subprocess.PIPE, text=True, timeout=10).strip().split()[-1]
            if version != manifest["version"]:
                raise ValueError("CLI binary version differs from its package manifest")
            host = required["code_mode_host"]
            help_result = subprocess.run([str(host), "--help"], env=environment, timeout=5,
                                         stdin=subprocess.DEVNULL, capture_output=True)
            validator = grpc_host_probe if b"[default: grpc+stdio://]" in help_result.stdout else host_probe
            asyncio.run(asyncio.wait_for(validator(host, environment), 15))
    return {"status": "PASS", "version": manifest["version"], "target": manifest["target"], "offline_tool_roundtrip": probe, "files": fingerprint(root) if hashes else {}}


def main() -> int:
    parser = argparse.ArgumentParser()
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--package", type=Path)
    source.add_argument("--config", type=Path)
    parser.add_argument("--version")
    parser.add_argument("--files-only", action="store_true")
    parser.add_argument("--hashes", action="store_true")
    parser.add_argument("--expected-files", type=Path)
    parser.add_argument("--condition", action="store_true")
    args = parser.parse_args()
    try:
        if args.config:
            config = tomllib.loads(args.config.read_text())
            binary = Path(config["bridge"]["codex_bin"]).expanduser()
            if not binary.is_absolute():
                raise ValueError("production codex_bin must pin an absolute runtime path")
            args.package = binary.resolve().parent.parent
        result = check_package(args.package, args.version, probe=not args.files_only, hashes=args.hashes or args.expected_files is not None)
        if args.expected_files and result["files"] != json.loads(args.expected_files.read_text())["files"]:
            raise ValueError("runtime package differs from the verified complete package")
    except Exception as error:
        if not args.condition:
            raise
        print(json.dumps({"status": "FAIL", "reason": f"{type(error).__name__}: {str(error)[:240]}"}))
        return 1
    if not args.hashes:
        result.pop("files")
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
