"""Observation-only filters for policy revisions and order snapshots."""
from decimal import Decimal
from PySide6.QtWidgets import QHBoxLayout
from joined_filter_ui import bind_cells, button
from joined_filter import Field
from daily_desk import Brief


def plan_bar(page,layout,table,refresh,scene,*,scope,mapping=None,index=None):
    return bind_cells('policy.'+scene,page,layout,table,table.model().headers,refresh,
                      compact=True,scope=scope,index=index,mapping=mapping)


class Marks:
    """A temporary batch-edit set, independent of the adopted flag in column zero."""
    def __init__(self,editor,panel,layout):
        self.editor=editor
        self.panel=panel
        self.keys=set()
        self.rows={}
        self.positive=0
        self.inside=set()
        self.caption=Brief()
        self.actions=QHBoxLayout()
        self.actions.addWidget(button('勾选高亮供批改',self.mark,'markForBatch','仅记入批改清单，不改变采用状态'))
        self.actions.addWidget(button('移除高亮勾选',lambda:self.mark(True)))
        self.actions.addWidget(button('清空批改勾选',self.clear))
        self.actions.addWidget(self.caption,1)
        layout.addLayout(self.actions)
        self.panel.filtered.connect(self.update)

    def mark(self,remove=False):
        selected={self.editor.review_rows[i][0] for i in self.panel.selected_rows()}
        if remove: self.keys.difference_update(selected)
        else: self.keys.update(selected)
        self.update()

    def clear(self):
        self.keys.clear()
        self.update()

    def indices(self,visible):
        return sorted(self.rows[key] for key in (self.inside if visible else self.keys))

    def update(self):
        from product_decision_table import decimal_value
        model=self.panel.source
        self.rows={r[0]:i for i,r in enumerate(self.editor.review_rows)}
        self.keys.intersection_update(self.rows)
        allowed=self.panel.proxy.allowed or set()
        self.inside={key for key in self.keys if self.rows[key] in allowed}
        self.positive=sum(1 for r in model.rows if r[0] and (decimal_value(r[4]) or 0)>0)
        text=(f'批改勾选 {len(self.keys):,} · 筛选内 {len(self.inside):,} · 筛选外 {len(self.keys-self.inside):,}'
              f' · 命中 {len(allowed):,} · 全部采用正量 {self.positive:,} 组，发布前另核')
        self.caption.update_text(text)
        self.caption.setToolTip(text)
        if hasattr(self.editor,'scopes'):
            self.editor.scopes.setItemText(5,f'筛选内已勾 {len(self.inside):,} 组')
            self.editor.scopes.setItemText(6,f'全部已勾 {len(self.keys):,} 组（含筛选外）')
