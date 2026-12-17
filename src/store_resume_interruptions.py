"""Isolated fault injection for the store-update GUI regression, no production path."""
import os
import threading
from unittest.mock import patch
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from store_resume_evidence import save
from store_resume_smoke import TT, NEW
from store_resume_cases import ready,no_change


def fault_gate(d,stage):
    # An outside QA driver may stop its own process here. Nothing in the
    # application initiates process termination.
    p=d.out/'gate.json'
    save(p.with_suffix('.tmp'),dict(point=stage,pid=os.getpid(),parent=os.getppid(),
                                   day=d.h.job_day,before=len(d.h.states)))
    p.with_suffix('.tmp').replace(p)
    if not threading.Event().wait(45):
        raise RuntimeError('未执行外部中断，不能将本次计为强退验收')


def held(d,before):
    import store_inputs
    h=d.h
    started=threading.Event()
    release=threading.Event()
    original=store_inputs.checked_files
    def pause(*a,**kw):
        started.set()
        if not release.wait(20):
            raise TimeoutError('测试闸门未释放')
        yield from original(*a,**kw)
    with patch.object(store_inputs,'checked_files',pause):
        try:
            if d.case=='repeat':
                d.files('TT001.xlsx',add=True,finish=False)
                d.click(h.load_btn)
            else:
                d.files('TT001.xlsx',finish=False)
            d.wait(started.is_set)
            d.pump(140)
            d.shot('03-正在检查')
            if d.case=='repeat':
                for i in range(3):
                    d.event('再次点击检查',enabled=h.load_btn.isEnabled())
                    QTest.mouseClick(h.load_btn,Qt.MouseButton.LeftButton)
                d.pump(560)
                d.require(len(h.production_tasks.items)==1 and h.worker,'三次重复点击与自动检查没有额外任务')
            elif d.case=='switch':
                d.nav('product-catalog')
                d.require(h.sections.currentIndex()!=1 and h.worker,'检查期间正常进入商品目录')
                d.shot('04-切换到商品目录')
            elif d.case=='cancel':
                d.click(h.cancel_btn)
            elif d.case=='late':
                # Simulate a later file-selection event while the earlier worker is suspended.
                h.sales.add_paths([str(d.source/NEW)])
                d.event('注入后到的文件选择事件',selected=NEW)
                d.pump(560)
            else:
                raise AssertionError(d.case)
        finally:
            release.set()
        d.settled()
    if d.case=='switch':
        d.require(h.sections.currentIndex()!=1,'后台完成未抢回当前页')
        d.nav('daily')
        d.shot('05-返回查看采用结果')
    if d.case in ('late','cancel'):
        no_change(d,before,d.observe('stale'))
        d.require(not d.u.busy and not d.u.changed and h.production_tasks.items[0].state=='CANCELLED',
                  '取消或过期回执没有替换原快照')
        d.shot('04-未采用旧结果')
        if d.case=='cancel':return set()
        d.click(h.load_btn)
        d.settled()
        d.require(d.v.records[TT]['day']=='2026-12-17','采用新选择原件，未被旧结果覆盖')
    else:
        d.require(len(d.report['reads'])==1 and len(h.production_tasks.items)==1,'检查一次，采用一次',
                  reads=d.report['reads'])
    ready(d,before)
    return {TT}


def faults(d,before):
    import store_inputs,store_apply
    from store_update_log import Receipt
    h=d.h
    case=d.case
    if case in ('readstop','mergestop'):
        if case=='readstop':
            def interrupt(*a,**kw):
                fault_gate(d,'已接收，正在读取文件')
            d.patches.enter_context(patch.object(store_inputs,'checked_files',interrupt))
        else:
            publish=store_apply._publish
            def interrupt(*a,**kw):
                publish(*a,**kw)
                fault_gate(d,'已在内存合并，未写成功回执')
            d.patches.enter_context(patch.object(store_apply,'_publish',interrupt))
        d.files('TT001.xlsx',finish=False)
        d.shot('03-受理后中断')
        d.wait(lambda:False,seconds=58)
        raise AssertionError('强退未执行')
    if case in ('readrestart','mergerestart','swap'):
        kind='readstop' if case in ('readrestart','swap') else 'mergestop'
        import json
        prior=json.loads((d.root/kind/'before.json').read_text('utf-8'))
        no_change(d,prior,before)
        previous=d.u.resume
        d.require(previous and d.v.calculate.text()=='继续上次检查' and TT not in before,
                  '重启显示未完成的原检查，25家原结果完整',receipt=previous)
        d.click(d.v.calculate)
        d.settled()
        receipt=Receipt(h) if case=='swap' else None
        if case=='swap':
            d.require(not d.u.changed and '已变化' in d.u.note,'中断期间同路径文件被替换，拒绝自动采用')
            d.shot('03-重开拒绝被换原件')
            return set()
        saved=json.loads(next((d.root/'settings/daily-input-updates').glob('*.json')).read_text('utf-8'))
        d.require(saved['id']==previous['id'] and saved['attempt']!=previous['attempt'] and
                  saved['phase'].startswith('已采用') and len(d.report['reads'])==1,
                  '同一原操作接续一次，采用成功有本地回执',receipt=saved)
        ready(d,before)
        return {TT}
    if case in ('repeat','switch','late','cancel'):
        return held(d,before)
    if case=='rollback':
        original=Receipt.write
        def broken(self,phase,**data):
            if phase.startswith('已采用'):
                raise OSError('注入采用回执写入失败')
            return original(self,phase,**data)
        with patch.object(Receipt,'write',broken):
            d.files('TT001.xlsx')
        d.shot('03-原快照回滚')
        no_change(d,before,d.observe('rollback'))
        d.require(TT not in h.states and TT not in h.store_widgets and TT not in h.loaded['stores']
                  and h.production_tasks.items[0].state=='FAILED','合并异常回滚且后台不显示成功')
        d.select('file:'+str(d.source/'TT001.xlsx'))
        d.click(d.v.row_btn)
        d.settled()
        ready(d,before)
        return {TT}
    if case=='duplicate':
        d.files('TT001.xlsx',NEW)
        d.require(len(d.u.choices)==2 and not d.u.changed and h.production_tasks.items[0].state=='REVIEW',
                  '同店两份资料待选择，未合计且未提前采用')
        no_change(d,before,d.observe('duplicate'))
        d.select('file:'+str(d.source/NEW))
        d.shot('03-重复待选择')
        d.click(d.v.row_btn)
        d.settled()
        d.require(d.v.records[TT]['day']=='2026-12-17' and not d.u.pending and not d.u.errors,
                  '仅采用已选择的新文件，另一份未混入')
        ready(d,before)
        return {TT}
    if case=='fixfile':
        path=str(d.source/'TT001_更新D03.xlsx')
        d.require(d.u.retry[path]['codes']==[TT] and '门店编码不一致' in d.u.errors[path]
                  and not d.u.resume,'重开保留原店范围及失败原因')
        d.select('file:'+path)
        d.click(d.v.row_btn)
        d.settled()
        no_change(d,before,d.observe('retry'))
        d.require(not d.u.changed and h.production_tasks.items[0].state=='REVIEW',
                  '重开后重试仍拒绝把D03错用为塔谈')
        d.select(TT)
        d.files(NEW)
        d.require(not d.u.errors and not d.u.retry and not d.u.pending and 'file:'+path not in d.v.records,
                  '重选正确文件后之前的失败项不再阻塞')
        ready(d,before)
        return {TT}
    if case in ('independent','conflict'):
        d.select('D03',more=True)
        d.files('TT001_明细冲突.xlsx' if case=='conflict' else 'TT001_损坏.xlsx','TT001_更新D03.xlsx')
        d.require(all(v['codes']==[TT] for v in d.u.retry.values()),'失败重试范围排除已采用的D03')
        if case=='conflict':
            d.require('同店商品明细冲突' in d.u.note,'同店同款不同库存冲突，不叠加、不替换原件')
        d.require(d.u.changed=={'D03'} and len(d.u.errors)==1 and
                  h.production_tasks.items[0].state=='PARTIAL','异常文件独立待核，另一家正常采用')
        d.select('D03')
        ready(d,before,['D03'])
        d.require(h.states[TT]['state']=='已完成' and d.u.errors,'另一家完成重算，错误行仍在')
        return {'D03'}
    inputs={'broken':('TT001_损坏.xlsx','保留'),'wrong':('TT001_更新D03.xlsx','门店编码不一致'),
            'outside':('TT001_混入其他门店.xlsx','计划外门店')}
    if case not in inputs:
        raise ValueError(case)
    path,msg=inputs[case]
    d.files(path)
    d.require(msg in d.u.note and path in d.u.note and TT in d.u.note and
              '保留' in d.u.note and not d.u.changed and h.production_tasks.items[0].state=='REVIEW',
              '失败原因、原件、目标店、未替换和后续入口明确',message=d.u.note)
    d.select('file:'+str(d.source/path))
    d.shot('03-未采用原因与重试入口')
    if case=='wrong':
        from store_resume_cases import save_draft
        save_draft(d)
    return set()
