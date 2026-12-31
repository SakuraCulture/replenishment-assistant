"""Local store continuity. Never creates platform identities or an entitlement to collect."""
from hashlib import sha256
from pathlib import Path
import unicodedata

from store_links import LINKS, OWNER
from work_repository import Conflict, dumps, today


def _name(value):
    return unicodedata.normalize('NFKC', str(value or '')).strip()


def _blocked(profile, platform):
    if platform.get('disabled') or profile.get('enabled') is False:
        return '门店已禁用，请核实原店状态'
    state = profile.get('status')
    if state and state not in ('筹备中', '营业中'):
        return f'经营状态为{state}，请先核实门店是否可经营'
    return ''


def classify(db, tables, doc, state, profiles, configs, plans, linked, *, corrupt=False):
    """Two separate questions: is this the same store, and may we maintain it?

    Require an attributable workspace, an exact code with a reliable name and
    independent operating evidence. Never count our own generated stub twice.
    """
    if not (doc or state.get('merchant') or corrupt or state['blocked']):
        # Local workspaces which never connected still use their existing local workflow.
        platform = state.get('evidence', {})
        return {c:dict(reason=r) for c,p in profiles.items()
                if (r := _blocked(p, platform.get(c, {})))}
    merchant = state.get('merchant')
    owner = db.execute(f'SELECT merchant FROM {OWNER} WHERE id=1').fetchone() if OWNER in tables else None
    tenant = bool(merchant and owner and owner[0] == merchant)
    current = {item['code'] for item in (doc or {}).get('items', ())}
    removed = set((doc or {}).get('explicit_removals', ()))
    prior = dict(db.execute(f'SELECT code,name FROM {LINKS}')) if LINKS in tables else {}
    platform = state.get('evidence', {})
    choices = profiles.keys() | configs.keys() | plans.keys() | linked.keys() | current
    orphan = set()
    if 'store_profile_versions' in tables:
        orphan = {c for c, in db.execute('SELECT DISTINCT code FROM store_profile_versions')
                  if c not in profiles}
    active = set()
    if choices - current and 'product_holding_policies' in tables:
        day = today()
        active = {code for code, in db.execute(
            """SELECT DISTINCT store FROM product_holding_policies
               WHERE enabled=1 AND starts<=? AND (ends IS NULL OR ends>=?)""", (day,day))}
    result = {}
    for code in choices:
        p, cfg = profiles.get(code, {}), configs.get(code) or {}
        evidence = platform.get(code, {})
        reason = state['blocked'] or state['errors'].get(code, '')
        if corrupt:
            reason = '门店目录不可读，请先核对原目录'
        if not reason and (not isinstance(code,str) or not code or code != code.strip() or
                           (p and (p.get('code') != code or p.get('merchant') not in (None, '', merchant)))):
            reason = '原档案编码或企业不符，请核对原店身份'
        if code in orphan:
            reason = '原档案有历史版本但当前记录缺失，请核对原始档案'
        reason = reason or _blocked(p, evidence)
        if code in removed:
            reason = '已由完整目录确认移出，请核对原企业门店并从合法目录恢复'
        meta = result[code] = dict(reason=reason, local=False)
        if code in current or reason:
            continue
        if not tenant:
            meta['reason'] = '尚未核实历史资料所属企业，请核对原企业后继续关联'
            continue
        refs = linked.get(code, {})
        sources = []
        labels = []
        def add(kind, name):
            if isinstance(name,str) and _name(name) not in ('', _name(code)):
                labels.append(str(name).strip())
                sources.append(kind)
        add('原目录', prior.get(code))
        add('已核验映射', evidence.get('name'))
        add('补货配置', cfg.get('name'))
        for _, name in plans.get(code, ()):
            add('补货计划', name)
        if p.get('action') not in ('history_link', 'initialize', 'directory_fill'):
            add('本机档案', p.get('name'))
        # A manual display alias must not override a verified identity. Conflicting
        # historical names without an unchanged platform id need explicit review.
        proof = state.get('proofs', {}).get(code, {})
        authority = prior.get(code) or evidence.get('name')
        if len(set(map(_name,labels))) > 1 and not (
                authority and proof and code in state.get('consistent_ids', ()) and
                _name(authority) == _name(evidence.get('name'))):
            meta['reason'] = '同编码历史名称不一致，请核对是否同一门店'
            continue
        if code in active:
            sources.append('有效策略')
        sources.extend(key for key in ('历史订单','政策仓单','分仓配送','平台店铺') if refs.get(key))
        sources = tuple(dict.fromkeys(sources))
        if not labels or len(sources) < 2 or not (
                set(sources) - {'原目录', '已核验映射', '本机档案'}):
            meta['reason'] = '原店独立经营依据不足，请核对本机档案及原企业目录'
            continue
        meta.update(local=True, name=labels[0], sources=sources,
                    basis=sha256(dumps([merchant,code,proof,labels[0]]).encode()).hexdigest())
    return result


def strategy_issue(shop):
    if not isinstance(shop,dict):
        return ''
    return (shop.get('identity_error') or shop.get('strategy_block') or
            ('门店不在当前目录，请核对原店' if shop.get('outside') and not shop.get('local_verified') else ''))


def write_scope(path, cancel):
    # Same lock order as directory adoption / profile projection. Prevent a full
    # replacement between the last per-store check and SQLite commit.
    from catalog_write_lock import lock_file
    return lock_file(Path(path).parent/'aoxiang/.store-directory.write-lock',cancel,timeout=12)


def require_strategy(db, codes, expected=None):
    """Recheck at the DB write boundary. Platform writes use their own strict checks."""
    from store_profiles import Repository
    from store_profile_query import roster
    path = db.execute('PRAGMA database_list').fetchone()[2]
    codes = set(codes)
    if not path or not codes:
        return
    snap = Repository(Path(path))._snapshot(db)
    state = snap['association']
    if state['blocked']:
        raise Conflict(state['blocked'])
    known = roster(snap)
    for c in codes:
        reason = state['errors'].get(c) or strategy_issue(known.get(c))
        if not reason and c not in known and (snap['directory'] or state['merchant'] or snap['directory_error'].startswith('门店目录待核')):
            reason = '门店身份未核实，请核对原店'
        if reason:
            raise Conflict(c+' · '+reason)
        prior = expected.get(c) if isinstance(expected,dict) else None
        if isinstance(prior,dict) and 'enterprise' in prior:
            for key in ('enterprise','outside','local_basis','strategy_block'):
                if prior.get(key) != known.get(c,{}).get(key):
                    raise Conflict(c+' · 门店身份或经营依据已变化，请重新核对')
