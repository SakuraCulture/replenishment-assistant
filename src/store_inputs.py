"""Check new originals in isolation. Never reconstruct untouched stores from a file picker."""
from collections import defaultdict
from pathlib import Path
import batch_service
import engine
from file_intake import checked_files
from runtime_support import checkpoint
from scheduled_snapshots import Rows, AdoptedRows


def owners(report):
    return set(report.get('verified_stores') or report.get('rows_by_store') or ())


def store_days(loaded, code):
    return sorted({day for f in (loaded or {}).get('intake', {}).get('files', ())
                   for day in f.get('verified_stores', {}).get(code, {}).get('days', ())})


def _combine_rows(previous, incoming, changed, key, cancel):
    if isinstance(previous, Rows):
        parts = {s: block for s, block in previous.parts.items() if s not in changed}
        by_store = defaultdict(list)
        for row in incoming:
            by_store[key(row)].append(row)
        parts.update({s: (AdoptedRows(values), len(values)) for s, values in by_store.items()})
        return Rows(previous.path, parts)
    keep = []
    for i, row in enumerate(previous):
        if not i % 2048:
            checkpoint(cancel)
        if key(row) not in changed:
            keep.append(row)
    keep.extend(incoming)
    return keep


def _reports(old, fresh, retained):
    # One workbook can serve several stores. Its hash and provenance still belong
    # to the unchanged stores. Never attach a changed hash to the old rows.
    files = []
    replacing_paths = {f['path'] for f in fresh['files']}
    for f in old['files']:
        if f.get('error') and f['path'] in replacing_paths:
            continue
        known = owners(f)
        keep = known & retained
        if known and not keep:
            continue
        if not known and not retained:
            continue
        if known != keep:
            f = dict(f)
            for field in ('verified_stores', 'rows_by_store'):
                if field in f:
                    f[field] = {s: v for s, v in f[field].items() if s in keep}
            f.update(stores=len(keep), rows=sum(v['rows'] for v in f['verified_stores'].values())
                     if f.get('verified_stores') else sum(f['rows_by_store'].values()))
        files.append(f)
    by_path = {f['path']: f for f in files}
    for f in fresh['files']:
        path = f['path']
        if path in by_path:
            original = by_path[path]
            if old['hashes'].get(path) != fresh['hashes'][path]:
                raise ValueError('同一路径仍供其他门店使用，请将新版另存为独立文件后再采用：'+Path(path).name)
            proof = {**original.get('verified_stores', {}), **f['verified_stores']}
            f = {**f, 'verified_stores': proof, 'stores': len(proof),
                 'rows': sum(v['rows'] for v in proof.values())}
        by_path[path] = f
    return list(by_path.values())


def merge(old, new, cancel=None):
    """Copy only containers. Keep source rows, scheduled references and product snapshots pinned."""
    if not old:
        return new
    prior, fresh = old['intake'], new['intake']
    if (old.get('catalogs') != new.get('catalogs') or prior.get('products') != fresh.get('products')
            or set(old.get('warehouse_rows', {})) != set(new.get('warehouse_rows', {}))):
        raise ValueError('本次使用的仓资料与原作业不同，请先核对共享资料版本')
    changed = set(new['stores'])
    retained = set(old['stores']) - changed
    stores = {**old['stores'], **new['stores']}
    config = dict(old['config'])
    profiles = dict(config.get('category_profiles', {}))
    for key, value in new['config'].get('category_profiles', {}).items():
        if key in profiles and profiles[key] != value:
            raise ValueError('商品分类参数与原快照冲突，请先核对共享资料：'+str(key))
        profiles[key] = value
    config['category_profiles'] = profiles
    field = config['sales_fields']['store_code']
    def identity(row):
        code, error = engine.adapter.identifier(row['values'].get(field))
        if error or not code:
            raise ValueError('原快照含门店身份待核的明细，已保留原作业')
        return code

    def combine(a, b, key):
        return _combine_rows(a, b, changed, key, cancel)

    files = _reports(prior, fresh, retained)
    keep_paths = {r['path'] for r in files} | {prior.get('products')}
    hashes = {p: v for p, v in prior['hashes'].items() if p in keep_paths}
    hashes.update(fresh['hashes'])
    selected = combine(prior['selected'], fresh['selected'], identity)
    conflicts = combine(prior['conflicts'], fresh['conflicts'], lambda c: c['store'])
    counts = {s: v for s, v in old.get('row_counts', {}).items() if s in retained}
    if 'row_counts' in old:
        for code in changed:
            counts[code] = [0, 0]
        for d, _ in new['normalized']:
            c = counts[d['B']]
            c[0] += 1
            c[1] += int(d['_source'] == '地采商品')
    def store(pair):
        return pair[0]['B']
    normalized = combine(old['normalized'], new['normalized'], store)
    # An identical duplicate is a second row from the same verified store, never added inventory.
    if all(f.get('verified_stores') for f in files if not f.get('error')):
        total = sum(v['rows'] for f in files for v in f.get('verified_stores', {}).values())
        duplicates = max(0, total - len(selected) - sum(len(c['variants']) for c in conflicts))
    else:
        duplicates = prior.get('duplicates', 0) + fresh['duplicates']
    source = dict(prior, stores=stores, files=files, selected=selected, conflicts=conflicts, hashes=hashes,
                  duplicates=duplicates, frozen=True, headers=list(dict.fromkeys(prior['headers'] + fresh['headers'])))
    all_hashes = {p: v for p, v in old['hashes'].items() if p not in prior['hashes']}
    result = dict(old, stores=stores, normalized=normalized, config=config, intake=source,
                  hashes={**all_hashes, **hashes}, sales=[f['path'] for f in files if not f.get('error')],
                  blocked={s: v for s, v in old['blocked'].items() if s in retained})
    if 'row_counts' in old:
        result['row_counts'] = counts
    if 'warehouse_rows' in old:
        result['warehouse_rows'] = {wh: combine(rows, new['warehouse_rows'][wh], store)
                                    for wh, rows in old['warehouse_rows'].items()}
    if hasattr(new,'secondary') or hasattr(old,'secondary'):
        from operating_data.parallel import Pair
        return Pair(result,merge(getattr(old,'secondary',old),getattr(new,'secondary',new),cancel))
    return result


def check(paths, old, request, progress=lambda _: None, cancel=None):
    """A file is the smallest unit for intake. Other independent, valid files can proceed."""
    from operating_data.readers import retain,checked as read_version
    from functools import partial
    from store_update_log import file_stamp
    paths = list(dict.fromkeys(str(Path(p).resolve()) for p in paths))
    if not paths:
        raise ValueError('请先选择需要补充或替换的补货文件')
    expected = set(request['codes'])
    plan = set(request['plan'])
    proof = request.get('proof', {})
    sources = {}
    if request.get('originals'):
        from store_originals import verify_originals
        proof=verify_originals(request, paths, progress, cancel)
        sources={p:v['operating'] for p,v in proof.items() if v.get('operating')}
    elif any(v.get('operating') for v in proof.values()):
        raise ValueError('缺少原采集记录，不能采用所选经营版本')
    if proof and set(proof) != set(paths):
        raise ValueError('原采集回执与采用文件不一致，请从原记录继续')
    errors, choices = {}, {}
    prior = (old or {}).get('intake') or {}
    by_code = defaultdict(list)
    progress('正在读取文件 · '+str(len(paths))+' 份')
    read={'task':partial(read_version,sources=sources,root=Path(request['db']).parent)} if sources else {}
    items = list(checked_files(paths, progress, cancel, **read))
    def changed(path):
        if path not in request.get('stamps',{}):
            return False
        new=file_stamp(path)
        if new is None and not Path(path).exists() and sources.get(path,{}).get('mode')=='active':
            return False
        return request['stamps'][path]!=new
    progress('正在识别门店 · 按文件明细中的门店编码核对')
    for item in items:
        f = item['report']
        path = f['path']
        if f['error']:
            errors[path] = f['error']
            continue
        found = owners(f)
        choice=sources.get(path)
        if item.get('_shadow_error'):
            from operating_data.bridge import warn
            warn(ValueError(item['_shadow_error']),progress)
        if f.get('operating')!=(choice if choice and choice['mode']=='active' else None):
            errors[path]='实际读取版本与原任务采用清单不符'
        elif not found or set(item['names']) != found:
            errors[path] = '未能从明细唯一识别门店'
        elif proof and (path not in proof or proof[path]['sha256'] != item['hash']
                        or found != {proof[path]['code']}):
            errors[path] = '原任务校验值或门店编码不一致，实际为 '+ '、'.join(sorted(found))
        elif plan and found - plan:
            errors[path] = '含计划外门店 '+ '、'.join(sorted(found - plan))+'，请核对计划或选择其他原件'
        elif expected and found - expected:
            errors[path] = '门店编码不一致，目标 '+ '、'.join(sorted(expected))+'，文件含 '+ '、'.join(sorted(found))
        elif changed(path):
            errors[path] = '原件在检查或中断期间已变化，请重新选择，不自动替换'
        elif path in request.get('pinned', {}) and request['pinned'][path] != item['hash']:
            errors[path] = '上次检查后文件已变化，请重新选择本店原件'
        else:
            for code in found:
                by_code[code].append(path)
            if proof:
                f['source'] = '翱象采集'
                f['command_id'] = proof[path].get('command_id', request['command_id'])
    progress('正在校验资料 · 核对原件、范围与重复门店')
    for code, files in by_code.items():
        replacing = code in (old or {}).get('stores', {})
        if len(files) > 1 or replacing and not request['replace'] and any(
                prior['hashes'].get(f) != next(i['hash'] for i in items if i['report']['path'] == f) for f in files):
            for path in files:
                errors[path] = '同店重复资料 · '+code+'，请选定一份原件，未合计库存'
                choices[path] = sorted(owners(next(i['report'] for i in items if i['report']['path'] == path)))
    from operating_data.scope import same_evidence
    accepted, reused = [], []
    for item in items:
        f = item['report']
        path = f['path']
        if path in errors:
            continue
        if (old and not request.get('force') and owners(f)<=set(old['stores'])
                and f.get('operating') and same_evidence(prior,f,item['hash'],Path(request['db']).parent,cancel)):
            reused.append(path)
        elif (prior.get('hashes', {}).get(path) == item['hash'] and owners(f) <= set(old['stores'])
                and all(any(report['path'] == path and c in owners(report)
                            and report.get('operating')==f.get('operating') for report in prior['files'])
                        for c in owners(f)) and not request.get('force')):
            reused.append(path)
        else:
            accepted.append(item)
    accepted_paths = [item['report']['path'] for item in accepted]
    codes = list(dict.fromkeys(c for item in accepted for c in item['names']))
    missing = sorted(expected - by_code.keys())
    result = dict(errors=errors, choices=choices, missing=missing, codes=codes, reused=reused,
                  accepted=accepted_paths, files=[item['report'] for item in items], loaded=None,
                  proof=proof,pinned={item['report']['path']: item['hash'] for item in items if 'hash' in item})
    if not codes:
        return result
    checkpoint(cancel)
    master = prior.get('catalogs') or prior.get('products') or request.get('products')
    repo = master if isinstance(master, batch_service.warehouse_catalog.Repository) else None
    if repo is not None:
        master, versions = repo.snapshots()
        if any(c.get('operating') for c in master.values()):
            from operating_data.warehouses import published
            master = published(repo.folder, master, 'update', progress, cancel)
    if not master:
        raise ValueError('原作业缺少可校验的商品资料，请先核对仓快照')
    def intake():
        return batch_service.intake(accepted_paths, master, progress, cancel, checked=accepted,
                                    frozen_master=prior if prior.get('products') else None)

    data = intake()
    if data['conflicts']:
        # An internally contradictory workbook is quarantined as one original. Independent
        # workbooks are still checked and adopted, without a second read from disk.
        conflict_codes = {c['store'] for c in data['conflicts']}
        clean = []
        for item in accepted:
            conflicting = set(item['names']) & conflict_codes
            if conflicting:
                errors[item['report']['path']] = ('同店商品明细冲突，请核对原件后重新检查：'
                                                 + '、'.join(sorted(conflicting)))
            else:
                clean.append(item)
        accepted = clean
        accepted_paths = [item['report']['path'] for item in accepted]
        codes = list(dict.fromkeys(c for item in accepted for c in item['names']))
        result.update(codes=codes, accepted=accepted_paths)
        if not codes:
            return result
        data = intake()
        if data['conflicts']:
            raise ValueError('所选文件仍有同店商品明细冲突，请核对原件。')
    if prior.get('products'):
        data['frozen'] = True
    fresh = batch_service.prepare(data, progress, cancel)
    if repo is not None:
        if any(repo.current_digest(wh) != version for wh, version in versions.items()):
            raise ValueError('检查期间仓资料已刷新，未采用本次文件')
        fresh['warehouse_catalog_versions'] = versions
    if set(fresh['stores']) != set(codes) or set(codes) != {d['B'] for d, _ in fresh['normalized']}:
        raise ValueError('读取结果与文件实际门店不一致，请核对门店编码')
    from app_defaults import DEFAULT_WAREHOUSES
    defaults = {s: {w: DEFAULT_WAREHOUSES[w] for w in fresh.get('catalogs', {})} for s in codes}
    counts = {s: [0, 0] for s in codes}
    for d, _ in fresh['normalized']:
        count = counts[d['B']]
        count[0] += 1
        count[1] += int(d['_source'] == '地采商品')
        if d['_source'] == '资料匹配':
            defaults[d['B']][d['AU']] = DEFAULT_WAREHOUSES.get(d['AU'], (-1, -1))
    result.update(defaults=defaults, counts=counts)
    reports={x['path']:x for x in data['files']}
    for path in accepted_paths:
        retain(request['db'],path,data['hashes'][path],reports[path],progress,cancel)
        if changed(path):
            raise ValueError('原件在校验期间已变化，未采用：'+Path(path).name)
    checkpoint(cancel)
    progress('正在合并原作业 · 仅更新 '+str(len(codes))+' 家，保留其余门店')
    result['loaded'] = merge(old, fresh, cancel)
    checkpoint(cancel)
    return result


def recover_legacy(host):
    """Undo a legacy whole-batch invalidation only when a verified snapshot proves the original basis.

    A dirty result with different effective settings is still stale, even if another store was added.
    Never guess which branch set the old single dirty bit.
    """
    import json
    loaded = host.loaded
    data = loaded['intake']
    extra = [p for p in host.sales.paths if p not in data['hashes']]
    if (not extra or not host.active_plan or not data.get('frozen') or not data.get('selected')
            or not loaded.get('normalized') or getattr(host, 'pending_copy', None)
            or set(host.states) != set(loaded['stores']) or set(data['stores']) != set(host.states)
            or set(loaded['stores']) - {s['code'] for s in host.active_plan['stores']}):
        return ''
    if data.get('products'):
        if not (data.get('products_snapshot') and host.master_legacy.isChecked()
                and data['products'] == host.products.path):
            return ''
    elif (host.master_legacy.isChecked() or not data.get('catalogs')
          or {w: batch_service.warehouse_catalog.metadata(v) for w,v in host.catalogs.items()} != loaded.get('catalogs')):
        return ''
    if any(not data['hashes'].get(p) for p in loaded.get('sales', ())):
        return ''
    # The selected rows are already checked by the persisted job checksum. Compare the result's
    # own input and effective settings before lifting any legacy execution guard.
    def canonical(d):
        return json.dumps(d, sort_keys=True, ensure_ascii=False, default=str)

    def proven(s, result):
        sources = result.get('sources', {})
        if result.get('store') != s or not sources or result.get('catalogs') != loaded.get('catalogs'):
            return False
        owned = {f['path'] for f in data['files'] if s in owners(f)}
        if not owned and sources != loaded.get('hashes'):
            return False
        if any(sources.get(p) != data['hashes'].get(p) for p in owned):
            return False
        old = result.get('effective_settings', {})
        current = host.selected_settings(s)
        if not old.get('parameter_signature') or not current:
            return False
        if (host.profile or {}).get('revision') != (result.get('must_list') or {}).get('revision'):
            return False
        return all(k in old and canonical(old[k]) == canonical(v) for k,v in current.items())

    verified = []
    for s, state in host.states.items():
        if (state['state'] == '待重算' and state.get('error') == '设置或输入变化，上次结果已过期'
                and s in host.results and not host.store_widgets[s].get('invalid')):
            try:
                if proven(s, host.results[s]):
                    verified.append(s)
            except (ValueError, TypeError, KeyError):
                continue
    host.input_dirty = False
    for s in verified:
        host.states[s].update(state='已完成', error='')
    return f'已识别旧版待检查草稿 · 原有 {len(host.states)} 家快照保留，核实恢复 {len(verified)} 家结果。仅检查新增文件。'
