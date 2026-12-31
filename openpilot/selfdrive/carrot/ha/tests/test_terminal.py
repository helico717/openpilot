from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import unittest
from unittest.mock import AsyncMock
import uuid
import time
from unittest.mock import patch

from openpilot.selfdrive.carrot.ha.terminal import LOCAL_WS_URL, TerminalAgent, validate_config
from openpilot.selfdrive.carrot.ha.terminal import discover, watch_discovery


class Response:
  status = 200

  def __init__(self, payload):
    self.payload = payload

  async def __aenter__(self):
    return self

  async def __aexit__(self, *args):
    pass

  def raise_for_status(self):
    pass

  async def json(self):
    return self.payload


class DiscoveryTest(unittest.IsolatedAsyncioTestCase):
  async def test_existing_config_is_sufficient_and_not_modified(self):
    original = {'url': 'https://worker.example', 'token': 'existing-upload', 'device': 'comma'}
    before = dict(original)
    resolved = {'ha_url': 'https://ha.example', 'terminal_token': 't' * 64, 'expires_at': time.time() * 1000 + 120000}
    from unittest.mock import Mock
    client = Mock()
    client.get.return_value = Response({'protocol': 1, 'config': resolved})
    result = await discover(client, original)
    self.assertEqual(result['device'], 'comma')
    self.assertEqual(original, before)
    self.assertEqual(client.get.call_args.kwargs['headers'], {'Authorization': 'Bearer existing-upload'})
    self.assertFalse(client.get.call_args.kwargs['allow_redirects'])
    resolved['expires_at'] = 1
    self.assertIsNone(await discover(client, original))
    client.get.return_value.status = 404
    self.assertIsNone(await discover(client, original))

  async def test_follows_the_name_ha_published_and_keeps_transfer_receipts(self):
    from unittest.mock import Mock
    original = {'url': 'https://worker.example', 'token': 'existing-upload', 'device': 'old'}
    value = {'ha_url': 'https://ha.example', 'terminal_token': 't' * 64, 'expires_at': time.time() * 1000 + 120000, 'device': 'new'}
    client = Mock()
    client.get.return_value = Response({'protocol': 1, 'config': value, 'receiver_device': 'new'})
    result = await discover(client, original)
    self.assertIn('device_id=old', client.get.call_args.args[0])
    receipt = hashlib.sha256(b'https://ha.exampleold').hexdigest()[:16]
    self.assertEqual((result['device'], result['receipt_id'], result['receiver_device']), ('new', receipt, 'new'))
    self.assertTrue(validate_config(result).endswith('/terminal/new'))
    self.assertEqual((await discover(client, {**original, 'device': 'new', 'receipt_id': receipt}))['receipt_id'], receipt)
    remote = AsyncMock()
    module = 'openpilot.selfdrive.carrot.ha.terminal'
    with patch(module + '.asyncio.sleep', new=AsyncMock()):
      await watch_discovery(client, original, remote, {**result, 'device': 'old'})
    remote.close.assert_awaited_once()

  async def test_revocation_closes_connection(self):
    remote = AsyncMock()
    module = 'openpilot.selfdrive.carrot.ha.terminal'
    with patch(module + '.asyncio.sleep', new=AsyncMock()), patch(module + '.discover', new=AsyncMock(return_value=None)):
      await watch_discovery(None, {}, remote, {})
    remote.close.assert_awaited_once()


class TerminalConfigTest(unittest.TestCase):
  def test_validate_config_builds_device_websocket_url(self):
    config = {"ha_url": "https://ha.example:8123", "terminal_token": "t" * 64, "device": "comma four"}
    self.assertEqual(validate_config(config), "wss://ha.example:8123/api/carrot_ha/v1/terminal/comma%20four")

  def test_reuses_carrot_web_support_pty_endpoint(self):
    self.assertEqual(LOCAL_WS_URL, "ws://127.0.0.1:7000/ws/terminal_pty?cols=100&rows=30")


class TerminalAgentTest(unittest.IsolatedAsyncioTestCase):
  async def test_onroad_rejects_session_before_local_connection(self):
    remote = AsyncMock()
    agent = TerminalAgent(status=lambda: False)
    agent.local_ready = AsyncMock(return_value=True)
    session_id = str(uuid.uuid4())

    await agent.start_local(remote, session_id)

    agent.local_ready.assert_not_awaited()
    remote.send_json.assert_awaited_once_with({"type": "ended", "session_id": session_id, "reason": "not_ready"})

  async def test_input_is_forwarded_only_for_active_offroad_session(self):
    remote = AsyncMock()
    local_ws = AsyncMock()
    agent = TerminalAgent(status=lambda: True)
    agent.local_ws = local_ws
    agent.session_id = str(uuid.uuid4())
    message = {"type": "raw", "data": "uptime\r"}

    await agent.command(remote, {"type": "input", "session_id": agent.session_id, "message": message})

    local_ws.send_json.assert_awaited_once_with(message)


class ModernWeb:
  """The rules of webapp/crates/server (access.rs, terminal.rs): own address and origin only, attach first."""
  def __init__(self, history=b"old secret\r\n", alive=True):
    self.history, self.alive, self.inputs, self.sockets = history, alive, [], []

  async def start(self):
    from aiohttp import web
    app = web.Application()
    app.router.add_get("/api/v1/terminal/status", self.status)
    app.router.add_get("/api/v1/terminal/stream", self.stream)
    self.runner = web.AppRunner(app)
    await self.runner.setup()
    site = web.TCPSite(self.runner, "127.0.0.1", 0)
    await site.start()
    self.base = "http://127.0.0.1:%d" % self.runner.addresses[0][1]
    return self

  async def status(self, request):
    from aiohttp import web
    if request.headers.getall("Host") != [self.base[7:]] or request.headers.get("Origin", self.base) != self.base:
      raise web.HTTPForbidden()
    return web.json_response({"session": "login-shell", "alive": self.alive, "pid": 5, "primary": False, "clients": 0,
                              "cols": 100, "rows": 30, "history_bytes": len(self.history)})

  async def stream(self, request):
    from aiohttp import web, WSMsgType
    if request.headers.getall("Host") != [self.base[7:]] or request.headers.getall("Origin", []) != [self.base] or request.query_string:
      raise web.HTTPForbidden()
    ws = web.WebSocketResponse(max_msg_size=16384)
    await ws.prepare(request)
    self.sockets.append(ws)
    if json.loads((await ws.receive(timeout=5)).data) != {"type": "attach", "cols": 100, "rows": 30}:
      await ws.close()
      return ws
    await ws.send_json({"type": "ready", "cols": 100, "rows": 30, "path": "/data"})
    for start in range(0, len(self.history), 5):
      await ws.send_bytes(self.history[start:start + 5])
    async for message in ws:
      if message.type != WSMsgType.BINARY:
        break  # any other control but resize and end closes the stream
      self.inputs.append(message.data)
      if message.data == b"exit\r":
        await ws.send_json({"type": "exit"})
        break
      await ws.send_bytes(b"echo " + message.data)
    await ws.close()
    return ws


class Remote:
  def __init__(self):
    self.sent = []

  async def send_json(self, payload):
    self.sent.append(payload)

  async def until(self, check):
    async with asyncio.timeout(5):
      while not (found := [item for item in self.sent if check(item)]):
        await asyncio.sleep(.01)
    return found[0]

  def output(self):
    return b"".join(base64.b64decode(item["message"]["b64"]) for item in self.sent
                    if item["type"] == "terminal" and item["message"]["type"] == "pty_output")


class ModernTerminalTest(unittest.IsolatedAsyncioTestCase):
  detect = "openpilot.selfdrive.carrot.ha.param_sync._detect_modern_web_base"

  async def open(self, **options):
    web = await ModernWeb(**options).start()
    self.addAsyncCleanup(web.runner.cleanup)
    agent, remote, session = TerminalAgent(status=lambda: True), Remote(), str(uuid.uuid4())
    self.addAsyncCleanup(agent.stop_local)
    with patch(self.detect, return_value=web.base):
      await agent.command(remote, {"type": "start", "session_id": session, "cols": 100, "rows": 30})
    self.assertEqual(remote.sent[0]["type"], "started")

    async def put(message):
      await agent.command(remote, {"type": "input", "session_id": session, "message": message})
    return web, agent, remote, put

  async def test_input_and_output_without_what_was_there_before(self):
    web, agent, remote, put = await self.open()
    await put({"type": "raw", "data": "가\r"})
    for action in ("ctrl_c", "refresh", "clear"):
      await put({"type": "control", "action": action})
    await remote.until(lambda item: item["type"] == "terminal" and b"clear" in remote.output())
    self.assertEqual(web.inputs, ["가\r".encode(), b"\x03", b"\x0c", b"clear\r"])
    self.assertEqual(remote.output(), "echo 가\recho \x03echo \x0cecho clear\r".encode())
    self.assertEqual(remote.sent[1]["message"]["type"], "meta")

  async def test_first_output_of_a_new_shell_is_shown(self):
    _, _, remote, _ = await self.open(history=b"$ ", alive=False)
    await remote.until(lambda item: remote.output() == b"$ ")

  async def test_exit_ends_the_session(self):
    _, agent, remote, put = await self.open()
    await put({"type": "raw", "data": "exit\r"})
    await remote.until(lambda item: item["type"] == "ended")
    self.assertEqual([item["message"]["type"] for item in remote.sent if item["type"] == "terminal"][-1], "pty_exit")
    self.assertIsNone(agent.session_id)

  async def test_follows_a_new_address_and_falls_back_to_the_python_web(self):
    module = "openpilot.selfdrive.carrot.ha.terminal"
    first, second = await ModernWeb().start(), await ModernWeb().start()
    self.addAsyncCleanup(second.runner.cleanup)
    agent = TerminalAgent(status=lambda: True)
    with patch(self.detect, return_value=first.base) as detect:
      self.assertTrue(await agent.local_ready())
      self.assertTrue(await agent.local_ready())
      self.assertEqual(detect.call_count, 1)
      await first.runner.cleanup()
      detect.return_value = second.base
      self.assertTrue(await agent.local_ready())
      self.assertEqual(agent.web, second.base)
      agent.web, detect.return_value = None, None
      with patch(module + ".local_json", new=AsyncMock(return_value={"ok": True})) as legacy:
        self.assertTrue(await agent.local_ready())
        legacy.assert_awaited_once()
      self.assertIsNone(agent.web)
      with patch(module + ".local_json", new=AsyncMock(return_value=None)):
        self.assertFalse(await agent.local_ready())


if __name__ == "__main__":
  unittest.main()
