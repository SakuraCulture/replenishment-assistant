"""Opt supported payment saves into the upgraded database formats."""
from daily_order_rounds import current, daily, scope_token
from sqlite_identity import canonical
from workbench_writer import activate, connect, upgraded
from work_repository import Conflict


def supported_save(plan):
    items = plan['plans']
    if not items or plan.get('daily_payment_claim') or not all(
        p['stage'] == 'payment' and not p['payload'].get('manual_correction')
        for p in items
    ):
        return False
    # A retained JST generation identifies the original source even without an Excel file.
    return bool(plan.get('files')) or all(
        p['payload'].get('jst_generation')
        and p['payload'].get('payment_source', {}).get('type') == 'jst_import_return'
        for p in items
    )


def canonical_payment_path(path):
    return canonical(path, create=False)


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
