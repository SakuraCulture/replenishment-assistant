"""Local, read-only candidate discovery for an explicit daily work scope."""

from collections import defaultdict, Counter
import sqlite3
from pathlib import Path

from runtime_support import checkpoint
from .audit import ReviewRequired, token
from .compatibility import read as compatibility
from .eligibility import local_authority, observation, check_receipt
from .receipts import ax_event
from .store import Center, CODEC, PARSER

AVAILABLE = '可直接使用'
MISSING = '需补取'
REVIEW = '待核'
FROZEN = '已冻结'
LABELS = (AVAILABLE, MISSING, REVIEW, FROZEN)


def rank(items):
    """Agreement never supplies a missing timestamp. Equal times require equal facts."""
    if not items:
        return None, '暂无资料'
    if any(not r.get('observed') for r in items):
        return None, '缺可靠观测时间，请查看原采集记录'
    latest = max(x['observed'] for x in items)
    top = [x for x in items if x['observed'] == latest]
    if len({r['content'] for r in top}) > 1:
        return None, '同一观测时点存在不同内容，先核对原任务'
    # A deterministic original among equivalent receipts, never by insertion order.
    return min(top, key=lambda x: (x['command'], x['task'])), ''


def _policy(db, account, use):
    paused, generation = compatibility(db, db.execute('SELECT owner FROM odc_meta').fetchone()[0])
    flags = defaultdict(set)
    for scope, feature in db.execute("""SELECT scope,feature FROM policy
            WHERE platform='ax' AND account=? AND purpose='replenishment' AND enabled=1""",
                                     (account,)):
        if not paused:
            flags[scope].add(feature)
    changed = dict(db.execute("""SELECT scope,max(id) FROM policy_log
            WHERE platform='ax' AND account=? AND purpose='replenishment' AND feature IN (?, 'shadow')
            GROUP BY scope""", (account, use)))
    return flags, changed, generation, paused


def _one(center, db, authority, job, item, day, code, use, policy):
    flags, changes, generation, paused = policy
    check_receipt(job, item, day, code)
    mapping = authority.check(job, code)
    if paused:
        raise ReviewRequired('兼容办理中，请按原入口核实原件')
    modes = flags[code]
    if use not in modes and 'shadow' not in modes:
        raise ReviewRequired('本入口尚无读取许可，请核对经营资料范围')
    event = ax_event(job, item['index'])
    from .eligibility import no_conflict
    no_conflict(db, event.id)
    actual, data = center.resolve_on(db, event.dataset_id(CODEC, PARSER), event.access, use)
    if actual.fingerprint != event.fingerprint:
        raise ReviewRequired('采集范围或文件摘要有变化，请核对原回执')
    at, basis = observation(day, item['result'])
    ref = center._ref(actual, data)
    mode = 'active' if use in modes else 'shadow'
    row = dict(scope=code, account=authority.account[:10], task=event.task, command=event.operation,
                index=item['index'], day=day, time=at or '未知', observed=at, clock=basis,
                rows=event.expected_rows, columns=event.expected_cols, month=event.month,
                issued=data['verified_at'], proof=ref, mode=mode, content=data['business_sha'],
                stamp=token(day, use, ref, mode, mapping, changes.get(code), generation,
                            job['record']['sequence'], at))
    return row, actual, data


def _inspect(root, day, use, codes, progress, cancel):
    from store_originals import _records
    root = Path(root)
    center = Center.optional(root)
    if center is None:
        raise ReviewRequired('尚未启用经营资料复用。可按原流程导入，或先选择资料范围。')
    authority = local_authority(root)
    wanted = set(codes) if codes is not None else set(authority.targets)
    seen = defaultdict(list)
    problems = defaultdict(list)
    pending = defaultdict(list)
    stale = defaultdict(list)
    candidates = []
    with center.reader() as db:
        policy = _policy(db, authority.account, use)
        for job in _records(root / 'aoxiang', day):
            checkpoint(cancel)
            rec = job.get('record') or {}
            if job['state'] in ('CANCELLED', 'ENDED'):
                continue
            excluded = set(job['context'].get('local_ended_codes', ()))
            items = rec.get('items', ())
            command = job['command']
            original = command['scope']['warehouse_codes']
            if not (wanted & set(original)):
                continue
            for i, code in enumerate(original):
                if code not in wanted or code in excluded:
                    continue
                item = items[i] if i < len(items) else {}
                state = item.get('state', job['state'])
                if state in ('CANCELLED', 'ENDED'):
                    continue
                context = dict(command=job['id'], task=item.get('task_id') or '', state=state)
                if token(command.get('account_binding')) != authority.account:
                    stale[code].append(dict(context, reason='原企业或账号不同，不能跨账号复用'))
                    continue
                if item.get('state') != 'SUCCEEDED':
                    pending[code].append(dict(context, reason='原任务尚未核清，请先查原任务，勿重复取数'))
                    continue
                try:
                    checkpoint(cancel)
                    if len(items) != len(original) or item.get('index') != i:
                        raise ReviewRequired('采集回执范围不完整或次序异常')
                    record = _one(center, db, authority, job, item, day, code, use, policy)
                    candidates.append((code, context, record))
                except (OSError, KeyError, ValueError, TypeError, IndexError, sqlite3.Error) as exc:
                    problems[code].append(dict(context, reason=str(exc)[:175]))
    # Partition location and suspect-content verification may acquire the
    # index again. A waiting publisher must be able to commit before either.
    checked = set()
    for code, context, (row, event, data) in candidates:
        checkpoint(cancel)
        try:
            center.recheck_failed(row['proof'], event, data, use, cancel)
            month = row['month']
            if month not in checked:
                with center.month_reader(center.locate(month)):
                    checked.add(month)
            seen[code].append(row)
        except (OSError, KeyError, ValueError, TypeError, IndexError, sqlite3.Error) as exc:
            problems[code].append(dict(context, reason=str(exc)[:175]))
    for code in wanted:
        if code not in authority.targets:
            problems[code].append(dict(reason='请先核对本机门店映射', command='', task=''))
        elif policy[-1] or use not in policy[0][code] and 'shadow' not in policy[0][code]:
            problems[code].append(dict(reason='本入口未启用，请先核对资料范围', command='', task=''))
        elif not seen[code]:
            problems[code].extend(stale[code])
    return authority, seen, problems, pending


def snapshot(root, day, use='daily', codes=None, progress=lambda _: None, cancel=None, *, frozen=None):
    """One index snapshot, only recheck known read failures with no implicit backfill on a list refresh."""
    authority, seen, problems, pending = _inspect(root, day, use, codes, progress, cancel)
    rows = []
    for code in dict.fromkeys(codes if codes is not None else authority.targets):
        options = seen[code]
        fixed = (frozen or {}).get(code)
        original = pending[code] + problems[code]
        selected, reason = rank(options)
        if original:
            state, reason, selected = REVIEW, original[0]['reason'], None
        elif selected and selected['mode'] == 'shadow':
            state, reason, selected = REVIEW, '仅双路核对。请从选择经营版本按原件办理', None
        elif selected:
            state, reason = AVAILABLE, '使用可用资料'
        elif not options:
            state, reason = MISSING, '仅补取缺失资料'
        else:
            state = REVIEW
        if fixed:
            adopted = next((v for v in options if v['proof']==fixed.get('proof')), None)
            if adopted:
                fixed = dict(fixed, observed=adopted['observed'], command=adopted['command'])
            state = FROZEN
            if selected and selected['proof'] == fixed.get('proof'):
                reason = '沿用已冻结依据'
            elif selected and fixed.get('observed') and selected['observed'] > fixed['observed']:
                reason = '有更新版本。确认更新后才重算'
            elif selected:
                reason = '已冻结。查看版本变化后再决定是否更新'
            else:
                reason = '保留原作业 · ' + reason
        ref = original[0] if original else (selected or (options[0] if options else {}))
        rows.append(dict(scope=code, name=authority.targets.get(code, {}).get('displayName', '') or authority.targets.get(code, {}).get('buyerWarehouseName', ''),
                         state=state, reason=reason, version=selected, sources=options, frozen=fixed,
                         command=ref.get('command', ''), task=ref.get('task', ''), issues=original,
                         pending=bool(pending[code]), generation=token(code, selected, original, options, fixed)))
    return rows


def summary(rows):
    counts = Counter(r['state'] for r in rows)
    return '  ·  '.join([f'已选 {len(rows)} 家'] + [f'{k} {counts[k]}' for k in LABELS])


def offers(root, day, use, progress, cancel, codes=None):
    rows = snapshot(root, day, use, codes, progress, cancel)
    options = [s for r in rows for s in r['sources']]
    return options, sum(len(r['issues']) for r in rows)


def check_selection(root, day, use, chosen, progress, cancel, *, automatic=False):
    codes = [v['scope'] for v in chosen]
    if not codes or len(codes) != len(set(codes)) or len({v['command'] for v in chosen}) != 1:
        raise ReviewRequired('一次请选择同一原采集号内每店一个版本。请按采集号分别办理')
    rows = snapshot(root, day, use, codes, progress, cancel)
    for row, choice in zip(rows, chosen, strict=True):
        if (choice not in row['sources'] or automatic and row['version'] != choice):
            raise ReviewRequired(row['scope'] + ' 的来源、映射、时点或用途已变化，请刷新核对')
