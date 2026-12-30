"""When the terminal may be used while the car is on: standing in P, or after an explicit, boot-scoped opt-in. No vehicle CAN access."""
from __future__ import annotations
import argparse
import json
from pathlib import Path
import time

STATE = Path("/data/carrot_ha/terminal-onroad.json")
BOOT = Path("/proc/sys/kernel/random/boot_id")
PARKED_SECONDS = 4  # the collector reports every second
_parked_at = None


def note_motion(motion, now=None):
  """Called by the collector with its fresh, valid carState values, or None without them."""
  global _parked_at
  speed = motion.get("speed_mps") if motion else None
  standing = type(speed) in (int, float) and 0 <= abs(speed) <= 0.1  # NaN is not
  _parked_at = (time.monotonic() if now is None else now) if standing and motion.get("gear") == "park" else None


def parked(now=None):
  """Unknown, old or missing values mean not parked."""
  at = _parked_at
  return at is not None and 0 <= (time.monotonic() if now is None else now) - at < PARKED_SECONDS


def enabled(path=STATE, boot_path=BOOT):
  try:
    boot = boot_path.read_text().strip()
    data = json.loads(path.read_text())
    return bool(boot) and isinstance(data, dict) and data.get("boot_id") == boot and data.get("enabled") is True
  except (OSError, ValueError, TypeError):
    return False


def set_enabled(value, path=STATE, boot_path=BOOT):
  if not value:
    path.unlink(missing_ok=True)
    return
  boot = boot_path.read_text().strip()
  if not boot:
    raise ValueError("boot identity unavailable")
  path.parent.mkdir(parents=True, exist_ok=True)
  temporary = path.with_suffix(".tmp")
  temporary.write_text(json.dumps({"enabled": True, "boot_id": boot}) + "\n")
  temporary.replace(path)


def main():
  parser = argparse.ArgumentParser(description="Temporary onroad HA terminal access until disabled or Comma reboots")
  parser.add_argument("action", choices=("enable", "disable", "status"))
  action = parser.parse_args().action
  if action != "status":
    set_enabled(action == "enable")
  print("onroad terminal: " + ("enabled for current boot" if enabled() else "disabled"))


if __name__ == "__main__":
  main()
