"""Opt supported payment saves into the upgraded database formats."""
from daily_order_rounds import current, daily, scope_token
from workbench_writer import upgraded
from work_repository import Conflict


def preview_basis(db, head):
    if upgraded(db) and daily(db, head):
        return scope_token(db, head, 'payment')
    return None


def check_preview(db, item):
    expected = preview_basis(db, item['head'])
    if expected != item.get('payment_warehouse_basis'):
        raise Conflict('付款预览后仓单或资料格式已更新，请从原付款来源重新核对保存')
    if item['payload'].get('jst_generation') and item['payload']['pending']:
        raise Conflict('原生成单付款预览仍有数量待核，请重新打开生成单付款核对')
    if expected is not None:
        pointer = current(db, item['head'], 'payment')
        if pointer and not item['changed'] and item['expected'] <= pointer['floor']:
            raise Conflict('这笔付款已随仓单改版转入历史，请在新版核对原付款依据')
