"""Verify MEB_ACC_01 Lead_Type passthrough from stock radar/camera."""
import types
import sys
import unittest

try:
  import openpilot.common.params
except ImportError:
  params = types.ModuleType("openpilot.common.params")
  params.Params = type("UnusedParams", (), {})
  sys.modules[params.__name__] = params

from opendbc.can.packer import CANPacker
from opendbc.car.volkswagen import mebcan


def _extract_little_endian_bits(payload: bytes, start_bit: int, length: int) -> int:
  raw = int.from_bytes(payload, "little")
  return (raw >> start_bit) & ((1 << length) - 1)


class MebLeadTypeTest(unittest.TestCase):
  def setUp(self):
    self.packer = CANPacker("vw_meb")

  def _pack_hud(self, lead_visible: bool, stock_lead_type: int = 0):
    return mebcan.create_acc_hud_control(
      self.packer, 0, mebcan.ACC_HUD_ACTIVE, 80.0,
      lead_visible, 3, True, False, 30.0, 20.0,
      False, 0, 0.0, stock_lead_type=stock_lead_type,
    )

  def test_passthrough_stock_lead_types(self):
    for stock_type in (2, 3, 4, 5):  # Truck, Car, Motorcycle, Bicycle
      with self.subTest(stock_type=stock_type):
        addr, payload, bus = self._pack_hud(True, stock_type)
        self.assertEqual(addr, 0x300)
        self.assertEqual(bus, 0)
        self.assertEqual(len(payload), 48)
        # Lead_Type : 287|3@1+ (little-endian)
        self.assertEqual(_extract_little_endian_bits(payload, 287, 3), stock_type)

  def test_fallback_to_car_when_stock_lead_type_zero_or_out_of_range(self):
    for stock_type in (0, -1, 8):
      with self.subTest(stock_type=stock_type):
        _, payload, _ = self._pack_hud(True, stock_type)
        self.assertEqual(_extract_little_endian_bits(payload, 287, 3), 3)

  def test_lead_not_visible_clears_lead_type(self):
    _, payload, _ = self._pack_hud(False, stock_lead_type=2)
    self.assertEqual(_extract_little_endian_bits(payload, 287, 3), 0)


if __name__ == "__main__":
  unittest.main()
