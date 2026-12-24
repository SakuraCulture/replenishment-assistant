"""Inventory-only controls in the effective strategy view."""
from collections import defaultdict
from functools import partial
from pathlib import Path
import os
from uuid import uuid4

from PySide6.QtWidgets import QDialog,QWidget,QVBoxLayout,QFileDialog,QInputDialog,QMessageBox,QLabel
from business_ui import run
from configuration_ui import fit_dialog
from daily_desk import row,menu_button
from final_list_preparation import captured_results
from runtime_support import checkpoint,Cancelled
from strategy_tables import Table,PageBar,title
from ui_controls import button,label
import strategy_attainment as core
from strategy_fetch import NEW,LOCAL,BLOCK
from work_repository import today


def output(path,r,items,keys,names,view,progress,cancel):
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter
    import re
    path=Path(path)
    tmp=path.with_name('.'+uuid4().hex+'.xlsx')
    book=Workbook(write_only=True)
    def add(sheet,values,header=False):
        cells=[]
        for v in values:
            cell=WriteOnlyCell(sheet,value=v if not isinstance(v,str) else re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f]','',v))
            if isinstance(v,str):
                cell.data_type='s'
            if header:
                cell.font=Font(bold=True,color='FFFFFF')
                cell.fill=PatternFill('solid',fgColor='146D63')
            cells.append(cell)
        sheet.append(cells)
    def tab(name,headers):
        w=book.create_sheet(name)
        w.freeze_panes='C2' if len(headers)>5 else 'A2'
        for i,key in enumerate(headers,1):
            w.column_dimensions[get_column_letter(i)].width=32 if key in ('项目','商品名称','门店','库存时点','原命令','任务号','来源摘要','待核原因','规则版本','辅助提示') else 22
        add(w,headers,True)
        return w
    summary=tab('范围与汇总',['项目','核查结果（只读，不能回填）'])
    summary.column_dimensions['B'].width=74
    by={core.row_key(v):v for v in items}
    counts=core.metrics(items)
    times=sorted({i['at'] for i in items if i['at'] and i['at']!=core.NO_TIME})
    for k,v in [('用途','商品经营策略达成核查 · 库存观察，不含采购精算'),('企业',r['merchant'] or '待核'),('业务日',r['day']),
                ('快照',r['snapshot']),('核对时间',r['stamp']),('库存时点跨度',' 至 '.join(times[::max(1,len(times)-1)]) or '未提供'),
                ('库存时点未知数',sum(i['at']==core.NO_TIME for i in items)),('导出范围',view),('导出行数',len(keys)),
                ('范围门店',counts['shops']),('范围总数',counts['total']),('已知数',counts['known']),('合计达成',counts['met']),('已达成',counts['normal']),('箱规适配达成',counts['adapted']),
                ('未达下限',counts['low']),('超出上限',counts['high']),('资料待核',counts['pending']),
                ('已知达成率',counts['rate']),('资料覆盖率',counts['coverage']),('已知率分母','已知组合，覆盖率分母为范围总数')]:
        add(summary,[k,v])
    for unit,(lo,hi) in counts['units'].items():add(summary,['下限缺口 / 超上限 · '+unit,str(lo)+' / '+str(hi)])
    heads=['门店编码','商品编码','门店','商品名称','单位','有效下限','有效上限','可用库存','有效在途','库存位置','达成状态',
        '下限缺口','超出上限','待核原因','辅助提示','来源','库存时点','原命令','任务号','来源摘要','规则版本','上次位置（仅参考）',*core.PACK_COLUMNS.values()]
    complete=tab('店品达成',heads)
    issues=tab('资料待核',heads)
    records=tab('更新记录',['门店编码','业务日','批次','处理方式','结果','原命令','任务号','备注'])
    try:
        for i,k in enumerate(keys):
            if i%250==0:
                checkpoint(cancel)
                progress(f'写入只读依据 {i:,} / {len(keys):,}')
            v=by[k]
            def field(name):
                if name in ('low','high') and v[name] is None:return '未设置'
                if name=='gap' and v['low'] is None or name=='over' and v['high'] is None:return '未设置'
                return v[name] if v[name] is not None else '待核'
            data=[*k,title(names,k[0]),v['product'],v['unit'],*(field(a) for a in
                   ('low','high','available','transit','position','state','gap','over','issue','flags','source','at','command','task','proof','rules')),v['prior'],*(v.get(t) for t in core.PACK_COLUMNS)]
            add(complete,data)
            if v['state']==core.UNKNOWN:add(issues,data)
        for s in sorted({s for s,k in keys}):
            u=r['updates'].get(s,{})
            add(records,[s,r['day'],u.get('run',''),u.get('action','本地读取'),u.get('state',''),u.get('command',''),u.get('task',''),u.get('message','')])
        book.save(tmp)
        checkpoint(cancel)
        os.replace(tmp,path)
    finally:
        book.close()
        tmp.unlink(missing_ok=True)


class Bar(QWidget):
    def __init__(self,owner):
        super().__init__(owner)
        self.m=owner
        self.busy=False
        self.items=[]
        self.data={}
        self.buttons={}
        v=QVBoxLayout(self)
        v.setContentsMargins(0,0,0,0)
        v.setSpacing(3)
        def opt(text,fn,primary=False):
            b=button(text,lambda *_:self.invoke(fn),primary)
            self.buttons[text]=b
            return b
        self.title=label('')
        self.title.setWordWrap(True)
        v.addWidget(self.title)
        self.cards={k:opt(k,partial(self.filter,k)) for k in core.STATES}
        v.addLayout(row(*self.cards.values(),opt('清除状态筛选',lambda:self.filter('全部')),None,
                    opt('刷新本地显示',owner.reload),menu_button('依据与记录',[
                    ('按门店、商品和原因汇总',lambda:self.invoke(self.groups)),
                    ('当前门店核对来源',lambda:self.invoke(self.sources)),
                    ('更新记录与历史快照',lambda:self.invoke(self.history))])))
        v.addLayout(row(*(opt(k,partial(self.request,k),j==0) for j,k in enumerate(
            ('一键更新达成情况','更新勾选门店','仅补取缺失资料'))),
            opt('查看未达成明细',lambda:self.filter(core.PARTIAL)),
            opt('导出达成情况',self.export),None))

    def filter(self,key):
        self.m.group.setCurrentText(key)

    def invoke(self,op):
        if self.busy or not self.m.ready or self.m.mode!=0:return
        self.busy=True
        try:op()
        except Cancelled:self.m.message('已停止等待，已登记的请求按原编号核对。')
        except Exception as e:self.m.message('未办完 · '+str(e)[:180])
        finally:self.busy=False

    def render(self):
        m=self.m
        stores=set(m.store_set)
        skus=set(m.sku_set)
        self.items=[x for x in m.stock['rows'] if (not stores or x['store'] in stores) and (not skus or x['sku'] in skus)]
        self.data={core.row_key(v):v for v in self.items}
        c=self.metrics=core.metrics(self.items)
        count=len({v['store'] for v in self.items if v['state']==core.UNKNOWN})
        times=sorted({i['at'] for i in self.items if i['at'] and i['at']!=core.NO_TIME})
        timed=(times[0][11:19]+' 至 '+times[-1][11:19]) if times else '未知'
        if times and any(i['at']==core.NO_TIME for i in self.items):timed+=' · 部分未知'
        self.title.setText(f"更新范围 {c['shops']} 店 / {c['total']:,} 组合   已知达成率 {c['rate']}（{c['met']:,}/{c['known']:,}）"
                           f"   资料覆盖率 {c['coverage']}   待核 {count} 店 / {c['pending']:,} 组合   库存时点 {timed}")
        if self.items:
            only=sum(v['low'] is None and v['high'] is not None for v in self.items)
            stops=sum(v['high']==0 for v in self.items)
            self.title.setText(self.title.text()+f'   仅设上限 {only:,} · 停补 {stops:,}（可重叠）')
        for state,key in zip(core.STATES,('normal','low','high','pending','adapted')):
            self.cards[state].setText(f'{state} {c[key]:,}')
        for action in ('一键更新达成情况','更新勾选门店','仅补取缺失资料'):
            self.buttons[action].setEnabled(m.day==today() and not m.host.readonly and bool(self.data))
        if m.group.currentText()==core.PARTIAL and not m.lookup and c['pending']:
            self.title.setText(self.title.text()+'   当前未发现差额，仍有待核组合')

    def request(self,mode):
        m=self.m
        selected=set(self.data)
        if mode=='更新勾选门店':
            selected&=m.ticked
            if not selected:return m.message('请先在业务范围内勾选门店或店品，不会自动更新全部。')
        stores={s for s,k in selected}
        proposal=run(self,partial(core.prepare,products=set(m.sku_set)),(m.repo,m.stock,mode,stores),'核对本地依据与原任务')
        if not proposal:return m.message('当前无可补取的库存缺项。规则、单位或授权问题请到对应入口核对。')
        clean={s:x for s,x in proposal.items() if x['action']!=BLOCK}
        hidden=len((m.ticked&set(self.data))-set(m.lookup))
        outside=len(m.ticked-set(self.data))
        dlg=QDialog(self)
        dlg.setObjectName('attainmentConfirm')
        dlg.setWindowTitle(mode+' · 核对范围')
        box=QVBoxLayout(dlg)
        extra=sum(i['total'] for i in clean.values())
        msg=label(f'本次核对 {len(clean)} 店 · {extra:,} 个有效店品 · 新取 {sum(v["action"]==NEW for v in clean.values())} 店 · '
                  f'暂不可办 {len(proposal)-len(clean)} 店\n筛选外勾选 {hidden} 行随范围办理，业务范围外 {outside} 行排除。'
                  '按店取资料，核对本范围内该店全部有效商品。只核库存，不精算、不生成订单。')
        msg.setWordWrap(True)
        box.addWidget(msg)
        table=Table(dlg)
        table.show_rows(('门店','店码','店内组合','库存缺项','处理方式','说明','原请求','原任务'),proposal,
            lambda s:(title(m.stores,s),s,*(proposal[s][k] for k in ('total','missing','action','detail','command','task'))))
        box.addWidget(table,1)
        box.addWidget(PageBar(table))
        accept=button('确认更新',dlg.accept,True)
        accept.setEnabled(bool(clean))
        box.addLayout(row(button('返回',dlg.reject),None,accept))
        fit_dialog(dlg,1160,580)
        try:
            if dlg.exec() and clean:self.perform(mode,clean)
        finally:dlg.deleteLater()

    def perform(self,mode,scope,*,prefer=False):
        m=self.m
        host=m.host
        if host.readonly or host.closing:raise ValueError('当前不能更新')
        current=captured_results(host.results,tuple(host.results)) if m.day==host.job_day and not host.input_dirty else {}
        old=m.stock
        pos=m.table.position()
        try:
            updated=run(self,partial(core.update,preference=prefer),
                        (m.repo,old,mode,scope,host.aoxiang_workflows,m.manager.data,current),'核实库存与原任务')
        except Exception:
            m.reload()
            raise
        if m.mode!=0 or m.day!=updated['day'] or m.stock is not old or updated.get('changed'):
            m.reload()
            return
        m.stock=updated
        m.data={core.row_key(v):dict(v,new=(v['low'],v['high'])) for v in updated['rows']}
        m.render()
        m.table.restore(pos)
        m.message('库存核查已记录 · '+updated['run'][:10]+'，资料待核请看原因，接续时点击「仅补取缺失资料」。本次未做采购精算。')

    def export(self):
        m=self.m
        choice,ok=QInputDialog.getItem(self,'导出达成情况','选择只读导出范围',
                [f'更新范围全部 {len(self.items):,} 行',f'当前明细 {len(m.lookup):,} 行，含全部页'],0,False)
        if not ok:return
        keys=list(m.lookup if choice.startswith('当前') else self.data)
        self.write(m.stock,self.items,keys,choice)

    def write(self,report,items,keys,view):
        dest=QFileDialog.getSaveFileName(self,'导出只读达成结果','库存达成核查-'+report['day']+'.xlsx','Excel (*.xlsx)')[0]
        if not dest:return
        run(self,output,(dest,report,items,keys,self.m.stores,view),'导出达成核查')
        self.m.message(f'已导出 {len(keys):,} 行 · {dest}')

    def groups(self):
        d=QDialog(self)
        d.setWindowTitle('按门店、商品或待核原因查看')
        from strategy_tables import choice
        axis=choice(('门店','商品','原因'))
        grid=Table(d)
        def fill(*_):
            grouped=defaultdict(list)
            for k in self.m.lookup:
                v=self.data[k]
                grouped[[v['store'],v['sku'],v['issue'] or v['state']][axis.currentIndex()]].append(v)
            rows={}
            for k,items in grouped.items():
                q=core.metrics(items)
                rows[k]=(k,q['total'],q['rate'],q['coverage'],q['low'],q['high'],q['pending'],
                         '、'.join(f'{unit} 缺 {a} 超 {b}' for unit,(a,b) in q['units'].items()))
            grid.show_rows(('分组','店品数','已知达成率','资料覆盖率','未达下限','超出上限','待核','按单位汇总'),rows,rows.get)
        axis.currentIndexChanged.connect(fill)
        box=QVBoxLayout(d)
        box.addWidget(axis)
        box.addWidget(grid,1)
        box.addWidget(PageBar(grid))
        box.addWidget(button('返回',d.accept))
        fill()
        fit_dialog(d,960,580)
        d.exec()
        d.deleteLater()

    def sources(self):
        m=self.m
        pair=m.table.current()
        if not pair:return m.message('请先选中店品行。')
        s=pair[0]
        options=m.stock['options'].get(s,())
        if not options:return m.message('暂无可信来源。请核对门店与账号，或仅补取缺失资料。')
        previous=m.stock['updates'].get(s,{})
        if previous and previous.get('state')!='已核实':raise ValueError('请先沿原任务处理本店，旧资料仅作参考')
        options=list(options)
        selected,ok=QInputDialog.getItem(self,'核对本店来源 · '+s,'按店采用，记录本次选择。仅选择可确认的依据',
                [f"{i+1} · {v['label']} · {v['at'] or core.NO_TIME} · {v['number']} · {v['sha'][:12]}" for i,v in enumerate(options)],0,False)
        if not ok:return
        opt=options[int(selected.split()[0])-1]
        self.perform('手工核对本店来源',{s:dict(action='指定本店依据',store=s,chosen=opt['key'],mapping=m.stock['allowed'][s],
                   task=opt['task'],command=opt['command'],state='已核实',message='人工核对来源')},prefer=True)

    def history(self):
        m=self.m
        records=core.history(m.repo.path,m.stock['merchant'],m.day)
        if not records:return m.message('本日无达成更新记录。历史依据需要当时留存的快照。')
        selected,ok=QInputDialog.getItem(self,'达成记录 · '+m.day,'完整快照可打开。未完成的批次沿原任务补取',
            [f"{i+1} · {at} · {mode} · {uid[:10]} · "+('完整快照' if ready else '待接续')
                for i,(uid,at,mode,ready) in enumerate(records)],0,False)
        if not ok:return
        uid=records[int(selected.split()[0])-1][0]
        def read(progress,cancel):
            return core.load(m.repo,m.day,None,{},progress,cancel,snapshot=uid)
        report=run(self,read,(),'核对留存快照')
        d=QDialog(self)
        d.setWindowTitle('达成记录 · 只读 · '+uid)
        box=QVBoxLayout(d)
        t=Table(d)
        items=report['rows']
        t.show_rows(('店码','商品编码','位置','达成','缺口','超额','原任务','原因'),range(len(items)),
                    lambda i:tuple(items[i][k] for k in ('store','sku','position','state','gap','over','task','issue')))
        box.addWidget(t,1)
        box.addWidget(PageBar(t))
        box.addLayout(row(button('返回',d.accept),None,button('导出原快照',lambda:self.write(report,items,[core.row_key(i) for i in items],'原快照'))))
        fit_dialog(d,1100,620)
        d.exec()
        d.deleteLater()
