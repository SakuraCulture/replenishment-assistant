"""Scenario assertions for --store-resume-smoke. Synthetic fixtures only."""
from pathlib import Path
from store_resume_evidence import save,documents
from store_resume_smoke import TT,NEW


def no_change(d,before,after,changed=()):
    diff={s:[k for k,v in row.items() if after.get(s,{}).get(k)!=v] for s,row in before.items()
          if s not in changed and row!=after.get(s)}
    d.require(not diff,'非目标店原输入、结果、调整、参数、状态及版本均不变',
              retained=len(set(before)-set(changed)),changed_fields=diff)


def verify_difference(d,before,after):
    from decimal import Decimal
    info=d.u.comparisons[TT]
    save(d.out/'difference.json',info)
    counts={'增加':1,'减少':1,'新增':1,'取消':1}
    d.require(info['counts']==counts,'增加、减少、取消、新增各一款',counts=info['counts'])
    values=[]
    for snapshot,key in [(before,'before'),(after,'after')]:
        entries=snapshot[TT]['automatic']
        q=sum(r[3] for r in entries)
        money=sum(Decimal(str(r[4])) for r in entries)
        totals=info[key]
        d.require((totals['quantity'],Decimal(str(totals['amount'])))==(q,money)
                  and totals['days']==snapshot[TT]['dates'] and totals['days'] and totals['when']!='未留存',
                  '自动建议逐款独立复算与差异汇总相符',stage=key,quantity=q,money=str(money))
        values.append({r[1]:r[3:] for r in entries})
    a,b=values
    d.require(all([q,x]==a[s] and [n,y]==b[s] for _,_,s,_,q,n,x,y in info['changes']),
              '差异四行逐项对应新旧自动明细')
    d.require(info['before']['manual'][0][2]==before[TT]['edits']['0001']['quantity']
              and TT in d.h.preissue_drafts,'原人工调整保留为待核对草稿，不自动沿用')
    d.shot('04-重算结果')
    if d.case=='paid':
        d.next_modal='继续审核本店'
    d.wait(lambda:d.h.daily_desk.execution.difference.isVisible() and
           d.h.daily_desk.execution.difference.isEnabled(),3)
    d.click(d.h.daily_desk.execution.difference)
    d.pump(220)
    if d.case=='paid':
        review=lambda:getattr(d.h,'_daily_product_reviews',{}).get((TT,),{}).get('dialog')
        d.wait(lambda:review() and review().isVisible())
        dialog=review()
        d.pump(360)
        d.shot('04-继续审核本店',dialog)
        d.require('商品决策' in dialog.windowTitle() and list(dialog.codes)==[TT],
                  '从差异弹窗直接继续审核目标店',caption=dialog.windowTitle(),scope=list(dialog.codes))
        dialog.reject()
        d.pump(180)


def ready(d,before,targets=(TT,)):
    h=d.h
    d.shot('03-采用本店资料')
    d.require(d.u.changed==set(targets) and len(h.states)==len(set(before)|set(targets)),
              '本次只采用目标门店，保留其余原件',changed=sorted(d.u.changed))
    d.require(not h.input_dirty and all(h.states[s]['state']!='已完成' for s in targets),
              '变更店原结果不能直接签发，全批未失效')
    if len(targets)==1:
        if d.v.selection()!=list(targets):
            d.select(targets[0])
        d.require(d.v.row_btn.text()=='计算本店','行入口切至计算本店',label=d.v.row_btn.text())
    d.click(d.v.row_btn)
    d.settled()
    d.shot('04-定向计算')
    check_run(d,targets)


def check_run(d,targets):
    h=d.h
    d.require(all(h.states[s]['state']=='已完成' for s in targets)
              and sorted(h.run_codes)==sorted(targets)
              and [sorted(i['codes']) for i in d.report['batches']]==[sorted(targets)],
              '实际计算队列恰为本次所选范围，未重复执行',codes=h.run_codes)


def save_draft(d):
    d.next_modal='save'
    d.click(d.h.save_job_btn)
    d.settled()
    d.require(not d.h.job_dirty,'保存当前草稿完成')
    d.shot('05-已保存本次作业')


def exercise(d):
    from store_recalc import consequences
    h,case=d.h,d.case
    if case=='scheduled':
        from store_resume_platform import scheduled
        scheduled(d)
    else:
        if case in ('axresume','reuse','tampered','restricted'):
            from store_resume_platform import setup
            setup(d)
        d.restore()
    d.shot('01-恢复原作业')
    if case=='full':
        files=['D%02d.xlsx'%n for n in range(1,26)]+[TT+'.xlsx']
        d.files(*files,add=True,finish=False)
        d.click(d.v.calculate)
        d.settled()
        codes=[Path(f).stem for f in files]
        check_run(d,codes)
        d.observe('after')
        d.shot('02-全批完成')
        return
    before=d.observe('before')
    old=documents(h.work_repository.path)
    save(d.out/'documents-before.json',old)
    d.select(TT)
    d.shot('02-仅选目标店')
    updates={TT}
    if case in ('odcMissing','odcForty','odcPaid','odcOnly'):
        from operating_acceptance import update
        update(d,before,old)
        return
    if case in ('reopen','reopenpaid'):
        d.require(len(before)==26 and not d.u.resume and all(s['state']['state']=='已完成' for s in before.values()),
                  '重启读取已保存的26家完成状态，无重复待办理')
        if case=='reopenpaid':
            d.require(TT in d.u.comparisons and TT in h.preissue_drafts and '已确认付款' in str(consequences(h,TT)),
                      '重启保留本店差异、待核调整及原付款')
            d.require(d.v.row_btn.text()=='核对重算差异','重开后可直接查看已保存差异')
            d.click(d.v.row_btn)
        d.require(not d.report['reads'] and not d.report['batches'],'未重读失效原件、未自动重新计算')
        updates=set()
    elif case=='direct':
        d.require(d.v.row_btn.text()=='重新计算本店','已有结果的门店可直接重算')
        d.click(d.v.row_btn)
        d.settled()
        check_run(d,[TT])
        d.require(not d.report['reads'] and not d.u.comparisons[TT]['changes'],
                  '同一冻结资料直接重算，无重读、无商品差异')
        d.shot('03-同一原资料定向重算')
    elif case=='sameclick':
        d.files(NEW)
        ready(d,before)
        prev=d.observe('first')
        d.click(h.nav[0])
        d.pump(320)
        d.select(TT)
        update_and_calculate(d,same=True)
        d.require(d.observe('second')[TT]['automatic']==prev[TT]['automatic']
                  and not d.u.comparisons[TT]['changes'],'同一原件重算未叠加，自动量与金额不变')
    elif case=='oneclick':
        update_and_calculate(d)
    elif case in ('missing','forty','signed','paid','bound','multi','partial','issue','scheduled','two'):
        if case in ('missing','partial','issue'):
            d.require(len(before)==25 and d.v.counts['待获取']==1 and d.v.counts['资料就绪']==25,
                      '原25家已完成，只有塔谈待获取',counts=d.v.counts)
            d.require(len(h.loaded['sales'])==25 and all(not Path(p).exists() for p in h.loaded['sales']),
                      '25家原始路径全部失效')
            d.files('TT001.xlsx')
        elif case=='two':
            d.select('D03',more=True)
            updates.add('D03')
            d.files('两店合表.xlsx')
        else:
            facts=consequences(h,TT)
            d.event('原单与履约',facts=facts)
            if case in ('paid','signed','bound'):
                d.require(d.v.row_btn.text()=='查看原单及重算影响' and 'V001' in str(facts),'查看本店签发原版本')
                d.click(d.v.row_btn)
            if case=='bound':
                d.require('QA-PO-TT001' in str(facts) and 'QA-OBSOLETE' not in str(facts) and
                          '禁止重复下单' in str(facts),'核实当前版本采购关联，排除其他原单的旧PO',facts=facts)
            if case in ('paid','bound'):
                d.require(all(text in str(facts) for text in ('回传','运营签发','库存占用','已确认付款')),
                          '保留回传、运营签发、库存占用和已确认付款，沿原单更正')
            d.files(NEW)
        ready(d,before,sorted(updates))
    elif case in ('legacy','budget'):
        count=sum(1 for p in before.values() if p['state']['state']=='已完成')
        d.require(count==(24 if case=='budget' else 25) and not h.input_dirty,'仅恢复可证实的有效结果',retained=count)
        d.click(d.v.calculate)
        d.settled()
        check_run(d,[TT])
        d.shot('03-旧格式仅算目标店')
    elif case in ('axresume','reuse','tampered','restricted'):
        from store_resume_platform import adopt
        updates=adopt(d,before)
    else:
        from store_resume_interruptions import faults
        updates=faults(d,before)
    after=d.observe('after')
    no_change(d,before,after,updates)
    if case in ('signed','paid','bound','forty','multi','oneclick'):
        verify_difference(d,before,after)
    if case in ('paid','missing','scheduled','multi'):
        save_draft(d)
    afterdocs=documents(h.work_repository.path)
    save(d.out/'documents-after.json',afterdocs)
    d.require(old==afterdocs, '签发及下游履约账簿对比一致', rows={k:v[0] for k,v in old.items()})
    if case=='bound':
        d.require(old['ax_purchase_creates'][0]==27 and old['lifecycle_mappings'][0]>=26 and
                  consequences(h,TT)==facts,'26个聚水潭本地登记、26个有效采购及一份其他订单绑定未变')
    if case in ('paid','bound'):
        d.require(old['warehouse_execution_heads'][0]==26 and old['jst_active'][0]==26
                  and old['lifecycle_versions'][0]==78 and old['jst_reservations'][0]==156,
                  '26仓单、26份分配、78份履约版本与156项库存占用均留存')
    if case=='issue':
        sign_store(d)
    if case=='forty':
        d.require(len(before)==len(after)==40,'40家总范围未缩小')

def sign_store(d):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from daily_review import CHECK
    import openpyxl
    from hashlib import sha256
    h=d.h
    prior={s:h.orders.head(h.job_day,s) for s in h.states}
    d.require(not prior[TT] and sum(bool(x) for x in prior.values())==25,
              '塔谈未签发，原25家已有签发记录')
    d.click(h.nav[3])
    d.pump(450)
    page=h.daily_desk.review
    i=h.overview_codes.index(TT)
    table=page.table
    target=table.model().index(i,CHECK)
    table.scrollTo(target)
    d.pump(180)
    view=h.fixed_overview.view if h.fixed_overview.view.isVisible() else table
    rect=view.visualRect(view.model().index(i,CHECK))
    if not view.viewport().rect().contains(rect.center()):
        raise RuntimeError(('签发行不可见',rect,i))
    QTest.mouseClick(view.viewport(),Qt.MouseButton.LeftButton,pos=rect.center())
    d.pump(280)
    d.require(page.checked_codes()==[TT],'核对与签发页只勾选塔谈',scope=page.checked_codes())
    d.shot('05-仅勾选塔谈签发')
    d.click(page.sign)
    d.pump(380)
    files=list((d.out/'本地签发').glob('*.xlsx'))
    d.shot('07-签发回执')
    current={s:h.orders.head(h.job_day,s) for s in h.states}
    d.require(len(files)==1 and current[TT] and current[TT]['revision']==1 and
              all(current[s]==v for s,v in prior.items() if s!=TT),
              '仅塔谈生成一份签发文件和V001，原25家仓单头及修订未变',
              files=[f.name for f in files])
    wb=openpyxl.load_workbook(files[0],read_only=True,data_only=True)
    try:
        d.require(len(wb.sheetnames)>0,'回读隔离签发Excel',tabs=wb.sheetnames,
                  sha256=sha256(files[0].read_bytes()).hexdigest())
    finally:
        wb.close()
    save(d.out/'signed-local.json',dict(before=prior,after=current,documents=documents(h.work_repository.path)))

def update_and_calculate(d,same=False):
    from PySide6.QtCore import QTimer,Qt
    from PySide6.QtTest import QTest
    from unittest.mock import patch
    menu=d.v.row_menu.menu()
    def choose():
        if not menu.isVisible():
            return
        selected=next(a for a in menu.actions() if a.text()=='更新并重算所选门店')
        d.shot('03-门店操作',menu)
        d.event('选择菜单',item=selected.text())
        QTest.mouseClick(menu,Qt.MouseButton.LeftButton,pos=menu.actionGeometry(selected).center())
    QTimer.singleShot(180,menu,choose)
    QTimer.singleShot(6000,menu,menu.close)
    with patch('work_feedback_ui.choose_workbooks',return_value=[str(d.source/NEW)]):
        d.click(d.v.row_menu)
        d.settled()
    if same:
        d.shot('05-同一文件明确重算')
        d.require([b['codes'] for b in d.report['batches']]==[[TT],[TT]] and
                  len(d.report['reads'])==2 and not d.u.pending and d.h.states[TT]['state']=='已完成',
                  '再次明确更新并重算，同一已采用文件只追加一次目标店计算',batches=d.report['batches'])
    else:
        check_run(d,[TT])
        d.require(len(d.report['reads'])==1 and not d.u.pending,'菜单更新后自动只算目标店')
    d.shot('04-更新并重算完成')
