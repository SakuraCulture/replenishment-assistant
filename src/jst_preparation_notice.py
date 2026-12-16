"""Local file preparation results, keyed by the exact saved allocation."""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QWidget, QHBoxLayout, QSizePolicy

from ui_controls import button, label


def active_orders(center):
    return {ref for item in getattr(center, 'items', ())
            if item.worker and isinstance(item.key, tuple) and item.key
            and item.key[0] in ('jst-prepare', 'jst-order-preview')
            for ref in item.order_refs}


def preparation_outcome(result):
    done, failures = len(result['ready']), result['failed']
    summary = f'{done} 张制表成功 · {len(failures)} 张待核'
    if failures:
        first = failures[0]
        summary += f" · {first['warehouse']} {first['reason'][:100]}"
        if not done:
            summary += ' · 未发起平台预览'
    return ('PARTIAL' if done and failures else 'FAILED' if failures else 'COMPLETE', summary)


class PreparationNotice(QWidget):
    def __init__(self, page):
        super().__init__(page)
        self.page = page
        self.by_gid = {}
        self.shown = []
        line = QHBoxLayout(self)
        line.setContentsMargins(0, 0, 0, 0)
        self.note = label('', 'dailyPrepareStatus')
        self.note.setProperty('tone', 'review')
        self.note.setTextFormat(Qt.TextFormat.PlainText)
        self.note.setWordWrap(False)
        self.note.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        line.addWidget(self.note, 1)
        self.details = button('查看制表原因', self.show_reasons)
        self.profile = button('补齐下单资料', self.edit_profile)
        self.pick = button('勾选待核仓单', self.select_affected)
        for btn in (self.details, self.profile, self.pick):
            line.addWidget(btn)
        self.hide()

    def record(self, selected, result):
        errors = {(r['number'], r['warehouse']):r for r in result['failed']}
        for row in selected:
            h, gid = row['head'], row['gid']
            failure = errors.get((h['number'], h['warehouse']))
            if failure:
                self.by_gid[gid] = failure
            else:
                self.by_gid.pop(gid, None)

    def display(self, visible_rows):
        p = self.page
        self.shown = [(row['head'], self.by_gid[row['gid']]) for row in visible_rows
                      if row.get('gid') in self.by_gid and row['state'] == 'ready'
                      and (not p.chosen or (row['head']['oid'], row['head']['warehouse']) in p.chosen)]
        self.setVisible(bool(self.shown))
        if not self.shown:
            return
        h, first = self.shown[0]
        same = all(r['reason'] == first['reason'] for _, r in self.shown)
        scope = ('、'.join(dict.fromkeys(head['warehouse'] for head, _ in self.shown))
                 if same else '首项 ' + h['warehouse'])
        self.note.setText(f"{len(self.shown)} 张制表未完成 · {scope} · {first['reason']}")
        self.note.setToolTip(f"{h['number']}\n{first['reason']}\n待核仓单未发起新预览，原分配保留。")
        self.details.setText(f'查看制表原因（{len(self.shown)}）')
        self.contacts = [h for h, r in self.shown if any(k in r['reason'] for k in
                         ('店铺名称','买家','收货','手机','电话','省份','城市','区县','地址','配送'))]
        self.profile.setVisible(bool(self.contacts))
        self.pick.setVisible(len(self.shown) != len(p.effective_keys()))
        self.setEnabled(not (p.worker or p.reviewing or p.reading or p.closing))

    def show_reasons(self):
        from jst_order_dialogs import failure_rows, show_job_details
        show_job_details(self.page, failure_rows([r for _, r in self.shown]))

    def select_affected(self):
        p = self.page
        p.chosen.difference_update(p.effective_keys())
        p.chosen.update((h['oid'], h['warehouse']) for h, _ in self.shown)
        p.render()
        p.controls()
        p.status.setText('已只勾选当前范围内制表待核的仓单。补齐资料后可按原分配重新准备。')

    def edit_profile(self):
        if self.contacts:
            self.page.open_profiles(self.contacts)
