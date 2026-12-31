"""Scope, differences and formal confirmation for the same signed export."""
from io_stages import trace
from collections import Counter
from functools import partial

from PySide6.QtCore import QSignalBlocker, QTimer, Qt
from PySide6.QtWidgets import QDialog, QPlainTextEdit

import export_locations
import export_settings
import normal_delivery
from business_ui import grid
from merchant_selection import MerchantSelection
from runtime_support import Cancelled
from signing_guidance import pending_stores
from ui_controls import button, label
from ui_work_io import Session, request


PRODUCT_FIELDS_FOR_SIGNING = {'AU', 'BD', 'G', 'V', '_category', '_budget_gap'}


class SigningReview(MerchantSelection):
    def __init__(self, host, session, stores, *, warehouse_scope=None, destination=None):
        super().__init__(host, initial_stores=stores or None)
        if warehouse_scope is not None:
            with QSignalBlocker(self.table):
                for store, warehouse, check, enabled in self.items:
                    selected = enabled and warehouse in warehouse_scope.get(store, ())
                    check.setCheckState(Qt.CheckState.Checked if selected else Qt.CheckState.Unchecked)
            self.destination.setText(destination)
            self.update_count()
            missing = sum(map(len, warehouse_scope.values())) - sum(map(len, self.warehouses().values()))
            if missing:
                self.note.setText(self.note.text()+f' · 原选范围有 {missing} 张仓单当前不可签发')
        self.host = host
        self.execute_request = partial(request, self, session)
        self.preview = None
        self.selection = None
        self.output_folder = None
        self.pending = ()
        self.refreshing = False
        self.setObjectName('guidedSigningReview')
        self.setWindowTitle('审核并签发')
        from table_readability import fit_window
        fit_window(self, 1100, 760)
        ll = self.layout()
        self.table.setMinimumHeight(130)
        ll.setStretchFactor(self.table, 2)
        self.summary = label('正在准备所选仓单差异', 'section')
        self.summary.setWordWrap(True)
        ll.insertWidget(ll.count()-1, self.summary)
        self.breakdown = QPlainTextEdit()
        self.breakdown.setReadOnly(True)
        self.breakdown.setMaximumHeight(98)
        self.breakdown.setAccessibleName('签发影响摘要')
        ll.insertWidget(ll.count()-1, self.breakdown)
        from order_review import HEADERS
        self.differences, self.model = grid(self, HEADERS)
        self.differences.setMinimumHeight(95)
        self.differences.setAccessibleName('签发差异')
        for column, width in enumerate((120, 113, 115, 175, 155, 130, 130)):
            self.differences.setColumnWidth(column, width)
        ll.insertWidget(ll.count()-1, self.differences, 3)
        footer = ll.itemAt(ll.count()-1).widget()
        self.refresh_btn = button('更新差异', self.prepare)
        self.edit_pending = button('核对调整并继续', self.open_pending, True)
        self.save_diff = button('导出完整差异', self.export_difference)
        footer.addButton(self.refresh_btn, footer.ButtonRole.ActionRole)
        footer.addButton(self.edit_pending, footer.ButtonRole.ActionRole)
        footer.addButton(self.save_diff, footer.ButtonRole.ActionRole)
        self.ok.setObjectName('primary')
        self.ok.style().unpolish(self.ok)
        self.ok.style().polish(self.ok)
        self.note.setWordWrap(True)
        self.table.itemChanged.connect(self.scope_changed)
        self.destination.textChanged.connect(self.update_buttons)
        self.update_buttons()
        QTimer.singleShot(0, self.prepare)

    def scope_changed(self, *_):
        self.preview = None
        self.pending = ()
        self.selection = None
        self.model.replace([])
        self.breakdown.clear()
        self.summary.setText('选定范围已变化，请更新差异。' if self.codes() else '请勾选本轮需签发的仓单。')
        self.update_buttons()

    def update_buttons(self, *_):
        self.ok.setEnabled(self.preview is not None and bool(self.destination.text().strip())
                           and not self.refreshing)
        self.ok.setText('按原版本导出' if self.preview and not self.preview[1] else '确认签发并导出')
        self.refresh_btn.setEnabled(bool(self.codes()) and not self.refreshing)
        self.edit_pending.setVisible(bool(self.pending))
        self.save_diff.setEnabled(self.preview is not None and bool(self.preview[0]['total']) and not self.refreshing)

    def prepare(self):
        if self.refreshing or not self.isVisible():
            return
        self.scope_changed()
        self.selection = self.warehouses()
        codes = list(self.selection)
        self.pending = pending_stores(self.host, codes)
        if self.pending:
            self.summary.setText(f'{len(self.pending)} 家调整待核对。应用最终数量后可继续原范围签发。')
            self.breakdown.setPlainText('、'.join(self.host.states[s]['name'] for s in self.pending))
            self.update_buttons()
            return
        if not codes:
            return
        self.refreshing = True
        self.summary.setText('正在核对所选仓单与已有签发版本…')
        self.update_buttons()
        blocked = ''
        def allow_signature():
            nonlocal blocked
            h = self.host
            blocked = normal_delivery.signing_block(busy=h.worker, readonly=h.readonly,
                day=h.job_day, input_dirty=h.input_dirty, new_signature=True)
            return not blocked
        try:
            self.preview = normal_delivery.prepare_export(self.host.snapshot(), codes, self.selection,
                                                          self.execute_request, allow_signature)
            if self.preview is None:
                self.summary.setText(blocked)
            else:
                self.show_preview(self.preview[0])
        except Cancelled:
            self.summary.setText('已停止差异核对，可更新差异或返回。')
        except Exception as exc:
            from readable_ui import failure_message
            self.preview = None
            self.summary.setText('所选范围待核对，见下方原因。')
            self.breakdown.setPlainText(failure_message(str(exc)))
        finally:
            self.refreshing = False
            self.update_buttons()

    def show_preview(self, data):
        from business_presenter import path_title, readable_changes
        from history_forms import fields
        plans = data['plans']
        files = [item for plan in plans for item in plan['files']]
        warehouses = Counter(item['warehouse'] for item in files)
        new = sum(not plan['same'] and plan['old'] is None for plan in plans)
        reuse = sum(plan['same'] for plan in plans)
        edits = len(plans) - new - reuse
        amount = sum(item['amount'] for item in files)
        quantity = sum(item.get('quantity', 0) for item in files)
        skus = sum(item['moving'] + item['new'] for item in files)
        self.summary.setText(
            f'{len(plans)} 家门店 · {len(files)} 张仓单 · {skus:,} 仓款 / {quantity:,} 基础单位 · ¥{amount:,.2f}\n'
            f'{" · ".join(f"{w} {n} 张" for w, n in warehouses.items())} · '
            f'首次签发 {new} 家 · 更新或补签 {edits} 家 · 沿用原版 {reuse} 家')
        summaries, detail = normal_delivery.export_review_details(data)
        if self.preview[1]:
            summaries.insert(0, '确认将保存本日草稿、签发所选仓单并写入所列目录。保留同名文件，重名项可在「导出任务与恢复」补导。')
        changes = [row for row in data['rows']
                   if row[1] != '商品字段' or row[4] in PRODUCT_FIELDS_FOR_SIGNING]
        if data['total'] > len(changes):
            summaries.insert(0, f'当前预览 {len(changes)} 条签发差异。全部 {data["total"]} 条可导出核对。')
        self.breakdown.setPlainText('\n'.join(summaries))
        self.model.replace(list(readable_changes(changes)) + [
            ['', '草稿覆盖', '', path_title(k), '', v, ''] for k, v, _ in fields(detail)])
        self.differences.setVisible(bool(self.model.rows))

    def open_pending(self):
        self.setProperty('applyAdjustments', True)
        self.reject()

    def export_difference(self):
        path, _ = export_locations.save_file(self, '保存完整签发差异', '签发差异.xlsx', 'Excel (*.xlsx)')
        if path:
            try:
                self.execute_request('review_export', path if path.lower().endswith('.xlsx') else path+'.xlsx')
            except (Cancelled, OSError, ValueError, RuntimeError) as exc:
                from readable_ui import failure
                failure(self, '差异文件导出未完成', exc)

    def accept(self):
        if not self.preview or self.refreshing or self.selection != self.warehouses():
            return
        try:
            trace("签发确认点击")
            self.output_folder = export_settings.validate(self.destination.text().strip(), writable=True)
        except (OSError, ValueError) as exc:
            self.note.setText(str(exc))
            return
        if self.output_folder:
            trace("签发目录已定")
            QDialog.accept(self)


def open_review(host, stores, *, warehouse_scope=None, destination=None):
    from application_window import signing_available, signing_feedback
    if not signing_available(host, '签发导出', new_signature=False):
        return
    board=getattr(getattr(host,'home_console',None),'decisions',None)
    popup=getattr(board,'notice',None)
    if popup and popup.key and popup.key[0] in ('restock-review','restock-sign'):
        key=popup.key[1]
        if key[0]==host.job_day and all(code in stores for code,_ in key[1]):
            popup.dismiss()
    pending = ()
    try:
        with Session(host.work_repository.path) as session:
            dialog = SigningReview(host, session, stores, warehouse_scope=warehouse_scope, destination=destination)
            if dialog.exec() == QDialog.DialogCode.Accepted:
                receipt = request(host, session, 'delivery_execute', dialog.output_folder)
                host.execution_warehouses = {**host.execution_warehouses, **dialog.selection}
                host.delivery_done(receipt, inline=True)
                trace("签发回执界面更新")
            else:
                if dialog.property('applyAdjustments'):
                    pending = tuple(dialog.pending)
                    warehouse_scope = dialog.selection
                    destination = dialog.destination.text()
                else:
                    signing_feedback(host, '已退出签发核对。')
            dialog.deleteLater()
    except Cancelled:
        signing_feedback(host, '已停止签发核对。')
    except Exception as exc:
        task = getattr(exc, 'evidence', {}).get('export_task')
        if task:
            host.tracking_stale = True
            host.show_delivery_receipt(task, inline=True)
            evidence = exc.evidence
            if evidence.get('commit_state') == 'not_started' and evidence.get('exception_type') == 'Conflict':
                reason = evidence.get('reason', '').removeprefix('Conflict：').strip()
                signing_feedback(host, '本窗口未提交，请刷新并查原单。' + reason)
            else:
                signing_feedback(host, '请核对签发导出结果中的已完成及待续项。')
        else:
            from readable_ui import failure
            failure(host, '签发导出未完成', exc)
    if pending:
        from daily_product_decision import open_scope
        day = host.job_day

        def resume():
            if host.closing or host.job_day != day:
                return
            open_review(host, tuple(warehouse_scope), warehouse_scope=warehouse_scope, destination=destination)

        has_edits = any((host.preissue_drafts.get(s) or {}).get('edits') for s in pending)
        open_scope(host, pending, group='edited' if has_edits else 'review_scope',
                   caption='签发前待核对门店', after_apply=resume)
