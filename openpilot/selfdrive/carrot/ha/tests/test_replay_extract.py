import gzip
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace as N
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
spec = importlib.util.spec_from_file_location('replay_extract', ROOT / 'replay_extract.py')
replay = importlib.util.module_from_spec(spec)
spec.loader.exec_module(replay)

ZERO = 5_000_000_000
WALL = 1_793_000_000_000_000_000


class Enum(str):
  raw = 0


def bits(*fields, size=8):
  value = 0
  for start, raw in fields:
    value |= raw << start
  return value.to_bytes(size, 'little')


def frame(address, data, src=1):
  return N(address=address, dat=data, src=src)


def bms(amps, volts, mode=1):
  return bits((16, mode), (24, round(amps * 10 + 16300)), (52, round(volts * 4)))


def points(offset=0.):
  return N(x=[0., 1., 4.], y=[offset, offset, offset], z=[1.2, 1.2, 1.2])


def car(**changes):
  values = dict(vEgo=10., vEgoCluster=10.5, aEgo=.981, steeringAngleDeg=3., gasPressed=True, brakePressed=False, brake=0.,
                gearShifter=Enum('drive'), vCruise=60., vCruiseCluster=60., leftBlinker=False, rightBlinker=False,
                leftBlindspot=False, rightBlindspot=False, standstill=False)
  return N(**{**values, **changes})


def drive(enabled=True):
  return N(enabled=enabled, state=Enum('enabled' if enabled else 'disabled'), alertSize=Enum('none'), alertStatus=Enum('normal'),
           alertText1='', alertText2='', alertType='')


def model(frame_id):
  return N(frameId=frame_id, position=points(), laneLines=[points(v) for v in (-5., -1.7, 1.7, 5.)], laneLineProbs=[.1, .9, .9, .1],
           roadEdges=[points(-6.), points(6.)], roadEdgeStds=[.2, .2], meta=N(laneChangeState=Enum('off'), laneChangeDirection=Enum('none')))


def log(frames=20, can=()):
  """One second of a segment whose first encoded frame is segmentId 2."""
  events = [('clocks', ZERO, N(wallTimeNanos=WALL + ZERO)), ('carState', ZERO, car()), ('selfdriveState', ZERO, drive())]
  events += [('can', ZERO + 1, list(can))] if can else []
  for i in range(2, frames):
    at = ZERO + i * replay.FRAME_NS
    events += [('qRoadEncodeIdx', at + 30_000_000, N(frameId=900 + i, segmentId=i, timestampSof=at)),
               ('modelV2', at + 60_000_000, model(900 + i))]
  return events


class ReplayExtractTest(unittest.TestCase):
  def test_video_time_comes_from_encoded_frame_not_arrival(self):
    hud, vehicle, info = replay.extract(reversed(log()))
    self.assertEqual([row[0] for row in hud], [i / 20 for i in range(2, 20)])
    self.assertEqual(info['started_ms'], round((WALL + ZERO) / 1e6))
    self.assertEqual([row[0] for row in vehicle['rows']], [0., .2, .4, .6, .8, 1.])
    self.assertEqual(hud[0][13], [0, 0, 120, 400, 0, 120])
    self.assertEqual(hud[0][1], 37.8)

  def test_model_frame_without_video_is_skipped(self):
    hud, _, _ = replay.extract(log() + [('modelV2', ZERO + 10**9, model(5))])
    self.assertEqual(len(hud), 18)
    with self.assertRaises(ValueError):
      replay.extract([e for e in log() if e[0] != 'qRoadEncodeIdx'])

  def test_vehicle_values_and_power_sign(self):
    can = [frame(0xCF, bms(-20, 350)), frame(0xCF, bms(-40, 350)), frame(0x65F, bits((36, 1280))), frame(0x5AC, bits((15, 40))),
           frame(0x5E1, bits((0, 117))), frame(0x1A555551, bits((40, 99))), frame(0x10B, bits((12, 50), size=32), 0)]
    _, vehicle, _ = replay.extract(log(can=can))
    row = dict(zip(vehicle['cols'], vehicle['rows'][1], strict=True))
    row = {key: row[key] for key in replay.BASE_COLUMNS}
    self.assertEqual(row, {'t': .2, 'power_kw': 10.5, 'gear': 'D', 'hv_voltage': 350., 'pedal_pct': 20, 'brake_pct': 0., 'soc': 50.,
                           'batt_c': 9.5, 'batt_min_c': None, 'batt_max_c': None, 'lat_g': 0., 'lon_g': .1, 'cell_mv': None,
                           'aux_kw': 2., 'outside_c': 8.5})
    self.assertIsNone(vehicle['rows'][2][1])  # no new sample is not reported as a repeated power

  def test_init_codes_other_buses_and_sent_frames_are_not_values(self):
    can = [frame(0xCF, bms(-20, 350, 7)), frame(0xCF, bms(-20, 350), 129), frame(0x65F, bits((36, 4094))), frame(0x5AC, bits((15, 510))),
           frame(0x5E1, bits((0, 254))), frame(0x1A555551, bits((40, 254))), frame(0x10B, bits((12, 50), size=32), 130), frame(0xCF, b'\0')]
    _, vehicle, _ = replay.extract(log(can=can))
    row = dict(zip(vehicle['cols'], vehicle['rows'][1], strict=True))
    for key in ('power_kw', 'hv_voltage', 'pedal_pct', 'soc', 'batt_c', 'aux_kw', 'outside_c'):
      self.assertIsNone(row[key], key)

  def test_detail_signals_scale_and_sign(self):
    can = [frame(0xA7, bits((22, 535))), frame(0xFC, bits((64, 13333), (168, 12), size=32), 0), frame(0x86, bits((31, 4), (30, 1)), 0),
           frame(0x9F, bits((40, 19)), 0), frame(0x102, bits((40, 50), (54, 1), (16, 125), (24, 516)), 0),
           frame(0x65F, bits((48, 75), (56, 129))), frame(0xFD, bits((56, 1)), 0), frame(0xCF, bms(-20, 350)),
           frame(0x12DD54D0, bits((38, 2327), (51, 1438))), frame(0x12DD54D1, bits((48, 9964), (17, 1396))),
           frame(0x1A555550, bits((40, 1727), (17, 864), (14, 2))), frame(0x1A555551, bits((48, 124), (56, 110), (16, 1)))]
    _, vehicle, _ = replay.extract(log(can=can))
    row = dict(zip(vehicle['cols'], vehicle['rows'][1], strict=True))
    self.assertEqual({key: row[key] for key in replay.DETAIL_COLUMNS}, {
      'torque_nm': 26, 'wheel_rl_kph': 100., 'wheel_rr_kph': 0., 'wheel_fl_kph': 0., 'wheel_fr_kph': 0., 'brake_rl': 0, 'brake_rr': 0,
      'brake_fl': 12, 'brake_fr': 0, 'steer_rate': 20, 'steer_torque_nm': -.19, 'yaw_dps': .5, 'lat_ms2': .15, 'lon_ms2': .12,
      'mass_kg': 2400, 'slope_pct': 1.6, 'abs': 1, 'asr': 0, 'current_a': -20., 'discharge_limit_kw': 232.7, 'charge_limit_kw': 143.8,
      'bms_kwh': 49.82, 'bms_soc': 69.8, 'bms_max_kwh': 69.08, 'insulation_kohm': 4320, 'balancing': 2, 'coolant_target_c': 22.,
      'coolant_return_c': 15., 'pump1_pct': 10, 'pump2_pct': 0})
    self.assertEqual(vehicle['rows'][0][15:], vehicle['rows'][1][15:])  # filled back to the start

  def test_detail_ignores_error_codes_short_frames_other_buses_and_old_values(self):
    can = [frame(0xA7, bits((22, 1022))), frame(0xFC, bits((64, 100), size=32)), frame(0xFC, bits((64, 65535), (152, 254), size=32), 0), frame(0x12DD54D0, bits((38, 8190), (51, 8191))),
           frame(0x1A555551, bits((48, 254), (56, 255), (16, 13), (20, 15)))]
    _, vehicle, _ = replay.extract(log(can=can))
    row = dict(zip(vehicle['cols'], vehicle['rows'][1], strict=True))
    for key in ('torque_nm', 'wheel_rl_kph', 'brake_rl', 'discharge_limit_kw', 'charge_limit_kw', 'coolant_target_c', 'coolant_return_c', 'pump1_pct', 'pump2_pct'):
      self.assertIsNone(row[key], key)
    reading = replay.Vehicle()
    reading.latest[(0xA7, 1)] = (1., bits((22, 535)))
    self.assertEqual(reading.detail(5.9)[0], 26)
    self.assertIsNone(reading.detail(6.)[0])

  def test_selector_b_is_told_apart_from_d_only_while_driving(self):
    gear = lambda raw, shifter='drive', bus=0: replay.extract([e for e in log(can=[frame(0x3DC, bits((40, raw)), bus)]) if e[0] != 'carState'] +
                                                               [('carState', ZERO, car(gearShifter=Enum(shifter)))])[1]['rows'][1][2]
    self.assertEqual([gear(8), gear(9), gear(9, bus=2), gear(9, 'park')], ['D', 'B', 'D', 'P'])

  def test_speed_bump_is_not_a_camera(self):
    sign = lambda kind: replay.camera_sign({'carrotMan': N(xSpdLimit=50, xSpdDist=200, xSpdType=kind)})
    self.assertEqual(sign(1), {'rawLimitKph': 50, 'distM': 200, 'isSection': False})
    self.assertIsNone(sign(22))

  def test_vehicles_in_the_next_lanes_are_kept_per_track(self):
    item = lambda track, distance, left, status=True: N(radarTrackId=track, dRel=distance, yRel=left, vRel=-2.004, vLead=8., status=status)
    radar = N(leadOne=item(7, 20., 0.), leadTwo=item(-1, 0., 0., False), leadsLeft=[item(8, 12.34, 3.1)], leadsRight=[item(9, 30., -3.2), item(-1, 0., 0., False)])
    hud, _, _ = replay.extract([('radarState', ZERO, radar), *log()])
    self.assertEqual(hud[0][17]['side'], [[-1, 8, 12.34, 3.1, -2.], [1, 9, 30., -3.2, -2.]])
    self.assertEqual(hud[0][10:12], [20., -2.])
    self.assertEqual(replay.extract(log())[0][0][17]['side'], [])

  def test_files_are_complete_and_repeatable(self):
    with tempfile.TemporaryDirectory() as temp:
      path = Path(temp) / 'hud.json.gz'
      self.assertEqual(replay.write(path, [[0., None]]), path.stat().st_size)
      first = path.read_bytes()
      replay.write(path, [[0., None]])
      self.assertEqual(path.read_bytes(), first)
      self.assertEqual(json.loads(gzip.decompress(first)), [[0., None]])
      with self.assertRaises(ValueError):
        replay.write(path, [float('nan')])
      self.assertEqual([p.name for p in Path(temp).iterdir()], ['hud.json.gz'])

  def guard(self, temp, available=1000, temperature=50, disk=30):
    root = Path(temp)
    for index, (name, value) in enumerate((('cpu0-silver-usr', temperature), ('gpu0-usr', 40), ('battery', 99))):
      zone = root / f'thermal_zone{index}'
      zone.mkdir(exist_ok=True)
      (zone / 'type').write_text(name + '\n')
      (zone / 'temp').write_text(str(value * 1000))
    (root / 'meminfo').write_text(f'MemTotal: 3693568 kB\nMemAvailable: {available * 1024} kB\n')
    patcher = mock.patch.object(replay.os, 'statvfs', lambda _: N(f_bavail=disk, f_blocks=100), create=True)
    patcher.start()
    self.addCleanup(patcher.stop)
    return replay.Guard(root, root / 'meminfo', root)

  def test_limits_are_stricter_to_start_than_to_continue(self):
    with tempfile.TemporaryDirectory() as temp:
      self.assertEqual(self.guard(temp).check(start=True), {'available_mb': 1000, 'temp_c': 50.})
      for changes, starts, continues in ((dict(available=649), False, True), (dict(available=499), False, False),
                                         (dict(temperature=76), False, True), (dict(temperature=80), False, False),
                                         (dict(disk=11), False, False)):
        guard = self.guard(temp, **changes)
        for start, allowed in ((True, starts), (False, continues)):
          with self.subTest(**changes, start=start):
            if allowed:
              guard.check(start)
            else:
              self.assertRaises(replay.Deferred, guard.check, start)

  def test_unknown_state_does_not_start(self):
    with tempfile.TemporaryDirectory() as temp:
      self.guard(temp)
      root = Path(temp)
      for guard in (replay.Guard(root, root / 'missing', root), replay.Guard(root, root / 'meminfo', root / 'missing')):
        self.assertRaises(replay.Deferred, guard.check, True)

  def test_low_memory_blocks_start_before_reading_the_log(self):
    with tempfile.TemporaryDirectory() as temp:
      with self.assertRaises(replay.Deferred):
        replay.convert(Path(temp) / 'does-not-exist.zst', Path(temp), self.guard(temp, available=649))

  def test_stops_midway_when_conditions_change(self):
    for change in (dict(available=499), dict(temperature=80)):
      with tempfile.TemporaryDirectory() as temp:
        guard, seen = self.guard(temp), []

        def events():
          for index in range(5 * replay.CHECK_EVERY):
            if index == replay.CHECK_EVERY + 1:
              self.guard(temp, **change)
            seen.append(index)
            yield 'can', index, []
        with self.assertRaises(replay.Deferred):
          replay.extract(events(), guard.watch)
        self.assertLessEqual(len(seen), 2 * replay.CHECK_EVERY + 1)

  def test_works_only_half_of_the_time(self):
    with tempfile.TemporaryDirectory() as temp:
      guard = self.guard(temp)
      with mock.patch.object(replay.time, 'sleep') as sleep, mock.patch.object(replay.time, 'monotonic', side_effect=(10.1, 10.4)):
        guard.worked = 10.
        guard.rest()
      self.assertAlmostEqual(sleep.call_args.args[0], .1)
      self.assertEqual(guard.worked, 10.4)


if __name__ == '__main__':
  unittest.main()
