"""CarrotPilot parameter synchronizer.

- Syncs settings catalog and current values from Modern Carrot Web (/api/v1/settings/snapshot)
  or directly from carrot_settings.json + openpilot Params when Modern Web is idle (e.g. LTE-only parked).
- Polls vehicle receiver for pending parameter changes requested by Home Assistant.
- Applies requested parameter changes via Modern Carrot Web (PATCH /api/v1/settings/value with expected_version)
  or validated openpilot Params write + readback when Modern Web is not bound to a LAN/Wi-Fi address.
- Acknowledges applied parameter changes back to vehicle receiver.
"""
from __future__ import annotations
from contextlib import closing, contextmanager
import json
import logging
import math
import re
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parent
STATE = Path("/data/carrot_ha")
MODERN_WEB_PORT = 7000
_PRIVATE_IPV4_RE = re.compile(r"^(10\.\d+|172\.(1[6-9]|2\d|3[01])|192\.168)\.\d+\.\d+$")


def _http_request(
    url: str,
    data: dict | None = None,
    headers: dict | None = None,
    timeout: float = 10.0,
    verbose: bool = True,
    method: str | None = None,
) -> dict | None:
    req_headers = {"User-Agent": "CarrotHA/0.4.0", "Accept": "application/json"}
    if headers:
        req_headers.update(headers)

    body = None
    if data is not None:
        body = json.dumps(data).encode("utf-8")
        req_headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=body, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if verbose:
            print(f"[param_sync] HTTP {exc.code} for {url}: {exc.reason}", flush=True)
        return None
    except Exception as exc:
        if verbose:
            print(f"[param_sync] Request error for {url}: {exc}", flush=True)
        return None


def _detect_modern_web_base() -> str | None:
    """Match scripts/carrot_web_native.sh address() to locate the bound Modern Carrot Web server."""
    try:
        out = subprocess.check_output(
            ["ip", "-o", "-4", "addr", "show", "up", "scope", "global"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
        )
    except Exception:
        return None

    wired = None
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 4 or parts[2] != "inet":
            continue
        dev = parts[1]
        ip = parts[3].split("/", 1)[0]
        if not _PRIVATE_IPV4_RE.match(ip):
            continue
        if dev == "wlan0":
            return f"http://{ip}:{MODERN_WEB_PORT}"
        if (dev.startswith("eth") or dev.startswith("en")) and wired is None:
            wired = f"http://{ip}:{MODERN_WEB_PORT}"
    return wired


def _modern_headers(base_url: str, write: bool = False) -> dict[str, str]:
    parsed = urllib.parse.urlparse(base_url)
    host = parsed.netloc
    headers = {"Host": host}
    if write:
        headers["Origin"] = f"{parsed.scheme}://{host}"
    return headers


def _normalize_v1_snapshot(raw: dict) -> dict | None:
    """Adapt Modern Carrot Web /api/v1/settings/snapshot into the HA receiver catalog format."""
    if not isinstance(raw, dict):
        return None
    raw_items = raw.get("items")
    raw_categories = raw.get("categories")
    raw_values = raw.get("values")
    if not isinstance(raw_items, dict) or not isinstance(raw_categories, list) or not isinstance(raw_values, dict):
        return None

    categories = []
    groups = []
    items_by_group: dict[str, list[dict]] = {}
    values = dict(raw_values)

    def _convert_item(name: str, spec: dict, section_labels: dict | None = None) -> dict:
        title = spec.get("title") or {}
        descr = spec.get("description") or {}
        entry = {
            "name": name,
            "title": title.get("ko") or title.get("en") or name,
            "etitle": title.get("en") or title.get("ko") or name,
            "ctitle": title.get("zh") or title.get("en") or title.get("ko") or name,
            "descr": descr.get("ko") or descr.get("en") or "",
            "edescr": descr.get("en") or descr.get("ko") or "",
            "cdescr": descr.get("zh") or descr.get("en") or descr.get("ko") or "",
            "default": spec.get("default", 0),
            "min": spec.get("min"),
            "max": spec.get("max"),
            "unit": spec.get("unit"),
            "display_unit": spec.get("display_unit"),
            "control": spec.get("control"),
            "options": spec.get("options"),
            "detail_parent": spec.get("detail_parent"),
            "detail_section": spec.get("detail_section"),
            "search_only": bool(spec.get("search_only", False)),
            "risk": spec.get("risk"),
        }
        if section_labels:
            entry["__section"] = section_labels
        if name not in values:
            values[name] = entry["default"]
        return entry

    seen_in_groups: set[str] = set()
    for cat in raw_categories:
        cat_labels = cat.get("labels") or {}
        cat_groups = []
        for grp in cat.get("groups") or []:
            gid = grp.get("id")
            if not gid:
                continue
            g_labels = grp.get("labels") or {}
            group_entries = []
            for sec in grp.get("sections") or []:
                sec_labels = sec.get("labels")
                for item_name in sec.get("items") or []:
                    spec = raw_items.get(item_name)
                    if isinstance(spec, dict):
                        group_entries.append(_convert_item(item_name, spec, sec_labels))
                        seen_in_groups.add(item_name)
            items_by_group[gid] = group_entries
            g_entry = {
                "id": gid,
                "group": gid,
                "ko": g_labels.get("ko") or gid,
                "en": g_labels.get("en") or g_labels.get("ko") or gid,
                "zh": g_labels.get("zh") or g_labels.get("en") or gid,
                "egroup": g_labels.get("en") or g_labels.get("ko") or gid,
                "count": grp.get("count", len(group_entries)),
            }
            cat_groups.append(g_entry)
            groups.append(g_entry)
        categories.append({
            "id": cat.get("id", ""),
            "ko": cat_labels.get("ko") or cat.get("id", ""),
            "en": cat_labels.get("en") or cat_labels.get("ko") or cat.get("id", ""),
            "zh": cat_labels.get("zh") or cat_labels.get("en") or cat.get("id", ""),
            "groups": cat_groups,
        })

    # Include any remaining catalog items not referenced in a category section.
    extras = [
        _convert_item(name, spec)
        for name, spec in raw_items.items()
        if name not in seen_in_groups and isinstance(spec, dict)
    ]
    if extras:
        items_by_group.setdefault("Other", []).extend(extras)

    return {
        "ok": True,
        "settings": {
            "categories": categories,
            "groups": groups,
            "items_by_group": items_by_group,
        },
        "values": values,
    }


def _find_settings_file() -> Path | None:
    candidate_paths = [
        Path("/data/openpilot/openpilot/selfdrive/carrot_settings.json"),
        Path("/data/openpilot/selfdrive/carrot_settings.json"),
        Path("/data/carrot/carrot_settings.json"),
        Path(__file__).resolve().parents[2] / "carrot_settings.json",
    ]
    for p in candidate_paths:
        if p.exists():
            return p
    return None


def _collect_menu_params(node: dict) -> list[str]:
    names = list(node.get("params") or [])
    for child in node.get("groups") or []:
        names.extend(_collect_menu_params(child))
    return names


def _load_settings_from_file() -> dict | None:
    settings_file = _find_settings_file()
    if not settings_file:
        return None
    try:
        data = json.loads(settings_file.read_text(encoding="utf-8"))
        params_list = data.get("params", [])
        by_name = {item["name"]: item for item in params_list if isinstance(item, dict) and item.get("name")}
        values = {}

        try:
            from openpilot.common.params import Params
            p = Params()
            for name, item in by_name.items():
                raw = p.get(name)
                if raw is not None:
                    val_str = raw.decode("utf-8", errors="ignore").strip()
                    try:
                        values[name] = float(val_str) if "." in val_str else int(val_str)
                    except ValueError:
                        values[name] = val_str
                else:
                    values[name] = item.get("default", 0)
        except Exception:
            for name, item in by_name.items():
                values[name] = item.get("default", 0)

        categories = []
        groups = []
        items_by_group: dict[str, list[dict]] = {}
        seen: set[str] = set()
        for cat in data.get("menu") or []:
            cat_groups = []
            for grp in cat.get("groups") or []:
                gid = grp.get("id")
                if not gid:
                    continue
                entries = []
                for pname in _collect_menu_params(grp):
                    item = by_name.get(pname)
                    if item is not None:
                        entries.append(item)
                        seen.add(pname)
                items_by_group[gid] = entries
                g_entry = {
                    "id": gid,
                    "group": gid,
                    "ko": grp.get("ko") or gid,
                    "en": grp.get("en") or grp.get("ko") or gid,
                    "zh": grp.get("zh") or grp.get("en") or gid,
                    "egroup": grp.get("en") or grp.get("ko") or gid,
                    "count": len(entries),
                }
                cat_groups.append(g_entry)
                groups.append(g_entry)
            categories.append({
                "id": cat.get("id", ""),
                "ko": cat.get("ko") or cat.get("id", ""),
                "en": cat.get("en") or cat.get("ko") or cat.get("id", ""),
                "zh": cat.get("zh") or cat.get("en") or cat.get("id", ""),
                "groups": cat_groups,
            })

        remaining = [item for name, item in by_name.items() if name not in seen]
        if remaining:
            items_by_group.setdefault("Other", []).extend(remaining)

        print(f"[param_sync] loaded {len(values)} settings from {settings_file}", flush=True)
        return {
            "ok": True,
            "settings": {
                "categories": categories,
                "groups": groups,
                "items_by_group": items_by_group,
                "params": params_list,
            },
            "values": values,
        }
    except Exception as e:
        print(f"[param_sync] fallback read error from {settings_file}: {e}", flush=True)
        return None


def fetch_local_settings_snapshot() -> dict | None:
    """Fetch catalog and current values from Modern Carrot Web (:7000) or carrot_settings.json."""
    base_url = _detect_modern_web_base()
    if base_url:
        raw = _http_request(
            f"{base_url}/api/v1/settings/snapshot",
            headers=_modern_headers(base_url, write=False),
            timeout=4.0,
            verbose=False,
        )
        normalized = _normalize_v1_snapshot(raw) if raw else None
        if normalized:
            print(f"[param_sync] loaded settings snapshot from Modern Carrot Web ({base_url})", flush=True)
            return normalized

    fallback = _load_settings_from_file()
    if fallback:
        return fallback

    print("[param_sync] WARNING: could not load settings snapshot from Modern Carrot Web or file", flush=True)
    return None


def _coerce_and_validate(definition: dict, value: any) -> int | str | None:
    """Validate against catalog bounds and coerce to Modern Carrot Web's SettingValue (int or str)."""
    if definition is None:
        return None
    min_v = definition.get("min")
    max_v = definition.get("max")
    if min_v is not None and max_v is not None:
        try:
            numeric = float(value)
            if not math.isfinite(numeric) or not float(min_v) <= numeric <= float(max_v):
                return None
            if numeric.is_integer():
                return int(numeric)
            return None
        except (TypeError, ValueError):
            return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float) and math.isfinite(value) and value.is_integer():
        return int(value)
    if isinstance(value, str) and value.strip() and not any(ord(ch) < 32 for ch in value):
        return value
    return None


def apply_local_param(name: str, value: any) -> dict | None:
    """Apply a parameter via Modern Carrot Web v1 API, falling back to validated Params write when idle."""
    base_url = _detect_modern_web_base()
    if base_url:
        raw = _http_request(
            f"{base_url}/api/v1/settings/snapshot",
            headers=_modern_headers(base_url, write=False),
            timeout=4.0,
            verbose=False,
        )
        if isinstance(raw, dict) and isinstance(raw.get("items"), dict):
            spec = raw["items"].get(name)
            versions = raw.get("versions") or {}
            expected_version = versions.get(name)
            coerced = _coerce_and_validate(spec, value)
            if coerced is None or not isinstance(expected_version, str):
                return None
            saved = _http_request(
                f"{base_url}/api/v1/settings/value",
                data={
                    "name": name,
                    "expected_version": expected_version,
                    "value": coerced,
                },
                headers=_modern_headers(base_url, write=True),
                timeout=4.0,
                verbose=False,
                method="PATCH",
            )
            if isinstance(saved, dict) and saved.get("name") == name and "value" in saved:
                return {"value": saved["value"]}
            return None

    # Fallback when Modern Carrot Web is not running (e.g. parked on LTE with no Wi-Fi IP).
    settings_file = _find_settings_file()
    if not settings_file:
        return None
    try:
        data = json.loads(settings_file.read_text(encoding="utf-8"))
        definition = next(
            (item for item in data.get("params", []) if isinstance(item, dict) and item.get("name") == name),
            None,
        )
        coerced = _coerce_and_validate(definition, value)
        if coerced is None:
            return None
        from openpilot.common.params import Params
        p = Params()
        p.put(name, str(coerced))
        raw_read = p.get(name)
        if raw_read is None:
            return None
        actual_str = raw_read.decode("utf-8", errors="ignore").strip()
        try:
            actual = int(actual_str)
        except ValueError:
            actual = actual_str
        return {"value": actual} if actual == coerced else None
    except Exception as exc:
        print(f"[param_sync] direct Params write failed for {name}: {exc}", flush=True)
        return None


class ProcessedQueueStore:
    """Persistent SQLite store for processed parameter change requests to guarantee idempotency."""

    def __init__(self, path: Path | str):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS processed_queue (
                    queue_id INTEGER PRIMARY KEY,
                    device_id TEXT NOT NULL,
                    param_name TEXT NOT NULL,
                    requested_val TEXT NOT NULL,
                    actual_val TEXT NOT NULL,
                    status TEXT NOT NULL,
                    processed_at REAL NOT NULL,
                    acked INTEGER NOT NULL DEFAULT 0
                )
            """)
        self.prune()

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=20)
        try:
            with db:
                yield db
        finally:
            db.close()

    def get(self, queue_id: int) -> dict | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT queue_id, param_name, actual_val, status, acked FROM processed_queue WHERE queue_id = ?",
                (queue_id,)
            ).fetchone()
            if row:
                return {
                    "queue_id": row[0],
                    "param_name": row[1],
                    "actual_val": row[2],
                    "status": row[3],
                    "acked": bool(row[4])
                }
            return None

    def record(self, queue_id: int, device_id: str, param_name: str, requested_val: any, actual_val: any, status: str):
        now = time.time()
        with self.connect() as db:
            db.execute("""
                INSERT INTO processed_queue (queue_id, device_id, param_name, requested_val, actual_val, status, processed_at, acked)
                VALUES (?, ?, ?, ?, ?, ?, ?, 0)
                ON CONFLICT(queue_id) DO UPDATE SET
                    actual_val = excluded.actual_val,
                    status = excluded.status,
                    processed_at = excluded.processed_at
            """, (queue_id, device_id, param_name, str(requested_val), str(actual_val), status, now))
        self.prune()

    def mark_acked(self, queue_ids: list[int]):
        if not queue_ids:
            return
        with self.connect() as db:
            placeholders = ",".join("?" for _ in queue_ids)
            db.execute(f"UPDATE processed_queue SET acked = 1 WHERE queue_id IN ({placeholders})", queue_ids)

    def prune(self, max_records: int = 500, max_age_days: int = 30):
        """Keep database tiny by pruning old/excess processed queue records."""
        cutoff = time.time() - (max_age_days * 86400)
        try:
            with self.connect() as db:
                db.execute("DELETE FROM processed_queue WHERE processed_at < ?", (cutoff,))
                db.execute("""
                    DELETE FROM processed_queue WHERE queue_id NOT IN (
                        SELECT queue_id FROM processed_queue ORDER BY queue_id DESC LIMIT ?
                    )
                """, (max_records,))
        except Exception as err:
            print(f"[param_sync] prune error: {err}", flush=True)


class PollSchedule:
    """15s idle, 3s while editing/draining commands, bounded failure backoff."""
    def __init__(self):
        self.active_until = 0.0
        self.failures = 0

    def delay(self, response, now):
        if not response or not response.get("ok"):
            self.failures = min(self.failures + 1, 4)
            return min(120, 15 * 2 ** (self.failures - 1))
        self.failures = 0
        if response.get("pending") or response.get("poll_after_s") == 3:
            self.active_until = now + 60
        return 3 if now < self.active_until else 15


def persistent_queue_store():
    """Preserve legacy ACK identities while keeping new state outside Git."""
    target = STATE / "param_sync.sqlite3"
    legacy = BASE / "state" / "param_sync.sqlite3"
    if not target.exists() and legacy.exists():
        STATE.mkdir(parents=True, exist_ok=True)
        temporary = target.with_suffix(".migrating")
        with closing(sqlite3.connect(f"file:{legacy}?mode=ro", uri=True)) as source:
            with closing(sqlite3.connect(temporary)) as destination:
                source.backup(destination)
        temporary.replace(target)
    return ProcessedQueueStore(target)


def run_param_sync(config: dict, store: ProcessedQueueStore | None = None):
    """Main loop for parameter synchronization with idempotency guarantee."""
    cloud_url = config.get("url", "").rstrip("/")
    token = config.get("token", "")
    device_id = config.get("device", "")

    if not cloud_url or not token or not device_id:
        print("[param_sync] missing connection config; aborting sync", flush=True)
        return

    if store is None:
        store = persistent_queue_store()

    headers = {"Authorization": f"Bearer {token}"}
    last_catalog_sync = float("-inf")
    last_catalog_attempt = float("-inf")
    schedule = PollSchedule()
    legacy_store = store
    namespace = None
    CATALOG_SYNC_INTERVAL = 180.0  # Sync full catalog every 3 minutes

    print(f"[param_sync] starting CarrotPilot parameter sync loop for device: {device_id}", flush=True)
    print(f"[param_sync] target vehicle receiver: {cloud_url}", flush=True)

    while True:
        now = time.monotonic()
        if config.get('_awaiting_provision'):
            from openpilot.selfdrive.carrot.ha.collector import load_config
            resolved = load_config()
            if not resolved or resolved.get('_awaiting_provision'):
                time.sleep(schedule.delay(None, now))
                continue
            config.update(resolved)
            config.pop('_awaiting_provision', None)
        # Another upload lane may complete provisioning on the shared object.
        current_url, current_token = config['url'].rstrip('/'), config['token']
        if current_url != cloud_url or current_token != token:
            cloud_url, token = current_url, current_token
            headers = {'Authorization': 'Bearer ' + token}
            last_catalog_sync = last_catalog_attempt = float('-inf')

        # Poll for pending parameter changes from Home Assistant
        pending_res = _http_request(
            f"{cloud_url}/api/params/pending?device_id={urllib.parse.quote(device_id)}",
            headers=headers,
            timeout=10.0,
            verbose=False
        )

        if (config.get('transport') == 'direct' and pending_res and pending_res.get('ok')
                and not isinstance(pending_res.get('queue_namespace'), str)):
            pending_res = None  # Never apply direct-server IDs in the legacy namespace.

        if pending_res and pending_res.get("ok"):
            incoming_namespace = pending_res.get('queue_namespace')
            if incoming_namespace != namespace:
                if incoming_namespace is None:
                    store = legacy_store
                else:
                    from openpilot.selfdrive.carrot.ha.direct_connection import queue_store_path
                    store = ProcessedQueueStore(queue_store_path(STATE, incoming_namespace))
                namespace = incoming_namespace
            pending_list = pending_res.get("pending", [])
            if pending_list:
                applied_ids = []
                failed_ids = []
                current_values = {}
                any_new_applied = False

                for item in pending_list:
                    item_id = item.get("id")
                    param_name = item.get("param_name")
                    raw_val = item.get("param_value")
                    if item_id is None or not param_name:
                        continue

                    # Idempotency check: if this queue_id was already processed, do NOT re-apply
                    existing = store.get(item_id)
                    if existing:
                        if existing["status"] == "applied":
                            applied_ids.append(item_id)
                            val = existing["actual_val"]
                            try:
                                val = float(val) if "." in val else int(val)
                            except (ValueError, TypeError):
                                pass
                            current_values[param_name] = val
                            print(f"[param_sync] queue item {item_id} ({param_name}) already applied ({existing['actual_val']}); skipping local write and resending ACK", flush=True)
                        elif existing["status"] == "failed":
                            failed_ids.append(item_id)
                        continue

                    parsed_val = raw_val
                    if isinstance(raw_val, str):
                        if raw_val.lower() == "true":
                            parsed_val = 1
                        elif raw_val.lower() == "false":
                            parsed_val = 0
                        else:
                            try:
                                if "." in raw_val:
                                    parsed_val = float(raw_val)
                                else:
                                    parsed_val = int(raw_val)
                            except ValueError:
                                parsed_val = raw_val

                    success = apply_local_param(param_name, parsed_val)
                    if success and "value" in success:
                        actual_val = success["value"]
                        store.record(item_id, device_id, param_name, parsed_val, actual_val, "applied")
                        applied_ids.append(item_id)
                        current_values[param_name] = actual_val
                        any_new_applied = True
                        print(f"[param_sync] applied param {param_name} = {parsed_val} (verified: {actual_val})", flush=True)
                    else:
                        store.record(item_id, device_id, param_name, parsed_val, "", "failed")
                        failed_ids.append(item_id)
                        print(f"[param_sync] rejected or failed param {param_name} = {parsed_val}", flush=True)

                if applied_ids or failed_ids:
                    # If new parameter was applied, upload fresh snapshot immediately
                    if any_new_applied:
                        last_catalog_attempt = now
                        last_catalog_sync = float("-inf")
                        try:
                            fresh_snapshot = fetch_local_settings_snapshot()
                            if fresh_snapshot and fresh_snapshot.get("settings") and fresh_snapshot.get("values"):
                                fresh_result = _http_request(
                                    f"{cloud_url}/api/settings/sync",
                                    data={
                                        "device_id": device_id,
                                        "catalog": fresh_snapshot["settings"],
                                        "values": fresh_snapshot["values"],
                                    },
                                    headers=headers,
                                    timeout=15.0,
                                    verbose=False
                                )
                                if fresh_result and fresh_result.get("ok"):
                                    last_catalog_sync = now
                                else:
                                    last_catalog_sync = float("-inf")
                        except Exception as e:
                            print(f"[param_sync] immediate snapshot sync error: {e}", flush=True)

                    ack_payload = {
                        "device_id": device_id,
                        "applied_ids": applied_ids,
                        "failed_ids": failed_ids,
                        "current_values": current_values
                    }
                    if namespace is not None:
                        ack_payload['queue_namespace'] = namespace
                    ack_res = _http_request(
                        f"{cloud_url}/api/params/ack",
                        data=ack_payload,
                        headers=headers,
                        timeout=10.0
                    )
                    if ack_res and ack_res.get("ok"):
                        store.mark_acked(applied_ids + failed_ids)
                        print(f"[param_sync] acknowledged {len(applied_ids)} applied params to cloud successfully", flush=True)
                    else:
                        pending_res = None  # Back off failed ACK transport too.
                        print(f"[param_sync] WARNING: failed to acknowledge {len(applied_ids)} params to cloud (will retry ACK on next poll)", flush=True)

        # Periodic catalog work follows command handling, never delays queued edits.
        if now - last_catalog_sync >= CATALOG_SYNC_INTERVAL and now - last_catalog_attempt >= 15:
            last_catalog_attempt = now
            snapshot = fetch_local_settings_snapshot()
            if snapshot and snapshot.get("settings") and snapshot.get("values"):
                sync_payload = {
                    "device_id": device_id,
                    "catalog": snapshot["settings"],
                    "values": snapshot["values"],
                }
                print(f"[param_sync] uploading {len(snapshot['values'])} parameters to vehicle receiver...", flush=True)
                res = _http_request(
                    f"{cloud_url}/api/settings/sync",
                    data=sync_payload,
                    headers=headers,
                    timeout=15.0
                )
                if res and res.get("ok"):
                    last_catalog_sync = now
                    print(f"[param_sync] settings snapshot synced to cloud successfully! ({len(snapshot['values'])} params)", flush=True)
                else:
                    print(f"[param_sync] settings sync response: {res}", flush=True)
            else:
                print("[param_sync] no settings snapshot available to upload", flush=True)

        delay = schedule.delay(pending_res, time.monotonic())
        time.sleep(max(0, now + delay - time.monotonic()))


def start_param_sync_thread(config: dict) -> threading.Thread:
    thread = threading.Thread(target=run_param_sync, args=(config,), daemon=True, name="CarrotParamSync")
    thread.start()
    return thread


if __name__ == "__main__":
    conn_file = STATE / "connection.json"
    if not conn_file.exists():
        conn_file = Path("/data/id4-collector/connection.json")
    if conn_file.exists():
        conf = json.loads(conn_file.read_text())
        run_param_sync(conf)
    else:
        print(f"connection.json not found at {conn_file}")
