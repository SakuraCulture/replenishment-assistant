"""One ingestion and recovery path for checked daily snapshots, manual files and AX originals."""
from contextlib import closing
from pathlib import Path
import logging
from PySide6.QtCore import QSignalBlocker

import deletion_barrier
import store_inputs
import store_apply
from app_defaults import WAREHOUSES
from store_originals import Originals
from store_update_log import Receipt


def canon(path):
    return str(Path(path).resolve())


def scope_message(batch, codes, *, update=True, calculate=True):
    total = len(set(batch) | set(codes))
    n = len(set(codes))
    actions = []
    if update:
        actions.append(f'更新 {n} 家')
    if calculate:
        actions.append(f'重算 {n} 家')
    return f'本批 {total} 家 · 本次'+ '、'.join(actions) + f' · 其余 {total-n} 家保留原结果'


class Updates:
    def __init__(self, flow):
        self.flow, self.h = flow, flow.host
        self.pending, self.errors, self.choices, self.retry = [], {}, {}, {}
        self.resume = None
        self.note = ''
        self.originals = Originals()
        self.comparisons = {}
        self.before = {}
        self.last_scope = ()
        self.changed = set()
        self.revisions = {}
        self.busy = False
        self.targeting = False
        self.epoch = 0

    def reset_for_batch(self):
        """Only a full intake changes the batch. Rechecking one store keeps all other scopes."""
        self.epoch += 1
        self.pending.clear()
        self.errors.clear()
        self.choices.clear()
        self.retry.clear()
        self.resume = None
        self.note = ''
        self.changed.clear()
        self.flow.replacement_pending = False
        self.comparisons.clear()
        self.before.clear()
        self.last_scope = ()

    def indicate(self, message):
        self.note = message
        self.h.status.setText(message)
        self.h.daily_desk.schedule()

    def scope(self):
        return list(dict.fromkeys([*self.flow.plan_scope(), *(self.h.loaded or {}).get('stores', {})]))

    def sources(self):
        return self.originals.index(self.h.repository.folder, self.h.job_day)

    def versions(self):
        h = self.h
        try:
            with closing(h.work_repository.connect()) as db:
                self.revisions = {s: r for s, r in db.execute(
                    "SELECT store,current FROM normal_orders WHERE day=? AND kind='normal_model'", (h.job_day,))}
        except Exception:
            logging.exception('读取本日原单版本失败')
            self.revisions = {}

    def reviewed_codes(self):
        from scheduled_snapshots import identity_for
        return [s for s, r in self.flow.reviewed.items() if r is not None
                and self.h.states.get(s, {}).get('state') == '已完成'
                and s not in self.h.preissue_drafts and r is identity_for(self.h.results, s)]

    def frozen_catalogs(self):
        """Only a verified, restored store scope can use the warehouse snapshot it displays."""
        h = self.h
        if not self.targeting or not h.loaded or h.input_dirty:
            return False
        intake = h.loaded['intake']
        if not intake.get('frozen') or not intake.get('catalogs'):
            return False
        from warehouse_catalog import metadata
        expected = h.loaded.get('catalogs')
        if any({w:metadata(c) for w,c in source.items()} != expected
               for source in (intake['catalogs'], h.catalogs)):
            raise ValueError('当前仓资料与原作业快照不同，未开始计算，请核对共享资料')
        return True

    def restore(self, payload):
        h = self.h
        self.versions()
        self.comparisons = {s: v for s, v in payload.get('store_recalculations', {}).items()
                            if s in h.states}
        self.before = {s: v for s, v in payload.get('store_recalc_prior', {}).items() if s in h.states}
        self.changed = set(payload.get('updated_store_inputs', ())) & set(h.states)
        self.flow.replacement_pending = bool(self.changed)
        if h.readonly:
            return
        if h.loaded and h.input_dirty:
            legacy = store_inputs.recover_legacy(h)
            if not legacy:
                return
            self.indicate(legacy)
            h.refresh_tables()
            h.update_controls()
        from scheduled_snapshots import identity_for
        for s in payload.get('reviewed_store_results', {}):
            if h.states.get(s, {}).get('state') == '已完成' and s in h.results and s not in h.preissue_drafts:
                self.flow.reviewed[s] = identity_for(h.results, s)
        if h.loaded:
            self.pending = [p for p in h.sales.paths if p not in h.loaded['intake']['hashes']]
        from store_update_log import restore_pending
        restore_pending(self, payload)
        try:
            record = Receipt(h).read()
            if record and not (record['phase'] in ('未能采用', '原件待核') and
                               set(record['paths']).issubset(self.retry)):
                self.resume = record
                self.indicate('上次'+record['phase']+' · 当前为原快照，点「继续上次检查」核对原件，未重复发起采集。')
        except Exception:
            logging.exception('检查接续记录不可用')
            self.indicate('上次检查记录无法读取，原快照已保留。可重新选择本店原件。')

    def resume_check(self):
        record = self.resume
        if not record:
            return
        self.start(record['paths'], record['codes'], replace=record['replace'], proof=record['proof'],
                   command_id=record['command_id'], pinned=record['pinned'], previous=record['id'])

    def files_changed(self):
        h = self.h
        self.epoch += 1
        self.resume = None
        paths = h.sales.paths
        known = h.loaded['intake']['hashes']
        additions = getattr(h.sales, 'added', ())
        self.pending = [p for p in paths if p not in known or p in additions or p in self.pending]
        if additions:
            for p in additions:
                self.errors.pop(p, None)
                self.choices.pop(p, None)
                self.retry.pop(p, None)
        self.errors = {p: msg for p, msg in self.errors.items() if p in self.pending}
        self.choices = {p: v for p, v in self.choices.items() if p in self.pending}
        self.retry = {p: v for p, v in self.retry.items() if p in self.pending}
        h.import_note.setText('当前列表只用于选择原件。未更新门店继续使用原作业快照。')
        self.indicate(f'待识别 {len(self.pending)} 份 · 将核对文件内实际门店，原资料及结果保留。'
                      if self.pending else '原件已移出选择列表，已采用的门店快照保留。')
        h.update_controls()
        h.touch()

    def check_pending(self, calculate=False):
        h = self.h
        if self.resume:
            return self.resume_check()
        if not self.pending:
            self.indicate('资料已经采用。更新请选门店后点「更新本店资料」，或直接重算所选门店。')
            return False
        paths = list(self.pending)
        fresh = [p for p in paths if p not in self.retry]
        if not fresh:
            if self.choices:
                self.indicate('同店有重复资料，请在对应文件行点「核对并选择原件」。原资料保留。')
                return False
            return self.try_again(paths, calculate=calculate)
        return self.start(fresh, calculate=calculate)

    def try_again(self, paths, *, calculate=False):
        if any(p in self.choices for p in paths):
            self.indicate('同店有重复资料。请先选择原件。')
            return False
        groups = [self.retry[p] for p in paths if p in self.retry]
        if not groups:
            return self.start(paths, calculate=calculate)
        if any(g is not groups[0] for g in groups) or len(groups) != len(paths):
            self.indicate('这些文件来自不同的检查任务，请按原任务分别重试。')
            return False
        group = groups[0]
        proof = {p: v for p, v in group['proof'].items() if p in paths}
        return self.start(paths, group['codes'], replace=group['replace'], proof=proof,
                          command_id=group['command_id'], pinned=group['pinned'], calculate=calculate)

    def start(self, paths, codes=(), *, replace=False, proof=None, command_id='', calculate=False,
              on_adopted=None, pinned=None, previous=None, recalculate_reused=False):
        h = self.h
        if h.production is not self.flow or h.closing or h.readonly:
            return False
        if h.worker or self.busy:
            self.indicate('原作业正在执行，未重复检查。请保持补货助手运行。')
            return False
        if h.loaded and h.input_dirty:
            self.indicate('本批共享资料或原输入尚待核对，请先恢复已检查的原快照。')
            return False
        h.auto_check.stop()
        self.flow.before_check = None
        self.flow.calculate_after_check = False
        self.flow.calc_after_load = None
        paths = list(dict.fromkeys(canon(path) for path in paths))
        codes = list(dict.fromkeys(codes))
        if not paths:
            self.indicate('请先选择本店补货建议文件。')
            return False
        plan = self.flow.plan_scope()
        proof = proof or {}
        if plan and set(codes) - set(plan):
            self.indicate('选择范围含计划外门店，请先核对本批范围。')
            return False
        scope = self.scope()
        if codes:
            self.indicate('已接收 · '+scope_message(scope, codes, calculate=calculate))
        else:
            self.indicate(f'已接收 {len(paths)} 份文件 · 按明细编码识别，不变更其他门店')
        from work_feedback_ui import checking
        checking(h, self.note)
        request = dict(codes=codes, plan=plan, replace=replace, db=h.work_repository.path,
                       proof=proof, command_id=command_id, pinned=pinned or {}, day=h.job_day,
                       products=h.products.path if h.master_legacy.isChecked() else h.catalog_repository)
        if proof and all(v.get('command_id') for v in proof.values()):
            request['originals'] = Path(h.repository.folder) / 'aoxiang'
        old, epoch = h.loaded, self.epoch
        try:
            receipt = Receipt(h)
            if previous and (not receipt.read() or receipt.record['id'] != previous):
                raise ValueError('接续记录已变化，请返回原批次核对')
            scope = set(scope) | set(codes)
            current = deletion_barrier.read_epochs(request['db'], h.job_day, scope)
            wh = deletion_barrier.read_warehouse_epochs(request['db'], h.job_day, {s: WAREHOUSES for s in scope})
            for s in h.states:
                if s in current and current[s] != getattr(h, 'deletion_generations', {}).get(s, 0):
                    raise ValueError('原作业删除范围已变化，请重新打开当前有效记录')
            guard = dict(day=h.job_day, generations=current, warehouse_generations=wh)
            receipt.start(paths, request, previous)
        except Exception as exc:
            self.indicate('未开始检查，原作业保留 · '+str(exc))
            return False
        self.in_progress_codes = tuple(codes)
        self.busy = True
        self.resume = None
        def valid():
            return (h.production is self.flow and h.loaded is old and not h.closing and not h.readonly
                    and (not old or not h.input_dirty) and self.epoch == epoch and receipt.current(h))

        def fail(message):
            if h.production is self.flow and old is h.loaded and self.epoch == epoch:
                self._fail(paths, request, message, receipt)
            else:
                self.busy = False

        def apply(result):
            if not valid():
                self.busy = False
                if receipt.current(h):
                    receipt.write('已过期')
                if h.production is self.flow:
                    self.indicate('作业或文件列表已切换，未采用迟到结果。请检查当前所选文件。')
                return 'CANCELLED', '作业已切换，未采用迟到结果'
            with closing(h.work_repository.connect()) as db:
                deletion_barrier.validate(db, guard)
            request['pinned'] = {**result['pinned'], **request['pinned']}
            request['proof']=result.get('proof',request['proof'])
            receipt.write('正在合并原作业', pinned=request['pinned'],identified=result['codes'],proof=request['proof'])
            self._apply(result, paths, request, receipt, current)
            self.busy = False
            if result['codes'] or result['reused']:
                if calculate:
                    # Reusing a verified workbook avoids replacing the snapshot. Only the
                    # explicit "更新并重算" action also recalculates already completed stores.
                    targets = list(result['codes'])
                    reusable = {c for f in result['files'] if f['path'] in result['reused']
                                for c in store_inputs.owners(f)}
                    targets.extend(c for c in codes if c in reusable and c not in targets and c in h.states
                                   and (recalculate_reused or h.states[c]['state'] != '已完成'))
                    if targets:
                        self.flow.calc_after_load = tuple(targets)
                if on_adopted and not result['errors'] and not result['missing']:
                    try:
                        on_adopted()
                    except Exception:
                        logging.exception('采集窗口已经切换，工作台已采用资料')
            if result['errors'] or result['missing']:
                return ('PARTIAL' if result['codes'] else 'REVIEW'), self.note
            return 'COMPLETE', self.note

        def cancelled():
            self.busy = False
            if h.production is self.flow and old is h.loaded and self.epoch == epoch:
                self.indicate('检查已停止，本次未替换资料。可重新检查本店原件。')
                if not h.closing and receipt.current(h):
                    receipt.write('已取消')
        h.job(store_inputs.check, (paths, old, request), apply, on_failed=fail, on_cancelled=cancelled)
        return True

    def _fail(self, paths, request, message, receipt):
        self.busy = False
        try:
            if receipt.current(self.h):
                receipt.write('未能采用', pinned=request['pinned'])
        except Exception:
            logging.exception('未能记录本次失败，原作业保留')
        for p in paths:
            self.errors[p] = '未完成资料校验或采用 · '+str(message)
            self.retry[p] = request
        self.pending = list(dict.fromkeys([*self.pending, *paths]))
        self.indicate('未采用 · '+self._error_text(paths[0], request))
        self.h.import_note.setText(self.note)
        self.h.touch()

    def _error_text(self, path, request):
        names = {s['code']: s['name'] for s in (self.h.active_plan or {}).get('stores', ())}
        names.update((self.h.loaded or {}).get('stores', {}))
        scope = '、'.join(f'{names[c]}（{c}）' if c in names else c for c in request['codes'][:3]) or '待识别门店'
        if len(request['codes']) > 3:
            scope += f" 等{len(request['codes'])}家"
        return (f'{scope} · {Path(path).name} · {self.errors[path]}。原资料和结果保留。'
                '可在失败行核对原件后重新检查，无需直接重新取数。')

    def _apply(self, result, paths, request, receipt, epochs):
        h = self.h
        codes = result['codes']
        handled = set(paths)
        resolved = set(codes)
        for f in result['files']:
            if f['path'] in result['reused']:
                resolved.update(store_inputs.owners(f))
        # Retire an earlier failed attempt only if its entire target scope was resolved.
        # Keep unrelated failures visible, even when only part of a batch succeeded.
        if resolved and request['replace']:
            for p, req in self.retry.items():
                scope = self.choices.get(p) or req['codes']
                if scope and set(scope).issubset(resolved):
                    handled.add(p)
        pending = [p for p in self.pending if p not in handled]
        pending += list(result['errors'])
        if codes:
            from store_recalc import capture
            prior = {s: capture(h, s) for s in codes if s in h.results and s not in self.before}
            def commit():
                receipt.write('已采用，原草稿尚未包含本次更新', accepted=result['accepted'])
            if h.loaded:
                store_apply.publish(h, result, pending, {s: epochs.get(s, 0) for s in codes}, commit)
            else:
                # First adoption uses the same initial setup as a complete, fresh batch.
                with QSignalBlocker(h.sales):
                    h.sales.paths = [*result['accepted'], *pending]
                    h.sales.refresh()
                h.loaded_ok(result['loaded'], stay_current=True)
                commit()
            self.before.update(prior)
            self.changed.update(codes)
            for s in codes:
                self.comparisons.pop(s, None)
                self.flow.acquisition_issues.pop(s, None)
                self.flow.reviewed.pop(s, None)
                self.flow.signed.pop(s, None)
            self.flow.replacement_pending = True
            h.daily_desk.review.invalidate()
        else:
            receipt.write('原件待核' if result['errors'] or result['missing'] else
                          '已核对，沿用原快照' if result['reused'] else '已取消')
        self.pending = pending
        if not codes and handled - set(paths) and h.loaded:
            with QSignalBlocker(h.sales):
                h.sales.paths = list(dict.fromkeys([*h.loaded['sales'], *pending]))
                h.sales.refresh()
        for p in handled:
            self.retry.pop(p, None)
            self.errors.pop(p, None)
            self.choices.pop(p, None)
        # A retry for rejected originals cannot overwrite stores that just succeeded.
        remaining = [s for s in request['codes'] if s not in resolved]
        retry = dict(request, codes=remaining) if remaining else request
        for p in result['errors']:
            self.errors[p] = result['errors'][p]
            self.retry[p] = retry
        self.choices.update(result['choices'])
        note = (f'资料已采用 · {len(codes)} 家' if codes else '本次未替换资料')
        if result['reused']:
            note += f" · {len(result['reused'])} 份已核对，沿用原快照"
        if result['errors']:
            note += ' · 检查未通过 · '+self._error_text(next(iter(result['errors'])), request)
        if result['missing']:
            note += ' · 未取得所选门店 '+ '、'.join(result['missing'])
        if codes:
            note += ' · 其余门店结果保留，请计算所选门店'
        self.indicate(note)
        h.import_note.setText(note)
        if result['errors']:
            h.touch()

    def acquire(self, codes, *, guided=False):
        from aoxiang_fetch_ui import open_fetch
        h = self.h
        index = self.sources()
        if self.originals.error:
            self.indicate(self.originals.error)
            return
        available = [index[c] for c in codes if c in index and index[c]['accepted']]
        original = [index[c] for c in codes if c in index and not index[c]['accepted']]
        if available:
            proof = {canon(item['path']): {k: item[k] for k in ('code', 'sha256','command_id')}
                     for item in available if item['path']}
            if len(proof) != len(available):
                self.indicate('已验收文件与门店无法一一对应，请从原任务检查原件。')
                return
            return self.start(list(proof), [i['code'] for i in available], replace=True,
                              proof=proof, calculate=guided)
        if original:
            command = original[0]['command_id']
            selected = [i['code'] for i in original if i['command_id'] == command]
            self.indicate(f'恢复原采集 · {len(selected)} 家，按原任务号继续，不新建导出')
            return open_fetch(h, codes=selected, merge=True, original=command)
        return open_fetch(h, guided=guided, codes=codes, merge=True)

    def recalculate(self, codes, *, background=False):
        h = self.h
        if h.production is not self.flow or h.closing or h.worker or h.readonly or not h.loaded or h.input_dirty:
            return
        codes = [c for c in dict.fromkeys(codes) if c in h.store_widgets]
        valid = [c for c in codes if not h.store_widgets[c].get('invalid', True)]
        if not valid:
            self.indicate('所选门店资料或参数待核，请查看门店行原因，原结果已保留。')
            return
        self.indicate('正在重新计算 · '+scope_message(self.scope(), valid, update=False))
        self.targeting = True
        try:
            h.start_calculation(valid, background=background)
        finally:
            self.targeting = False
        if h.worker:
            self.last_scope = tuple(valid)
            if len(valid) != len(codes):
                self.indicate(self.note+f' · {len(codes)-len(valid)} 家配置待核')
        else:
            self.note = h.status.text()
            h.daily_desk.schedule()

    def remember(self, codes):
        from store_recalc import capture
        h = self.h
        # Do not materialize an entire scheduled result set on a normal full-batch run.
        if len(codes) != 1 and not self.targeting:
            return
        for s in codes:
            if s in h.results and s not in self.before:
                self.before[s] = capture(h, s)
            if s in self.before:
                self.comparisons.pop(s, None)

    def calculated(self, code):
        from store_recalc import compare, capture
        if code in self.before:
            self.comparisons[code] = compare(self.before[code], capture(self.h, code))
            del self.before[code]
        if code in self.changed or code in self.last_scope:
            self.changed.discard(code)
            self.flow.replacement_pending = bool(self.changed)
            self.note = f'{self.h.states[code]["name"]} · 计算完成，等待审核。可查看本店差异并继续审核。'
            self.h.daily_desk.schedule()
