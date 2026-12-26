"""Faults exclusively for the validated offline QA87 transport.

Only constrain available resources, delay real transactions, or wait for
an external observer at a durable boundary. Never inject business success.
"""
import json
import os
import time
import threading
from contextlib import contextmanager
from unittest.mock import patch


def inject(a,stack):
    tag=a.spec['prep_fault']
    assert a.spec['live_platform'] is False and a.spec['synthetic'] is True
    assert a.path.resolve()==a.root/'settings/workbench.sqlite3'
    counter=0
    def write(event,**fields):
        row=dict(tag=tag,pid=os.getpid(),event=event,clock=time.perf_counter_ns(),wall=time.time_ns(),**fields)
        with (a.root/'signals.jsonl').open('a',encoding='utf8') as f:
            f.write(json.dumps(row,ensure_ascii=False)+'\n')
    def hold(edge,**kw):
        write('edge',edge=edge,**kw)
        threading.Event().wait(75)
        raise TimeoutError('未取得隔离观察器回应')
    if tag=='saved37':
        from scheduled_replenishment import Repository
        save=Repository.save_value
        def watch(repo,rid,name,*args,**kw):
            nonlocal counter
            out=save(repo,rid,name,*args,**kw)
            if rid==a.spec['prep_probe'] and name.startswith('result:'):
                counter+=1
                write('committed',rid=rid,name=name,n=counter)
                if counter==37:hold('after37',rid=rid,name=name)
            return out
        stack.enter_context(patch.object(Repository,'save_value',watch))
        return
    if tag=='result-before' or tag=='result-after' or tag=='commit-slow':
        import manual_checkpoint as mc
        real=mc.transaction
        @contextmanager
        def transaction(path,*args,**kw):
            nonlocal counter
            stage=kw.get('operation')
            with real(path,*args,**kw) as db:
                yield db
                if stage=='daily.result' and tag.startswith('result-'):
                    counter+=1
                    if counter==2 and tag=='result-before':hold('before2',stage=stage)
                if tag=='commit-slow' and stage in ('daily.input','daily.result') and counter<4:
                    counter+=1
                    write('delay',stage=stage,n=counter)
                    time.sleep(.43)
            if stage=='daily.result' and tag.startswith('result-'):
                write('committed',n=counter,stage=stage)
                if counter==2 and tag=='result-after':hold('after2',stage=stage)
        stack.enter_context(patch.object(mc,'transaction',transaction))
        if tag!='commit-slow':return
    if tag in ('offset','floors','commit-slow','queue-volume','queue-age'):
        from host_admission import Lease,MIB
        from prep_budget import Capacity
        reserve=Lease.reserve
        started=[]
        ids={}
        sampling=[]
        def take(lease,request,system,**kw):
            if lease.kind!='store':return reserve(lease,request,system,**kw)
            if not started:started.append(time.perf_counter())
            age=time.perf_counter()-started[0]
            if lease not in ids:ids[lease]=len(ids)+1
            if tag=='offset':request=max(request,3072*MIB)
            label='real'
            def sample():
                nonlocal label,age
                if not sampling:sampling.append(time.perf_counter())
                age=time.perf_counter()-sampling[0]
                limits=dict(system() or {})
                if tag=='offset' and age<8:
                    shift=len(sampling)>1
                    if ids[lease]>1 and not shift:sampling.append(time.perf_counter())
                    # App sees the first reservation throughout. A separate
                    # process reading is intentionally earlier than the OS sample.
                    label='host-and-process' if shift else ('process-only' if ids[lease]>1 else 'initial')
                    cap=(5632-(1024 if shift else 0))*MIB
                    key='physical_available_bytes'
                    if limits.get(key)!=None:limits[key]=min(limits[key],cap+1536*MIB)
                    if limits.get('commit_limit_bytes')!=None and limits.get('commit_total_bytes')!=None:
                        limits['commit_limit_bytes']=min(limits['commit_limit_bytes'],limits['commit_total_bytes']+cap+1024*MIB)
                elif tag=='floors':
                    if age<2:label='physical';limits['physical_available_bytes']=0
                    elif age<4:label='commit';limits.update(commit_limit_bytes=1,commit_total_bytes=1)
                    elif age<6:label='unknown';return {}
                return limits
            if tag.startswith('queue-') and age<3:
                if not queue.amount:queue.reserve((180 if tag=='queue-volume' else 1)*MIB,system)
            elif tag.startswith('queue-'):
                queue.close()
            was=bool(lease.amount)
            reason=reserve(lease,request,sample,**kw)
            write('reserve',request=ids[lease],age=age,first=not was,label=label,
                  process_growth=1024*MIB if label in ('process-only','host-and-process') else 0,
                  why=reason,bytes=request,details=lease.sample,ahead=kw.get('speculative'))
            return reason
        if tag.startswith('queue-'):
            queue=Lease('queued')
            stack.callback(queue.close)
        stack.enter_context(patch.object(Lease,'reserve',take))
        finish=Capacity.done
        def done(self,store):
            key=ids.get(self.tickets.get(store))
            finish(self,store)
            write('done',request=key,store=store)
        stack.enter_context(patch.object(Capacity,'done',done))
        return
    raise ValueError('未知隔离注入点')


def resume(a):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QInputDialog,QMenu
    from daily_continuity_smoke import require,visible
    from reuse_ui_smoke import press,modal
    from preparation_smoke import observe
    h=a.win
    def choose(d):
        require(isinstance(d,QInputDialog),'恢复选择')
        a.shot(d,'原任务及已保存范围')
        a.mark('核对恢复原号',choice=d.textValue())
        QTest.keyClick(d,Qt.Key.Key_Return)
    def menu(d):
        require(isinstance(d,QMenu),'文件操作')
        act=next(t for t in d.actions() if t.text()=='恢复中断计算')
        point=d.actionGeometry(act).center()
        a.mark('恢复计算菜单',act.isEnabled() and d.rect().contains(point),item=act.text())
        modal(a,lambda:QTest.mouseClick(d,Qt.MouseButton.LeftButton,pos=point),choose)
    modal(a,lambda:press(a,h,'文件操作'),menu,menu=True)
    a.wait(lambda:not h.worker and h.loaded and getattr(h,'_manual_calculation',None),'查回原结果',90)
    expected=a.spec['expect_ready']
    a.mark('工作台恢复已完成门店',len(h.results)==expected,
           done=list(h.results),scope=h.run_codes,status=h.status.text())
    a.shot(h,'仅继续未完成门店')
    left=a.sample['stores']-expected
    if left:
        a.press(a.wait(lambda:visible(h,f'继续本轮已停止的 {left} 家'),'继续剩余'))
        observe(a)
    a.wait(lambda:not h.worker and len(h.results)==a.sample['stores'],'全部完成')
    a.press(h.save_job_btn)
    a.wait(lambda:not h.job_dirty and h.saved_time,'原计算保存')
    a.shot(h,'接续结果')
