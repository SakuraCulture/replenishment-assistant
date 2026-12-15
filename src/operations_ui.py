"""Operations reuses the return review. These actions never call a platform."""
from PySide6.QtWidgets import QMessageBox
from business_ui import run
from export_progress import RowProgress
from lifecycle_ui import Review,commit,warn
import operations_flow


def review_progress(progress):
    def report(value):
        if isinstance(value,dict) and 'done' in value and 'total' in value:
            done,total=value['done'],value['total']
            value=RowProgress(f'运营签发已核对 {done}/{total} 张 · 剩余 {total-done} 张 · 尚未保存',done,total)
        progress(value)
    return report


def adopt(parent,host,heads,*,initial_returns=False):
    if not heads:
        QMessageBox.information(parent,'请先勾选','勾选要采用回传的仓单；每单独立保留原回传。');return
    try:
        from operations_rework import impact, show_review

        def prepare(path, selected, progress, cancel):
            value = operations_flow.adoption_review(path, selected, review_progress(progress), cancel)
            return impact(path,value,progress,cancel) if value['plans'] else value

        plan=run(parent,prepare,(host.work_repository.path,heads),f'核对运营签发 · 采用已确认回传 {len(heads)} 张')
        excluded = plan.get('excluded_selection', ())
        if excluded and not plan['plans'] and not plan.get('operations_effects'):
            from readable_ui import details
            details(parent,'本次没有可运营签发的仓单',['补货单号','门店','仓','原因与下一步'],excluded,
                    '尚未保存本次签发，处理后可按原仓单继续。')
            return
        # A deliberate replacement gets the same difference review as returns.
        if excluded or plan.get('operations_effects') or any(
                p['changed'] and (p['expected'] or getattr(parent, 'desk', None) is not None) for p in plan['plans']):
            d=Review(parent,plan)
            show_review(parent,d,plan)
            if (initial_returns and not excluded and not plan.get('operations_effects')
                    and len(plan['plans']) == len(heads) and d.extra_ack.isChecked()
                    and all(p['changed'] and not p['expected'] and not p['payload']['extra']
                            and not p['payload']['missing'] for p in plan['plans'])):
                # One explicit decision on a clean, first issue. Unchanged
                # safeguards still apply to exceptions and every revision.
                d.setWindowTitle('按已确认回传量运营签发')
                d.complete.hide()
                d.save.setText(f"已核对回传量，确认运营签发 {len(heads)} 张")
                d.save.setEnabled(True)
            if excluded:
                from ui_controls import button
                from readable_ui import details
                title = f"勾选 {len(heads)} 张，本次签发 {len(plan['plans'])} 张 · 查看 {len(excluded)} 张未采用的原因"
                d.layout().insertWidget(0,button(title,lambda:details(
                    d,'未采用的仓单',['补货单号','门店','仓','原因与下一步'],excluded,
                    '不改原单。回传后或重新核对版本后，只补办未签发仓单。')))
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
