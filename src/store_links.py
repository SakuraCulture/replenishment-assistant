"""Store identity comes from this workspace and the adopted directory, never a display name.

This is a read model. No parameter, admission, policy or order is duplicated here.
Missing business fields are not identity errors. Unattributed local legacy stores
stay in this workspace. Only reliable platform identifiers can narrow that scope.
"""
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path
import json

from work_repository import Conflict, loads, read_connection

LINKS = 'directory_store_links_v1'
SYNC = 'directory_reconciliations_v1'
OWNER = 'directory_owner_v1'


def _present(db, table):
    return db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (table,)).fetchone()


def _code(value):
    return str(value).strip() if isinstance(value, (str, int)) and not isinstance(value, bool) else ''


def binding(folder, *, evidence=None):
    """Use the saved enterprise, not an operator, account or stale browser session."""
    file = Path(folder) / 'aoxiang/component-state/config/portable.config.json'
    if not file.exists():
        return '', {}, {}
    try:
        config = json.loads(file.read_text('utf-8-sig'))
        bound = config.get('tenantBinding') or {}
        tenant = _code(bound.get('merchantCode'))
        if bound.get('merchantCode') not in ('', None) and (not tenant or str(bound['merchantCode'])!=tenant):
            raise Conflict('翱象企业编码格式待核，不能自动关联')
        if not tenant:
            return '', {}, {}
        targets = {}
        errors = {}
        for target in config.get('targets', ()):
            code = _code(target.get('buyerWarehouseCode'))
            if not code:
                continue
            if evidence is not None:
                item = evidence.setdefault(code, {})
                if target.get('enabled', True) is not True:
                    item['disabled'] = True
                if target.get('mappingVerifiedAt') and code == str(target['buyerWarehouseCode']):
                    item['name'] = _code(target.get('displayName'))
            if not target.get('enabled', True):
                continue
            identity = {k: _code(target[k]) for k in ('buyerWarehouseId', 'warehouseId', 'storeId', 'storeCode')
                        if _code(target.get(k))}
            if code in targets or str(target.get('buyerWarehouseCode')) != code:
                errors[code] = '平台同编码存在多份身份，请核对门店绑定'
            targets[code] = identity
        return tenant, targets, errors
    except (ValueError, OSError, TypeError, AttributeError) as exc:
        raise Conflict('翱象企业资料不可读，请核对原资料目录') from exc


def scope(db, folder, directory=None, *, evidence=None):
    bound, targets, errors = binding(folder, evidence=evidence)
    row = db.execute(f'SELECT merchant FROM {OWNER} WHERE id=1').fetchone() if _present(db, OWNER) else None
    original = row[0] if row else ''
    if not original:
        # Compact audit headers also protect pre-upgrade workspaces while the
        # first resumable link task is pending. No history payloads on this path.
        from store_reconcile import _legacy_check
        original = _legacy_check(db, '', headers_only=True)
    recorded = (directory or {}).get('enterprise', '')
    if len({v for v in (bound, original, recorded) if v}) > 1:
        raise Conflict('企业身份冲突，当前绑定与本资料库或门店目录不一致，请切回原企业后核对')
    if recorded and not (original or bound):
        raise Conflict('尚未核实本资料库所属企业，不能采用外部企业目录')
    prior = {}
    if _present(db, LINKS):
        for code, proof in db.execute(f'SELECT code,proof FROM {LINKS}'):
            before = loads(proof)
            current = targets.get(code, {})
            if evidence is not None and current.keys() & before.keys():
                evidence.setdefault(code,{})['matched'] = True
            if any(current[k] != before[k] for k in current.keys() & before.keys()):
                errors[code] = '原平台门店身份与现有编码不符，请核对原绑定'
            prior[code] = before
    return original or bound, {code: prior.get(code, {}) | value for code, value in targets.items()}, errors


def precheck(folder, directory):
    path = Path(folder) / 'workbench.sqlite3'
    if path.is_file():
        with closing(read_connection(path)) as db:
            merchant = scope(db, folder, directory)[0]
            if not _present(db, OWNER) or not db.execute(
                    f"SELECT 1 FROM {OWNER} WHERE id=1 AND merchant<>''").fetchone():
                from store_reconcile import _legacy_check
                merchant = _legacy_check(db, merchant)
            return merchant
    merchant = binding(folder)[0]
    if directory.get('enterprise') and directory['enterprise'] != merchant:
        raise Conflict('目录企业与本机已核实企业不一致，未采用')
    return merchant


def require(db, codes, *, directory=False):
    """Only block verified contradictions on a new write. Original lookups stay available."""
    path = db.execute('PRAGMA database_list').fetchone()[2]
    if not path:
        return
    root = Path(path).parent
    from aoxiang_directory import load_for_settings
    doc = load_for_settings(root) if directory else None
    _, _, errors = scope(db, root, doc)
    known = {r['code'] for r in doc['items']} if doc else set()
    for code in set(codes):
        if code in errors:
            raise Conflict(code + ' · ' + errors[code])
        if doc and code not in known:
            raise Conflict(code + ' · 已移出当前门店目录，请重新核对')


def overview(db, tables):
    """Use covering keys and headers. Don't decode order bodies, receipts or job snapshots."""
    counts = defaultdict(Counter)
    sources = [('product_holding_policies', 'store', '商品经营策略'),
               ('normal_orders', 'store', '历史订单'),
               ('store_admission', 'store', '商品准入'),
               ('jst_auto_profiles', 'store', '分仓配送'),
               ('daily_policy_orders', 'store', '政策仓单')]
    for table, column, label in sources:
        if table in tables:
            for code, count in db.execute(f'SELECT {column},count(*) FROM {table} GROUP BY {column}'):
                if isinstance(code, str) and code.strip():
                    counts[code][label] = count
    # Retired and replaced policy identities normally keep their indexed head.
    # Only unpack orphan version rows in a legacy database.
    if 'product_holding_versions' in tables:
        where = (' WHERE id IN (SELECT id FROM product_holding_versions EXCEPT SELECT id FROM product_holding_policies)'
                 if 'product_holding_policies' in tables else '')
        for raw, in db.execute('SELECT payload FROM product_holding_versions v' + where):
            code = loads(raw).get('store')
            if code:
                counts[code]['旧策略历史'] += 1
    if 'lifecycle_mappings' in tables:
        import payment_shop_names as names
        for key, raw in db.execute("""SELECT name,payload FROM lifecycle_mappings
                WHERE stage='payment' AND name GLOB ?""", (names.ITEM+'*',)):
            try:
                row = loads(raw)
                code, warehouse = row['store'], row['warehouse']
                if code and warehouse in names.WAREHOUSES and key == names.key(code, warehouse):
                    counts[code]['平台店铺'] += 1
            except (TypeError, ValueError, KeyError):
                continue  # No trustworthy store key. Existing mapping checks still apply.
    return dict(counts)


def readiness(db, folder, directory):
    evidence = {}
    try:
        merchant, proofs, errors = scope(db, folder, directory, evidence=evidence)
    except Conflict as exc:
        return dict(merchant='', errors={}, blocked=str(exc), result={})
    result = {}
    if directory and _present(db, SYNC):
        from store_reconcile import _identity
        row = db.execute(f'SELECT summary FROM {SYNC} WHERE id=?',
                         (_identity(directory, merchant, proofs, errors),)).fetchone()
        if row:
            result = loads(row[0])
            errors = {**result.get('reasons',{}), **errors}
    status=''
    if directory and not result.get('done'):
        failure=Path(folder)/'aoxiang/store-link-last-failure.json'
        if failure.is_file():
            try:
                value=json.loads(failure.read_text('utf8'))
                if value.get('adoption')==directory.get('adoption') and value.get('version')==directory.get('version'):
                    status=value.get('reason','')
            except (ValueError,OSError,AttributeError):
                status='上次建档状态待核'
    return dict(merchant=merchant, errors=errors, blocked='', result=result, status=status,
                evidence=evidence, proofs=proofs, consistent_ids=[c for c,x in evidence.items() if x.get('matched')])


def describe(state):
    if state.get('blocked'):
        return state['blocked']
    summary = state.get('result', {})
    if state.get('status') and not summary.get('done'):
        return '目录已保存 · 档案关联未完成，请从维护工具继续核对 · '+state['status']
    if not summary:
        return '尚无关联回执，可在维护工具中继续自动建档'
    if not summary.get('done'):
        return f"目录已保存 · 建档进度 {summary['checked']}/{summary['size']} · 可继续原目录"
    return (f"关联核对完成 · 原档案 {summary['existing']} · 补建 {summary['created']} · "
            f"补齐地区 {summary['filled']} · 身份待核 {summary['pending']}")
