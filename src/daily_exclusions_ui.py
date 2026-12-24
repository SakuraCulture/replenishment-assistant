"""Operate on the full proxy scope, never just the page or every store implicitly."""
from decimal import Decimal

from PySide6.QtWidgets import QFileDialog, QMessageBox

import daily_exclusions as rules
import work_repository as wr


def attach(d, tools, menu_button):
    d.skip_button, menu = menu_button('本批不补', d)
    tools.addWidget(d.skip_button)
    if d.editable:
        menu.addAction('全部二类医疗 · 当前门店范围（含双仓）', lambda: select(d, 'medical'))
        menu.addAction('将勾选商品设为本批不补', lambda: select(d, 'checked'))
        menu.addAction('将当前筛选结果设为本批不补', lambda: select(d, 'filter'))
        menu.addAction('导入本批不补清单（Excel）', lambda: import_sheet(d))
        menu.addSeparator()
    menu.addAction('查看本批手动排除', lambda: d.show_special_group(rules.MANUAL))
    menu.addAction('查看门店拒补', lambda: d.show_special_group(rules.REFUSED))
    menu.addAction('查看门店耗材', lambda: d.show_special_group(rules.GROUP))
    menu.addAction('查看排除商品（耗材另列）', lambda: d.show_special_group('excluded'))
    if d.editable:
        menu.addSeparator()
        menu.addAction('解除当前行的本批不补', lambda: select(d, 'one'))
        menu.addAction('解除当前筛选内的手动排除', lambda: select(d, 'release'))


def update_caption(d, stores):
    counts = d.model.group_counts
    manual = sum(counts[s][rules.MANUAL] for s in stores)
    total = sum(counts[s]['excluded'] + counts[s][rules.GROUP] for s in stores)
    d.skip_button.setText(f'本批不补 {total:,}')
    d.skip_button.setToolTip(f'当前门店范围全仓 · 手动排除 {manual:,} 条，系统排除 {total-manual:,} 条。'
                            '门店拒补、无有效资质二类、禁采禁用及门店耗材等不能在此解除。')


def import_sheet(d):
    path, _ = QFileDialog.getOpenFileName(d, '单表 · 商品编码，选填门店编码（无此列应用至当前门店范围）',
                                          '', 'Excel (*.xlsx)')
    if path:
        d.run(rules.read_sheet, (path,), lambda result: select(d, 'import', result))


def select(d, mode, imported=None):
    if not d.editable:
        return
    if d.joined.session.draft is not None:
        d.status('请先应用或取消正在编辑的筛选条件。')
        d.joined.open_tree()
        return
    d.table.clearFocus()
    current = d.current_product_index()
    current_key = d.model.key(current.row()) if current.isValid() else None
    if d.timer.isActive() or d.proxy_dirty:
        d.filter()
    model = d.model
    stores = (d.proxy.store,) if d.proxy.store else d.codes
    allowed_stores = set(stores)
    release = mode in ('one', 'release')
    missing = set()
    source = ''
    if mode == 'one':
        keys = {current_key} if current_key in d.shown() else set()
        scope = '当前商品'
    elif mode == 'checked':
        keys = {model.key(i) for i in d.chosen()}
        scope = d.selection_scope.currentText()
    elif mode == 'medical':
        keys = {key for key, i in model.positions.items() if key[0] in allowed_stores and rules.medical(model.entries[i][1])}
        scope = '二类医疗 · 当前门店范围全部仓（不受商品筛选限制）'
    elif mode == 'import':
        pairs, source = imported
        if all(s is not None for s, _ in pairs):
            keys = {k for k in pairs if k[0] in allowed_stores and k in model.positions}
            missing = pairs - keys
        else:
            skus = {sku for _, sku in pairs}
            keys = {k for k in model.positions if k[0] in allowed_stores and k[1] in skus}
            missing = {('全部所选门店', sku) for sku in skus - {sku for _,sku in keys}}
        scope = ('Excel 清单 · 按门店与商品编码匹配（全部仓）' if all(s is not None for s, _ in pairs)
                 else 'Excel 清单 · 无门店列，应用至当前门店范围全部仓')
    else:
        keys = set(d.shown())
        scope = '当前筛选结果（含其他页）'
    updates, changed = {}, set()
    delta = amount = Decimal(0)
    now = wr.now()
    for store, sku in sorted(keys):
        i = model.positions[store, sku]
        old = model.edit_for(i)
        if release:
            if not old.get('batch_skip') or model.blocks[i]:
                continue
        elif model.excluded(i) or model.blocks[i]:
            continue
        row = model.entries[i][1]
        if store not in updates:
            updates[store] = model.edits[store].copy()
        if release:
            updates[store].pop(sku)
            diff = Decimal(str(model.automatic(i)))
        else:
            diff = -Decimal(str(model.qty(i)))
            edit = dict(batch_skip=True, quantity=0, reason='本批不补 · '+scope, kind='manual',
                        warehouse=row['AU'], sequence=model.sequence, edited_at=now)
            if source:
                edit['sheet_sha256'] = source
            updates[store][sku] = edit
        delta += diff
        amount += diff * Decimal(str(row['V']))
        changed.add((store, sku))
    if not changed:
        d.status(f'没有可{"解除" if release else "排除"}的记录 · 已跳过 {len(keys)} 条，未匹配或超范围 {len(missing)} 条。'
                 + (' 请先打开「本批手动排除」。' if release else ''))
        return
    title = '解除本批不补' if release else '确认本批不补'
    effect = ('按本批原自动量恢复，不恢复此前手工修改。' if release else
              '拟签发量归零，替换原调整。清单补足、批量调整和恢复自动量将跳过这些商品。')
    sample = '、'.join(model.results[s]['store_name'] for s in sorted(updates)[:3])
    text = (f'{scope}\n{sample} · 共 {len(updates)} 店\n'
            f'命中 {len(keys):,} 条，实际变更 {len(changed):,} 条，跳过 {len(keys)-len(changed):,} 条。\n'
            f'拟签发数量变化 {delta:+,}，货值变化 ¥{amount:+,.2f}。\n{effect}')
    if missing:
        text += f'\n未匹配或超范围 {len(missing)} 条，不处理。示例 ' + '、'.join(
            f'{s} / {sku}' for s, sku in sorted(missing)[:3])
    if QMessageBox.question(d, title, text, QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel,
                            QMessageBox.StandardButton.Cancel) != QMessageBox.StandardButton.Ok:
        return
    model.sequence += 1
    model.replace_edits(updates, cleared=changed, release=release)
    d.filter()
    d.status(f'已{"解除" if release else "设为"}本批不补 {len(changed):,} 条，核对修改与预算后应用。')
