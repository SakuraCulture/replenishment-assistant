"""Operations reuses the return review. These actions never call a platform."""
from PySide6.QtWidgets import QMessageBox
from business_ui import run
from lifecycle_ui import Review,commit,warn
import operations_flow


def adopt(parent,host,heads):
    if not heads:
        QMessageBox.information(parent,'请先勾选','勾选要采用回传的仓单；每单独立保留原回传。');return
    try:
        from operations_rework import impact, show_review

        def prepare(path, selected, progress, cancel):
            return impact(path, operations_flow.adopt_plan(path, selected, progress, cancel), progress, cancel)

        plan=run(parent,prepare,(host.work_repository.path,heads),'采用已确认回传')
        # A deliberate replacement gets the same difference review as returns.
        if plan.get('operations_effects') or any(
                p['changed'] and (p['expected'] or getattr(parent, 'desk', None) is not None) for p in plan['plans']):
            d=Review(parent,plan)
            show_review(parent,d,plan)
            try:
                if not d.exec():return
            finally:d.deleteLater()
        if not plan['plans']:
            return
        result=commit(parent,host,plan)
        parent.imported(result)
        return result
    except Exception as exc:warn(parent,exc)


def forward(parent,host,heads):
    if not heads:
        QMessageBox.information(parent,'请先勾选','勾选运营已确认的仓单；分配后直接准备付款，无需搬表。');return
    desk = getattr(parent, 'desk', None)
    if desk is not None:
        desk.switch('jst', source=parent, heads=heads, prepare_payment=True)
        return
    from lifecycle_home_ui import StageDialog
    from jst_results import key
    d=StageDialog(parent,'jst',heads)
    previous=getattr(host,'_large_io_dialog',None);host._large_io_dialog=d
    d.panel.auto_payment_scope={key(h) for h in heads}
    d.panel.status.setText('先核对或完成本范围分配；结果就绪后自动打开付款核对，未确认前不会保存付款。')
    try:d.exec()
    finally:host._large_io_dialog=previous;d.deleteLater();parent.query(keep_page=True)
