import asyncio
import tempfile
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch
import uuid
from openpilot.selfdrive.carrot.ha.terminal_onroad import enabled, note_motion, parked, set_enabled
from openpilot.selfdrive.carrot.ha.terminal import TerminalAgent


class OnroadAccessTest(unittest.TestCase):
  def test_default_enable_disable_and_reboot(self):
    with tempfile.TemporaryDirectory() as root:
      state, boot = Path(root) / "state.json", Path(root) / "boot"
      boot.write_text("boot-a")
      self.assertFalse(enabled(state, boot))
      set_enabled(True, state, boot)
      self.assertTrue(enabled(state, boot))
      boot.write_text("boot-b")
      self.assertFalse(enabled(state, boot))
      set_enabled(True, state, boot)
      set_enabled(False, state, boot)
      self.assertFalse(enabled(state, boot))

  def test_malformed_and_missing_boot_fail_closed(self):
    with tempfile.TemporaryDirectory() as root:
      state, boot = Path(root) / "state.json", Path(root) / "boot"
      state.write_text("[]")
      boot.write_text("boot-a")
      self.assertFalse(enabled(state, boot))
      state.write_text("invalid")
      self.assertFalse(enabled(state, boot))
      boot.unlink()
      self.assertFalse(enabled(state, boot))

  def test_agent_uses_override_without_falsifying_offroad(self):
    with patch("openpilot.selfdrive.carrot.ha.terminal.is_offroad", return_value=False), patch("openpilot.selfdrive.carrot.ha.terminal_onroad.enabled", return_value=True):
      agent = TerminalAgent()
      self.assertFalse(agent.offroad_status())
      self.assertTrue(agent.status())
      agent.onroad_override = lambda: False
      self.assertFalse(agent.status())


class ParkedAccessTest(unittest.IsolatedAsyncioTestCase):
  def setUp(self):
    self.addCleanup(note_motion, None)
    note_motion(None)

  def test_only_fresh_standing_park_counts(self):
    self.assertFalse(parked(100))
    note_motion({"gear": "park", "speed_mps": 0.0}, 100)
    self.assertTrue(parked(100))
    self.assertTrue(parked(103.9))
    self.assertFalse(parked(104))
    for motion in (None, {}, {"gear": "park"}, {"gear": "park", "speed_mps": float("nan")}, {"gear": "park", "speed_mps": 0.5},
                   {"gear": "park", "speed_mps": -0.5}, *({"gear": gear, "speed_mps": 0.0} for gear in ("drive", "reverse", "neutral", "unknown", None))):
      note_motion({"gear": "park", "speed_mps": 0.0}, 100)
      note_motion(motion, 100)
      self.assertFalse(parked(100), motion)

  async def test_session_ends_soon_after_leaving_park(self):
    with patch("openpilot.selfdrive.carrot.ha.terminal.is_offroad", return_value=False), \
         patch("openpilot.selfdrive.carrot.ha.terminal_onroad.enabled", return_value=False):
      agent, remote, session = TerminalAgent(), AsyncMock(), str(uuid.uuid4())
      agent.local_ready = AsyncMock(return_value=True)
      self.assertFalse(agent.status())
      note_motion({"gear": "park", "speed_mps": 0.0})
      agent.session_id, agent.local_ws, agent.local_client = session, AsyncMock(), AsyncMock()
      local = agent.local_ws
      task = asyncio.create_task(agent.status_loop(remote))
      try:
        await asyncio.sleep(0.1)
        first = remote.send_json.await_args.args[0]
        self.assertEqual((first["offroad"], first["onroad_override"], first["local_ready"]), (False, True, True))
        self.assertEqual(agent.session_id, session)
        note_motion({"gear": "drive", "speed_mps": 0.0})
        # typing is refused at once
        await agent.command(remote, {"type": "input", "session_id": session, "message": {"type": "raw", "data": "x"}})
        local.send_json.assert_not_awaited()
        self.assertIsNone(agent.session_id)
        # without typing the session ends within about a second
        note_motion({"gear": "park", "speed_mps": 0.0})
        await asyncio.sleep(1.1)
        agent.session_id = session
        note_motion(None)
        await asyncio.sleep(1.3)
        self.assertIsNone(agent.session_id)
        last = remote.send_json.await_args.args[0]
        self.assertEqual((last["onroad_override"], last["local_ready"]), (False, False))
      finally:
        task.cancel()


if __name__ == "__main__":
  unittest.main()
