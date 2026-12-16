"""Explicit source proposals, scoped to visible groups; no default winner."""
from pathlib import Path
from PySide6.QtWidgets import QHBoxLayout,QComboBox,QCheckBox,QLineEdit,QMessageBox
from ui_controls import button,label

from conflict_choices import proposals


def add_bulk_choices(dialog,layout,table,conflicts,combos):
    row=QHBoxLayout();search=QLineEdit();search.setPlaceholderText('筛选门店 / 商品 / 来源');row.addWidget(search)
    source=QComboBox()
    for path in dict.fromkeys(r['path'] for c in conflicts for r in c['variants']):source.addItem(Path(path).name,path)
    row.addWidget(source);replace=QCheckBox('包含已经选择的组');row.addWidget(replace)
    undo=[];note=label('只对当前可见冲突提出选择；同文件有多条候选时仍需逐条核对。','muted')
    from joined_filter_ui import table_subset
    def filter_rows(*_):
        text=search.text()
        dialog.joined.restrict([i for i in range(len(conflicts)) if all(t.casefold() in (table.item(i,0).text()+' '+table.item(i,1).text()).casefold() for t in text.split())])
    dialog.joined=table_subset('data.conflicts',dialog,layout,table,filter_rows,skip=(2,),
                                scope='仅对可见冲突提出选择 · 不自动应用')
    search.textChanged.connect(filter_rows)
    def propose():
        choices=[c.currentData() for c in combos];changes=proposals(conflicts,choices,source.currentData(),{i for i in range(len(conflicts)) if not table.isRowHidden(i)},replace.isChecked())
        if not changes:note.setText('没有可批量选择的组；同一来源多条候选的组请逐条选择。');return
        message=f'拟将当前可见的 {len(changes)} 组选择为：\n{Path(source.currentData()).name}\n仅更新窗口中的选择，最终仍需点击“应用选择并重新检查”。'
        box=QMessageBox(QMessageBox.Icon.Question,'核对批量来源选择',message,QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,dialog);box.setDefaultButton(QMessageBox.StandardButton.No)
        from readable_ui import review_table
        review_table(box,['门店 / 商品','原选择','新选择'],[[table.item(i,0).text(),'未选择' if choices[i] is None else f'候选{choices[i]+1}',f'候选{n+1}'] for i,n in changes])
        if box.exec()!=QMessageBox.StandardButton.Yes:return
        undo.append(choices)
        for i,n in changes:combos[i].setCurrentIndex(n+1)
        note.setText(f'已提出 {len(changes)} 组选择，可撤销；未选择其他组。')
    def revert():
        if undo:
            for c,n in zip(combos,undo.pop()):c.setCurrentIndex(0 if n is None else n+1)
            note.setText('已撤销上次批量选择。')
    row.addWidget(button('按来源批量提出选择',propose));row.addWidget(button('撤销批量选择',revert));layout.addLayout(row);layout.addWidget(note)
