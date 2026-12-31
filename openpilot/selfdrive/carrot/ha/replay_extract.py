"""Extract a compact replay (HUD 20 Hz, vehicle data 5 Hz) from one finalized rlog.

Read-only on the segment: nothing is published, no CAN, no Params. It also runs
while driving, so it must never compete with it: idle scheduling on cores 0-2
only (control, planning and models use 4-7, pandad 3), mostly sleeping, stops
when memory, temperature or disk get tight, and is the first process the kernel
ends. Started by replay_service only when enabled. Manual run (prints a report):
  python -m openpilot.selfdrive.carrot.ha.replay_extract <segment dir> <output dir>
"""
from __future__ import annotations

import gzip
import json
import math
import os
from pathlib import Path
import re
import sys
import time

try:
  from .telemetry_fields import decode_battery_energy, decode_battery_monitoring, decode_bms_actual
except ImportError:
  from telemetry_fields import decode_battery_energy, decode_battery_monitoring, decode_bms_actual

FORMAT = 1
SEGMENT_S = 60
PT_HZ = 5
FRAME_NS = 50_000_000  # qcamera is 20 fps
BASE_COLUMNS = ('t', 'power_kw', 'gear', 'hv_voltage', 'pedal_pct', 'brake_pct', 'soc', 'batt_c', 'batt_min_c',
                'batt_max_c', 'lat_g', 'lon_g', 'cell_mv', 'aux_kw', 'outside_c')
# Values of the replay's nerd mode, receive-only: (address, bus): (column, start bit, bits, factor, offset, digits,
# highest valid raw value, sign bit). A sign bit that is not set makes the value negative: right is positive.
DETAIL = {
  (0xA7, 1): (('torque_nm', 22, 10, 1, -509, 0, 1021, None),),
  (0xFC, 0): tuple((f'wheel_{w}_kph', 64 + 16 * i, 16, .0075, 0, 2, 65532, None) for i, w in enumerate(('rl', 'rr', 'fl', 'fr'))) +
             tuple((f'brake_{w}', 152 + 8 * i, 8, 1, 0, 0, 253, None) for i, w in enumerate(('rl', 'rr', 'fl', 'fr'))),
  (0x86, 0): (('steer_rate', 31, 9, 5, 0, 0, 509, 30),),
  (0x9F, 0): (('steer_torque_nm', 40, 10, .01, 0, 2, 1021, 55),),
  (0x102, 0): (('yaw_dps', 40, 14, .01, 0, 2, 16381, 54), ('lat_ms2', 16, 8, -.15, 18.9, 2, 253, None),
               ('lon_ms2', 24, 10, .03125, -16, 2, 1021, None)),  # the longitudinal value includes the road slope
  (0x65F, 1): (('mass_kg', 48, 8, 32, 0, 0, 253, None), ('slope_pct', 56, 8, .8, -101.6, 1, 253, None)),
  (0xFD, 0): (('abs', 56, 1, 1, 0, 0, 1, None), ('asr', 57, 1, 1, 0, 0, 1, None)),
  (0xCF, 1): (('current_a', 24, 15, .1, -1630, 1, 32765, None),),  # + while charging
  (0x12DD54D0, 1): (('discharge_limit_kw', 38, 13, .1, 0, 1, 8189, None), ('charge_limit_kw', 51, 13, .1, 0, 1, 8189, None)),
  (0x12DD54D1, 1): (('bms_kwh', 48, 16, .005, 0, 2, 65533, None), ('bms_soc', 17, 11, .05, 0, 1, 2045, None)),
  (0x1A555550, 1): (('bms_max_kwh', 40, 13, .04, 0, 2, 8189, None), ('insulation_kohm', 17, 12, 5, 0, 0, 4093, None),
                    ('balancing', 14, 2, 1, 0, 0, 3, None)),
  (0x1A555551, 1): (('coolant_target_c', 48, 8, .5, -40, 1, 253, None), ('coolant_return_c', 56, 8, .5, -40, 1, 253, None),
                    ('pump1_pct', 16, 4, 10, 0, 0, 12, None), ('pump2_pct', 20, 4, 10, 0, 0, 12, None)),
}
DETAIL_COLUMNS = tuple(signal[0] for signals in DETAIL.values() for signal in signals)
PT_COLUMNS = BASE_COLUMNS + DETAIL_COLUMNS  # new ones go last: older pages read the first columns by position
DETAIL_HOLD_S = 5
GEARS = {'park': 'P', 'drive': 'D', 'neutral': 'N', 'reverse': 'R', 'sport': 'S', 'brake': 'B', 'eco': 'E'}
# The latest message of each is held and read only when a row is written.
HELD = frozenset(('carState', 'carControl', 'selfdriveState', 'radarState', 'liveCalibration',
                  'longitudinalPlan', 'carrotMan', 'carrotNavi', 'livePose'))
USED = HELD | {'can', 'modelV2', 'gpsLocationExternal', 'clocks', 'qRoadEncodeIdx'}
CLUSTER_WH_PER_PERCENT = 640  # energy / 64 kWh matches the instrument cluster
BUMP = 22  # carrotMan.xSpdType: speed bump, not a camera

# openpilot disengages above 90% memory use (about 340 MB available of 3607 MB on
# comma). Recorded drives left 830 MB or more; one conversion takes about 150 MB.
START_AVAILABLE_MB = 650
STOP_AVAILABLE_MB = 500
MEMORY_CAP_MB = 400
# Thermal status leaves green above 80 C; recorded drives peaked at 58-63 C.
START_TEMP_C = 75
STOP_TEMP_C = 79
MIN_DISK_PERCENT = 12  # openpilot disengages below 7%
CORES = (0, 1, 2)
DUTY = .5  # share of time spent working
CHECK_EVERY = 100
ZONES = re.compile(r'(cpu[0-7]-(silver|gold)|gpu[01]|ddr)-usr')


class Deferred(Exception):
  """Not a failure: conditions do not allow converting now, try again later."""


class Guard:
  def __init__(self, output, meminfo=Path('/proc/meminfo'), thermal=Path('/sys/devices/virtual/thermal')):
    self.output, self.meminfo = output, meminfo
    self.worked = time.monotonic()
    try:
      self.zones = [zone / 'temp' for zone in thermal.glob('thermal_zone*') if ZONES.fullmatch((zone / 'type').read_text().strip())]
    except OSError:
      self.zones = []

  def read(self):
    available = next(int(row.split()[1]) // 1024 for row in self.meminfo.read_text().splitlines() if row.startswith('MemAvailable:'))
    disk = os.statvfs(self.output)
    return available, max(int(zone.read_text()) for zone in self.zones) / 1000, 100 * disk.f_bavail / disk.f_blocks

  def check(self, start=False):
    try:
      available, temperature, disk = self.read()
    except (OSError, ValueError, IndexError, StopIteration, ZeroDivisionError) as error:
      raise Deferred('state unavailable') from error
    if available < (START_AVAILABLE_MB if start else STOP_AVAILABLE_MB):
      raise Deferred(f'only {available} MB available')
    if temperature > (START_TEMP_C if start else STOP_TEMP_C):
      raise Deferred(f'{temperature:.0f} C')
    if disk < MIN_DISK_PERCENT:
      raise Deferred(f'only {disk:.0f}% disk free')
    return {'available_mb': available, 'temp_c': round(temperature, 1)}

  def rest(self):
    """Sleep in proportion to the work since the last rest, then check again."""
    time.sleep(min(2., (time.monotonic() - self.worked) * (1 / DUTY - 1)))
    self.check()
    self.worked = time.monotonic()

  def watch(self, events):
    for index, event in enumerate(events):
      if index % CHECK_EVERY == 0:
        self.rest()
      yield event


def limit_process():
  """Bound this process, run it only on time nothing else wants, and make it the
  kernel's first choice when memory runs out."""
  import resource
  resource.setrlimit(resource.RLIMIT_DATA, (MEMORY_CAP_MB << 20, MEMORY_CAP_MB << 20))
  Path('/proc/self/oom_score_adj').write_text('1000')
  os.nice(19)
  os.sched_setaffinity(0, CORES)
  os.sched_setscheduler(0, os.SCHED_IDLE, os.sched_param(0))


def lock(path):
  """One conversion at a time, also across a restart of the parent daemon."""
  import fcntl
  handle = path.open('w')
  try:
    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
  except OSError as error:
    raise Deferred('already converting') from error
  return handle


def number(value, digits=2):
  return round(value, digits) if value is not None and math.isfinite(value) else None


def centimetres(value):
  return math.floor(value * 100 + .5)


def line(points):
  """Every second model point as a flat x, y, z list in centimetres."""
  xs, ys, zs = points.x, points.y, points.z
  result = []
  for i in range(0, len(xs), 2):
    result += (centimetres(xs[i]), centimetres(ys[i]), centimetres(zs[i]))
  return result


class Vehicle:
  """Latest ID.4 values from recorded CAN. Init/error codes clear a value."""
  def __init__(self):
    self.voltage = self.energy = self.temp = self.low = self.high = self.cell = None
    self.aux = self.outside = self.pedal = None
    self.brake_mode = False  # selector in B
    self.latest = {}  # DETAIL messages, decoded only when a row is written
    self.power_sum = 0.
    self.power_count = 0

  def bms(self, data, bus):
    decoded = decode_bms_actual(data, bus) if bus == 1 else {}
    if decoded:
      power = decoded['bms_power_w_bus1']
      self.voltage = decoded['bms_voltage_v_bus1']
      if power is not None:
        self.power_sum -= power / 1000  # BMS is + while charging; the replay shows + for use, - for regeneration
        self.power_count += 1

  def energy_content(self, data, bus):
    if bus == 1 and len(data) == 8:  # Motor_16.MO_Energieinhalt_BMS
      raw = int.from_bytes(data, 'little')
      value = decode_battery_energy({'Motor_16': {'MO_Energieinhalt_BMS': (raw >> 36 & 0xfff) * 25}})
      if value is not None:
        self.energy = value

  def temperature(self, data, bus):
    if bus == 1 and len(data) == 8:
      self.temp = decode_battery_monitoring(0x1A555551, data)['battery_temperature_c']

  def cells(self, data, bus):
    if bus in (0, 1) and len(data) == 8:
      decoded = decode_battery_monitoring(0x16A954A6, data)
      self.low, self.high = decoded['battery_min_temperature_c'], decoded['battery_max_temperature_c']
      self.cell = decoded['battery_cell_voltage_delta_mv']

  def auxiliary(self, data, bus):
    if bus == 1 and len(data) == 8:  # HVEM_02.HVEM_IstLeistungNA
      raw = int.from_bytes(data, 'little') >> 15 & 0x1ff
      self.aux = raw * .05 if raw < 510 else None

  def ambient(self, data, bus):
    if bus == 1 and len(data) == 8:  # Klima_Sensor_02.BCM1_Aussen_Temp_ungef
      self.outside = data[0] * .5 - 50 if data[0] < 253 else None

  def accelerator(self, data, bus):
    if bus == 0 and len(data) >= 3:  # Motor_51.Accel_Pedal_Pressure
      self.pedal = min(100., (int.from_bytes(data[:3], 'little') >> 12 & 0x1ff) * .4)

  def selector(self, data, bus):
    if bus == 0 and len(data) == 8:  # Gateway_73.GE_Fahrstufe: 8 is D, 9 is B; openpilot reads both as drive
      self.brake_mode = data[5] & 0xf == 9

  def detail(self, at):
    row = []
    for key, signals in DETAIL.items():
      seen, data = self.latest.get(key, (None, b''))
      raw = int.from_bytes(data, 'little') if seen is not None and at - seen < DETAIL_HOLD_S else None
      for _, start, width, factor, offset, digits, highest, sign in signals:
        value = raw >> start & (1 << width) - 1 if raw is not None and len(data) * 8 >= start + width else None
        if value is None or value > highest:
          row.append(None)
          continue
        value = value * factor + offset
        if sign is not None and not raw >> sign & 1:
          value = -value
        row.append(round(value, digits) + 0. if digits else round(value))  # + 0. turns -0.0 into 0.0
    return row

  def power(self):
    value = self.power_sum / self.power_count if self.power_count else None
    self.power_sum, self.power_count = 0., 0
    return value


FRAMES = {0xCF: Vehicle.bms, 0x65F: Vehicle.energy_content, 0x1A555551: Vehicle.temperature, 0x16A954A6: Vehicle.cells,
          0x5AC: Vehicle.auxiliary, 0x5E1: Vehicle.ambient, 0x10B: Vehicle.accelerator, 0x3DC: Vehicle.selector}
WANTED = frozenset(FRAMES) | {address for address, _ in DETAIL}


def vehicle_row(at, vehicle, state):
  car = state.get('carState')
  if car is None:
    return [at] + [None] * (len(PT_COLUMNS) - 1)
  pose = state.get('livePose')
  yaw = pose.angularVelocityDevice.z if pose is not None else 0.
  soc = min(100., vehicle.energy / CLUSTER_WH_PER_PERCENT) if vehicle.energy is not None else None
  gear = GEARS.get(str(car.gearShifter))
  return [at, number(vehicle.power(), 1), 'B' if gear == 'D' and vehicle.brake_mode else gear, number(vehicle.voltage, 1),
          number(vehicle.pedal, 0), number(car.brake, 1), number(soc, 1), number(vehicle.temp, 1),
          number(vehicle.low, 1), number(vehicle.high, 1), number(car.vEgo * yaw / 9.81), number(car.aEgo / 9.81),
          number(vehicle.cell, 0), number(vehicle.aux), number(vehicle.outside, 1)] + vehicle.detail(at)


def fill_start(rows):
  """Slow messages first arrive a little after the segment starts: use their first value until then."""
  for column in range(len(BASE_COLUMNS), len(PT_COLUMNS)):
    first = next((i for i, row in enumerate(rows[:DETAIL_HOLD_S * PT_HZ + 1]) if row[column] is not None), 0)
    for row in rows[:first]:
      row[column] = rows[first][column]


def lead(value):
  return [number(value.dRel), number(value.vRel), number(value.yRel)] if value.status else None


def side_leads(radar):
  """Vehicles ahead in the next lanes: [-1 left or 1 right, track id, distance, left, relative speed]."""
  if radar is None:
    return []
  return [[side, item.radarTrackId, number(item.dRel), number(item.yRel), number(item.vRel)]
          for side, items in ((-1, radar.leadsLeft), (1, radar.leadsRight)) for item in items if item.status]


def camera_sign(state):
  man = state.get('carrotMan')
  if man is None or man.xSpdLimit <= 0 or man.xSpdDist <= 0 or man.xSpdType == BUMP:
    return None
  navi = state.get('carrotNavi')
  return {'rawLimitKph': man.xSpdLimit, 'distM': man.xSpdDist,
          'isSection': bool(navi is not None and navi.speed.sectionActive)}


def hud_row(at, model, state):
  car, drive = state['carState'], state['selfdriveState']
  control, radar, calibration, plan = (state.get(k) for k in ('carControl', 'radarState', 'liveCalibration', 'longitudinalPlan'))
  lateral = control is not None and control.latActive
  first = lead(radar.leadOne) if radar is not None else None
  second = lead(radar.leadTwo) if radar is not None else None
  camera = None
  if calibration is not None and len(calibration.rpyCalib) == 3:
    camera = [number(v, 6) for v in calibration.rpyCalib] + [number(calibration.height[0] if len(calibration.height) else 1.22, 3)]
  meta = {
    'version': 2, 'outer': [line(model.laneLines[0]), line(model.laneLines[3])],
    'laneLineProbs': [number(v, 3) for v in model.laneLineProbs],
    'edges': [line(edge) for edge in model.roadEdges], 'edgeStd': [number(v, 3) for v in model.roadEdgeStds],
    'accel': [number(v, 3) for v in list(plan.accels)[::2]] if plan is not None else [],
    'laneChangeState': str(model.meta.laneChangeState), 'laneChangeDirection': str(model.meta.laneChangeDirection),
    'hasLong': True, 'vCruise': number(car.vCruise, 1), 'vCruiseCluster': number(car.vCruiseCluster, 1),
    'clusterKph': number(car.vEgoCluster * 3.6, 1), 'leftBlinker': car.leftBlinker, 'rightBlinker': car.rightBlinker,
    'leftBlindspot': car.leftBlindspot, 'rightBlindspot': car.rightBlindspot, 'standstill': car.standstill,
    'enabled': drive.enabled, 'state': str(drive.state), 'alertSize': drive.alertSize.raw, 'alertStatus': drive.alertStatus.raw,
    'alertText1': drive.alertText1, 'alertText2': drive.alertText2, 'alertType': drive.alertType,
    'leadTwo': second, 'side': side_leads(radar), 'cam': camera_sign(state),
  }
  if lateral and not drive.enabled:
    meta['mads'] = {'available': True, 'enabled': True, 'active': True, 'state': 'enabled'}
  return [at, number((car.vEgoCluster or car.vEgo) * 3.6, 1), number(car.steeringAngleDeg, 1), number(car.aEgo),
          int(car.gasPressed), int(car.brakePressed), int(lateral), int(control is not None and control.longActive),
          number(control.actuators.accel, 3) if control is not None else None, None,
          first[0] if first else None, first[1] if first else None, camera,
          line(model.position), line(model.laneLines[1]), line(model.laneLines[2]), first[2] if first else None, meta]


def extract(events, watch=iter):
  """events: iterable of (service, logMonoTime, payload). watch may stop either pass."""
  events = sorted((e for e in watch(events) if e[0] in USED), key=lambda e: e[1])
  encoded = [e[2] for e in events if e[0] == 'qRoadEncodeIdx']
  if not encoded:
    raise ValueError('No qcamera frame index')
  # Video time is the recorded frame position, not a guess from log arrival order.
  zero = min(e.timestampSof - e.segmentId * FRAME_NS for e in encoded)
  frames = {e.frameId: e.segmentId / 20 for e in encoded}
  offsets = sorted(e[2].wallTimeNanos - e[1] for e in events if e[0] == 'clocks' and e[2].wallTimeNanos > 1.6e18)
  wall = offsets[len(offsets) // 2] if offsets else None

  vehicle, state = Vehicle(), {}
  hud, rows, route = [], [], []
  next_gps = -1.
  for service, mono, data in watch(events):
    at = (mono - zero) / 1e9
    while len(rows) < SEGMENT_S * PT_HZ and at >= len(rows) / PT_HZ:
      rows.append(vehicle_row(round(len(rows) / PT_HZ, 1), vehicle, state))
    if service == 'can':
      for frame in data:
        address = frame.address
        if address not in WANTED:  # most frames; reading more of them costs the most time here
          continue
        payload, bus = bytes(frame.dat), frame.src
        if address in FRAMES:
          FRAMES[address](vehicle, payload, bus)
        if (address, bus) in DETAIL:
          vehicle.latest[address, bus] = (at, payload)
    elif service in HELD:
      state[service] = data
    elif service == 'gpsLocationExternal':
      if data.hasFix and at >= next_gps:
        next_gps = at + 1
        route.append([number(at), data.latitude, data.longitude, number(data.speed * 3.6)])
    elif service == 'modelV2':
      position = frames.get(data.frameId)
      if position is not None and 'carState' in state and 'selfdriveState' in state:
        hud.append(hud_row(position, data, state))
  if not hud:
    raise ValueError('No model frames match the video')
  hud.sort(key=lambda row: row[0])
  fill_start(rows)
  info = {'format': FORMAT, 'started_ms': round((zero + wall) / 1e6) if wall is not None else None,
          'route': route}
  return hud, {'hz': PT_HZ, 'cols': PT_COLUMNS, 'rows': rows}, info


def read_events(path):
  from openpilot.cereal import log
  data = path.read_bytes()
  if path.suffix == '.zst':
    import zstandard
    with zstandard.ZstdDecompressor().stream_reader(data, read_across_frames=True) as stream:
      data = stream.read()
  elif path.suffix == '.bz2':
    import bz2
    data = bz2.decompress(data)
  for event in log.Event.read_multiple_bytes(data):
    try:
      service = event.which()
    except Exception:  # union member added by a newer schema
      continue
    if service in USED:
      yield service, event.logMonoTime, getattr(event, service)


def write(path, value):
  data = gzip.compress(json.dumps(value, separators=(',', ':'), allow_nan=False, ensure_ascii=False).encode(), 6, mtime=0)
  temporary = path.with_name(path.name + '.tmp')
  with temporary.open('wb') as stream:
    stream.write(data)
    stream.flush()
    os.fsync(stream.fileno())  # a sudden power cut must not leave a complete-looking empty file
  temporary.replace(path)
  return path.stat().st_size


def convert(rlog, output, guard):
  guard.check(start=True)
  hud, vehicle, info = extract(read_events(rlog), guard.watch)
  sizes = {}
  for name, value in (('hud', hud), ('pt', vehicle), ('info', info)):  # info last: its presence means complete
    guard.rest()
    sizes[name] = write(output / f'{name}.json.gz', value)
  return sizes


def main():
  segment, output = Path(sys.argv[1]), Path(sys.argv[2])
  start, cpu = time.monotonic(), time.process_time()
  limit_process()
  report = {'segment': segment.name}
  code = 0
  try:
    output.mkdir(parents=True, exist_ok=True)
    held = lock(output.parent / '.lock')
    guard = Guard(output)
    report['before'] = guard.check(start=True)
    rlog = next(p for p in (segment / n for n in ('rlog.zst', 'rlog.bz2', 'rlog')) if p.is_file())
    report['bytes'] = convert(rlog, output, guard)
    report['after'] = dict(zip(('available_mb', 'temp_c'), guard.read()))
    held.close()
  except Deferred as error:
    report['deferred'] = str(error)
    code = 75
  except (MemoryError, ValueError, StopIteration) as error:
    report['error'] = f'{type(error).__name__}: {error}'[:200]
    code = 1
  import resource
  report.update(wall_s=round(time.monotonic() - start, 1), cpu_s=round(time.process_time() - cpu, 1),
                peak_mb=round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024))
  print(json.dumps(report))
  raise SystemExit(code)


if __name__ == '__main__':
  main()
