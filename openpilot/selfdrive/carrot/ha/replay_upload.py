"""Send converted replay segments to Home Assistant, which also decides whether this runs.

HA answers with a policy; turning it on there starts the two switches of replay_service
(new segments, and once those already recorded in the last DAYS days). About 2.5 MB per recorded minute.
Recordings from before the switch was turned on wait while the connection is metered or
cellular, unless STATE/any-network exists.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
import time
from urllib.parse import quote

from openpilot.selfdrive.carrot.ha.driving_logs import CHUNK, SEGMENT, credential, prepare_video
from openpilot.selfdrive.carrot.ha.replay_service import DAYS, ROOT, STATE, counts, recent

POLL_S = 30
COUNT_EVERY = 20  # polls; listing the device is not free
FILES = ('hud.json.gz', 'pt.json.gz', 'info.json.gz')
PAYLOAD = (*FILES, 'qcamera.ts', 'qcamera.mp4', 'timeouts', 'rejected')
REJECTIONS = 3
POSTPONE_S = 6 * 3600


def apply_policy(state, policy):
  """Follow the HA switch. Switches set by hand on the device are left alone while HA is off."""
  receipt = state / 'policy.json'
  try:
    applied = json.loads(receipt.read_text()).get('generation')
  except (OSError, ValueError, AttributeError):
    applied = None
  generation = policy.get('generation')
  if policy.get('enabled') is True and isinstance(generation, str) and generation:
    if generation != applied:
      state.mkdir(parents=True, exist_ok=True)
      (state / 'enabled').unlink(missing_ok=True)  # its time decides what counts as new
      (state / 'enabled').touch()
      (state / 'backfill').touch()
      temporary = receipt.with_suffix('.tmp')
      temporary.write_text(json.dumps({'generation': generation}))
      temporary.replace(receipt)
    return True
  if applied is not None:
    for name in ('enabled', 'backfill', 'policy.json'):
      (state / name).unlink(missing_ok=True)
  return False


def limited_network(params=Path('/data/params/d')):
  try:
    return (params / 'NetworkMetered').read_bytes().strip() == b'1'
  except OSError:
    return False


def ready(state):
  """Complete, unsent results: newest drive first, in order within a drive."""
  found, newest = [], {}
  for result in (state / 'out').iterdir() if (state / 'out').is_dir() else []:
    video = next((result / name for name in ('qcamera.ts', 'qcamera.mp4') if (result / name).is_file()), None)
    if not SEGMENT.fullmatch(result.name) or video is None or (result / 'sent').exists() or not all((result / name).is_file() for name in FILES):
      continue
    if postponed(result):
      continue
    recorded = video.stat().st_mtime
    if recorded < time.time() - DAYS * 86400:
      continue
    route, number = result.name.rsplit('--', 1)
    newest[route] = max(newest.get(route, 0), recorded)
    found.append((route, int(number), recorded, result, video))
  return [(recorded, result, video) for route, _, recorded, result, video in sorted(found, key=lambda item: (-newest[item[0]], item[0], item[1]))]


class Rejected(Exception):
  """This one segment is the problem, not the connection or HA as a whole."""


def postponed(result):
  try:
    mark = (result / 'rejected').stat()
  except OSError:
    return False
  return mark.st_size >= REJECTIONS and 0 <= time.time() - mark.st_mtime < POSTPONE_S


def reject(result, root, state):
  """Keep a damaged segment from holding up the others: send it again, then convert it again
  while its recording exists, then try only every POSTPONE_S. Nothing is given up for good,
  so a fault in HA cannot discard results; they expire after DAYS like all others."""
  with (result / 'rejected').open('a') as stream:
    stream.write('.')
  if (result / 'rejected').stat().st_size == REJECTIONS - 1 and (root / result.name).is_dir():
    for name in ('info.json.gz', 'hud.json.gz', 'pt.json.gz', 'qcamera.ts', 'qcamera.mp4'):
      (result / name).unlink(missing_ok=True)
    (state / 'backfill').touch()  # may have finished already


def mark_sent(result):
  (result / 'sent').touch()  # first: it also keeps the segment from being converted again
  for name in PAYLOAD:
    (result / name).unlink(missing_ok=True)


async def answer(response):
  response.raise_for_status()
  value = await response.json()
  if not isinstance(value, dict):
    raise ValueError('Invalid HA answer')
  return value


async def send(client, base, recorded, result, video, working):
  try:
    mp4 = await prepare_video(video, working)
  except OSError as error:
    raise Rejected('video') from error
  files = {}
  for name, source in [*((name, result / name) for name in FILES), ('qcamera.mp4', mp4)]:
    digest, position = hashlib.sha256(), 0
    with source.open('rb') as stream:
      while data := await asyncio.to_thread(stream.read, CHUNK):
        async with client.put(f"{base}/chunk/{quote(result.name, safe='')}/{name}", data=data,
                              headers={'X-Upload-Offset': str(position)}, allow_redirects=False) as response:
          position += len(data)
          if (await answer(response)).get('offset') != position:
            raise ValueError('HA upload acknowledgement mismatch')
        digest.update(data)
        await asyncio.sleep(.05)  # stay below the driving processes
    files[name] = {'size': position, 'sha256': digest.hexdigest()}
  async with client.post(base + '/commit', json={'segment': result.name, 'recorded': recorded, 'files': files}, allow_redirects=False) as response:
    if (await answer(response)).get('complete') is not True:
      raise ValueError('HA did not commit the segment')


def untouched(root, state):
  """Recordings nothing was done with here yet."""
  return [item[0].name for item in recent(root) if not (state / 'out' / item[0].name).exists()]


async def skip_known(client, base, root, state):
  """HA may have segments that never came from here, converted elsewhere from a copy: do not convert those."""
  names = await asyncio.to_thread(untouched, root, state)
  for start in range(0, len(names), 500):
    asked = names[start:start + 500]
    async with client.post(base + '/check', json={'segments': asked}, allow_redirects=False) as response:
      missing = (await answer(response)).get('missing')
    if not isinstance(missing, list):
      raise ValueError('Invalid HA answer')
    for name in set(asked) - set(missing):
      result = state / 'out' / name
      if not result.exists():  # a conversion may have started meanwhile
        result.mkdir(parents=True)
        (result / 'sent').touch()


def last_note(state):
  try:
    return json.loads((state / 'log.jsonl').read_text().splitlines()[-1])
  except (OSError, IndexError, ValueError):
    return None


async def run(resolved, root=ROOT, state=STATE):
  import aiohttp
  base = resolved['ha_url'].rstrip('/') + '/api/carrot_ha/v1/replay_upload/' + quote(resolved['device'], safe='')
  headers = {'Authorization': 'Bearer ' + credential(resolved['terminal_token'])}
  polls, total, delay = 0, None, POLL_S
  async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60), headers=headers) as client:
    while True:
      try:
        items = await asyncio.to_thread(ready, state)
        limited = await asyncio.to_thread(limited_network) and not (state / 'any-network').exists()
        counting = polls % COUNT_EVERY == 0
        if counting:
          total = await asyncio.to_thread(counts, root, state)
        polls += 1
        report = {'waiting': len(items), 'limited': limited, 'total': total, 'last': await asyncio.to_thread(last_note, state)}
        async with client.post(base + '/state', json=report, allow_redirects=False) as response:
          policy = await answer(response)
        if policy.get('enabled') is True and (counting or not (state / 'policy.json').exists()):
          await skip_known(client, base, root, state)  # before the switch below starts converting
        enabled = apply_policy(state, policy)
        delay = POLL_S
        if enabled and items:
          names = [result.name for _, result, _ in items[:500]]
          async with client.post(base + '/check', json={'segments': names}, allow_redirects=False) as response:
            missing = (await answer(response)).get('missing')
          if not isinstance(missing, list):
            raise ValueError('Invalid HA answer')
          since = (state / 'enabled').stat().st_mtime
          working = state / 'sending'
          working.mkdir(exist_ok=True)
          budget = 10  # segments before looking for newer ones and at the HA switch again
          for recorded, result, video in items[:500]:
            if result.name not in missing:
              mark_sent(result)
            elif budget and not (limited and recorded < since):
              budget -= 1
              try:
                await send(client, base, recorded, result, video, working)
              except (Rejected, aiohttp.ClientResponseError) as error:
                if getattr(error, 'status', 409) not in (409, 413):
                  raise
                print('[Carrot HA replay] segment rejected: ' + result.name, flush=True)
                reject(result, root, state)
                continue
              mark_sent(result)
          (working / 'qcamera.mp4').unlink(missing_ok=True)
          delay = 1 if not budget else POLL_S
      except (aiohttp.ClientError, OSError, ValueError, KeyError, TimeoutError) as error:
        # An older HA answers 404: nothing is changed here until it is updated.
        print('[Carrot HA replay] transfer deferred: ' + type(error).__name__, flush=True)
        delay = min(max(POLL_S, delay * 2), 120)
      await asyncio.sleep(delay)
