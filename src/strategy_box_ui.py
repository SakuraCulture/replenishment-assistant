"""Local route review. A view never changes the membership of a plan."""
from collections import Counter
from types import SimpleNamespace

from PySide6.QtWidgets import QDialog,QVBoxLayout,QTextBrowser
from business_ui import run
from configuration_ui import fit_dialog
from daily_desk import row
from strategy_box import basis, diagnose, FILTERS, SMALL
from strategy_sources import capture_editor
from strategy_tables import Table, PageBar, title, fmt, choice, edit
from ui_controls import button, label


def capture(owner, day, stores):
    view=SimpleNamespace(owner=owner,inventory=owner.capture_items)
    return capture_editor(view,SimpleNamespace(day=day,uid='holding-routes-'+day),stores)


def inspect(owner):
    if owner.mode or not owner.manager.data or not owner.browsable:
        raise ValueError('请先打开有效策略并等候仓档就绪。')
    records=dict(owner.lookup)
    if not records:
        raise ValueError('当前筛选没有有效策略。')
    source=capture(owner,owner.day,{s for s,k in records})
    cat=owner.manager.data
    day=owner.day
    from strategy_attainment import local_identity
    def read(progress,cancel):
        merchant=local_identity(owner.repo.path)[0]
        facts=basis(source,records,cat,progress,cancel)
        return facts,{p:diagnose(v,day,facts.get(p,{}),cat.products.get(p[1]),merchant=merchant) for p,v in records.items()}
    facts,rows=run(owner,read,(),'按本地日常资料核对箱规和候选量')
    Review(owner,day,records,facts,rows,cat).exec()


class Review(QDialog):
    def __init__(self,owner,day,entries,facts,rows,cat):
        super().__init__(owner)
        self.owner,self.day,self.entries,self.facts,self.results,self.cat=owner,day,entries,facts,rows,cat
        self.setWindowTitle('箱规与限制原因 · '+day)
        self.setObjectName('boxReview')
        body=QVBoxLayout(self)
        counts=Counter(flag for v in rows.values() for flag in v['flags'])
        self.marked=set()
        self.group=choice(FILTERS)
        self.q=edit('查门店、商品、策略或原因')
        self.size=label('')
        body.addLayout(row(self.group,self.q,self.size,button('返回',self.reject)))
        info=label('   '.join(f'{k} {v:,}' for k,v in counts.items()) or '无已知限制')
        info.setWordWrap(True)
        body.addWidget(info)
        body.addWidget(label('按同一批资料核对。空间不足只是风险，只有原策略版本相同且留存前后候选量才统计实际减量。'))
        self.table=Table(self)
        body.addWidget(self.table,1)
        body.addWidget(PageBar(self.table))
        self.side=QTextBrowser()
        self.side.setMaximumHeight(126)
        body.addWidget(self.side)
        self.upgrade=button('预览改为一箱上限',lambda:self.owner.perform(self.change))
        body.addLayout(row(button('勾选当前筛选',self.mark),self.upgrade,None,label('仅勾选的正上限不足一箱项可调整，停补项保持不变。')))
        self.table.selectionModel().currentChanged.connect(self.detail)
        self.group.currentTextChanged.connect(self.refresh)
        self.q.textChanged.connect(self.refresh)
        self.refresh()
        fit_dialog(self,1370,760)

    def mark(self):
        self.marked.update(self.table.rows.identities)
        self.refresh()

    def change(self):
        from strategy_plan_ui import open_hub
        keys={pair for pair in self.table.rows.identities if pair in self.marked and SMALL in self.results[pair]['flags']}
        if not keys:raise ValueError('请先勾选正上限不足一箱的店品')
        if open_hub(self.owner,selection=keys,one_box=True):self.accept()

    def refresh(self,*_):
        mode=self.group.currentText()
        search=self.q.text().strip().lower()
        keys=[]
        for p,r in self.results.items():
            s,k=p
            kind=self.facts.get(p,{}).get('kind')
            if mode!='全部' and mode not in r['flags'] and mode!=kind and not (mode=='单件' and kind=='空白按1'):
                continue
            if search and search not in (' '.join([s,k,title(self.owner.stores,s),r['why']]+
                    [x['name']+' '+x['product']+' '+x['id'] for x in self.entries[p]])).lower():
                continue
            keys.append(p)
        self.size.setText(f'显示 {len(keys):,} / {len(self.results):,} 组')
        def values(p):
            s,k=p
            r,f=self.results[p],self.facts.get(p,{})
            def limit(name):
                if r.get('limits_pending'):return '待核'
                return r[name] if r[name] is not None else '未设'
            def metric(name):
                return fmt(r[name]) if name in r else '待计算'
            return (title(self.owner.stores,s),self.entries[p][0]['product'],f.get('wh'),f.get('kind'),f.get('step'),
                    r['state'],'、'.join(r['flags']) or '—',limit('low'),limit('high'),f.get('position'),r.get('legal'),
                    metric('before'),metric('after'),metric('reduction'),r['why'],k,s,r['upper_mode'])
        self.side.clear()
        self.table.show_rows(('门店','商品','实际仓','出库类型','有效步长','库存状态','限制与风险','下限','上限','库存位置',
                              '最多可补','原候选','裁剪后','实际减量','原因','商品编码','门店编码','上限方式'),keys,values,self.marked)
        if keys:
            self.table.setCurrentIndex(self.table.rows.index(0,0))
            self.detail()

    def detail(self,*_):
        p=self.table.current()
        if p not in self.results:return
        f,r=self.facts.get(p,{}),self.results[p]
        item=self.cat.products.get(p[1])
        sites='   '.join(f"{wh} 出库 {'空白（按1）' if site.raw.get('出库箱规') in ('',None) else site.raw.get('出库箱规')} · {site.raw.get('商品状态')}" for wh,site in item.sites.items()) if item else '缺仓档'
        self.side.setPlainText('\n'.join([sites+'   本批仓档 '+f.get('version','待核'),
            f"库存 {fmt(f.get('available'))} ＋ 有效在途 {fmt(f.get('transit'))}   下限保障试算 {fmt(r.get('guarantee'))}   预算减量 {fmt(f.get('budget'))}   {r['why']}",
            *[f"{x['name']}  V{x['revision']}  {x['start']} 至 {x['end'] or '长期'}   {x['reason']}   {x['id']}" for x in self.entries[p]]]))
