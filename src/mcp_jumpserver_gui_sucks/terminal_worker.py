"""Long-lived KoKo terminal worker for CLI session reuse (one shell per target)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import socket
from pathlib import Path
from typing import Any

from .config import Settings
from .errors import JumpServerMCPError
from .koko import KoKoProbeError
from .service import (
    acquire_terminal_session_payload,
    close_terminal_session_payload,
    run_terminal_command_payload,
)

LOGGER = logging.getLogger(__name__)


def unix_request(
    socket_path: str,
    payload: dict[str, Any],
    *,
    timeout_seconds: float = 600.0,
) -> dict[str, Any]:
    """Send one JSON-line request to a terminal worker and parse the JSON-line response."""
    message = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
    chunks: list[bytes] = []
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout_seconds)
        sock.connect(socket_path)
        sock.sendall(message)
        while True:
            part = sock.recv(1 << 20)
            if not part:
                break
            chunks.append(part)
            if b"\n" in part:
                break
    if not chunks:
        raise JumpServerMCPError("Terminal worker returned no data.")
    raw = b"".join(chunks)
    line = raw.split(b"\n", 1)[0]
    return json.loads(line.decode("utf-8"))


class TerminalReuseWorker:
    def __init__(
        self,
        *,
        asset_ref: str,
        account_ref: str,
        protocol: str = "ssh",
        connect_method: str = "web_cli",
        startup_idle_timeout_seconds: float = 1.5,
        cols: int = 120,
        rows: int = 32,
    ) -> None:
        self._asset_ref = asset_ref
        self._account_ref = account_ref
        self._protocol = protocol
        self._connect_method = connect_method
        self._startup_idle = startup_idle_timeout_seconds
        self._cols = cols
        self._rows = rows
        self._handle: str | None = None
        self._lock = asyncio.Lock()
        self._stopping = False

    async def dispatch(self, request: dict[str, Any]) -> dict[str, Any]:
        op = str(request.get("op") or "").strip().lower()
        if op == "ping":
            return await self._op_ping()
        if op == "shutdown":
            return await self._op_shutdown()
        if op == "close_session":
            return await self._op_close_session()
        if op == "run":
            return await self._op_run(request)
        raise KoKoProbeError(f"Unsupported terminal worker op: {op!r}")

    async def _op_ping(self) -> dict[str, Any]:
        return {
            "ok": True,
            "session_open": self._handle is not None,
            "session_handle": self._handle,
        }

    async def _op_shutdown(self) -> dict[str, Any]:
        self._stopping = True
        await self._drop_session()
        return {"ok": True, "shutdown": True}

    async def _op_close_session(self) -> dict[str, Any]:
        await self._drop_session()
        return {"ok": True, "session_closed": True}

    async def _op_run(self, request: dict[str, Any]) -> dict[str, Any]:
        command = str(request.get("command") or "")
        if not command.strip():
            raise KoKoProbeError("Terminal worker run requires a non-empty command.")
        settle = float(request.get("settle_timeout_seconds", 1.5))
        total = float(request.get("total_timeout_seconds", 20.0))
        run_as_root = request.get("run_as_root")
        async with self._lock:
            if run_as_root is True:
                os.environ["MCP_JUMPSERVER_GUI_SUCKS_RUN_AS_ROOT"] = "1"
            elif run_as_root is False:
                os.environ.pop("MCP_JUMPSERVER_GUI_SUCKS_RUN_AS_ROOT", None)

            reused = self._handle is not None
            try:
                await self._ensure_session()
                payload = await self._run_once(command, settle, total)
            except Exception:
                await self._drop_session()
                raise

            if payload.get("connection_closed"):
                await self._drop_session()
                await self._ensure_session()
                reused = False
                payload = await self._run_once(command, settle, total)

            payload["worker_session_reused"] = reused
            payload["worker_session_handle"] = self._handle
            return payload

    async def _run_once(
        self,
        command: str,
        settle: float,
        total: float,
    ) -> dict[str, Any]:
        if not self._handle:
            raise KoKoProbeError("Terminal worker has no open session.")
        return await run_terminal_command_payload(
            session_handle=self._handle,
            command=command,
            settle_timeout_seconds=settle,
            total_timeout_seconds=total,
        )

    async def _ensure_session(self) -> None:
        if self._handle:
            return
        opened = await acquire_terminal_session_payload(
            asset_ref=self._asset_ref,
            account_ref=self._account_ref,
            protocol=self._protocol,
            connect_method=self._connect_method,
            cols=self._cols,
            rows=self._rows,
            startup_idle_timeout_seconds=self._startup_idle,
            reuse_existing=True,
        )
        self._handle = str(opened["session_handle"])
        LOGGER.info(
            "Terminal worker opened KoKo session %s (reused_existing=%s).",
            self._handle,
            opened.get("reused_existing"),
        )

    async def _drop_session(self) -> None:
        handle = self._handle
        self._handle = None
        if not handle:
            return
        with contextlib.suppress(Exception):
            await close_terminal_session_payload(session_handle=handle)

    @property
    def stopping(self) -> bool:
        return self._stopping


async def _handle_client(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    worker: TerminalReuseWorker,
) -> None:
    request_id = None
    try:
        raw = await asyncio.wait_for(reader.readline(), timeout=30.0)
        if not raw:
            return
        request = json.loads(raw.decode("utf-8"))
        request_id = request.get("id")
        result = await worker.dispatch(request)
        response: dict[str, Any] = {"id": request_id, **result}
    except Exception as exc:
        response = {
            "id": request_id,
            "error": str(exc),
            "error_type": type(exc).__name__,
        }
    writer.write((json.dumps(response, ensure_ascii=False) + "\n").encode("utf-8"))
    await writer.drain()
    writer.close()
    with contextlib.suppress(Exception):
        await writer.wait_closed()


async def serve_terminal_worker(
    socket_path: str,
    *,
    pid_file: str = "",
    asset_ref: str,
    account_ref: str,
    protocol: str = "ssh",
    connect_method: str = "web_cli",
    startup_idle_timeout_seconds: float = 1.5,
) -> None:
    settings = Settings.from_env()
    from .logging_utils import configure_logging

    configure_logging(settings.log_level)

    path = Path(socket_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()

    worker = TerminalReuseWorker(
        asset_ref=asset_ref,
        account_ref=account_ref,
        protocol=protocol,
        connect_method=connect_method,
        startup_idle_timeout_seconds=startup_idle_timeout_seconds,
    )

    server = await asyncio.start_unix_server(
        lambda r, w: _handle_client(r, w, worker),
        path=str(path),
    )
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass

    pid_path: Path | None = None
    if pid_file:
        pid_path = Path(pid_file)
        pid_path.parent.mkdir(parents=True, exist_ok=True)
        pid_path.write_text(f"{os.getpid()}\n", encoding="utf-8")

    stop_event = asyncio.Event()

    def _request_stop(*_args: object) -> None:
        worker._stopping = True  # noqa: SLF001 — signal handler
        stop_event.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, _request_stop)

    LOGGER.info("Terminal worker listening on %s", path)
    try:
        while not stop_event.is_set() and not worker.stopping:
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=1.0)
            except TimeoutError:
                continue
    finally:
        await worker._drop_session()
        server.close()
        await server.wait_closed()
        with contextlib.suppress(OSError):
            path.unlink()
        if pid_path and pid_path.is_file():
            with contextlib.suppress(OSError):
                pid_path.unlink()
        LOGGER.info("Terminal worker stopped.")