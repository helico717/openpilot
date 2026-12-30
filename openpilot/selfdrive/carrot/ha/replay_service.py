"""Convert recorded segments for the replay, one at a time. Off by default.

Two independent switches, both files in STATE, which replay_upload sets from the HA switch:
  enabled   convert each segment finished after it was turned on, also while driving
  backfill  convert what is already on the device, only while parked, then turn itself off
Only recordings of the last DAYS days are converted, sent and kept.
Every conversion is a separate, self-limiting process (see replay_extract.Guard), so a
failure there cannot take down telemetry or the terminal, and its memory is returned
after each segment.

  cd /data/openpilot && python3 -m openpilot.selfdrive.carrot.ha.replay_service status
"""
from __future__ import annotations

import datetime
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time

from openpilot.selfdrive.carrot.ha.driving_logs import SEGMENT, completed

ROOT = Path('/data/media/0/realdata')
STATE = Path('/data/carrot_ha/replay')
DEFERRED = 75
TIMEOUT_S = 300
TIMEOUTS = 3
IDLE_S = 15
DEFER_S = 60
LOG_BYTES = 512 * 1024
RESCAN_S = 600
DAYS = 14  # as long as the trip list in HA; HA drops older ones too
KEEP_BYTES = 4 << 30  # results whose recording is gone; about 1500 minutes
KST = datetime.timezone(datetime.timedelta(hours=9))


def recent(root):
  oldest = time.time() - DAYS * 86400
  return [item for item in completed(root) if item[1] >= oldest]


def pending(root, state):
  """Newest finished segment without a result, among those finished since enabling."""
  try:
    since = (state / 'enabled').stat().st_mtime
  except OSError:
    return None
  for directory, recorded, _rlog, _video in recent(root):
    if recorded <= since:
      return None
    if not finished(state, directory.name):
      return directory
  return None


def finished(state, name):
  result = state / 'out' / name
  return any((result / mark).exists() for mark in ('info.json.gz', 'sent', 'failed'))


def proven(state):
  """Something was converted here before. The first one on a device runs while parked."""
  return any(any(result.glob('info.json.gz')) or (result / 'sent').exists() for result in (state / 'out').glob('*--*'))


def parked(params=Path('/data/params/d')):
  """Only an explicit parked state counts; a missing or unreadable one does not."""
  try:
    return (params / 'IsOffroad').read_bytes().strip() == b'1' and (params / 'IsOnroad').read_bytes().strip() == b'0'
  except OSError:
    return False


class Backlog:
  """Unconverted segments, newest first. Listing the whole device is not free, so it is reused."""
  def __init__(self):
    self.items, self.listed, self.pruned = [], None, None

  def next(self, root, state):
    if not self.items or time.monotonic() - self.listed > RESCAN_S:
      self.items = [item[0] for item in recent(root) if not finished(state, item[0].name)]
      self.listed = time.monotonic()
    while self.items and not self.items[0].is_dir():  # deleted to free space meanwhile
      self.items.pop(0)
    return self.items[0] if self.items else None

  def prune(self, root, state):
    if self.pruned is None or time.monotonic() - self.pruned > RESCAN_S:
      prune(root, state)
      self.pruned = time.monotonic()


def prune(root, state):
  """A complete result outlives its recording, which openpilot deletes to keep space free.
  Those are limited to DAYS and KEEP_BYTES, oldest removed first; incomplete ones go with the recording."""
  kept = []
  for result in (state / 'out').iterdir() if (state / 'out').is_dir() else []:
    if not SEGMENT.fullmatch(result.name) or result.is_symlink() or not result.is_dir() or (root / result.name).exists():
      continue
    files = [p.stat() for p in result.iterdir()]
    if (result / 'info.json.gz').is_file() and any(result.glob('qcamera.*')):
      kept.append((max(p.stat().st_mtime for p in result.glob('qcamera.*')), sum(f.st_size for f in files), result))
    else:
      shutil.rmtree(result)
  total = sum(size for _, size, _ in kept)
  for recorded, size, result in sorted(kept, key=lambda item: item[0]):
    if total <= KEEP_BYTES and recorded >= time.time() - DAYS * 86400:
      break
    shutil.rmtree(result)
    total -= size


def keep_video(segment, output):
  """The replay needs the video as well. A hard link takes no space while the recording exists."""
  for name in ('qcamera.ts', 'qcamera.mp4'):
    source, target = segment / name, output / name
    if source.is_file() and not source.is_symlink() and not target.exists():
      try:
        os.link(source, target)
      except OSError:  # another file system
        temporary = output / (name + '.tmp')
        shutil.copy2(source, temporary)
        temporary.replace(target)


def note(state, entry):
  path = state / 'log.jsonl'
  if path.exists() and path.stat().st_size > LOG_BYTES:
    path.replace(path.with_suffix('.old'))
  with path.open('a') as stream:
    stream.write(json.dumps({'at': round(time.time()), **entry}) + '\n')


def convert(segment, state, command=None):
  """Returns True when converted, None when deferred and False when it cannot be."""
  output = state / 'out' / segment.name
  output.mkdir(parents=True, exist_ok=True)
  keep_video(segment, output)  # first, so a complete result always has its video
  command = command or [sys.executable, '-m', 'openpilot.selfdrive.carrot.ha.replay_extract', str(segment), str(output)]
  try:
    result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            timeout=TIMEOUT_S, check=False)
    code, text, error = result.returncode, result.stdout, result.stderr
  except subprocess.TimeoutExpired:
    code, text, error = 'timeout', b'', b''
  try:
    entry = json.loads(text)
  except ValueError:
    entry = {'segment': segment.name, 'exit': code, 'error': error.decode(errors='replace').strip()[-200:]}
  note(state, entry)
  if code == 0:
    return True
  # Killed from outside (reboot, kernel memory pressure) says nothing about the log.
  if code == DEFERRED or (isinstance(code, int) and code < 0):
    return None
  if code == 'timeout':  # usually busy cores, not a bad log
    with (output / 'timeouts').open('a') as stream:
      stream.write('.')
    if (output / 'timeouts').stat().st_size < TIMEOUTS:
      return None
  (output / 'failed').touch()
  for video in output.glob('qcamera.*'):
    video.unlink()
  return False


def step(root=ROOT, state=STATE, command=None, backlog=None, is_parked=parked):
  """One pass; returns seconds to wait before the next."""
  enabled, backfill = (state / 'enabled').exists(), (state / 'backfill').exists()
  if not enabled and not backfill:
    return IDLE_S
  backlog = backlog or Backlog()
  backlog.prune(root, state)
  # The backlog lists every unconverted segment, so it also covers the ones since enabling.
  whole = backfill and is_parked()
  if not whole and not proven(state) and not is_parked():
    return IDLE_S
  segment = backlog.next(root, state) if whole else pending(root, state)
  if segment is None:
    if whole:
      (state / 'backfill').unlink()
      note(state, {'backfill': 'finished'})
    return IDLE_S
  result = convert(segment, state, command)
  if result is None:
    return DEFER_S
  if whole:
    backlog.items.pop(0)
  return 1


def run():
  backlog = Backlog()
  while True:
    try:
      delay = step(backlog=backlog)
    except Exception as error:
      print('[Carrot HA replay] skipped: ' + type(error).__name__, flush=True)
      delay = DEFER_S
    time.sleep(delay)


def run_in_thread():
  threading.Thread(target=run, daemon=True, name='CarrotHAReplay').start()


def days(root, state):
  result = {}
  for directory, recorded, _rlog, _video in recent(root):
    day = result.setdefault(datetime.datetime.fromtimestamp(recorded, KST).strftime('%Y-%m-%d'), [0, 0, 0, 0])
    output = state / 'out' / directory.name
    sent = (output / 'sent').exists()
    day[0] += 1
    day[1] += sent or (output / 'info.json.gz').is_file()
    day[2] += sent
    day[3] += (output / 'failed').exists()
  return result


def counts(root=ROOT, state=STATE):
  values = list(days(root, state).values())
  return dict(zip(('recorded', 'converted', 'sent', 'failed'), (sum(day[i] for day in values) for i in range(4))))


def status(root=ROOT, state=STATE):
  """What is on the device, per day. Reads only."""
  line = lambda name, v: f'{name}  원본 {v[0]}분  변환 {v[1]}  HA 전송 {v[2]}  실패 {v[3]}  남음 {v[0] - v[1] - v[3]}'
  table = days(root, state)
  rows = [line(day, value) for day, value in sorted(table.items())]
  results = state / 'out'
  only = sum(1 for p in results.iterdir() if (p / 'info.json.gz').is_file() and not (root / p.name).exists()) if results.is_dir() else 0
  rows += [line('합계', [sum(day[i] for day in table.values()) for i in range(4)]), f'원본은 지워지고 전송을 기다리는 구간 {only}분',
           f"새 주행 자동 변환 {'켜짐' if (state / 'enabled').exists() else '꺼짐'} · 과거 일괄 변환 {'켜짐' if (state / 'backfill').exists() else '꺼짐'}"]
  try:
    rows.append('최근 기록  ' + (state / 'log.jsonl').read_text().splitlines()[-1])
  except (OSError, IndexError):
    pass
  return '\n'.join(rows)


def main(arguments, root=ROOT, state=STATE):
  switches = {'on': ('enabled', True), 'off': ('enabled', False), 'backfill': ('backfill', True), 'backfill-stop': ('backfill', False),
              'any-network': ('any-network', True), 'any-network-off': ('any-network', False)}
  if len(arguments) != 1 or arguments[0] not in ('status', *switches):
    raise SystemExit('usage: replay_service status | backfill | backfill-stop | on | off | any-network | any-network-off')
  if arguments[0] in switches:
    name, active = switches[arguments[0]]
    state.mkdir(parents=True, exist_ok=True)
    if not active:
      (state / name).unlink(missing_ok=True)
    elif not (state / name).exists():  # its time decides what counts as new
      (state / name).touch()
  print(status(root, state))


if __name__ == '__main__':
  main(sys.argv[1:])
