"""Publish display-only road and enforcement signs for the ID.4 cluster.

Everything fork-specific stays here so upstream navigation, cereal, card and controls files
keep their upstream text. carrot_man.py has the only hook. The Volkswagen HUD reads the values
through opendbc/car/volkswagen/navi_signs.py. They never influence speed control.
"""
import json
from pathlib import Path
import time

from openpilot.selfdrive.carrot.navigation_hud import cluster_limits

PATH = Path('/dev/shm/carrot-id4-signs.json')  # same path in navi_signs.py; volatile, cleared by a reboot


def write_signs(road, enforcement, valid=True, path=PATH, clock=time.monotonic):
  temporary = path.with_name(path.name + '.tmp')
  temporary.write_text(json.dumps({'mono': clock(), 'valid': bool(valid), 'road': road, 'enforcement': enforcement}))
  temporary.replace(path)


class _CarrotManTap:
  """Pass every message through; publish signs right after each carrotMan message."""
  def __init__(self, pm, publish):
    self._pm, self._publish = pm, publish

  def __getattr__(self, name):
    return getattr(self._pm, name)

  def send(self, service, message):
    self._pm.send(service, message)
    if service == 'carrotMan':
      self._publish(message.valid)


def with_cluster_signs(base):
  class CarrotServWithClusterSigns(base):
    cluster_legacy_road = 0
    cluster_legacy_road_at = float('-inf')

    def _observe_road(self, road):
      self.cluster_legacy_road = int(road)
      self.cluster_legacy_road_at = time.monotonic()

    def _clear_carrot_navi_control(self):
      self.cluster_legacy_road = 0
      self.cluster_legacy_road_at = float('-inf')
      super()._clear_carrot_navi_control()

    def update_kisa(self, data):
      ignored = self._external_route_connected()
      super().update_kisa(data)
      if not ignored and data.get('kisawazeroadspdlimit', 0) > 0:
        self._observe_road(self.nRoadLimitSpeed)

    def update(self, json):
      super().update(json)
      if json is None or 'nRoadLimitSpeed' not in json:
        return
      # The base debounces a new limit for five samples; 1..5 means it is not accepted yet.
      # Missing or non-positive input makes the base fall back to 30, which is not an observation.
      accepted = not 1 <= self.nRoadLimitSpeed_counter <= 5
      observed = int(json.get('nRoadLimitSpeed', 20)) > 0
      self._observe_road(self.nRoadLimitSpeed if accepted and observed else 0)

    def _publish_signs(self, valid):
      try:
        write_signs(*cluster_limits(self, time.monotonic()), valid)
      except Exception as e:
        # A display extra must never stop navigation. The reader expires the last value.
        if not getattr(self, '_cluster_signs_failed', False):
          self._cluster_signs_failed = True
          print(f'id4_cluster_signs: {type(e).__name__}: {e}')

    def update_navi(self, remote_ip, sm, pm, *args, **kwargs):
      return super().update_navi(remote_ip, sm, _CarrotManTap(pm, self._publish_signs), *args, **kwargs)

  return CarrotServWithClusterSigns
