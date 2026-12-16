"""Open the daily product workbench on the exact selected calculation results."""
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QDialog

from final_list_preparation import captured_results, prepare_rows, result_token
from normal_delivery import job_head
from work_repository import today


def notify(host, message):
    host.status.setText(message)
    host.statusBar().showMessage(message, 8000)


def open_scope(host, codes, *, group='review_scope', caption='所选门店', listing=None, after_apply=None):
    requested = tuple(dict.fromkeys(codes))
    if not requested or host.closing:
        return
    if any(store not in host.results for store in requested):
        notify(host, '所选范围有门店尚无计算结果。请核对原门店范围。')
        return
    editable = (not host.readonly and not host.input_dirty and host.job_day == today()
                and all(host.states[store]['state'] == '已完成' for store in requested))
    opened = host.__dict__.setdefault('_daily_product_reviews', {})
    active = next((request for scope, request in opened.items() if set(scope).intersection(requested)), None)
    if active is not None:
        if active['codes'] != requested:
            notify(host, '所选范围含正在审核的门店。请先返回已打开的商品决策工作台。')
        else:
            if after_apply:
                active['after_apply'] = after_apply
            if active.get('dialog'):
                dialog = active['dialog']
                dialog.show()
                dialog.raise_()
                dialog.activateWindow()
                if group != 'review_scope':
                    dialog.show_special_group(group)
                if after_apply:
                    dialog.guide_signing()
            elif active.get('data'):
                active['show'](True)
            else:
                notify(host, '正在准备所选门店商品决策。')
        return

    day = host.job_day
    token = {s: result_token(host.results, s) for s in requested}
    drafts = {s: host.preissue_drafts[s] for s in requested if s in host.preissue_drafts}
    head = job_head(host.work_repository, day)
    request = {'codes': requested, 'data': None, 'dialog': None, 'after_apply': after_apply}
    opened[requested] = request
    anchor = (host.sections.currentIndex(), host.pages.currentIndex())

    def current():
        return (not host.closing and host.job_day == day
                and opened.get(requested) is request
                and all(result_token(host.results, s) == version for s, version in token.items())
                and all(host.preissue_drafts.get(s) is drafts.get(s) for s in requested))

    def show(return_to_review=False):
        if not current():
            if opened.get(requested) is request:
                opened.pop(requested, None)
            notify(host, '原商品决策范围已有更新，请从门店审核重新打开。')
            return
        if request.get('dialog'):
            request['dialog'].raise_()
            return
        data = request.get('data')
        if data is None:
            notify(host, '正在准备所选门店商品决策。')
            return
        if return_to_review:
            host.show_section(1)
            host.navigate(3)
        elif (host.sections.currentIndex(), host.pages.currentIndex()) != anchor:
            notify(host, '商品审核资料已就绪，可从后台任务返回原范围。')
            return
        from preissue_ui import FinalListDialog
        dialog = FinalListDialog(host, requested, listing, data=data, group=group, scope_label=caption,
                                 expected=token, job=head, editable=editable, expected_drafts=drafts)
        request.update(dialog=dialog, data=None)
        dialog.finished.connect(lambda code: closed(code, dialog))
        dialog.show()
        if request['after_apply']:
            QTimer.singleShot(0, dialog, dialog.guide_signing)

    def closed(code, dialog):
        opened.pop(requested, None)
        request.update(dialog=None, data=None)
        try:
            if code == QDialog.DialogCode.Accepted and dialog.outcome:
                finish(host, requested, dialog.outcome)
                if dialog.outcome['action'] == 'apply' and request['after_apply']:
                    QTimer.singleShot(0, host, request['after_apply'])
        finally:
            dialog.deleteLater()

    def ready(data):
        request['data'] = data
        show()

    def failed(message):
        opened.pop(requested, None)
        notify(host, '商品决策准备未完成 · ' + str(message))

    def ended(item):
        if item.state in ('CANCELLED', 'FAILED') and opened.get(requested) is request:
            opened.pop(requested, None)

    request['show'] = show
    notify(host, f'正在准备 {len(requested)} 家门店的商品决策资料')
    args = (captured_results(host.results, requested), drafts, host.new_focus)
    item = host.production_tasks.submit(prepare_rows, args, '准备商品决策工作台', success=ready,
                                        failed=failed, finished=ended, scope=f'{day} · {caption} · {len(requested)} 家',
                                        route=lambda: show(True), resources=('product-review-read',))
    if item is None:
        opened.pop(requested, None)


def finish(host, codes, outcome, *, legacy=False):
    action = outcome['action']
    if action == 'special':
        store = outcome['store']
        kind = outcome['kind']
        if kind == 'new':
            host.choose_new_products(store=store, keep_review=True)
        elif kind == 'strategy':
            host.edit_restock_policy([store], post=True)
        else:
            from admission_ui import open_editor
            open_editor(host, host, store)
        return
    if action == 'draft':
        host.preissue_drafts.update(outcome['drafts'])
        host.touch()
        saved = host.save_current()
        host.refresh_tables()
        notify(host, '已保存待核对草稿。请应用最终数量后签发。' if saved
               else '待核对调整已留在当前窗口。请保存本次草稿。')
        return
    results = outcome['results']
    from scheduled_snapshots import OrderedResults, ordered
    if isinstance(host.results, OrderedResults):
        host.results = ordered(tuple(host.results), results, host.results)
    else:
        host.results.update(results)
    host.production.reviewed.update(results)
    for store in codes:
        host.preissue_drafts.pop(store, None)
    if legacy:
        host.current_store = codes[0]
        host.result = host.results[codes[0]]
        host.dirty = False
        host.set_rows(host.result['rows'], True)
    elif host.current_store in results:
        host.result = results[host.current_store]
    host.refresh_tables()
    host.touch()
    host.update_controls()
    if getattr(host, 'home_tasks', None):
        host.home_tasks.invalidate()
    notify(host, '最终数量已应用到本次草稿，请在门店补货方案核对后签发。')


def close_editors(host):
    for request in tuple(getattr(host, '_daily_product_reviews', {}).values()):
        dialog = request.get('dialog')
        if not dialog:
            continue
        if dialog.task:
            dialog.task.finished.connect(lambda: QTimer.singleShot(0, host.close))
            dialog.reject()
            return False
        dialog.reject()
        if dialog.isVisible():
            return False
    return True
