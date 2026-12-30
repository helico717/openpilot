import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

from openpilot.selfdrive.carrot.ha import replay_service as service


class ReplayServiceTest(unittest.TestCase):
  def setUp(self):
    temp = tempfile.TemporaryDirectory()
    self.addCleanup(temp.cleanup)
    self.root, self.state = Path(temp.name) / 'realdata', Path(temp.name) / 'replay'
    self.root.mkdir()
    self.state.mkdir()

  def segment(self, index, age, locked=False):
    directory = self.root / f'0000026e--cdea143fde--{index}'
    directory.mkdir()
    for name in ('rlog.zst', 'qcamera.ts', *(('rlog.lock',) if locked else ())):
      (directory / name).write_bytes(b'x')
      os.utime(directory / name, (time.time() - age,) * 2)
    return directory

  def enable(self, age):
    (self.state / 'enabled').touch()
    os.utime(self.state / 'enabled', (time.time() - age,) * 2)

  def command(self, code, output='{}'):
    return [sys.executable, '-c', f'print({output!r}); raise SystemExit({code})']

  def log(self):
    return [json.loads(row) for row in (self.state / 'log.jsonl').read_text().splitlines()]

  def test_off_by_default(self):
    self.segment(1, 100)
    self.assertEqual(service.step(self.root, self.state, self.command(0)), service.IDLE_S)
    self.assertEqual(list(self.state.iterdir()), [])

  def test_newest_finished_since_enabling_and_never_the_open_one(self):
    self.segment(0, 1000)
    self.segment(1, 200)
    newest = self.segment(2, 100)
    self.segment(3, 50, locked=True)
    self.segment(4, 1)
    self.enable(500)
    self.assertEqual(service.pending(self.root, self.state), newest)
    for index in (1, 2):
      result = self.state / 'out' / f'0000026e--cdea143fde--{index}'
      result.mkdir(parents=True)
      (result / 'info.json.gz').touch()
    self.assertIsNone(service.pending(self.root, self.state))

  def test_deferred_is_retried_and_failed_is_not(self):
    segment = self.segment(1, 100)
    self.enable(500)
    self.assertEqual(service.step(self.root, self.state, self.command(75, '{"deferred": "80 C"}'), is_parked=lambda: True), service.DEFER_S)
    self.assertEqual(service.pending(self.root, self.state), segment)
    self.assertEqual(service.step(self.root, self.state, self.command(1, 'broken'), is_parked=lambda: True), 1)
    self.assertIsNone(service.pending(self.root, self.state))
    self.assertEqual([row.get('deferred', row.get('exit')) for row in self.log()], ['80 C', 1])

  def test_timeout_is_ended_and_retried_a_limited_number_of_times(self):
    segment = self.segment(1, 100)
    self.enable(500)
    limit, service.TIMEOUT_S = service.TIMEOUT_S, .3
    self.addCleanup(setattr, service, 'TIMEOUT_S', limit)
    start = time.monotonic()
    for _ in range(service.TIMEOUTS):
      self.assertEqual(service.pending(self.root, self.state), segment)
      service.step(self.root, self.state, [sys.executable, '-c', 'import time; time.sleep(30)'], is_parked=lambda: True)
    self.assertLess(time.monotonic() - start, 10)
    self.assertIsNone(service.pending(self.root, self.state))

  def result(self, index, age=100, files=('info.json.gz', 'qcamera.ts'), size=10):
    result = self.state / 'out' / f'0000026e--cdea143fde--{index}'
    result.mkdir(parents=True)
    for name in files:
      (result / name).write_bytes(b'x' * size)
      os.utime(result / name, (time.time() - age,) * 2)
    return result

  def names(self):
    return sorted(p.name.rsplit('--')[-1] for p in (self.state / 'out').iterdir())

  def test_only_complete_results_outlive_their_recording(self):
    self.segment(1, 100)
    self.result(1, files=())
    self.result(2)
    self.result(3, files=('info.json.gz',))
    self.result(4, files=('qcamera.ts', 'hud.json.gz'))
    (self.state / 'out' / 'unrelated').mkdir()
    service.prune(self.root, self.state)
    self.assertEqual(self.names(), ['1', '2', 'unrelated'])

  def test_kept_results_are_limited_and_the_oldest_go_first(self):
    limit, service.KEEP_BYTES = service.KEEP_BYTES, 50
    self.addCleanup(setattr, service, 'KEEP_BYTES', limit)
    self.segment(9, 9000)
    self.result(9, age=9000)  # recording still there: never counted or removed
    for index, age in ((1, 100), (2, 900), (3, 500)):
      self.result(index, age)
    service.prune(self.root, self.state)
    self.assertEqual(self.names(), ['1', '3', '9'])

  def backfill(self, backlog, code=0, is_parked=lambda: True):
    return service.step(self.root, self.state, self.command(code), backlog, is_parked)

  def finish(self, index):
    (self.state / 'out' / f'0000026e--cdea143fde--{index}' / 'info.json.gz').touch()

  def test_backfill_converts_old_recordings_newest_first_and_turns_itself_off(self):
    for index, age in ((0, 90000), (1, 80000), (2, 70000)):
      self.segment(index, age)
    self.segment(3, 50, locked=True)
    (self.state / 'backfill').touch()
    backlog, order = service.Backlog(), []
    while (self.state / 'backfill').exists():
      item = backlog.next(self.root, self.state)
      self.backfill(backlog)
      if item is not None:
        order.append(item.name[-1])
        self.finish(item.name[-1])
    self.assertEqual(order, ['2', '1', '0'])
    self.assertEqual(self.log()[-1], {'at': self.log()[-1]['at'], 'backfill': 'finished'})
    self.assertFalse((self.state / 'enabled').exists())

  def test_backfill_waits_while_driving_but_new_segments_go_on(self):
    self.segment(0, 90000)
    (self.state / 'backfill').touch()
    self.assertEqual(self.backfill(service.Backlog(), is_parked=lambda: False), service.IDLE_S)
    self.assertFalse((self.state / 'log.jsonl').exists())
    self.assertTrue((self.state / 'backfill').exists())
    self.enable(500)
    self.segment(1, 100)
    self.assertEqual(self.backfill(service.Backlog(), is_parked=lambda: False), service.IDLE_S)  # never tried here yet
    self.result(7)
    self.assertEqual(self.backfill(service.Backlog(), is_parked=lambda: False), 1)
    self.assertEqual(self.names(), ['1', '7'])

  def test_backfill_retries_deferred_and_passes_over_deleted_and_bad_ones(self):
    segments = [self.segment(index, 1000 * (index + 1)) for index in range(3)]
    (self.state / 'backfill').touch()
    backlog = service.Backlog()
    self.assertEqual(self.backfill(backlog, 75), service.DEFER_S)
    self.assertEqual(backlog.next(self.root, self.state), segments[0])
    self.assertEqual(self.backfill(backlog, 1), 1)
    self.assertEqual([p.name for p in (self.state / 'out' / segments[0].name).iterdir()], ['failed'])
    for path in segments[1].iterdir():
      path.unlink()
    segments[1].rmdir()
    self.assertEqual(backlog.next(self.root, self.state), segments[2])

  def test_video_stays_when_the_recording_is_deleted(self):
    segment = self.segment(1, 100)
    self.assertTrue(service.convert(segment, self.state, self.command(0)))
    self.finish(1)
    for path in segment.iterdir():
      path.unlink()
    segment.rmdir()
    service.prune(self.root, self.state)
    self.assertEqual((self.state / 'out' / segment.name / 'qcamera.ts').read_bytes(), b'x')

  def test_unknown_drive_state_is_not_parked(self):
    self.assertFalse(service.parked(self.state))
    for offroad, onroad, expected in ((b'1', b'0', True), (b'0', b'1', False), (b'1', b'1', False), (b'', b'', False)):
      (self.state / 'IsOffroad').write_bytes(offroad)
      (self.state / 'IsOnroad').write_bytes(onroad)
      self.assertEqual(service.parked(self.state), expected)

  def test_command_line_switches(self):
    self.segment(1, 100)
    with contextlib.redirect_stdout(io.StringIO()) as output:
      service.main(['status'], self.root, self.state)
      self.assertEqual(list(self.state.iterdir()), [])
      service.main(['backfill'], self.root, self.state)
      self.assertTrue((self.state / 'backfill').exists())
      service.main(['backfill-stop'], self.root, self.state)
    self.assertEqual(list(self.state.iterdir()), [])
    self.assertIn('남음 1', output.getvalue())
    with self.assertRaises(SystemExit):
      service.main(['everything'], self.root, self.state)


class WindowTest(unittest.TestCase):
  def test_only_the_last_two_weeks_are_converted_counted_and_kept(self):
    with tempfile.TemporaryDirectory() as temp:
      root, state = Path(temp) / 'root', Path(temp) / 'state'
      for name, days in (('in--1', 13.9), ('out--1', 14.1)):
        (root / name).mkdir(parents=True)
        for file in ('rlog.zst', 'qcamera.ts'):
          (root / name / file).write_bytes(b'x')
          os.utime(root / name / file, (time.time() - days * 86400,) * 2)
      state.mkdir()
      backlog = service.Backlog()
      self.assertEqual(backlog.next(root, state).name, 'in--1')
      self.assertEqual([d.name for d in backlog.items], ['in--1'])
      self.assertEqual(service.counts(root, state)['recorded'], 1)
      (state / 'enabled').touch()
      os.utime(state / 'enabled', (1, 1))
      (state / 'out' / 'in--1').mkdir(parents=True)
      (state / 'out' / 'in--1' / 'sent').touch()
      self.assertIsNone(service.pending(root, state))
      for name, days in (('gone--1', 13), ('gone--2', 15)):
        (state / 'out' / name).mkdir()
        for file in ('info.json.gz', 'qcamera.ts'):
          (state / 'out' / name / file).write_bytes(b'x')
          os.utime(state / 'out' / name / file, (time.time() - days * 86400,) * 2)
      service.prune(root, state)
      self.assertEqual(sorted(p.name for p in (state / 'out').iterdir()), ['gone--1', 'in--1'])


if __name__ == '__main__':
  unittest.main()
