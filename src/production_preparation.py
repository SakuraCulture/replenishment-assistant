"""Follow the operator's selected daily scope through check, calculation and review."""
from collections import defaultdict

from PySide6.QtCore import QTimer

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
        self.acquisition_issues = {}

    def record_acquisition(self, manifest):
        for item in manifest['files']:
            self.acquisition_issues.pop(item['warehouse_code'], None)
        for item in manifest.get('omitted', ()):
            error = item.get('error') or {}
            self.acquisition_issues[item['warehouse_code']] = error.get('message') or '原采集未取得合格文件'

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

    def calculate(self):
        h = self.host
        if h.closing or h.readonly or h.production is not self or h.worker or not h.loaded or h.input_dirty:
            return
        ready, reasons = self.eligibility()
        if ready:
            h.start_calculation(ready)
            self.continue_to_review = isinstance(h.worker, BatchWorker)
            if self.continue_to_review and reasons:
                h.status.setText(f'{len(ready)} 家已进入计算 · {len(reasons)} 家待处理，详见门店与参数。')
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
        if isinstance(worker, BatchWorker):
            if self.continue_to_review and not h.worker:
                self.continue_to_review = False
                if not h.closing and h.pages.currentIndex() == 2 and any(
                        row['state'] == '已完成' for row in h.states.values()):
                    h.navigate(3)
                    failed = sum(row['state'] in ('计算失败', '已停止') for row in h.states.values())
                    _, reasons = self.eligibility()
                    h.status.setText(f'计算结果已就绪 · {failed} 家失败或停止 · {len(reasons)} 家待处理')
        elif self.calculate_after_check:
            self.calculate_after_check = False
            if not worker.cancel.is_set() and h.loaded and not h.input_dirty:
                QTimer.singleShot(0, self.advance)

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
