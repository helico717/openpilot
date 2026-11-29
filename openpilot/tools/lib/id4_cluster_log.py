"""Decode the retired ID.4 CarrotMan layout only for known producing revisions."""
from functools import cache
from pathlib import Path

import capnp

# First-parent production commits whose CarrotMan layout was verified against 2f71f8b0.
LEGACY_COMMITS = frozenset({
  "d0869399752c7c7ad79c284ea1140a5e1e99a366",
  "676099007d1e7dae5c7df8d9eba7a18d7d8a684a",
  "9de3e06c08dd062534bed3e8e37fa8b68f293ee5",
  "6c852de9ae6cf473786a8617fce72500bd55ed16",
  "234bc0e5700d77f24348efa91ffdbd8926c562d4",
  "b250fcad2ca187a970e92ff38b9a9abe8161b8b4",
  "176b980fcce9374b1c67ee1090b8aa2a4aa5892c",
  "fdd8294b840ab6ba4d2423c5bbbe22f9128a1ccc",
  "7ff2acd2c5039923128d41885cfec2b016d155fb",
  "091b69d6c514853001c8ecdc7440d82ff8c79a42",
  "e7044d331008051b5cdf185003c8f9d93fd195b2",
  "11a80a6ae4aaf1318036cd576dfb353073c51891",
  "2f71f8b0d65b18421ea7e96ad22f11d0479dd200",
})


@cache
def legacy_schema():
  return capnp.load(str(Path(__file__).with_name("legacy_id4_cluster.capnp"))).LegacyCarrotMan


def split_legacy_carrot(event, event_schema):
  with legacy_schema().from_bytes(event.carrotMan.as_builder().to_bytes()) as legacy:
    fields = legacy.to_dict()
  limits = {"roadLimitKph": fields.pop("clusterRoadLimitKph"), "enforcementKph": fields.pop("clusterEnforcementKph")}
  header = {"logMonoTime": event.logMonoTime, "valid": event.valid}
  return (event_schema.new_message(carrotMan=fields, **header).as_reader(),
          event_schema.new_message(id4ClusterLimits=limits, **header).as_reader())


def migrate_segment(events, event_schema):
  # initData identifies the writer even when events are out of timestamp order.
  init = next((event for event in events if event._has("initData")), None)
  if init is None or init.initData.gitCommit not in LEGACY_COMMITS:
    return events

  migrated = []
  for event in events:
    if event._has("carrotMan"):
      migrated.extend(split_legacy_carrot(event, event_schema))
    else:
      migrated.append(event)
  return migrated
