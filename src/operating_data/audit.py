"""Cold inventory and independent, redacted before/after controls.

Never open an original database read/write. Fail when an uncheckpointed
journal makes an immutable read incomplete. Per-row controls use physical
primary keys, not names, timestamps or amounts. No pickle deserialization.
"""
from __future__ import annotations

import collections
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import struct


class ReviewRequired(ValueError):
    """Do not infer success or restart the original operation."""


def digest(value):
    return hashlib.sha256(value).hexdigest()


def file_digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def stable_bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'),
                      allow_nan=False).encode("utf-8")


def token(*values):
    return digest(stable_bytes(values))


def checked_file(path):
    path = Path(path)
    if (not path.is_file() or path.is_symlink() or path.is_junction()
            or path.stat().st_nlink != 1 or path.resolve() != path.absolute()):
        raise ReviewRequired("缺少必要文件或路径身份异常，停止处理：" + path.name)
    return path


def cold(path):
    path = checked_file(path)
    for suffix in ("-wal", "-journal"):
        journal = Path(str(path) + suffix)
        if journal.exists() and journal.stat().st_size:
            raise ReviewRequired("存在待核数据库日志，请先正常关闭写入者：" + path.name)
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    db.execute("PRAGMA trusted_schema=OFF")
    db.execute("PRAGMA query_only=ON")
    return db


def _hash_row(row):
    result = hashlib.sha256()
    for x in row:
        if isinstance(x, bytes):
            result.update(b'b')
            data = x
        elif isinstance(x, float):
            result.update(b'f')
            data = struct.pack(">d", x)
        else:
            result.update(b'j')
            data = stable_bytes(x)
        result.update(struct.pack(">Q", len(data)))
        result.update(data)
    return result.hexdigest()


# Material ledgers are small. Large snapshot and projection tables receive
# whole-table controls; their enclosing database also receives a byte hash.
LEDGERS = frozenset("""
normal_orders normal_revisions normal_work_revisions normal_events jobs
lifecycle_versions lifecycle_events lifecycle_routes warehouse_execution_heads
warehouse_execution_revisions jst_locks jst_reservations jst_generations
jst_headers jst_active jst_baselines jst_events jst_steps jst_tasks jst_batches
jst_batch_members jst_batch_stock jst_auto_orders jst_auto_order_history
jst_fulfillment_sources jst_fulfillment_checks jst_allocation_rounds scheduled_runs
scheduled_values manual_runs manual_values scheduled_arrangements scheduled_events catalog_sync_applies
ax_jobs ax_workflows ax_schedules source_files originals stores store_profiles
presets special_settings special_plans new_products purchase_versions
product_strategy_submissions_v2 store_snapshots snapshots runs current_days
binding intake_event dataset business_receipts odc_receipts
""".split())

GROUPS = frozenset("state status stage day warehouse trigger purpose locked action platform_status".split())


def controls(path, *, details=True, full=False, integrity=True, progress=lambda _: None):
    """Call on a closed copy. No raw business values in the returned row ledger."""
    result = {"tables": {}, "ledger": {}, "groups": {}}
    with closing(cold(path)) as db:
        db.execute("BEGIN")
        if integrity and db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ReviewRequired("数据库完整性校验失败：" + Path(path).name)
        result["version"] = db.execute("PRAGMA user_version").fetchone()[0]
        schema = db.execute("SELECT name, sql FROM sqlite_schema WHERE type='table' ORDER BY name").fetchall()
        result["schema"] = token(schema)
        for name, sql in schema:
            if "VIRTUAL TABLE" in (sql or "").upper():
                raise ReviewRequired("无法对虚拟表进行冷备核验：" + name)
            quoted = '"' + name.replace('"', '""') + '"'
            columns = list(db.execute(f"PRAGMA table_info({quoted})"))
            keys = [x[0] for x in sorted(columns, key=lambda y:y[5]) if x[5]]
            fields = [x[1] for x in columns]
            progress(name)
            n = db.execute(f"SELECT count(*) FROM {quoted}").fetchone()[0]
            info = result["tables"][name] = {"count": n}
            if not (full or details and name in LEDGERS):
                continue
            index = {k: i for i, k in enumerate(fields) if k in GROUPS}
            order = ','.join(str(i+1) for i in keys) or "rowid"
            checksum = hashlib.sha256()
            groups = collections.Counter()
            members = {}
            query = f"SELECT * FROM {quoted} ORDER BY {order}"
            seen = 0
            for seen, row in enumerate(db.execute(query), 1):
                h = _hash_row(row)
                checksum.update(bytes.fromhex(h))
                if name in LEDGERS:
                    pk = _hash_row([row[x] for x in keys] if keys else [seen])
                    if pk in members:
                        raise ReviewRequired("业务行标识冲突：" + name)
                    members[pk] = h
                    if index:
                        groups[tuple(str(row[i]) for i in index.values())] += 1
            if seen != n:
                raise ReviewRequired("核验期间行数变化：" + name)
            info["sha256"] = checksum.hexdigest()
            if name in LEDGERS:
                result["ledger"][name] = members
            if groups:
                result["groups"][name] = [{**dict(zip(index, v)), "n": count} for v,count in sorted(groups.items())]
    return result


def changes(before, after):
    """Return every added, removed and changed business identity and table."""
    for name in sorted(before["tables"].keys() | after["tables"].keys()):
        a, b = before["tables"].get(name), after["tables"].get(name)
        x, y = before["ledger"].get(name, {}), after["ledger"].get(name, {})
        if a != b:
            yield {"table": name, "id": "*", "before": a, "after": b}
        for key in sorted(x.keys() | y.keys()):
            if x.get(key) != y.get(key):
                yield {"table": name, "id": key, "before": x.get(key), "after": y.get(key)}
