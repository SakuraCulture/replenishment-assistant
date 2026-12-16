"""Shared workspace for reviewing and confirming SKU corrections."""
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QApplication, QDialog, QFileDialog, QFormLayout, QHBoxLayout,
                               QInputDialog, QLineEdit, QMessageBox, QVBoxLayout)

from business_ui import run
from interaction_ui import review_rows
from lifecycle_io import TITLES
from order_product_rows import ProductRows
from product_decision_table import ProductTable
from ui_controls import button, label


class Editor(QDialog):
    parallel_workflow = True
    protect_editor_while_waiting = True

    def __init__(self, parent, host, head, stage, snapshot, prepare, save):
        super().__init__(parent)
        self.host, self.head, self.stage = host, head, stage
        self.snapshot, self.prepare, self.save = snapshot, prepare, save
        self.path = self.host.work_repository.path
        self.payment = stage == 'payment'
        self.evidence = None
        self.working = False
        title = {'operations': '运营需求调整', 'allocation': '库存分配调整', 'signed': '本地签发更正'}.get(stage)
        title = title or TITLES.get(stage, stage)+'更正'
        self.task_scope = head['number']+' · '+head['warehouse']
        self.setWindowTitle('商品决策工作台 · '+title)
        from table_readability import fit_window
        fit_window(self, 1310, 790)
        layout = QVBoxLayout(self)
        layout.addWidget(label(f"{head['name']} · {head['warehouse']} · {head['number']} · V{head['revision']:03d}", 'section'))
        version='当前分配' if stage=='allocation' else '原版本 '+str(snapshot['version'])
        layout.addWidget(label(f"{title} · {version} · {snapshot['saved']} · 数量按库存单位。核对并保存后新增更正版，原记录保留。", 'muted'))
        self.model = ProductRows(stage, snapshot, self)
        groups = {'edited': '本次已调整'}
        if stage in ('allocation', 'operations'):
            groups.update(different='供应差额' if stage == 'allocation' else '相对回传有变更', pending='建议审核')
        elif stage == 'receipt':
            groups['different'] = '实收与上游有差异'
        self.products = ProductTable(self.model, self, scene=stage, widths=(120, 164, *([97]*(len(self.model.headers)-2))),
                                     scope_for=lambda _: (head['store'], head['name'], head['warehouse']),
                                     quick_for=self.model.quick, groups=groups, numeric=self.model.numeric,
                                     detail_for=self.model.detail, search_for=self.search_values,
                                     pinned=(0, 1), read_only=False)
        header = self.products.view.horizontalHeader()
        header.moveSection(header.visualIndex(self.model.quantity), 2)
        if self.model.amount is not None:
            header.moveSection(header.visualIndex(self.model.amount), 3)
        layout.addWidget(self.products, 1)
        actions = QHBoxLayout()
        actions.addWidget(button('添加商品', self.add_product))
        actions.addWidget(button('标记移除', lambda: self.change_selected('delete')))
        actions.addWidget(button('批量设置数量', lambda: self.change_selected('set')))
        actions.addWidget(button('恢复所选原值', lambda: self.change_selected('restore')))
        actions.addWidget(button('粘贴表格', self.paste))
        actions.addStretch(1)
        self.selection = label('', 'muted')
        actions.addWidget(self.selection)
        layout.addLayout(actions)
        layout.addWidget(label('双击数量直接编辑。粘贴依次填写商品编码、数量、商品名称'+('、实际金额' if self.payment else '')+'。', 'muted'))
        form = QFormLayout()
        self.operator = QLineEdit(); self.operator.setMaxLength(80); form.addRow('经办人', self.operator)
        self.reason = QLineEdit(); self.reason.setMaxLength(500); form.addRow('更正原因', self.reason)
        if stage not in ('allocation','signed'):
            self.file = button('选择凭据（选填）', self.choose_file)
            form.addRow('凭据', self.file)
        layout.addLayout(form)
        actions = QHBoxLayout(); actions.addWidget(button('取消', self.reject))
        action = {'operations': '应用运营调整', 'allocation': '应用分配方案'}.get(stage, '核对差异并保存')
        self.review = button(action, self.confirm_changes, True)
        actions.addWidget(self.review); layout.addLayout(actions)
        self.products.filtered.connect(self.update_selection)
        self.products.view.selectionModel().selectionChanged.connect(self.update_selection)
        self.model.dataChanged.connect(self.update_selection)
        self.model.rowsInserted.connect(self.update_selection)
        self.model.modelReset.connect(self.update_selection)
        if self.model.rowCount():
            self.products.focus_source(0, self.model.quantity)

    def search_values(self, index):
        sku = self.model.codes[index]
        return (self.snapshot.get('product_details', {}).get(sku, {}).get('条码'),
                self.model.original.get(sku, {}).get('reason'))
        self.update_selection()

    def update_selection(self, *_):
        self.selection.setText(f'已选 {len(self.products.selected_rows())} 仓款 · 本次调整 {len(self.model.edits)} 仓款')
        self.review.setEnabled(bool(self.model.edits))

    def add_product(self):
        sku, ok = QInputDialog.getText(self, '添加商品', '商品编码（按文本保留原样）')
        if not ok or not sku.strip():
            return
        sku = sku.strip()
        if sku in self.model.locations:
            self.products.reset()
            self.products.focus_source(self.model.locations[sku], self.model.quantity)
            return
        name, ok = QInputDialog.getText(self, '添加商品', '商品名称')
        if ok:
            self.model.update_edits({sku: dict(action='set', sku=sku, name=name.strip(), quantity='')})
            self.products.reset()
            self.products.focus_source(self.model.locations[sku], self.model.quantity)

    def change_selected(self, action):
        rows = self.products.selected_rows()
        if not rows:
            QMessageBox.information(self, '选择商品', '请先选中当前筛选内的商品。')
            return
        current = [self.model.codes[i] for i in rows]
        edits = self.model.edits
        if action == 'restore':
            changes = dict.fromkeys(current)
        elif action == 'delete':
            changes = {sku: dict(action='delete', sku=sku) if sku in self.model.original else None for sku in current}
        else:
            quantity, ok = QInputDialog.getText(self, '批量设置数量', f'仅调整所选 {len(current)} 仓款，按库存单位填写')
            if not ok or not quantity.strip():
                return
            changes = {sku: dict(action='set', sku=sku, name=edits.get(sku, {}).get('name'), quantity=quantity.strip())
                       for sku in current}
        self.model.update_edits(changes)

    def paste(self):
        text = QApplication.clipboard().text()
        rows = [line.split('\t') for line in text.splitlines() if line.strip()]
        if rows and rows[0][0].strip() == '商品编码': rows.pop(0)
        if any(not 2 <= len(row) <= (4 if self.payment else 3) for row in rows):
            QMessageBox.warning(self, '粘贴未完成', '每行需包含商品编码、数量和可选字段，请从 Excel 按列复制。')
            return
        codes=[row[0].strip() for row in rows]
        if not all(codes) or len(set(codes)) != len(codes):
            QMessageBox.warning(self,'粘贴未完成','粘贴范围内的商品编码须填写且唯一。')
            return
        changes = {}
        for row, sku in zip(rows, codes):
            quantity, name, amount = ([cell.strip() for cell in row[1:]] + ['', ''])[:3]
            changes[sku] = dict(action='set', sku=sku, quantity=quantity, name=name, amount=amount)
        self.model.update_edits(changes)

    def choose_file(self):
        path, _ = QFileDialog.getOpenFileName(self, '选择更正凭据')
        if path:
            self.evidence = path
            self.file.setText(Path(path).name)

    def reject(self):
        if self.working:
            return
        if self.model.edits:
            from interaction_ui import confirm
            if not confirm(self, '返回原业务', '当前商品调整尚未保存。确认放弃本次调整？'):
                return
        super().reject()

    def confirm_changes(self):
        from lifecycle_ui import warn
        self.working = True
        try:
            changes = list(self.model.edits.values())
            plan=run(self,self.prepare,(self.path,self.head,self.stage,self.snapshot['token'],changes,
                                        self.operator.text().strip(),self.reason.text().strip(),self.evidence),'核对更正依据')
            rows, headers = change_rows(plan['changes'], self.stage, self.snapshot.get('signed', {}))
            note=self.head['number']+' · '+self.head['warehouse']+f" · 共 {len(rows)} 项更正。已核对数量采用库存单位。"
            if self.stage == 'operations':
                note += '\n货值按签发时基本售价 × 数量估算，缺价显示待核，实际付款另行核对。'
            if self.stage == 'allocation':
                note += '\n确认后由原分配服务校验仓库存及更换本仓占用，后续平台作业从库存分配页办理。'
            if self.snapshot.get('draft_operations'):
                note += '\n此处确认差异后进入运营签发核对。'
            if plan.get('note'):note+='\n'+plan['note']
            if plan.get('payment_effects'):
                from payment_correction import HEADERS
                for impact in plan['payment_effects']:
                    note+='\n'+'\n'.join(f'{title} {value}' for title,value in zip(HEADERS[1:],impact['values'][1:]))
            pending = self.snapshot.get('draft_operations')
            if not review_rows(self, '核对手动更正', headers, rows, note,
                               '进入运营签发核对' if pending else '确认保存更正'):
                return
            if pending:
                from lifecycle_ui import Review
                review = Review(self, plan['write'])
                review.setWindowTitle('运营签发 · 核对并保存')
                try:
                    if review.exec() != QDialog.DialogCode.Accepted:
                        return
                finally:
                    review.deleteLater()
            self.saved_receipt=self.save(self,self.host,plan['write'])
            self.accept()
        except Exception as exc:
            warn(self,exc)
        finally:
            self.working = False


def change_rows(changes, stage, signed):
    from product_decision_table import decimal_value
    from fulfillment_layout import quantity
    rows = []
    for change in changes:
        before, after = change['before'], change['after']
        price = decimal_value(signed.get(change['sku'], {}).get('price'))
        def display(row, key):
            if row is None:
                return '—'
            if key == 'amount' and stage == 'operations':
                count = decimal_value(row.get('base_quantity'))
                return f'{price * count:,.2f}' if price is not None and count is not None else '待核'
            return '空白' if row.get(key) is None else quantity(row[key])
        rows.append([change['sku'], '新增' if before is None else '删除' if after is None else '更正',
                     display(before, 'base_quantity'), display(after, 'base_quantity'),
                     display(before, 'amount'), display(after, 'amount')])
    metric = '估算货值' if stage == 'operations' else '金额'
    return rows, ['商品编码','更正操作','更正前数量','更正后数量','更正前'+metric,'更正后'+metric]


def open_editor(parent, host, head, stage, *, on_saved=None):
    from lifecycle_ui import commit, warn
    if stage == 'allocation':
        import allocation_amendments as service
        def commit(parent, host, plan):
            return run(parent,service.commit,(host.work_repository.path,plan),'保存本仓分配更正')
    elif stage == 'signed':
        import signing_amendments as service
        def commit(parent, host, plan):
            return run(parent,service.commit,(host.work_repository.path,plan),'保存本仓签发更正')
    else:
        import order_amendments as service
    if on_saved is not None and getattr(host, 'production_tasks', None):
        editors = vars(host).setdefault('stage_product_editors', {})
        key = (head['oid'], head['revision'], head['warehouse'], stage)
        if key in editors:
            if editors[key] is not None:
                editors[key].raise_()
                editors[key].activateWindow()
            return

        def show(snapshot):
            if host.closing:
                editors.pop(key, None)
                return
            dialog = Editor(host, host, head, stage, snapshot, service.prepare, commit)
            dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
            editors[key] = dialog
            dialog.finished.connect(lambda _: editors.pop(key, None))
            dialog.accepted.connect(lambda: on_saved(dialog.saved_receipt))
            dialog.show()

        def failed(message):
            if not host.closing:
                host.statusBar().showMessage('无法打开商品决策 · '+str(message), 9000)

        editors[key] = None
        item = host.production_tasks.submit(service.read, (host.work_repository.path, head, stage),
                                             '读取商品决策依据', scope=head['number']+' · '+head['warehouse'],
                                             success=show, failed=failed,
                                             finished=lambda _: editors.pop(key, None) if editors.get(key) is None else None)
        if item is None:
            editors.pop(key, None)
        return
    try:
        snapshot = run(parent, service.read, (host.work_repository.path, head, stage), '读取原单及版本')
        dialog = Editor(parent,host,head,stage,snapshot,service.prepare,commit)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            if on_saved is None:
                return dialog.saved_receipt
            on_saved(dialog.saved_receipt)
    except Exception as exc:
        warn(parent,exc)


def close_editors(host):
    for editor in tuple(getattr(host, 'stage_product_editors', {}).values()):
        if editor:
            editor.reject()
            if editor.isVisible():
                return False
    return True


class CorrectionChooser(QDialog):
    def __init__(self, parent, head, options):
        super().__init__(parent)
        self.setWindowTitle('手动更正')
        self.setMinimumWidth(490)
        self.stage = None
        self.choices = {}
        layout = QVBoxLayout(self)
        layout.addWidget(label(head['warehouse']+' · '+head['number'], 'section'))
        names = {**TITLES,'signed':'本地签发','allocation':'库存分配'}
        available = [row for row in options if not row['reason']]
        layout.addWidget(label('选择要更正的环节。核对并保存后新增版本，原件保留。' if available
                               else '本仓单当前没有可更正的环节。'))
        for row in available:
            stage = row['stage']
            version = row['version'] or (head['revision'] if stage=='signed' else None)
            title = names[stage]+(f" · 当前第 {version} 版" if version else ' · 当前分配')
            control = button(title, lambda checked=False, key=stage:self.choose(key))
            control.setAutoDefault(False)
            self.choices[stage] = control
            layout.addWidget(control)
        unavailable = [names[row['stage']]+'　'+row['reason'] for row in options if row['reason']]
        if unavailable:
            layout.addWidget(label('当前只读', 'section'))
            text = label('\n'.join(unavailable), 'muted')
            text.setTextFormat(Qt.TextFormat.PlainText)
            layout.addWidget(text)
        layout.addWidget(label('查看原件可从「单据与依据」打开相应环节。', 'muted'))
        layout.addWidget(button('关闭', self.reject))

    def choose(self, stage):
        self.stage = stage
        self.accept()


def choose_stage(parent, host, head, view):
    from order_amendments import correction_options
    from lifecycle_ui import warn
    versions={key:doc['version'] for key,doc in view['documents'].items() if doc}
    try:
        options=run(parent,correction_options,(host.work_repository.path,head,versions),'核对本仓单可更正环节')
    except Exception as exc:
        warn(parent,exc)
        return
    dialog=CorrectionChooser(parent,head,options)
    if dialog.exec()==QDialog.DialogCode.Accepted and dialog.stage:
        return open_editor(parent,host,head,dialog.stage)
