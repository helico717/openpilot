import asyncio
import unittest
from unittest import mock

from openpilot.selfdrive.carrot.ha import collector, replay_upload, terminal


class Remote:
  async def __aenter__(self):
    return self

  async def __aexit__(self, *_):
    return False


class TerminalTransfersTest(unittest.TestCase):
  def test_only_the_replay_is_sent_while_connected(self):
    resolved = {'ha_url': 'https://ha.test', 'terminal_token': 't' * 64, 'device': 'car', 'receiver_device': 'car'}
    seen = []

    async def sending(config):
      seen.append(config['device'])
      try:
        await asyncio.Event().wait()
      finally:
        seen.append('stopped')

    async def waiting(*_):
      await asyncio.Event().wait()

    async def connection(_agent, _remote):
      await asyncio.sleep(0.01)
      seen.append(sorted(task.get_coro().__name__ for task in asyncio.all_tasks()))
      raise asyncio.CancelledError  # ends run() after one connection

    async def scenario():
      with mock.patch.object(collector, 'load_config', return_value={'device': 'car'}), \
           mock.patch.object(terminal, 'discover', mock.AsyncMock(return_value=resolved)), \
           mock.patch.object(terminal, 'validate_config', return_value='wss://ha.test'), \
           mock.patch.object(terminal, 'watch_discovery', waiting), \
           mock.patch.object(terminal.TerminalAgent, 'connection', connection), \
           mock.patch.object(replay_upload, 'run', sending), \
           mock.patch('aiohttp.ClientSession.ws_connect', return_value=Remote()):
        with self.assertRaises(asyncio.CancelledError):
          await terminal.run()

    asyncio.run(scenario())
    self.assertEqual(seen, ['car', ['scenario', 'sending', 'waiting'], 'stopped'])


if __name__ == '__main__':
  unittest.main()
