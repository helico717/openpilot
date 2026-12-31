## 2026-12-31 — C4 modern road screen: full-width camera and thinner speed digits

- Requested by the user after an interactive preview, and approved again from pictures drawn by the real renderer. The camera stopped at 476 px because the confidence ball column was painted black.
- While driving, the camera, road, shading, edge lights and alert frame now use all 536 px and the road is centred at 268. The column is no longer painted; it stays black on standby. Current speed uses weight 600 and set speed 700 instead of 900.
- Warning cards are centred on the wider screen. Large cards end before the confidence ball and folded ones before the driver icon, so long text shrinks a little. Other text keeps its 476 px layout.
- Files: `openpilot/selfdrive/ui/onroad_native/crates/components/src` only. C3 pictures are byte-identical in 20 scenes. A trial merge with the newest upstream has no conflict, but later upstream edits to these files can conflict.
- x86-64 Linux: rustfmt and clippy clean, 539 tests passed. Three failed, and all three also fail without this change: two need a GPU device and `a_file_at_rest_is_read_once` is intermittent. Two older checks were adjusted to the new centre and width, and two new ones added.
- `prebuilt/aarch64` is not updated, so the device rebuilds the screen on its first boot (about 100 MB of Rust once). The ARM64 build and the picture on a C4 are not verified.

## 2026-12-31 — Reapply the ID.4 speed sign isolation after user approval

- `aaff54a49` had been pushed before the approach was agreed and was reverted in `2c15371d2`. The user then approved it: the rlog copy of the limits is not needed, because the replay camera sign reads `carrotMan`, not `id4ClusterLimits`. The code is the same as in `aaff54a49`; its entry follows.
- The cluster frame was identical before and after isolation in 1,680 combinations of openpilot state, camera, road limit and event. Enforcement signs are still sent with cruise off. The stock lead vehicle type code is untouched. Both need openpilot longitudinal control enabled in the settings, as before. Not verified in the car.

## 2026-12-31 — Isolate the ID.4 speed signs from upstream files

- Requested by the user: upstream sync kept stopping and needed a manual merge. Apart from `CHANGELOG.md`, every source conflict in the syncs since 2026-10-01 came from the `id4ClusterLimits` lines in `card.py`, `carrot_serv.py`, `custom.capnp` and `log.capnp`.
- Those files, `services.py`, `controlsd.py` and `car.capnp` are identical to upstream again. The fork code is now in `carrot/id4_cluster_signs.py` and `volkswagen/navi_signs.py`, with a two-line hook in `carrot_man.py`. The `id4ClusterLimits` message is retired; the signs pass through `/dev/shm/carrot-id4-signs.json`.
- Display rules are unchanged. The signs now expire after 0.5 s and no longer appear in rlogs. For the 13 legacy revisions LogReader still repairs `carrotMan`, but it no longer emits separate limit messages.
- Replaying the four stopped merges with the new layout leaves no conflict except the `CHANGELOG.md` one of 2026-12-28, which was already removed by keeping fork notes in this file. Conflicts in other fork-edited files (`AGENTS.md`, Volkswagen, `pandad.cc`, `process_config.py`, `logreader.py`, the `carrot_man.py` hook) remain possible.
- Old and new sign decisions were identical over 223,251 random input steps. Desktop suites: 21 passed. Schema, DBC and Volkswagen tests need `pycapnp` and run in the ID4 navigation display CI. Not verified in the car.

## 2026-12-30 — Allow the HA terminal while the car is on and standing in P

- Requested by the user: the terminal was refused in P because the car being on puts the device in onroad mode.
- The collector, which runs in the same process, passes its fresh and valid gear and speed to `ha/terminal_onroad.py`. The terminal is allowed in P at no more than 0.1 m/s; missing, invalid or older than 4 s values refuse it. No new vehicle message subscriber. The manual opt-in is unchanged.
- The condition is now checked every second instead of every three, so a session ends about a second after leaving P. Input is refused as soon as the new gear is known. A shell command that is already running is not stopped.
- HA needs no update: the existing `onroad_override` field carries it. Verified with the real HA relay code against a stand-in web server. Not verified on a device.

## 2026-12-30 — Connect the HA terminal to Modern Carrot Web

- Cause: `ha/terminal.py` still used `127.0.0.1:7000` and `/ws/terminal_pty`. Modern Carrot Web listens on the Wi-Fi/LAN address only and offers `/api/v1/terminal/stream` with binary frames, so the device always reported `local_ready: false` and the HA card could not connect.
- Use the address found by `param_sync._detect_modern_web_base`, follow it when it changes, and translate the new stream to the messages HA already uses. Fall back to the Python web's loopback endpoint. Output that predates the HA session is still withheld.
- Verified against a stand-in that enforces the Host/Origin/attach rules of `webapp/crates/server`, together with the real HA relay code. Not verified on a device.

## 2026-12-30 — Resolve upstream sync conflict in card.py (card_submaster refactor)

- Failed runs: `52601714093` (2026-12-29 19:57 UTC) and `52694581746` (2026-12-30 06:26 UTC) after upstream commit `98221269b` extracted `SubMaster` creation into `card_submaster()`.
- Keep upstream `card_submaster()` and `PubMaster` (`carrotNativeSignal`) in `openpilot/selfdrive/car/card.py` and retain fork subscription `'id4ClusterLimits'` inside `card_submaster()`.
- Preserve fork `.github/workflows/` tree unchanged from pre-merge HEAD.

## 2026-12-29 — Adapt Carrot HA param_sync.py to Modern Carrot Web v1 API

- Migrate `openpilot/selfdrive/carrot/ha/param_sync.py` from retired Legacy endpoints (`/api/settings/snapshot`, `/api/param_set`, `/api/params_bulk`) to Modern Carrot Web v1 (`/api/v1/settings/snapshot` and `PATCH /api/v1/settings/value` with `expected_version`, `Host`, and `Origin` headers).
- Detect the bound Modern Carrot Web LAN/Wi-Fi IPv4 address matching `scripts/carrot_web_native.sh` (`wlan0` preferred, then `eth*`/`en*`) instead of assuming `127.0.0.1:7000`.
- Normalize v1 snapshot responses into the `items_by_group` catalog structure expected by `carrot_receiver` and HA parameter cards, and fall back to validated `carrot_settings.json` + `openpilot.common.params.Params` write/readback when Modern Carrot Web is not bound (e.g. LTE-only parked).
- Add unit tests in `openpilot/selfdrive/carrot/ha/tests/test_param_polling.py` covering v1 snapshot normalization, `PATCH` with `Origin`/`expected_version`, bounds rejection, and interface IP selection.

## 2026-12-28 — Resolve upstream sync conflicts (ObdData @145 and CHANGELOG.md)

- Failed runs: `Auto Sync Upstream Model Selector` failed repeatedly starting after 2026-12-19 (latest failed run: https://github.com/helico717/openpilot/actions/runs/52240230989) due to source conflicts with `upstream/happymaj11r/carrot-wip-model_selector` (`e75c3dc3`).
- Move fork-only `Id4ClusterLimits` (`id4ClusterLimits`) from `CustomReserved19` (`@145`, `@0xa4f1eb3323f5f582`) to `CustomReserved18` (`@144`, `@0xc86a3d38d13eb3ef`) in `openpilot/cereal/custom.capnp` and `openpilot/cereal/log.capnp`, preserving upstream `ObdData` (`obdData`) at `@145`.
- Move fork changelog history from `CHANGELOG.md` to `CHANGELOG_HA.md` and keep upstream `CHANGELOG.md` unmodified to prevent recurring `add/add` and content conflicts on future syncs.
- Preserve fork `.github/workflows/` tree unchanged from pre-merge HEAD.

## 2026-11-30 — Read ID.4 road limit directly from id4ClusterLimits in card

- Remove fork-only `roadSpeedLimit @24` from `CarControl.HUDControl` in `opendbc_repo/opendbc/car/car.capnp` and restore `signalStopObject @24` to match upstream ordinals.
- Subscribe to `id4ClusterLimits` in `openpilot/selfdrive/car/card.py` and pass `id4_road_limit_kph` (gated on `carrotMan` and `id4ClusterLimits` `alive` + `valid`) directly to Volkswagen `CarController`.
- Updated `tools/test_id4_navigation_hud.py`, `tools/test_id4_speed_notices.py`, and `tools/test_id4_speed_notices_native.py`. Desktop HUD and classification suites: 18 passed. Native `capnp` test not run on Windows; real-car verification pending.

## 2026-11-30 — Separate ID.4 cluster limits from upstream navigation

- Resolve the source collision in upstream sync run 46238127710. Publish display-only road and enforcement limits on the reserved id4ClusterLimits event, require a live valid source at the HUD, and leave CarrotMan ordinals 37 onward for upstream.
- Python LogReader splits legacy CarrotMan records from the 13 verified fork revisions (including 9de3e06c) by initData.gitCommit. For unidentified recordings, use the producing revision's schema. Original log bytes are preserved.
- Desktop HUD and classification suites: 18 passed. Native wire/DBC tests run in ID4 navigation display CI. ID4 job 141399896204 passed 22 tests. Sync run 46238127710 (attempt 2) succeeded and published cd5e3479 with upstream 898e797b. Added segment-level coverage for old and new wire data on the merged branch. Vehicle installation and physical display verification are pending.

## 2026-11-14 — Retire TM_01 parked lock experiment

- Owner ended research and requested rollback preparation. Removed trial CLI/tests/CI, pandad lease handling and safety mode35/Classic-CAN/queue exceptions. Five modified runtime sources restored byte-for-byte to2f71f8b0d; all other pre-existing work retained.
- Technical report retained and marked historical. No runtime result files or evidence deleted. Validation and publication status recorded in companion carrot-ha CHANGELOG and rollback report.
- Git-only user update/reboot applies matching firmware through normal startup. No Comma access, source copy, CAN TX, firmware flash or reboot performed by the agent.

## 2026-11-04 — Charging record quality CI passed

- Published code27e02e26baa3c905f6de484fa501912ab2404639 on carrot-wip-model_selector-ha. Dedicated Linux charging-record CI41765211369 completed success: https://github.com/helico717/openpilot/actions/runs/41765211369 . Remote SHA matched before recording this result.
- Existing unrelated camera2/sync1 desktop failures remain documented separately. Companion report/HA reason preservation published as carrot-ha06cbfc5; home VPN unavailable, so HA direct application and owner vehicle Git Pull/reboot remain pending. No IQ publication, vehicle source SSH/SCP edits, reboot or release.

## 2026-11-04 — Charge completeness: normal departure and missing measurements

- User request: preserve a normal charge-to-drive boundary as complete; use partial only for missing/invalid collection evidence and explain its cause. Legacy energy-led collector could mark a normal departure partial before closing a session; current CAN-led recorder already avoids that condition.
- Add deduplicated partial_reasons and detect measurement gaps across collector downtime/restarts even without update(None). Same-mode reconstructed gaps remain unknown time and partial, not confirmed collection. Track missing battery energy separately from stable quantized energy. Preserve driving boundaries and never credit a driving energy sample.
- Files: openpilot/selfdrive/carrot/ha/charge_recorder.py and tests/test_charge_quality.py. Companion carrot-ha preserves reason metadata and provides a historical replay report/tool. User confirmed carrot-wip-model_selector-ha (not IQpilot). Charge tests20 + existing CAN recorder9 + polling4 pass. Full121 tests:118 pass; camera2/sync1 failures also reproduce on the unchanged HEAD baseline. Actual archive replay26 sessions preserves energy; five old partial flags reproduce the normal-departure pattern; archive-only gaps remain inconclusive. No vehicle edits/install/reboot. Git-only publication pending.

# Changelog

## 2026-11-07 — Separate ID.4 road recognized and enforcement ahead notices

- Request: valid external road limits should briefly show recognized even with ACC
  inactive; camera/section warnings should show ahead with their own original limit.
- Add independent display fields through navigation producer, cereal, controls and
  HUD. Keep initial/fallback/stale road values out, classify enforcement separately,
  preserve raw signs without control factors, and expire hidden road changes.
- Road banner40 HUD frames (~2.4s), no inactive control icon; real ACC status and
  steering/longitudinal commands unchanged. No Panda/forwarding changes.
- Optional MK1 parked probe: primary text36/44/45 only, P/near-zero speed/inactive
  ACC+lateral/fault/event guards,2s expiry, boot binding, matched status, cancellation.
  No live request sent; software packing is not vehicle rendering confirmation.
- Files: navigation_hud, carrot_serv, custom/car schemas, controlsd, MEB controller/
  packer/probe, focused tests, sync regression gate, CI and docs/id4_speed_notices_20261107.md.
- Validation: local20 tests (6 existing+11 new+3 real schema/DBC), including20 real DBC/state/
  event combinations and6 exact-bit probe/restore combinations, schema roundtrips,
  Python syntax and Git whitespace checks pass. Dedicated Linux CI added.
  Vehicle installation/rendering remains pending.
- Delivery: Git-only carrot-wip-model_selector-ha publication; user pull/reboot.
  No device source copying, physical CAN test or reboot by the agent.


## 2026-11-03 — Full 4-bit LDW_Texte experiment range

- User clarified that1..9 was illustrative and explicitly requested all raw values0..15. Added text0..text15 as individual profiles;0 is neutral,4/8 defined warnings, other meanings unverified.
- Same1s default expiry, restoration and existing-warning preservation. No automatic sweep, CAN ID/control/Panda changes, or startup request.
- Validation:10 focused real-DBC tests now cover all22 profiles and exact text range0..15; CLI list and diff checks pass. No additional vehicle trial performed. Docs-Not-Needed: internal operator experiment without settings changes.

## 2026-11-03 — Explore user-selected LDW_Texte values

- User explicitly authorized adding raw values1,2,3,5,6,7,9 to the existing one-field display experiment after warning8/4 worked and three left-field trials showed no visible response. Meanings remain unknown on MEB; do not label these as navigation presets.
- Added exactly seven allowlisted profiles; same1s default expiry and normal restoration. No generic numeric send, automatic sweep, new CAN IDs, Panda or control changes.
- Validation:10 real-DBC packer tests cover all15 profiles and explicit text allowlist1..9; CLI help and syntax checked. Seven new values not yet vehicle-tested; user Git update/reboot required.
- Docs-Not-Needed: internal operator experiment; no settings/catalog changes. See docs/idlight_warning_probe_20261103.md.

## 2026-11-03 — ID.4 LDW display-field isolation probe

- User requested preparing one-field remote experiments from the working hands-on warning path, with actual transmission only after an explicit send instruction. Added an optional ID4 MK1-only existing LDW_02 packer hook and a Git-managed request/check/status/cancel CLI.
- Profiles cover defined takeover text8/text4 and separate left/right lane/warning fields. Default1s expiry restores normal generator values; no startup request, independent sender, control CAN, Panda safety or forwarding changes. Runtime state outside Git. No speed/brake gate added.
- Nine real-DBC/packer desktop tests pass, including bit-mask preservation, expiry, passive check, malformed/replay rejection and existing-warning preservation. Windows Params import shim only. Physical device installation, request handling and visible ID.Light responses remain unverified. No vehicle CAN/UDS test sent. This is cause-isolation preparation, not discovery of navigation animation IDs.
- Details: docs/idlight_warning_probe_20261103.md. Docs-Not-Needed: internal experiment without user settings/catalog changes.

## 2026-11-03 — Temporary onroad HA terminal opt-in

- User explicitly requested temporary onroad remote terminal access without speed or brake conditions for ID.Light testing.
- Added boot-scoped enable/disable/status CLI under selfdrive/carrot/ha/terminal_onroad.py; runtime state stays outside Git. Default off; reboot or disable restores offroad-only access.
- Agent reports actual offroad separately from the explicit override. Existing authentication, single-controller lease and input limits remain enforced by HA.
- Validation: 9 terminal/override tests pass on desktop. Companion HA real-WebSocket tests 5 pass. No CAN/UDS transmission, physical onroad test or device installation performed. User clean pull/reboot required; enable only after reboot.

## 2026-11-03 — ID.4 cluster display catalog

- User requested a complete explanation of the factory-cluster messages, icons,
  numeric fields, unused mappings and stock-relayed warnings, plus HA terminal update guidance.
- Added `docs/id4_cluster_display_catalog_20261103.md`, audited against runtime
  `cd5bfae1a`, MEB controller/packer/controls, values, speed table and MK1 DBC.
- Includes all primary/secondary ACC text enums as explicitly dormant protocol choices;
  separates automatic OP events from stock EA relay and unknown/unverified rendering.
- Validation: source/DBC cross-check; appendix entry counts checked programmatically;
  Markdown links and Git whitespace checked. Documentation only; no new runtime test,
  version bump, vehicle installation, restart or physical CAN transmission.
- Delivery: documentation commit on `carrot-wip-model_selector-ha`; no separate
  vehicle update required for the catalog. Remote publication verified in task report.

## 2026-11-03 — ID.4 navigation camera notice while ACC is inactive

- Request/reason: show the cluster's speed-camera/section-control "ahead" notice
  whenever valid navigation enforcement data is received, independent of ACC engagement.
- Runtime: `opendbc_repo/opendbc/car/volkswagen/carcontroller.py` now selects camera
  event 4 before the ACC active/override gate; `mebcan.py` includes its speed-limit
  enumeration in inactive states. Real ACC status/enabled flags and actuation are unchanged.
- Freshness: `openpilot/selfdrive/controls/controlsd.py` forwards camera data only
  while carrotMan is alive/valid and activeCarrot >= 2. Bump type 22 remains excluded.
  Existing navigation source timeout behavior is retained; disconnect is not instantaneous.
- Scope: existing MEB openpilot-longitudinal HUD path only. Stock longitudinal,
  passive/dashcam mode and a powered-off Comma do not acquire a new HUD transmit path.
  Road-limit "recognized" and turn/curve events retain their engagement conditions.
- Upstream preservation: `.github/scripts/sync_upstream_model_selector.sh` runs
  `tools/test_id4_navigation_hud.py` before committing/pushing an upstream merge.
  A regression aborts the merge; existing source-conflict abort behavior is retained.
- Validation: six stdlib desktop regression tests pass, including inactive/main-off,
  standby, active, override, fault status, clearing, camera priority, other-event gating,
  stock-longitudinal exclusion and stale/invalid navigation. Reverting each of the three
  runtime files separately makes the regression suite fail. Python AST parsing,
  bash syntax and Git whitespace checks pass. Isolated Git integration fixtures verify
  successful preservation, regression abort and source-conflict abort (3/3).
- Test limits: production controller/packer-value code runs with hardware/native imports
  substituted; native CAN binary encoding and physical cluster rendering are unverified.
- Deployment artifact: Git source commit on `carrot-wip-model_selector-ha`. Vehicle
  installation remains pending; no live file changes, CAN transmission or reboot.
  User applies Git pull/reboot; remote publication is verified in the task report.
