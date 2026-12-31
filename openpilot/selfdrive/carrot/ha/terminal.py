"""Outbound HA relay for the PTY shared by Carrot Web and support_terminal.

Modern Carrot Web listens on the Wi-Fi/LAN address only and has its own stream format;
the Python web, which also takes over when the modern one cannot start, uses the loopback one.
"""
from __future__ import annotations

import asyncio
import base64
from contextlib import suppress
import json
import time
from urllib.parse import quote, urlencode, urlsplit, urlunsplit
import uuid


PROTOCOL = 1
MAX_REMOTE_BYTES = 131072
LOCAL_STATUS_URL = "http://127.0.0.1:7000/api/terminal_pty/status"
LOCAL_WS_URL = "ws://127.0.0.1:7000/ws/terminal_pty?cols=100&rows=30"
MODERN_STATUS = "/api/v1/terminal/status"
MODERN_STREAM = "/api/v1/terminal/stream"


def validate_config(config: dict) -> str:
  if not isinstance(config, dict):
    raise ValueError("invalid configuration")
  address = config.get("ha_url", "")
  if not isinstance(address, str) or any(ord(char) <= 32 for char in address):
    raise ValueError("invalid HA URL")
  url = urlsplit(address)
  if (url.scheme != "https" or not url.hostname or url.path not in ("", "/")
      or url.query or url.fragment or url.username or url.password or url.port == 0):
    raise ValueError("ha_url must be an HTTPS base URL")
  token = config.get("terminal_token", "")
  if (not isinstance(token, str) or not 32 <= len(token) <= 256 or not token.isascii()
      or any(char.isspace() for char in token)):
    raise ValueError("invalid terminal token")
  device_id = config.get("device", "")
  if not isinstance(device_id, str) or not device_id or len(device_id) > 128 or "/" in device_id:
    raise ValueError("invalid device ID")
  return urlunsplit(("wss", url.netloc, "/api/carrot_ha/v1/terminal/" + quote(device_id, safe=""), "", ""))


def _param_bool(value) -> bool | None:
  if isinstance(value, bool):
    return value
  if isinstance(value, bytes):
    value = value.decode(errors="ignore")
  if isinstance(value, str):
    text = value.strip().lower()
    if text in ("1", "true"):
      return True
    if text in ("0", "false"):
      return False
  return None


def is_offroad() -> bool:
  try:
    from openpilot.common.params import Params
    params = Params()
    return _param_bool(params.get("IsOffroad")) is True and _param_bool(params.get("IsOnroad")) is False
  except Exception:
    return False


async def local_json(url: str) -> dict | None:
  import aiohttp
  try:
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=2)) as client:
      async with client.get(url, allow_redirects=False) as response:
        data = await response.json() if response.status == 200 else None
        return data if isinstance(data, dict) else None
  except (aiohttp.ClientError, OSError, ValueError, TimeoutError):
    return None


async def modern_status(base: str | None) -> dict | None:
  data = await local_json(base + MODERN_STATUS) if base else None
  return data if data is not None and type(data.get("alive")) is bool and type(data.get("history_bytes")) is int else None


class LegacyTerminal:
  """The JSON messages of the Python web are also those HA uses."""
  @classmethod
  async def open(cls, client):
    return cls(await client.ws_connect(LOCAL_WS_URL, heartbeat=10, max_msg_size=1048576, compress=0))

  def __init__(self, ws):
    self.ws = ws
    self.send_json = ws.send_json
    self.close = ws.close

  async def messages(self):
    import aiohttp
    async for message in self.ws:
      if message.type == aiohttp.WSMsgType.TEXT:
        if len(message.data.encode()) > 1048576:
          raise ValueError("local terminal message is too large")
        payload = message.json()
        if not isinstance(payload, dict) or payload.get("type") not in (
            "meta", "pty_output", "pty_resize", "pty_exit", "error"):
          raise ValueError("invalid local terminal message")
        yield payload
      elif message.type == aiohttp.WSMsgType.ERROR:
        raise ConnectionError("local terminal failed")


class ModernTerminal:
  """Terminal bytes travel in binary frames, text frames carry only session controls."""
  CONTROLS = {"ctrl_c": b"\x03", "clear": b"clear\r", "refresh": b"\x0c"}

  @classmethod
  async def open(cls, client, base: str):
    status = await modern_status(base)
    if status is None:
      raise ConnectionError("Carrot Web is gone")
    ws = await client.ws_connect(base.replace("http", "ws", 1) + MODERN_STREAM, origin=base,
                                 heartbeat=10, max_msg_size=1048576, compress=0)
    await ws.send_json({"type": "attach", "cols": 100, "rows": 30})
    return cls(ws, status["history_bytes"] if status["alive"] else 0)

  def __init__(self, ws, history: int):
    # The web first repeats the earlier output, without marking it as such.
    self.ws, self.history = ws, history
    self.close = ws.close

  async def send_json(self, message: dict) -> None:
    await self.ws.send_bytes(message["data"].encode() if message["type"] == "raw" else self.CONTROLS[message["action"]])

  async def messages(self):
    import aiohttp
    async for message in self.ws:
      if message.type == aiohttp.WSMsgType.BINARY:
        old = min(self.history, len(message.data))
        self.history -= old
        for data, replay in ((message.data[:old], True), (message.data[old:], False)):
          if data:
            yield {"type": "pty_output", "session": "login-shell", "b64": base64.b64encode(data).decode(), "replay": replay}
      elif message.type == aiohttp.WSMsgType.TEXT:
        event = message.json()
        kind = event.get("type") if isinstance(event, dict) else None
        if kind == "ready":
          yield {"type": "meta", "mode": "pty", "session": "login-shell", "cols": event.get("cols"), "rows": event.get("rows")}
        elif kind == "resize":
          yield {"type": "pty_resize", "session": "login-shell", "cols": event.get("cols"), "rows": event.get("rows")}
        elif kind == "exit":
          yield {"type": "pty_exit", "session": "login-shell", "exit_code": None}
        elif kind != "path":
          raise ValueError("invalid local terminal message")
      elif message.type == aiohttp.WSMsgType.ERROR:
        raise ConnectionError("local terminal failed")


class TerminalAgent:
  def __init__(self, status=None):
    from openpilot.selfdrive.carrot.ha.terminal_onroad import enabled, parked
    self.offroad_status = is_offroad if status is None else status
    self.onroad_override = (lambda: parked() or enabled()) if status is None else lambda: False
    self.status = lambda: self.offroad_status() or self.onroad_override()
    self.local_ws = None
    self.local_client = None
    self.local_task = None
    self.session_id = None
    self.web = None  # address of the modern web, None for the Python one
    self.send_lock = asyncio.Lock()
    self.stop_lock = asyncio.Lock()

  async def local_ready(self) -> bool:
    if not self.status():
      return False
    if await modern_status(self.web) is not None:
      return True
    from openpilot.selfdrive.carrot.ha.param_sync import _detect_modern_web_base
    self.web = await asyncio.to_thread(_detect_modern_web_base)  # the address changes with the Wi-Fi
    if await modern_status(self.web) is not None:
      return True
    self.web = None
    data = await local_json(LOCAL_STATUS_URL)
    # Opening the stream starts the shared PTY when it is not alive yet.
    return data is not None and data.get("ok") is True

  async def send(self, remote, payload: dict) -> None:
    async with self.send_lock, asyncio.timeout(5):
      await remote.send_json(payload)

  async def start_local(self, remote, session_id: str) -> None:
    if self.session_id is not None:
      await self.send(remote, {"type": "ended", "session_id": session_id, "reason": "busy"})
      return
    if not self.status() or not await self.local_ready():
      await self.send(remote, {"type": "ended", "session_id": session_id, "reason": "not_ready"})
      return
    import aiohttp
    client = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
    try:
      # Both are backed by the same PTY as the terminal page of Carrot Web.
      local_ws = await (ModernTerminal.open(client, self.web) if self.web else LegacyTerminal.open(client))
    except Exception:
      await client.close()
      await self.send(remote, {"type": "ended", "session_id": session_id, "reason": "local_unavailable"})
      return
    self.local_client = client
    self.local_ws = local_ws
    self.session_id = session_id
    self.local_task = asyncio.create_task(self.pump_local(remote, local_ws, session_id))
    await self.send(remote, {"type": "started", "session_id": session_id})

  async def pump_local(self, remote, local_ws, session_id: str) -> None:
    import aiohttp
    reason = "local_ended"
    try:
      async for payload in local_ws.messages():
        # Never disclose terminal contents that predate this HA session.
        if payload.get("type") == "pty_output" and payload.get("replay") is True:
          continue
        await self.send(remote, {"type": "terminal", "session_id": session_id, "message": payload})
    except (aiohttp.ClientError, ConnectionError, RuntimeError, ValueError, TimeoutError):
      reason = "local_error"
    finally:
      if self.session_id == session_id:
        await self.stop_local()
        with suppress(ConnectionError, RuntimeError, TimeoutError):
          await self.send(remote, {"type": "ended", "session_id": session_id, "reason": reason})

  async def stop_local(self) -> None:
    async with self.stop_lock:
      local_ws, client, task = self.local_ws, self.local_client, self.local_task
      self.local_ws = None
      self.local_client = None
      self.local_task = None
      self.session_id = None
    if local_ws is not None:
      await local_ws.close()
    if client is not None:
      await client.close()
    if task is not None and task is not asyncio.current_task():
      task.cancel()
      with suppress(asyncio.CancelledError):
        await task

  async def command(self, remote, data: dict) -> None:
    if not isinstance(data, dict):
      raise ValueError("invalid terminal command")
    kind = data.get("type")
    if kind == "hello":
      if data.get("protocol") != PROTOCOL:
        raise ValueError("unsupported terminal protocol")
      return
    session_id = data.get("session_id")
    if not isinstance(session_id, str):
      raise ValueError("missing terminal session")
    uuid.UUID(session_id)
    if kind == "start":
      await self.start_local(remote, session_id)
      return
    if kind == "stop":
      if session_id == self.session_id:
        await self.stop_local()
      return
    if kind != "input":
      raise ValueError("unsupported terminal command")
    if session_id != self.session_id or self.local_ws is None:
      return
    if not self.status():
      await self.stop_local()
      await self.send(remote, {"type": "ended", "session_id": session_id, "reason": "device_not_offroad"})
      return
    message = data.get("message")
    if not isinstance(message, dict):
      raise ValueError("invalid terminal input")
    input_type = message.get("type")
    if input_type == "raw":
      value = message.get("data")
      if not isinstance(value, str) or not value or len(value.encode()) > 4096:
        raise ValueError("invalid raw terminal input")
    elif input_type == "control":
      if message.get("action") not in ("ctrl_c", "clear", "refresh"):
        raise ValueError("unsupported terminal control")
    else:
      raise ValueError("unsupported terminal input")
    await self.local_ws.send_json(message)

  async def status_loop(self, remote) -> None:
    while True:
      offroad = self.offroad_status()
      onroad_override = self.onroad_override()
      allowed = offroad or onroad_override
      ready = allowed and await self.local_ready()
      if not allowed and self.session_id is not None:
        old_session = self.session_id
        await self.stop_local()
        await self.send(remote, {"type": "ended", "session_id": old_session, "reason": "device_not_offroad"})
      await self.send(remote, {
        "type": "status",
        "protocol": PROTOCOL,
        "offroad": offroad,
        "onroad_override": onroad_override,
        "local_ready": ready,
      })
      for _ in range(3):  # leaving P or driving off must not wait for the next report
        await asyncio.sleep(1)
        if self.status() != allowed:
          break

  async def connection(self, remote) -> None:
    import aiohttp
    status_task = asyncio.create_task(self.status_loop(remote))
    try:
      async for message in remote:
        if message.type == aiohttp.WSMsgType.TEXT:
          if len(message.data.encode()) > MAX_REMOTE_BYTES:
            raise ValueError("terminal message is too large")
          await self.command(remote, message.json())
        elif message.type in (aiohttp.WSMsgType.BINARY, aiohttp.WSMsgType.ERROR):
          raise ValueError("invalid terminal server message")
    finally:
      status_task.cancel()
      with suppress(asyncio.CancelledError):
        await status_task
      await self.stop_local()


async def discover(client, config):
  """Use the existing upload identity; never write connection.json."""
  address = config.get('url', '')
  url = urlsplit(address)
  allowed_path = url.path.rstrip('/') in ('', '/carrot-receiver') if config.get('transport') == 'direct' else url.path in ('', '/')
  if url.scheme != 'https' or not url.hostname or url.username or url.password or url.query or url.fragment or not allowed_path:
    raise ValueError('invalid Worker URL')
  async with client.get(
    address.rstrip('/') + '/api/terminal/bootstrap?' + urlencode({'device_id': config['device']}),
    headers={'Authorization': 'Bearer ' + config['token']}, allow_redirects=False,
  ) as response:
    if response.status == 404:
      return None  # Older Workers are supported while rollout is in progress.
    response.raise_for_status()
    payload = await response.json()
  value = payload.get('config')
  if payload.get('protocol') != PROTOCOL or not isinstance(value, dict):
    return None
  expiry = value.get('expires_at')
  if not isinstance(expiry, (int, float)) or not time.time() * 1000 < expiry <= time.time() * 1000 + 240000:
    return None
  from openpilot.selfdrive.carrot.ha.direct_connection import receipt_id
  # HA and this device may use different names while the vehicle is being renamed.
  result = {**value, 'device': value.get('device') or config['device'],
            'receipt_id': receipt_id(value['ha_url'], config), 'receiver_device': payload.get('receiver_device')}
  validate_config(result)
  return result


async def watch_discovery(client, original, remote, resolved):
  while True:
    await asyncio.sleep(15)
    try:
      latest = await discover(client, original)
      valid = latest and all(latest.get(key) == resolved.get(key) for key in ('ha_url', 'terminal_token', 'device'))
    except Exception:
      valid = False
    if not valid:
      await remote.close()
      return


async def run() -> None:
  import aiohttp
  from openpilot.selfdrive.carrot.ha.collector import load_config

  agent = TerminalAgent()
  delay = 2
  while True:
    config = load_config()
    if not config or config.get('_awaiting_provision'):
      await asyncio.sleep(30)
      continue
    try:
      timeout = aiohttp.ClientTimeout(total=20)
      async with aiohttp.ClientSession(timeout=timeout) as client:
        resolved = await discover(client, config)
        if not resolved:
          await asyncio.sleep(30)
          continue
        url = validate_config(resolved)
        # Only when the receiver and HA both use it; until then the old name still works everywhere.
        if config.get('transport') == 'direct' and resolved['receiver_device'] == resolved['device'] != config['device']:
          from openpilot.selfdrive.carrot.ha.direct_connection import adopt_device
          if adopt_device(resolved['receiver_device'], resolved['ha_url']):
            print("[Carrot HA terminal] saved the new device name; used from the next start", flush=True)
        async with client.ws_connect(
          url,
          headers={"Authorization": "Bearer " + resolved["terminal_token"]},
          heartbeat=10,
          max_msg_size=MAX_REMOTE_BYTES,
          compress=0,
        ) as remote:
          print("[Carrot HA terminal] connected; waiting for an HA administrator", flush=True)
          delay = 2
          watcher = asyncio.create_task(watch_discovery(client, config, remote, resolved))
          from openpilot.selfdrive.carrot.ha.driving_logs import run as sync_driving_logs
          logs_task = asyncio.create_task(sync_driving_logs(resolved))
          from openpilot.selfdrive.carrot.ha.replay_upload import run as sync_replay
          replay_task = asyncio.create_task(sync_replay(resolved))
          try:
            await agent.connection(remote)
          finally:
            watcher.cancel()
            logs_task.cancel()
            replay_task.cancel()
            await asyncio.gather(watcher, logs_task, replay_task, return_exceptions=True)
    except (aiohttp.ClientError, OSError, ValueError, RuntimeError, TimeoutError) as exc:
      print(f"[Carrot HA terminal] connection unavailable: {type(exc).__name__}", flush=True)
    await asyncio.sleep(delay)
    delay = min(delay * 2, 60)


def run_in_thread() -> None:
  try:
    asyncio.run(run())
  except Exception as exc:
    print(f"[Carrot HA terminal] stopped: {type(exc).__name__}: {exc}", flush=True)


if __name__ == "__main__":
  asyncio.run(run())
