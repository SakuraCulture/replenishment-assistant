"""Resolve the selected original only. The dialog never authorizes a submission."""
import getpass
from PySide6.QtWidgets import QCheckBox, QComboBox, QDialog, QFormLayout, QLineEdit
from jst_manual_outcome import CANCEL, ABSENT, PROOFS, allowed
from ui_controls import button, label


def choose(parent, row):
    dialog=QDialog(parent)
    dialog.setWindowTitle('核实聚水潭原单 · 单张仓单')
    form=QFormLayout(dialog)
    form.addRow('仓库及店铺',label(f"{row['warehouse']} · {row['shop']}"))
    form.addRow('补货单号',label(row['number']))
    form.addRow('原线上单号',label(row['online']))
    internal=QLineEdit(row['internal'] or '')
    internal.setReadOnly(bool(row['internal']))
    internal.setPlaceholderText('确认取消时按聚水潭原单填写')
    form.addRow('原内部单号',internal)
    action=QComboBox()
    action.addItems(['暂时无法确认，保留原任务','已建单，核对并关联',CANCEL,ABSENT])
    enabled=allowed(row['warehouse'])
    for i,decision in enumerate((CANCEL,ABSENT),2):
        if decision not in enabled:
            action.model().item(i).setEnabled(False)
            action.model().item(i).setText(decision+'（本账号未开通）')
    form.addRow('实际核实结果',action)
    operator=QLineEdit(getpass.getuser())
    reason=QLineEdit()
    reason.setPlaceholderText('填写本次处置原因')
    category=QComboBox()
    evidence=QLineEdit()
    evidence.setPlaceholderText('填写凭证编号、截图位置或完整终态记录')
    fields=(operator,reason,category,evidence)
    for name,widget in zip(('经办人','原因','依据类型','核实依据'),fields):
        form.addRow(name,widget)
    confirm=QCheckBox()
    form.addRow(confirm)
    note=label('查询超时、查无结果不能证明未成单。保留原凭据，平台重新提交需另行授权。','muted')
    note.setWordWrap(True)
    form.addRow(note)
    done=button('保留原任务',dialog.accept,True)
    form.addRow(button('返回',dialog.reject),done)

    def update():
        mode=action.currentText()
        observed = row.get('original_exception')
        blocked = mode == ABSENT and bool(row['internal'] or observed or row.get('import_outcome')=='accepted')
        if mode == CANCEL and observed:
            note.setText('平台曾查到内部号 ' + observed['internal'] + '。请在网页核实该原单确已取消，等待合并不能当作取消。')
            blocked = observed['internal'] != internal.text().strip()
        elif blocked:
            note.setText('已有关联或受理凭据，请先核对原平台任务。')
        else:
            note.setText('查询超时、查无结果不能证明未成单。保留原凭据，平台重新提交需另行授权。')
        done.setEnabled(not blocked and (mode not in PROOFS or (confirm.isChecked()
            and bool(operator.text().strip()) and len(reason.text().strip())>=2
            and len(evidence.text().strip())>=4 and (mode!=CANCEL or bool(internal.text().strip())))))

    def change():
        mode=action.currentText()
        category.clear()
        category.addItems(PROOFS.get(mode,()))
        for widget in (*fields,confirm):
            form.setRowVisible(widget,mode in PROOFS)
        internal.setEnabled(mode==CANCEL)
        if not row['internal']:
            internal.clear()
        evidence.clear()
        confirm.setChecked(False)
        confirm.setText('已在聚水潭核实旧单取消' if mode==CANCEL else '已核实未生成订单，原上传已终止，无未决导入')
        done.setText(('保留原任务','核对已有订单','确认取消并导出','确认未成单并恢复资格')[action.currentIndex()])
        update()

    action.currentIndexChanged.connect(change)
    for field in (operator,reason,evidence,internal):
        field.textChanged.connect(update)
    confirm.toggled.connect(update)
    category.currentIndexChanged.connect(lambda:confirm.setChecked(False))
    change()
    dialog.resize(560,360)
    try:
        if not dialog.exec() or not action.currentIndex():
            return None
        if action.currentIndex()==1:
            return 'link'
        return (action.currentText(),operator.text(),reason.text(),category.currentText(),
                evidence.text(),internal.text())
    finally:
        dialog.deleteLater()
