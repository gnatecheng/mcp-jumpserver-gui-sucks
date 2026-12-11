import asyncio
import json
import unittest
from pathlib import Path

from mcp_jumpserver_gui_sucks.terminal_worker import TerminalReuseWorker, unix_request


class TerminalWorkerProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def test_dispatch_ping_without_session(self) -> None:
        worker = TerminalReuseWorker(asset_ref="asset", account_ref="account")
        payload = await worker.dispatch({"op": "ping"})
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["session_open"])

    async def test_unix_socket_round_trip(self) -> None:
        from mcp_jumpserver_gui_sucks import terminal_worker as tw

        sock_path = Path("/tmp/jms-terminal-worker-test.sock")
        if sock_path.exists():
            sock_path.unlink()

        worker = TerminalReuseWorker(asset_ref="asset", account_ref="account")
        server = await asyncio.start_unix_server(
            lambda r, w: tw._handle_client(r, w, worker),
            path=str(sock_path),
        )

        async def client_ping() -> dict:
            return await asyncio.to_thread(
                unix_request,
                str(sock_path),
                {"op": "ping"},
                timeout_seconds=5.0,
            )

        try:
            response = await client_ping()
        finally:
            server.close()
            await server.wait_closed()
            sock_path.unlink(missing_ok=True)

        self.assertTrue(response["ok"])

if __name__ == "__main__":
    unittest.main()