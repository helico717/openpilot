"""Finalized recordings on the device, as the replay uses them.

Nothing is sent from here and no logger file is modified.
The MP4 is a stream copy of the recorded TS.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
from pathlib import Path
import re
import shutil
import time

CHUNK = 256 * 1024
SEGMENT = re.compile(r'^[A-Za-z0-9_|.-]{1,96}--[0-9]{1,6}$')


def credential(token):
  return hmac.new(token.encode(), b'carrot-driving-logs-v1', hashlib.sha256).hexdigest()


def completed(root):
  candidates = []
  for directory in root.iterdir() if root.exists() else []:
    if directory.is_symlink() or not directory.is_dir() or not SEGMENT.fullmatch(directory.name):
      continue
    entries = list(directory.iterdir())
    if any(p.name.endswith('.lock') for p in entries):
      continue
    rlog = next((directory / f for f in ('rlog.zst', 'rlog.bz2', 'rlog')
                 if (directory / f).is_file() and not (directory / f).is_symlink()), None)
    video = next((directory / f for f in ('qcamera.ts', 'qcamera.mp4')
                  if (directory / f).is_file() and not (directory / f).is_symlink()), None)
    if not rlog or not video or not rlog.stat().st_size or not video.stat().st_size:
      continue
    recorded = video.stat().st_mtime
    if time.time() - max(p.stat().st_mtime for p in (rlog, video)) < 10:
      continue
    candidates.append((directory, recorded, rlog, video))
  return sorted(candidates, key=lambda item: (item[1], item[0].name), reverse=True)


async def prepare_video(video, working):
  if video.suffix == '.mp4':
    return video
  binary = shutil.which('ffmpeg')
  if not binary:
    raise OSError('ffmpeg is required to remux finalized qcamera for HA')
  output = working / 'qcamera.mp4'
  output.unlink(missing_ok=True)
  process = await asyncio.create_subprocess_exec(
    'nice', '-n', '19', binary, '-nostdin', '-hide_banner', '-loglevel', 'error',
    '-i', str(video), '-c', 'copy', '-movflags', '+faststart', '-y', str(output),
    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
  try:
    await asyncio.wait_for(process.wait(), 90)
    if process.returncode or not output.is_file() or not output.stat().st_size:
      raise OSError('Camera remux failed')
  finally:
    if process.returncode is None:
      process.kill()
      await process.wait()
  return output
