"""Production-code regressions for information-only road/enforcement display."""
import ast
import importlib.util
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import time
import unittest

import test_id4_navigation_hud as base

ROOT = Path(__file__).resolve().parents[1]


def module(name, relative):
  spec = importlib.util.spec_from_file_location(name, ROOT / relative)
  result = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(result)
  return result


signs = module('navigation_hud', 'openpilot/selfdrive/carrot/navigation_hud.py')
sys.modules['openpilot.selfdrive.carrot.navigation_hud'] = signs  # stdlib-only, without the package's imports
publisher = module('id4_cluster_signs', 'openpilot/selfdrive/carrot/id4_cluster_signs.py')
reader = module('navi_signs', 'opendbc_repo/opendbc/car/volkswagen/navi_signs.py')
probe = module('acc_display_probe', 'opendbc_repo/opendbc/car/volkswagen/acc_display_probe.py')


def production_serv():
  """Real CarrotServ input methods without its imports or __init__."""
  path = ROOT / 'openpilot/selfdrive/carrot/carrot_serv.py'
  tree = ast.parse(path.read_text(encoding='utf-8'))
  cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'CarrotServ')
  wanted = {'update', 'update_kisa', '_clear_carrot_navi_control'}
  cls.body = [n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name in wanted]
  assert {n.name for n in cls.body} == wanted
  space = {'time': time, 'PC': True, 'CV': NS(MPH_TO_KPH=1.609344), 'print': lambda *a: None}
  exec(compile(ast.Module(body=[cls], type_ignores=[]), str(path), 'exec'), space)

  class Serv(publisher.with_cluster_signs(space['CarrotServ'])):
    """Attributes that __init__ would set and these methods only copy into."""
    is_metric, nRoadLimitSpeed, nRoadLimitSpeed_counter = True, 30, 0
    active_count = active_kisa_count = active_sdi_count = carrotIndex = 0
    active_sdi_count_max, autoNaviSpeedSafetyFactor = 200, 1.05
    carrot_navi_active = connected = False

    def _external_route_connected(self):
      return self.connected

    def _reset_carrot_navi_sequences(self, _):
      pass

    def _gps_sources(self):
      return NS(remove=lambda *_: None, update=lambda *_, **__: None)

    def _clear_carrot_navi_traffic(self):
      pass

    def __getattr__(self, name):
      if name.startswith('__') or name == '_cluster_signs_failed':
        raise AttributeError(name)
      return (lambda *_, **__: None) if name.startswith('_') else 0

  return Serv()


class TestSignTransport(unittest.TestCase):
  def test_roundtrip_expiry_and_rejection(self):
    self.assertEqual(publisher.PATH, reader.PATH)
    with TemporaryDirectory() as directory:
      path = Path(directory) / 'signs.json'
      read = lambda now: reader.read_navi_signs(path, lambda: now)
      self.assertEqual(read(10), (0, 0))
      publisher.write_signs(60, 50, path=path, clock=lambda: 10)
      self.assertEqual([read(t) for t in (10, 10.4, 10.5, 9.9)], [(60, 50), (60, 50), (0, 0), (0, 0)])
      publisher.write_signs(60, 50, valid=False, path=path, clock=lambda: 10)
      self.assertEqual(read(10), (0, 0))
      for bad in ('', '[]', '{}', json.dumps({'mono': 10, 'valid': True, 'road': 'x', 'enforcement': 0}),
                  json.dumps({'mono': 10, 'valid': True, 'road': 900, 'enforcement': 0})):
        path.write_text(bad)
        self.assertEqual(read(10), (0, 0), bad)

  def test_publishes_after_carrot_man_and_never_raises(self):
    sent = []
    pm = NS(send=lambda name, msg: sent.append(name), other=7)
    serv = publisher.with_cluster_signs(type('Base', (), {
      'update_navi': lambda self, ip, sm, pm, *a, **k: [pm.send(n, NS(valid=True)) for n in ('carrotMan', 'navInstructionCarrot')]}))()
    serv.carrot_navi_active, serv.active_count, serv.active_kisa_count = False, 0, 0
    original = publisher.write_signs
    try:
      publisher.write_signs = lambda *a: sent.append(a)
      serv.update_navi('', {}, pm, 1, extra=2)
      self.assertEqual(sent, ['carrotMan', (0, 0, True), 'navInstructionCarrot'])

      def fail(*a):
        raise OSError('no space')
      publisher.write_signs = fail
      serv.update_navi('', {}, pm)
      self.assertEqual(sent[3:], ['carrotMan', 'navInstructionCarrot'])
    finally:
      publisher.write_signs = original
    self.assertEqual(publisher._CarrotManTap(pm, None).other, 7)

  def test_upstream_hook_and_send_remain(self):
    man = (ROOT / 'openpilot/selfdrive/carrot/carrot_man.py').read_text(encoding='utf-8')
    self.assertIn('self.carrot_serv = with_cluster_signs(CarrotServ)()', man)
    tree = ast.parse((ROOT / 'openpilot/selfdrive/carrot/carrot_serv.py').read_text(encoding='utf-8'))
    navi = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == 'update_navi')
    self.assertEqual([a.arg for a in navi.args.args[:4]], ['self', 'remote_ip', 'sm', 'pm'])
    sends = [n.args[0].value for n in ast.walk(navi) if isinstance(n, ast.Call) and
             isinstance(n.func, ast.Attribute) and n.func.attr == 'send' and
             isinstance(n.func.value, ast.Name) and n.func.value.id == 'pm']
    self.assertIn('carrotMan', sends)
    self.assertIn('nRoadLimitSpeed_counter', {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)})

  def test_only_accepted_real_road_values_are_observed(self):
    s = production_serv()
    for _ in range(5):
      s.update({'nRoadLimitSpeed': 60})
      self.assertEqual(s.cluster_legacy_road, 0)
    for _ in range(3):
      s.update({'nRoadLimitSpeed': 60})
      self.assertEqual(s.cluster_legacy_road, 60)
    for _ in range(8):
      s.update({'nRoadLimitSpeed': 0})
      self.assertEqual(s.cluster_legacy_road, 0)
    self.assertEqual(s.nRoadLimitSpeed, 30)
    s.update({'nRoadLimitSpeed': 30})
    self.assertEqual(s.cluster_legacy_road, 30)
    s._clear_carrot_navi_control()
    self.assertEqual((s.cluster_legacy_road, s.cluster_legacy_road_at), (0, float('-inf')))
    s.update({'carrotIndex': 1})
    s.update(None)
    self.assertEqual(s.cluster_legacy_road_at, float('-inf'))

  def test_kisa_road_and_connected_route(self):
    s = production_serv()
    s.connected = True
    s.update_kisa({'kisawazeroadspdlimit': 80})
    self.assertEqual(s.cluster_legacy_road, 0)
    s.connected = False
    s.update_kisa({'kisawazeroadspdlimit': 0})
    self.assertEqual(s.cluster_legacy_road, 0)
    s.update_kisa({'kisawazeroadspdlimit': 80})
    self.assertEqual(s.cluster_legacy_road, 80)


class TestNotices(unittest.TestCase):
  def controller(self):
    c = base.CONTROLLER.__new__(base.CONTROLLER)
    c.navi_event_last = c.navi_banner_frames = c.road_limit_last = c.road_banner_frames = 0
    return c

  def frame(self, c, **kwargs):
    return base.controller_frame(camera=0, controller=c, **kwargs)[0]

  def test_road_in_all_normal_acc_states(self):
    for enabled, available, override, status in ((False, False, False, 0), (False, True, False, 2),
                                                (True, True, False, 3), (True, True, True, 4)):
      v = self.frame(self.controller(), road=60, enabled=enabled, available=available, override=override)
      self.assertEqual((v['ACC_Events'], v['ACC_Tempolimit'], v['ACC_Status_ACC']), (5, 13, status))
      self.assertEqual(v['ACC_Enabled'], int(enabled))

  def test_road_lifetime_repeat_change_and_invalid_recovery(self):
    c = self.controller()
    self.assertEqual(sum(self.frame(c, road=60)['ACC_Events'] == 5 for _ in range(60)), 40)
    self.assertEqual(self.frame(c, road=60)['Lead_Brightness'], 0)
    for road in (80, 60):
      self.assertEqual(self.frame(c, road=road)['ACC_Events'], 5)
    self.frame(c, road=0)
    self.assertEqual(self.frame(c, road=60)['ACC_Events'], 5)

  def test_camera_priority_and_no_old_road_replay(self):
    c = self.controller()
    for _ in range(45):
      v = base.controller_frame(controller=c, camera=50, road=60)[0]
      self.assertEqual((v['ACC_Events'], v['ACC_Tempolimit']), (4, 11))
    self.assertEqual(self.frame(c, road=60)['ACC_Events'], 0)

  def test_fault_does_not_create_road_notice(self):
    self.assertEqual(self.frame(self.controller(), road=60, fault=True)['ACC_Events'], 0)

  def test_default_and_expired_legacy_values_do_not_announce(self):
    s = NS(carrot_navi_active=False, active_count=80, active_kisa_count=0,
           cluster_legacy_road=0, cluster_legacy_road_at=0, nSdiType=-1)
    self.assertEqual(signs.cluster_limits(s, 1), (0, 0))
    s.cluster_legacy_road = 60
    self.assertEqual(signs.cluster_limits(s, 21), (0, 0))
    self.assertEqual(signs.cluster_limits(s, 1), (60, 0))

  def test_legacy_enforcement_raw_and_section(self):
    s = NS(carrot_navi_active=False, active_count=80, active_kisa_count=0,
           cluster_legacy_road=60, cluster_legacy_road_at=0, nSdiType=1,
           nSdiDist=100, nSdiSpeedLimit=50, nSdiBlockType=-1)
    self.assertEqual(signs.cluster_limits(s, 1), (60, 50))
    s.nSdiType = 22
    self.assertEqual(signs.cluster_limits(s, 1), (60, 0))
    s.nSdiType, s.nSdiBlockType, s.nSdiBlockDist, s.nSdiBlockSpeed = 4, 2, 1000, 80
    self.assertEqual(signs.cluster_limits(s, 1), (60, 80))
    s.nSdiType = 50
    self.assertEqual(signs.cluster_limits(s, 1), (60, 0))

  def test_new_navi_road_independent_of_control_and_offroute(self):
    speed = NS(road_limit_kph=60, section_active=False, sdi_present=False)
    navi = NS(off_route=False, speed=speed)
    s = NS(carrot_navi_active=True, carrot_navi_control=navi)
    self.assertEqual(signs.cluster_limits(s, 1), (60, 0))
    speed.section_active, speed.section_speed_limit_kph = True, 50
    self.assertEqual(signs.cluster_limits(s, 1), (60, 50))
    navi.off_route = True
    self.assertEqual(signs.cluster_limits(s, 1), (0, 0))

  def test_probe_changes_text_only_and_restores_on_expiry(self):
    for profile, text in probe.PROFILES.items():
      with self.subTest(profile=profile), TemporaryDirectory() as directory:
        root = Path(directory)
        boot = root / 'boot'
        boot.write_text('boot')
        now = [1_000_000_000]
        p = probe.AccDisplayProbe(root, boot, lambda: now[0])
        probe.write_json(root / 'request.json', {'id': 'a', 'boot_id': 'boot', 'issued_ns': now[0],
                                               'expires_ns': now[0] + 2_000_000_000, 'profile': profile})
        values = {'ACC_Status_ACC': 0, 'ACC_Events': 0, 'ACC_Enabled': 0, 'ACC_Tempolimit': 0}
        self.assertEqual(p.apply(values, True), {**values, 'ACC_Texte_Primaeranz_02': text})
        p.packed((0x300, bytes(48), 0))
        self.assertEqual(p.status['phase'], 'candidate_packed')
        now[0] += 2_000_000_000
        self.assertEqual(p.apply(values, True), values)
        p.packed((0x300, bytes(48), 0))
        self.assertEqual(p.status['phase'], 'expired_normal_packed')

  def test_probe_cancel_and_malformed_profile(self):
    with TemporaryDirectory() as directory:
      root = Path(directory)
      boot = root / 'boot'
      boot.write_text('boot')
      p = probe.AccDisplayProbe(root, boot, lambda: 10)
      values = {'ACC_Status_ACC': 0, 'ACC_Events': 0}
      request = {'id': 'a', 'boot_id': 'boot', 'issued_ns': 1, 'expires_ns': 100, 'profile': []}
      probe.write_json(root / 'request.json', request)
      self.assertEqual(p.apply(values, True), values)
      request.update(id='b', profile='overspeed')
      probe.write_json(root / 'request.json', request)
      self.assertIn('ACC_Texte_Primaeranz_02', p.apply(values, True))
      request.update(id='c', cancel=True)
      probe.write_json(root / 'request.json', request)
      self.assertEqual(p.apply(values, True), values)
      self.assertIsNone(p.active)

  def test_probe_rejects_reboot_moving_or_existing_event(self):
    for parked, event, request_boot in ((False, 0, 'boot'), (True, 4, 'boot'), (True, 0, 'old')):
      with TemporaryDirectory() as directory:
        root = Path(directory)
        boot = root / 'boot'
        boot.write_text('boot')
        p = probe.AccDisplayProbe(root, boot, lambda: 10)
        probe.write_json(root / 'request.json', {'id': 'a', 'boot_id': request_boot, 'issued_ns': 1,
                                               'expires_ns': 100, 'profile': 'overspeed'})
        values = {'ACC_Status_ACC': 0, 'ACC_Events': event}
        self.assertEqual(p.apply(values, parked), values)
        self.assertIsNone(p.active)


if __name__ == '__main__':
  unittest.main()
