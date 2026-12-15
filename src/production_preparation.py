"""Follow the operator's selected daily scope through check, calculation and review."""
from collections import defaultdict

from pathlib import Path

from PySide6.QtCore import QSignalBlocker, QTimer

from ui_tasks import BatchWorker


def files_by_store(loaded):
    by_store = defaultdict(dict)
    source = loaded.get('intake', {})
    for report in source.get('files', ()):
        if not report.get('error'):
            path = report['path']
            for code in report.get('verified_stores', ()):
                by_store[code][path] = source['hashes'].get(path)
    return by_store


class PreparationFlow:
    def __init__(self, host):
        self.host = host
        self.before_check = None
        self.auto_check = False
        self.calculate_after_check = False
        self.continue_to_review = False
        self.fetch_attempted = False
        self.replacement_pending = False
        self.acquisition_issues = {}
        self.reviewed = {}
        self.signed = {}
        self.calc_after_load = None

    def record_signatures(self, orders):
        from warehouse_execution import warehouses
        from scheduled_snapshots import head_for, identity_for

        for order in orders:
            store = order['store']
            result = identity_for(self.host.results, store)
            if result is None:
                continue
            prior, saved, _ = self.signed.get(store, (None, set(), False))
            saved = (saved if prior is result else set()) | {h['warehouse'] for h in order.get('warehouse_heads', ())}
            header = head_for(self.host.results, store) or {}
            if header.get('warehouses') is not None:
                eligible = {item['warehouse'] for item in header['warehouses']}
            else:
                eligible = set(warehouses({'result':self.host.results[store], 'new_focus':self.host.new_focus}))
            self.signed[store] = (result, saved, bool(eligible and eligible <= saved))
            if eligible and not eligible <= saved:
                self.reviewed[store] = result

    def fully_signed(self, code):
        from scheduled_snapshots import identity_for
        result, _, covered = self.signed.get(code, (None, None, False))
        if not covered or result is None or identity_for(self.host.results, code) is not result:
            return False
        if code in self.host.preissue_drafts:
            from preissue import draft_needs_review
            return not draft_needs_review(self.host.results[code], self.host.preissue_drafts[code])
        return True

    def record_acquisition(self, manifest):
        for item in manifest['files']:
            self.acquisition_issues.pop(item['warehouse_code'], None)
        for item in manifest.get('omitted', ()):
            error = item.get('error') or {}
            self.acquisition_issues[item['warehouse_code']] = (error.get('message') or
                ('原采集尚未完成' if item['state'] in {'PENDING','QUEUED','RUNNING'} else '原采集未取得合格文件'))

    def plan_scope(self):
        return [entry['code'] for entry in (self.host.active_plan or {}).get('stores', ())]

    def work_scope(self):
        h = self.host
        plan = self.plan_scope()
        selected = set(h.selected_codes())
        if plan:
            return [code for code in plan if code not in h.store_widgets
                    or code in selected or h.store_widgets[code]['blocked']]
        return [code for code, row in h.store_widgets.items() if code in selected or row['blocked']]

    def eligibility(self):
        h = self.host
        reasons, ready = {}, []
        for code in self.work_scope():
            row = h.store_widgets.get(code)
            if row is None:
                reasons[code] = self.acquisition_issues.get(code, '待获取门店资料')
            elif row['invalid']:
                reasons[code] = row['message']
            elif h.states[code]['state'] != '已完成':
                ready.append(code)
        return ready, reasons

    def capture(self):
        h = self.host
        if self.before_check is not None or h.input_dirty or not h.loaded or h.worker:
            return
        done = {code: dict(row) for code, row in h.states.items()
                if row['state'] == '已完成' and code in h.results}
        if done:
            self.before_check = (h.loaded, done, h.results, h.profile,
                                 {code: h.current_parameter_record(code) for code in done},
                                 dict(h.new_bases))

    def restore_unchanged(self):
        """Use checked source hashes and the effective configuration as evidence."""
        h = self.host
        snapshot, self.before_check = self.before_check, None
        if snapshot is None:
            return
        loaded, states, results, profile, parameters, new_bases = snapshot
        previous, current = loaded['intake'], h.loaded['intake']
        previous_master, current_master = previous.get('products'), current.get('products')
        if (previous_master != current_master
                or previous['hashes'].get(previous_master) != current['hashes'].get(current_master)
                or loaded.get('warehouse_catalog_versions') != h.loaded.get('warehouse_catalog_versions')
                or loaded.get('catalogs') != h.loaded.get('catalogs')
                or loaded.get('config') != h.loaded.get('config')
                or previous.get('headers') != current.get('headers')
                or profile != h.profile):
            return
        old_files, new_files = files_by_store(loaded), files_by_store(h.loaded)
        for code, state in states.items():
            row = h.store_widgets.get(code)
            if (not row or row['invalid'] or not old_files[code]
                    or None in old_files[code].values() or old_files[code] != new_files[code]
                    or parameters[code] != h.current_parameter_record(code)):
                continue
            h.states[code] = state
            h.results[code] = results[code]
            h.preissue_drafts.pop(code, None)
            if code in new_bases:
                h.new_bases[code] = new_bases[code]
        if h.results:
            h.refresh_tables()

    def replace_sources(self, sources, replacements):
        import batch_service
        h = self.host
        if not h.loaded or h.input_dirty or h.worker or h.readonly or h.closing:
            return
        existing = list(h.sales.paths)
        sources = set(sources)
        replacements = list(dict.fromkeys(str(Path(path).resolve()) for path in replacements))
        if not sources or not replacements or not sources <= set(existing):
            return
        if set(replacements).intersection(set(existing) - sources):
            h.status.setText('所选新文件已用于其他门店资料，请先核对文件范围。')
            return
        prior = h.loaded['intake']
        owned = {code for f in prior['files'] if f['path'] in sources
                 for code in f.get('verified_stores', ())}
        if not owned:
            h.status.setText('所选资料尚未确认门店身份，请先检查原文件。')
            return
        paths = list(existing)
        index = min(paths.index(path) for path in sources)
        paths = [path for path in paths if path not in sources]
        paths[index:index] = replacements
        products = h.products.path if h.master_legacy.isChecked() else h.catalog_repository
        self.capture()
        self.auto_check = h.pages.currentIndex() == 0
        h.auto_check.stop()

        def accepted(loaded):
            untouched = set(existing) - sources
            for source in untouched:
                if prior['hashes'].get(source) != loaded['intake']['hashes'].get(source):
                    h.status.setText('其他原文件也发生变化。请重新检查，它们尚未纳入本次替换。')
                    self.before_check = None
                    return
            if (h.loaded.get('warehouse_catalog_versions') != loaded.get('warehouse_catalog_versions')
                    or h.loaded.get('catalogs') != loaded.get('catalogs')):
                h.status.setText('当前仓资料版本也发生变化。请先核对本批采用的仓资料。')
                self.before_check = None
                return
            files = [f for f in loaded['intake']['files'] if f['path'] in replacements]
            identified = {code for f in files for code in f.get('verified_stores', ())}
            if (len(files) != len(replacements) or any(f['error'] for f in files)
                    or identified != owned):
                h.status.setText('门店范围或文件校验未通过，已保留本批原资料。请核对原文件与新版的门店范围。')
                self.before_check = None
                return
            previous_source = {f['path']: f['source'] for f in prior['files'] if f.get('source')}
            for f in loaded['intake']['files']:
                if f['path'] not in replacements and f['path'] in previous_source:
                    f['source'] = previous_source[f['path']]
            with QSignalBlocker(h.sales):
                h.sales.paths = paths
                h.sales.refresh()
            self.replacement_pending = True
            h.loaded_ok(loaded, stay_current=True)
            changed = sum(h.states[s]['state'] != '已完成' for s in owned)
            h.status.setText(f'已检查替换资料 · {changed} 家待处理，原版本可在资料历史查看。')
            self.calc_after_load = tuple(owned)

        h.job(batch_service.load, (paths, products), accepted)

    def has_catalog(self):
        h = self.host
        return bool(h.products.path if h.master_legacy.isChecked() else h.catalogs)

    def missing_plan_codes(self):
        return [code for code in self.plan_scope() if code not in self.host.store_widgets]

    def begin(self):
        h = self.host
        if h.readonly or h.closing or h.worker:
            return
        if not self.has_catalog():
            h.status.setText('请先准备对应仓的商品资料。可在右侧刷新或导入仓资料。')
            return
        from work_feedback_ui import checking
        checking(h,'日常补货 · 正在核对本轮门店和计算资料')
        self.fetch_attempted = False
        if not h.sales.paths and (not h.loaded or h.input_dirty):
            self.fetch_attempted = True
            from aoxiang_fetch_ui import open_fetch
            open_fetch(h, guided=True)
        elif h.input_dirty or not h.loaded:
            self.calculate_after_check = True
            h.auto_check.stop()
            h.start_load()
        else:
            self.advance()

    def advance(self):
        h = self.host
        if h.closing or h.production is not self or h.worker or h.input_dirty:
            return
        missing = self.missing_plan_codes()
        if missing and not self.fetch_attempted:
            from aoxiang_fetch_ui import open_fetch
            self.fetch_attempted = True
            open_fetch(h, guided=True, codes=missing, merge=True)
        else:
            self.calculate()

    def calculate(self, *, background=False, codes=None):
        h = self.host
        if h.closing or h.readonly or h.production is not self or h.worker or not h.loaded or h.input_dirty:
            return
        ready, reasons = self.eligibility()
        if codes is not None:
            ready = [code for code in ready if code in codes]
        if ready:
            h.start_calculation(ready, background=background)
            self.continue_to_review = isinstance(h.worker, BatchWorker)
            if self.continue_to_review:
                self.replacement_pending = False
            if self.continue_to_review and reasons:
                h.status.setText(f'{len(ready)} 家已进入计算 · {len(reasons)} 家待处理，详见门店与参数。')
        elif background:
            return
        elif any(h.states.get(code, {}).get('state') == '已完成' for code in self.work_scope()):
            h.navigate(3)
            h.status.setText('已打开完成结果' + (f' · {len(reasons)} 家仍待处理' if reasons else '。'))
        else:
            missing = sum(code not in h.store_widgets for code in reasons)
            if h.loaded.get('blocked'):
                h.navigate(0)
                h.status.setText('请先处理重复资料冲突，再继续可用门店。')
            elif missing and missing == len(reasons):
                h.navigate(0)
                h.status.setText('请获取本计划门店资料，或导入补货文件。')
            else:
                h.navigate(1)
                note = next(iter(reasons.values()), '请勾选本批要计算的门店')
                h.status.setText(note + ' · 配置完成后可直接继续计算。')

    def checked(self, guided, automated):
        h = self.host
        if guided or automated:
            h.navigate(0)
            h.status.setText('资料检查完成 · 可继续计算，门店参数按本批生效设置。')
        else:
            h.navigate(1)

    def finished(self, worker):
        h = self.host
        if self.calc_after_load is not None:
            codes, self.calc_after_load = self.calc_after_load, None
            if not worker.cancel.is_set():
                QTimer.singleShot(0, h, lambda: self.calculate(background=True, codes=codes))
        if isinstance(worker, BatchWorker):
            if self.continue_to_review and not h.worker:
                self.continue_to_review = False
                if not h.closing and any(row['state'] == '已完成' for row in h.states.values()):
                    failed = sum(row['state'] in ('计算失败', '已停止') for row in h.states.values())
                    _, reasons = self.eligibility()
                    h.status.setText(f'计算结果已就绪 · 可查看已完成结果 · {failed} 家失败或停止 · {len(reasons)} 家待处理')
        elif self.calculate_after_check:
            self.calculate_after_check = False
            if not worker.cancel.is_set() and h.loaded and not h.input_dirty:
                QTimer.singleShot(0, lambda: self.advance() if h.sections.currentIndex() == 1 else
                                  self.calculate(background=True))

    def refresh(self, primary, local, hint):
        h = self.host
        ready, reasons = self.eligibility()
        available = not h.worker and not h.readonly and not h.closing
        label = '获取资料并计算'
        note = '可添加补货文件，或使用已核验的翱象门店。'
        if h.worker:
            note = '当前作业执行中，可在底部查看进度。'
        elif not self.has_catalog():
            note = '请先在右侧刷新或导入仓商品资料。'
        elif h.sales.paths and h.loaded and h.input_dirty:
            label = '更新并重算'
            note = '重新检查资料，只计算受影响且可执行的所选门店。'
        elif h.loaded and not h.input_dirty:
            note = f'{len(ready)} 家可计算' + (f' · {len(reasons)} 家待处理' if reasons else '')
            if self.missing_plan_codes():
                label = '补齐资料并计算'
            elif self.replacement_pending and ready:
                label = '更新并重算'
            elif not ready and any(h.states.get(code, {}).get('state') == '已完成' for code in self.work_scope()):
                label = '核对已完成结果'
            if reasons:
                details = [f"{h.states.get(code, {}).get('name', code)} · {reason}" for code, reason in reasons.items()]
                note += ' · ' + '；'.join(details)
        local.setVisible(bool(ready and self.missing_plan_codes() and h.loaded and not h.input_dirty))
        local.setEnabled(available)
        primary.setText(label)
        primary.setEnabled(available)
        primary.setToolTip(note)
        hint.update_text(note)
