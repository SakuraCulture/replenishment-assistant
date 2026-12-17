"""Selection-scoped daily actions. Filtering/selection never changes the batch's checked stores."""
from pathlib import Path
from PySide6.QtCore import QSignalBlocker
from PySide6.QtWidgets import QDialog, QVBoxLayout, QListWidget, QListWidgetItem
from ui_controls import label, button
from daily_desk import menu_button, row
from store_update_session import scope_message


class StoreActions:
    @property
    def updates(self):
        return self.host.production.updates

    def selection(self):
        return [self.grid.key(i) for i in self.grid.selectionModel().selectedRows()
                if self.grid.key(i) in self.records]

    def action_buttons(self):
        self.original_btn = button('重算差异与原单', lambda:self.open_difference())
        self.original_btn.setObjectName('dailyStoreImpact')
        self.row_btn = button('办理所选', lambda:self.act())
        self.row_btn.setObjectName('dailyStoreAction')
        self.row_menu = menu_button('门店操作', [
            ('更新并重算所选门店', lambda:self.replace_selected(calculate=True)),
            ('获取或恢复所选门店原任务', self.acquire_selected),
            ('仅计算所选门店', lambda:self.updates.recalculate(self.selected_stores())),
            ('继续审核所选门店', self.review_selected),
            ('查看原因及原件路径', self.selected_details),
        ])
        return row(self.row_btn, self.original_btn, self.row_menu, None)

    def selected_stores(self):
        return [key for key in self.selection() if not key.startswith('file:')]

    def operation(self, key, item):
        h, updates = self.host, self.updates
        if key.startswith('file:'):
            if key[5:] in updates.choices:
                return '核对并选择原件'
            return '查看原因、重新检查' if item['status']=='读取失败' else '检查文件'
        if item['status'] == '待获取':
            source = self.originals.get(key)
            if source:
                return '采用本店资料' if source['accepted'] else '恢复本店原任务'
            return '获取本店'
        if item['status'] == '重复资料待核':
            return '处理冲突'
        if item['status'] == '配置待核':
            return '核对门店配置'
        if item['status'] == '待检查':
            return '检查文件'
        if key in updates.comparisons:
            return '核对重算差异'
        if key in updates.changed:
            return '计算本店'
        if key in updates.revisions:
            return '查看原单及重算影响'
        if h.states.get(key, {}).get('state') == '已完成':
            return '重新计算本店'
        return '计算本店'

    def refresh_range(self, *_):
        if not hasattr(self, 'row_btn'):
            return
        h, updates = self.host, self.updates
        keys = self.selection()
        stores = self.selected_stores()
        single = len(keys) == 1
        clean = bool(stores) and len(stores)==len(keys)
        unlocked = not h.worker and not h.closing and not h.readonly
        action = self.records[keys[0]]['action'] if single else '办理所选'
        if clean and not single:
            missing = [s for s in stores if s not in h.states]
            action = '获取或恢复所选' if len(missing)==len(stores) else '计算所选门店' if not missing else '请分组选择'
        self.row_btn.setText(action)
        self.row_btn.setEnabled(unlocked and (single or clean) and action!='请分组选择')
        self.row_menu.setEnabled(unlocked and clean and (not h.loaded or not h.input_dirty))
        self.original_btn.setVisible(single and clean and stores[0] in h.states and
                                     action not in ('查看原单及重算影响', '核对重算差异'))
        self.original_btn.setEnabled(not h.worker)
        self.replace_button.setText(('更新本店资料' if stores[0] in h.states else '导入本店资料')
                                    if clean and single else '更新所选资料')
        self.replace_button.setEnabled(clean and unlocked and (not h.loaded or not h.input_dirty))
        scope = f'显示 {self.grid.proxy.rowCount()} 项 · 已选 {len(keys)} 项'
        if clean:
            scope = scope_message(updates.scope(), stores) + (' · 已签发，原单保留' if
                    any(s in updates.revisions for s in stores) else '')
        self.range.update_text(scope)
        self.row_btn.setToolTip(action+' · '+scope)

    def replace_selected(self, *, calculate=False):
        from work_feedback_ui import choose_workbooks
        codes = self.selected_stores()
        if not codes or len(codes) != len(self.selection()):
            return
        updates = self.updates
        paths = choose_workbooks(self.host, '选择所选门店的补货建议原件', 'Excel (*.xlsx)')
        if paths:
            updates.start(paths, codes, replace=True, calculate=calculate, recalculate_reused=calculate)

    def acquire_selected(self):
        codes = self.selected_stores()
        if codes:
            self.updates.acquire(codes)

    def review_selected(self):
        codes = self.selected_stores()
        if not codes or any(self.host.states.get(s, {}).get('state') != '已完成' for s in codes):
            self.updates.indicate('请先完成所选门店计算，再继续审核。')
            return
        self.host.open_product_decision(codes, caption='仅审核所选门店')

    def open_difference(self, code=None):
        from store_recalc import show
        if code is None:
            codes = self.selected_stores()
            if len(codes) != 1:
                return
            code = codes[0]
        if code in self.host.states:
            show(self.host, code)

    def act(self, key=None):
        keys = self.selection() if key is None else [key]
        h = self.host
        if h.worker or h.closing or h.readonly or not keys:
            return
        action = self.records[keys[0]]['action'] if len(keys)==1 else self.row_btn.text()
        if action == '处理冲突':
            h.conflict_btn.click()
        elif action in ('获取本店','恢复本店原任务','采用本店资料','获取或恢复所选'):
            self.updates.acquire(keys)
        elif action == '核对门店配置':
            h.navigate(1)
            h.store_table.focus_key(keys[0])
        elif action in ('查看原单及重算影响','核对重算差异'):
            self.open_difference(keys[0])
        elif action in ('计算本店','重新计算本店','计算所选门店'):
            self.updates.recalculate(keys)
        elif action == '核对并选择原件':
            self.choose_original(keys[0][5:])
        elif action == '查看原因、重新检查':
            self.retry_file(keys[0][5:])
        elif action == '检查文件':
            h.start_load()

    def retry_file(self, path):
        from interaction_ui import confirm
        updates = self.updates
        message = self.records['file:'+path]['note']
        if confirm(self.host, '检查未通过 · 原资料保留', f'{path}\n{message}\n请核对原件后重试。更换文件可返回并选择门店。', actions=('重新检查','返回')):
            if path in updates.retry:
                updates.try_again([path])
            else:
                self.host.start_load()

    def choose_original(self, path):
        u = self.updates
        codes = u.choices[path]
        paths = [p for p, stores in u.choices.items() if codes == stores]
        dialog = QDialog(self.host)
        dialog.setWindowTitle('同店资料重复 · 核对并选择原件')
        dialog.setObjectName('storeOriginalChoice')
        dialog.resize(min(860, self.host.screen().availableGeometry().width()-48), 360)
        layout = QVBoxLayout(dialog)
        layout.addWidget(label('、'.join(codes)+' · 请核对原件。仅替换所选门店，库存不叠加。'))
        items = QListWidget()
        layout.addWidget(items)
        for p in paths:
            digest = u.retry[p]['pinned'].get(p, '')
            it = QListWidgetItem(f'{Path(p).name} · 校验 {digest[:12]}\n{p}')
            it.setToolTip(p)
            items.addItem(it)
        choose = button('采用选中原件', dialog.accept, True)
        choose.setEnabled(False)
        items.currentRowChanged.connect(lambda i:choose.setEnabled(i>=0))
        layout.addLayout(row(button('返回并保留原资料', dialog.reject),None,choose))
        accepted = dialog.exec()
        index = items.currentRow()
        dialog.deleteLater()
        if not accepted or index < 0 or self.updates is not u:
            return
        chosen = paths[index]
        request = u.retry[chosen]
        def resolved():
            for p in paths:
                u.errors.pop(p, None)
                u.choices.pop(p, None)
                u.retry.pop(p, None)
            u.pending = [p for p in u.pending if p not in paths]
            h = self.host
            with QSignalBlocker(h.sales):
                h.sales.paths = list(dict.fromkeys([*h.loaded['sales'], *u.pending]))
                h.sales.refresh()
            self.desk.schedule()
        u.start([chosen], codes, replace=True, on_adopted=resolved,
                pinned={chosen:request['pinned'][chosen]},
                proof={chosen:request['proof'][chosen]} if request['proof'] else {},
                command_id=request['command_id'])
