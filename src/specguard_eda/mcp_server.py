"""SpecGuard-EDA 零外部依赖 Stdio JSON-RPC 2.0 MCP Server。

将 SpecGuard-EDA 的全部 20 项确定性硬件审查、安全工作包络反推、电源支路外围联动求解、缺料齐套多版本 BOM 求解、多厂商比选与事务级沙箱 ECO 工具
以标准 Model Context Protocol (MCP) 形式暴露给任意主流 AI 宿主客户端
（Claude Code、Cursor、Codex、T3 Code、Cline、Cherry Studio 等）。

安全护栏：
1. 默认 `allow_write_eco=False`：外部大模型即便自行传入 `dry_run=false` 与 `user_confirmed=true`，
   也会被宿主写盘门控拦截；仅当工程师在启动命令显式传入 `--allow-write-eco` 时才开放隔离副本写盘 ECO。
2. 支持 `--allowed-dir` 目录白名单，严格限制 PDF、`.eprj3` 工程与交付导出路径，杜绝越界读写。
3. 同时兼容现代 MCP 规范的 NDJSON 行分隔传输与 `Content-Length` 头帧传输，严禁向 stdout 打印非协议日志。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, BinaryIO, Optional

from specguard_eda import __version__
from specguard_eda.agent_runner import SYSTEM_PROMPT, TOOL_DEFINITIONS, SpecGuardToolSession

SUPPORTED_PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18")
DEFAULT_PROTOCOL_VERSION = "2024-11-05"


def _mcp_tool_definitions() -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = []
    for entry in TOOL_DEFINITIONS:
        fn = entry.get("function") or {}
        tools.append({
            "name": fn["name"],
            "description": fn.get("description", ""),
            "inputSchema": fn.get("parameters", {"type": "object", "properties": {}}),
        })
    return tools


def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


class SpecGuardMCPServer:
    """无外部 SDK 依赖的标准 MCP JSON-RPC 2.0 服务端。"""

    def __init__(
        self,
        *,
        allowed_base_dirs: Optional[list[str | Path]] = None,
        allow_write_eco: bool = False,
        session: Optional[SpecGuardToolSession] = None,
    ) -> None:
        self.session = session or SpecGuardToolSession(
            allowed_base_dirs=allowed_base_dirs,
            allow_write_eco=allow_write_eco,
        )
        self.tools = _mcp_tool_definitions()
        self.initialized = False

    def handle_message(self, message: dict[str, Any]) -> Optional[dict[str, Any]]:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _jsonrpc_error(message.get("id") if isinstance(message, dict) else None, -32600, "Invalid Request")

        method = message.get("method")
        req_id = message.get("id")
        params = message.get("params")
        is_notification = "id" not in message

        if not isinstance(method, str) or not method:
            return None if is_notification else _jsonrpc_error(req_id, -32600, "Invalid Request: missing method")

        if method == "notifications/initialized":
            self.initialized = True
            return None
        if method.startswith("notifications/"):
            return None

        if method == "initialize":
            client_ver = params.get("protocolVersion") if isinstance(params, dict) else None
            negotiated = client_ver if client_ver in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
            return _jsonrpc_result(
                req_id,
                {
                    "protocolVersion": negotiated,
                    "capabilities": {
                        "tools": {"listChanged": False},
                    },
                    "serverInfo": {
                        "name": "specguard-eda",
                        "version": __version__,
                    },
                    "instructions": SYSTEM_PROMPT,
                },
            )

        if method == "ping":
            return _jsonrpc_result(req_id, {})

        if method == "tools/list":
            return _jsonrpc_result(req_id, {"tools": self.tools})

        if method == "tools/call":
            if not isinstance(params, dict):
                return _jsonrpc_error(req_id, -32602, "Invalid params: expected object")
            tool_name = params.get("name")
            arguments = params.get("arguments")
            if not isinstance(tool_name, str) or not tool_name.strip():
                return _jsonrpc_error(req_id, -32602, "Invalid params: missing tool name")
            if arguments is None:
                arguments = {}
            if not isinstance(arguments, dict):
                return _jsonrpc_error(req_id, -32602, "Invalid params: arguments must be an object")

            result = self.session.dispatch(tool_name.strip(), arguments)
            is_error = not bool(result.get("ok", True))
            return _jsonrpc_result(
                req_id,
                {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(result, ensure_ascii=False, indent=2),
                        }
                    ],
                    "structuredContent": result,
                    "isError": is_error,
                },
            )

        if method == "resources/list":
            return _jsonrpc_result(req_id, {"resources": []})
        if method == "resources/templates/list":
            return _jsonrpc_result(req_id, {"resourceTemplates": []})
        if method == "prompts/list":
            return _jsonrpc_result(req_id, {"prompts": []})

        if is_notification:
            return None
        return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")


def _read_mcp_frame(stream: BinaryIO) -> tuple[Optional[bytes], bool]:
    """读取一帧 MCP 消息，自动兼容 Content-Length 帧与换行分隔 NDJSON。返回 (payload_bytes, uses_content_length)。"""
    while True:
        line = stream.readline()
        if not line:
            return None, False
        stripped = line.strip()
        if not stripped:
            continue
        low = stripped.lower()
        if low.startswith(b"content-length:"):
            try:
                content_length = int(stripped.split(b":", 1)[1].strip())
            except ValueError:
                return stripped, True
            while True:
                hdr = stream.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            body = stream.read(content_length)
            return body if body else None, True
        return stripped, False


def _write_mcp_frame(stream: BinaryIO, payload: dict[str, Any], *, use_content_length: bool) -> None:
    encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if use_content_length:
        header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
        stream.write(header)
        stream.write(encoded)
    else:
        stream.write(encoded + b"\n")
    stream.flush()


def serve_stdio_mcp(
    *,
    allowed_base_dirs: Optional[list[str | Path]] = None,
    allow_write_eco: bool = False,
    stdin: Optional[BinaryIO] = None,
    stdout: Optional[BinaryIO] = None,
    stderr: Optional[Any] = None,
) -> int:
    """运行 Stdio JSON-RPC 2.0 MCP Server 主循环，直至 EOF。"""
    in_stream = stdin if stdin is not None else sys.stdin.buffer
    out_stream = stdout if stdout is not None else sys.stdout.buffer
    err_stream = stderr if stderr is not None else sys.stderr

    server = SpecGuardMCPServer(
        allowed_base_dirs=allowed_base_dirs,
        allow_write_eco=allow_write_eco,
    )
    if err_stream is not None:
        dirs_note = ", ".join(str(p) for p in server.session.allowed_base_dirs) or "不限"
        err_stream.write(
            f"[specguard-mcp] ready (tools={len(server.tools)}, allow_write_eco={allow_write_eco}, allowed_dirs={dirs_note})\n"
        )
        err_stream.flush()

    while True:
        raw_payload, use_cl = _read_mcp_frame(in_stream)
        if raw_payload is None:
            break
        try:
            msg = json.loads(raw_payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            _write_mcp_frame(
                out_stream,
                _jsonrpc_error(None, -32700, f"Parse error: {exc}"),
                use_content_length=use_cl,
            )
            continue

        if isinstance(msg, list):
            responses = []
            for item in msg:
                resp = server.handle_message(item)
                if resp is not None:
                    responses.append(resp)
            if responses:
                encoded = json.dumps(responses, ensure_ascii=False).encode("utf-8")
                if use_cl:
                    out_stream.write(f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii") + encoded)
                else:
                    out_stream.write(encoded + b"\n")
                out_stream.flush()
            continue

        resp = server.handle_message(msg)
        if resp is not None:
            _write_mcp_frame(out_stream, resp, use_content_length=use_cl)

    return 0
