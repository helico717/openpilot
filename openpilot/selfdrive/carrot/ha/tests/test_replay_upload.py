import asyncio
import json
import os
from pathlib import Path
import tempfile
import time
import unittest

from openpilot.selfdrive.carrot.ha import replay_service as service, replay_upload as upload


class ReplayUploadTest(unittest.TestCase):
  def setUp(self):
    temp = tempfile.TemporaryDirectory()
    self.addCleanup(temp.cleanup)
    self.state = Path(temp.name) / 'replay'

  def result(self, name, age, files=(*upload.FILES, 'qcamera.mp4')):
    directory = self.state / 'out' / name
    directory.mkdir(parents=True)
    for file in files:
      (directory / file).write_bytes(b'x')
      os.utime(directory / file, (time.time() - age,) * 2)
    return directory

  def switches(self):
    return sorted(p.name for p in self.state.iterdir()) if self.state.exists() else []

  def test_ha_switch_starts_both_once_and_stops_only_what_it_started(self):
    self.assertFalse(upload.apply_policy(self.state, {'enabled': False, 'generation': 'disabled'}))
    self.assertEqual(self.switches(), [])
    on = {'enabled': True, 'generation': 'a'}
    self.assertTrue(upload.apply_policy(self.state, on))
    self.assertEqual(self.switches(), ['backfill', 'enabled', 'policy.json'])
    (self.state / 'backfill').unlink()  # finished
    self.assertTrue(upload.apply_policy(self.state, on))
    self.assertEqual(self.switches(), ['enabled', 'policy.json'])
    self.assertFalse(upload.apply_policy(self.state, {'enabled': False, 'generation': 'b'}))
    self.assertEqual(self.switches(), [])
    (self.state / 'enabled').touch()  # by hand
    self.assertFalse(upload.apply_policy(self.state, {'enabled': False, 'generation': 'b'}))
    self.assertEqual(self.switches(), ['enabled'])
    for bad in ({}, {'enabled': 'true', 'generation': 'x'}, {'enabled': True}):
      self.assertFalse(upload.apply_policy(self.state, bad))

  def test_newest_drive_first_in_order_and_only_complete_unsent_results(self):
    self.result('old--1', 900)
    self.result('new--10', 100)
    self.result('new--9', 160)
    self.result('new--11', 40, files=('hud.json.gz', 'qcamera.mp4'))
    upload.mark_sent(self.result('new--8', 220))
    self.result('past--1', 14 * 86400 + 60)
    self.assertEqual([result.name for _, result, _ in upload.ready(self.state)], ['new--9', 'new--10', 'old--1'])

  def test_sent_segment_frees_its_space_and_is_not_converted_again(self):
    result = self.result('new--1', 100)
    upload.mark_sent(result)
    self.assertEqual([p.name for p in result.iterdir()], ['sent'])
    self.assertTrue(service.finished(self.state, 'new--1'))
    self.assertTrue(service.proven(self.state))
    service.prune(self.state / 'realdata', self.state)  # recording gone
    self.assertFalse(result.exists())

  def test_rejected_segment_is_resent_converted_again_and_then_postponed(self):
    root = self.state / 'realdata'
    result = self.result('new--1', 100)
    (root / 'new--1').mkdir(parents=True)
    self.result('new--2', 40)
    names = lambda: [result.name for _, result, _ in upload.ready(self.state)]
    upload.reject(result, root, self.state)
    self.assertEqual(names(), ['new--1', 'new--2'])
    upload.reject(result, root, self.state)
    self.assertEqual([p.name for p in result.iterdir()], ['rejected'])
    self.assertFalse(service.finished(self.state, 'new--1'))
    self.assertTrue((self.state / 'backfill').exists())
    for file in (*upload.FILES, 'qcamera.ts'):
      (result / file).write_bytes(b'x')
    self.assertEqual(names(), ['new--1', 'new--2'])
    upload.reject(result, root, self.state)
    self.assertEqual(names(), ['new--2'])
    self.assertTrue((result / 'info.json.gz').exists())
    os.utime(result / 'rejected', (time.time() - upload.POSTPONE_S - 1,) * 2)
    self.assertIn('new--1', names())

  def test_result_without_recording_is_never_discarded_by_a_rejection(self):
    result = self.result('new--1', 100)
    for _ in range(5):
      upload.reject(result, self.state / 'realdata', self.state)
    self.assertTrue((result / 'info.json.gz').exists() and (result / 'qcamera.mp4').exists())

  def test_segments_ha_already_has_are_not_converted_again(self):
    root = self.state / 'realdata'
    for name in ('new--1', 'new--2', 'new--3'):
      (root / name).mkdir(parents=True)
      for file in ('rlog.zst', 'qcamera.ts'):
        (root / name / file).write_bytes(b'x')
        os.utime(root / name / file, (time.time() - 100,) * 2)
    self.result('new--3', 100)  # converted here, not sent yet
    asked = []

    class Answer:
      def __init__(self, value):
        self.value = value

      async def __aenter__(self):
        return self

      async def __aexit__(self, *args):
        pass

      def raise_for_status(self):
        pass

      async def json(self):
        return self.value

    class Client:
      def __init__(self, value):
        self.value = value

      def post(self, url, json, **kwargs):
        asked.append(sorted(json['segments']))
        return Answer(self.value)
    with self.assertRaises(ValueError):
      asyncio.run(upload.skip_known(Client({}), '', root, self.state))
    self.assertFalse(service.finished(self.state, 'new--1'))
    asyncio.run(upload.skip_known(Client({'missing': ['new--2']}), '', root, self.state))
    self.assertEqual(asked[-1], ['new--1', 'new--2'])
    self.assertEqual([service.finished(self.state, f'new--{i}') for i in (1, 2, 3)], [True, False, True])
    self.assertFalse((self.state / 'out' / 'new--2').exists())
    self.assertFalse((self.state / 'out' / 'new--3' / 'sent').exists())

  def test_missing_network_state_is_not_limited(self):
    self.state.mkdir()
    self.assertFalse(upload.limited_network(self.state))
    (self.state / 'NetworkMetered').write_bytes(b'1')
    self.assertTrue(upload.limited_network(self.state))

  def test_send_checks_every_acknowledgement(self):
    result = self.result('new--1', 100)

    class Answer:
      def __init__(self, value):
        self.value = value

      async def __aenter__(self):
        return self

      async def __aexit__(self, *args):
        pass

      def raise_for_status(self):
        pass

      async def json(self):
        return self.value

    class Client:
      def __init__(self, offset):
        self.offset, self.committed = offset, None

      def put(self, *args, **kwargs):
        return Answer({'offset': self.offset})

      def post(self, url, json, **kwargs):
        self.committed = json
        return Answer({'complete': True})
    client = Client(1)
    asyncio.run(upload.send(client, '', 5., result, result / 'qcamera.mp4', self.state))
    self.assertEqual(sorted(client.committed['files']), sorted([*upload.FILES, 'qcamera.mp4']))
    self.assertEqual(json.loads(json.dumps(client.committed))['segment'], 'new--1')
    client = Client(2)
    with self.assertRaises(ValueError):
      asyncio.run(upload.send(client, '', 5., result, result / 'qcamera.mp4', self.state))
    self.assertIsNone(client.committed)


if __name__ == '__main__':
  unittest.main()
