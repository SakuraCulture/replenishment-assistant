"""Explicit approval for new records inside a manual adjustment."""
from PySide6.QtWidgets import QDialog,QCheckBox,QVBoxLayout
from configuration_ui import fit_dialog
from daily_desk import Brief,row
from strategy_tables import Table,PageBar,title,product,edit
from strategy_adjustment import MODIFY,CREATE,CHECK,SKIP,partition,seal,GROUPS
from ui_controls import label,button
from product_strategies import end_date

class ChooseAdds(QDialog):
    def __init__(self,parent,j,groups):
        super().__init__(parent)
        self.setWindowTitle('核对调整范围与新增期限')
        self.setObjectName('strategyAddConsent')
        main=QVBoxLayout(self)
        lines=sorted(groups[CREATE])
        modify=len(groups[MODIFY])
        main.addWidget(label(f'可修改 {modify:,} 组 · 另有 {len(lines):,} 组没有原策略','consoleHeading'))
        main.addWidget(label('未选入的新增和待核项保留在原作业。要选部分新增，请返回列表勾选后按勾选核对。'))
        self.include=QCheckBox(f'同时新增下列 {len(lines):,} 组，确认使用下方期限' if modify else
                               f'确认新增下列 {len(lines):,} 组并使用下方期限')
        main.addWidget(self.include)
        self.start=edit('年-月-日')
        self.finish=edit('留空为长期')
        self.start.setText(j.start or j.day)
        self.finish.setText('' if j.end=='长期' else j.end)
        main.addLayout(row(label('新增开始日'),self.start,label('截止日（含）'),self.finish,label('修改沿用原设置')))
        self.table=Table(self)
        def values(n):
            r=j.row(n);s,k=r['store'],r['sku']
            def show(key):
                x=r.get(key)
                return str(x) if x is not None and str(x).strip() else '不设置'
            return title(parent.owner.stores,s),s,product(parent.catalog,k),k,show('minimum'),show('maximum')
        self.table.show_rows(('门店','门店编码','商品','商品编码','下限','上限'),lines,values)
        main.addWidget(self.table,1)
        main.addWidget(PageBar(self.table))
        self.tip=Brief()
        main.addWidget(self.tip)
        self.next=button('继续核对',self.proceed,True)
        self.cancel=button('返回调整',self.reject)
        main.addLayout(row(None,self.cancel,self.next))
        def changed(on):
            self.start.setEnabled(on and not j.start)
            self.finish.setEnabled(on and not j.start)
            self.next.setEnabled(on or bool(modify))
            self.next.setText(f'核对修改及新增 {len(lines)+modify:,} 组' if on else
                              f'仅核对修改 {modify:,} 组' if modify else '请先勾选确认新增')
            self.tip.update_text('下一步将按以上范围重新核验。确认保存后才写入。' if on else '默认不新增，待确认项保留在原稿。')
        self.include.toggled.connect(changed)
        changed(False)
        self.period=()
        fit_dialog(self,1050,585)

    def proceed(self):
        if self.include.isChecked():
            try:
                a=end_date(self.start.text().strip())
                b=end_date(self.finish.text().strip())
                if not a or b and b<a:raise ValueError()
                self.period=(a,b)
            except (ValueError,TypeError):
                self.tip.update_text('请填写有效开始日。截止日可留空，填写时不得早于开始日。')
                return
        self.accept()

def choose(parent,snapshot,full,keys):
    groups=partition(snapshot,full,keys)
    if groups[CREATE]:
        d=ChooseAdds(parent,snapshot,groups)
        try:
            if not d.exec():return
            snapshot.new_period=d.period
        finally:d.deleteLater()
    target=groups[MODIFY]|groups[SKIP]
    if snapshot.new_period:target|=groups[CREATE]
    if not target:
        raise ValueError('所选项均待核或同店品另有未选修改，请核对同一店品的全部相关记录。')
    keys=tuple(sorted(target))
    args=parent.build_args(snapshot,keys)
    # Never use a full-batch summary or precomputed procurement figures as subset approval.
    from business_ui import run
    from strategy_analysis import run_review
    frozen=run(parent,lambda progress,cancel:run_review(*args,cancel),(),'重新核对本次实际保存范围')
    if frozen['issues']:raise ValueError(next(iter(frozen['issues'].values())))
    seal(snapshot,frozen,groups,bool(snapshot.new_period))
    return keys,frozen

def show_groups(editor,report):
    totals=report.get('operation_counts',{}) if report else {}
    for key,control in editor.class_buttons.items():
        count=totals.get(key,0)
        control.setEnabled(bool(count) and editor.review is not None and not editor.busy)
        control.setText(f'{key} {count:,}' if report else key+' …')

def buttons(editor,report,keys,eligible,reason,hidden,outside):
    show_groups(editor,report)
    labels=report['operations'] if report else {}
    def describe(ids,prefix,control):
        from collections import Counter
        c=Counter(labels.get(n) for n in ids)
        modify,add,skip=c[MODIFY],c[CREATE],c[SKIP]
        text=(f'修改 {modify:,} · 可选新增 {add:,}' if modify and add else f'核对修改 {modify:,} 组' if modify else f'核对待新增 {add:,} 组' if add else
              f'结束跳过 {skip:,} 组' if skip else '无可办理项')
        control.setText(prefix+text)
        control.setEnabled(bool(modify or add or skip) and not reason and not editor.busy)
        return modify,add,skip
    picked=eligible if editor._view else eligible & set(editor.filtered)
    m,a,s=describe(keys,'全范围 · ' if hidden or len(picked)!=len(keys) else '',editor.save)
    describe(picked,'仅勾选 · ',editor.save_marked)
    editor.save_marked.setVisible(bool(picked) and len(picked)!=len(keys))
    message=(f'全范围 {len(keys):,} · 可先修改 {m:,} · 待确认新增 {a:,} · 自动跳过 {s:,} · 待核 {len(report["issues"]):,}'
             if report else '正在核对原记录')
    if hidden:message+=f' · 隐藏 {hidden:,}'
    if outside:message+=f' · 范围外保留 {outside:,}'
    if report and not (m or a or s):reason=reason or '请点待核查看原因，修正后重新核对'
    if report and not (m or a) and s:reason=reason or '无须写入策略，可确认结束跳过项'
    editor.problem(message+'  |  '+(reason or '待核和暂缓新增均留在原作业'))



def history(parent):
    from strategy_adjustment import receipts,recall
    from strategy_tables import choice
    from business_ui import run
    records=run(parent,lambda progress,cancel:receipts(parent.repo),(),'查调整回执')
    if not records:return parent.message('暂无分批调整回执，历史变更可在「历史变更」查看。')
    d=QDialog(parent)
    d.setObjectName('adjustmentHistory')
    d.setWindowTitle('调整回执 · 按原操作查回')
    layout=QVBoxLayout(d)
    menu=choice([f'{stamp} · 作业 {job[:8]} · 写入 {n} 条 · 当时保留 {left} 行 · {actor}'
                 for token,stamp,actor,job,n,left in records])
    layout.addWidget(menu)
    d.summary=Brief()
    layout.addWidget(d.summary)
    d.table=Table(d)
    layout.addWidget(d.table,1)
    layout.addWidget(PageBar(d.table))
    d.back=button('返回',d.accept)
    layout.addLayout(row(None,d.back))
    def read(i):
        try:
            token=records[i][0]
            rows,a=run(d,lambda progress,cancel:recall(parent.repo,token),(),'核对历史版本')
            d.table.show_rows(('原行','门店编码','商品编码','处理','版本','策略编号或原因'),range(len(rows)),rows.__getitem__)
            d.summary.update_text(f"回执 {token} · 已核对版本 · 新增 {len(a['authorized'])} · 跳过 {len(a['skipped'])} · 当时待核 {a['issues']} · 暂缓新增 {a['withheld']}")
        except Exception as e:
            d.table.show_rows(('待核',),[],lambda k:())
            d.summary.update_text('原回执待核 · '+str(e))
    menu.currentIndexChanged.connect(read)
    read(0)
    fit_dialog(d,1100,620)
    try:d.exec()
    finally:d.deleteLater()
