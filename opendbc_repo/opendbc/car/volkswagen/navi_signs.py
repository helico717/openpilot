"""Read display-only signs from openpilot/selfdrive/carrot/id4_cluster_signs.py."""
import json
from pathlib import Path
import time

PATH = Path('/dev/shm/carrot-id4-signs.json')
MAX_AGE = 0.5  # seconds: ten missed 20 Hz updates


def read_navi_signs(path=PATH, clock=time.monotonic):
  """(road, enforcement) in km/h, or (0, 0) when missing, invalid or stale."""
  try:
    signs = json.loads(path.read_text())
    road, enforcement = signs['road'], signs['enforcement']
    fresh = signs['valid'] is True and 0 <= clock() - signs['mono'] < MAX_AGE
    if fresh and all(type(v) is int and 0 <= v <= 200 for v in (road, enforcement)):
      return road, enforcement
  except (OSError, ValueError, KeyError, TypeError):
    pass
  return 0, 0
