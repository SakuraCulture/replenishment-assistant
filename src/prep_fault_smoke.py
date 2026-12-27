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
    if tag=='dimensions':
        dimensions(stack,write,a)
        return
    if tag in ('exit-worker','stop-read','stop-core'):
        from functools import partial
        import prep_timing,scheduled_reads
        require_for_test(a.root,tag)
        module=scheduled_reads if tag=='stop-read' else prep_timing
        field='prepare' if tag=='stop-read' else 'timed_store'
        hook=patch.object(module,field,partial(child_edge,a.root,os.getpid(),tag))
        hook.start()
        a.restore_edge=hook.stop
        stack.callback(hook.stop)
        return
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


def dimensions(stack,write,a):
    """Observe real admission without changing decisions. Test malformed descriptors separately."""
    from prep_policy import bounded,independent
    from scheduled_execution import PendingInputs
    for rows,columns,n in ((0,1,0),(1,1,1),(1,0,0),(1,64,1),(1,65,0),
                            (20000,64,20000),(20001,64,0),(-1,53,0),(1,-2,0),
                            (1,None,0),(None,1,0),(True,1,0),(1,False,0)):
        actual=bounded([(rows,columns)])
        write('case',source='隔离描述',rows=rows,columns=columns,expected=n,actual=actual)
        assert actual==n
    for items,n in (([],0),([(1,1),(19999,63)],20000),([(1,65),(1,2)],0),
                    ([(10001,1),(10000,1)],0)):
        actual=bounded(items)
        write('case',source='隔离多表描述',items=items,expected=n,actual=actual)
        assert actual==n
    code='QA87001'
    for choice,scope in (({},set()),({}, {code}),({'mode':'active','use':'daily'},{code}),
                         ({'mode':'shadow','use':'daily','ref':1},{code}),
                         ({'mode':'active','use':'daily','ref':1},{code,'QA87002'})):
        n=independent(a.path.parent,code,{'sample':'test'},{'sample':scope},{'sample':choice},'daily')
        write('case',source='隔离归属',scope=sorted(scope),choice=choice,expected=0,actual=n)
        assert not n
    original=PendingInputs.configure
    def schedule(pending,*args,**kwargs):
        value=original(pending,*args,**kwargs)
        write('scheduled',files=pending.files,dimensions=pending.dimensions,sizes=pending.sizes,
              repeated=sorted(pending.repeated),fast=pending.fast,pinned=pending.pinned,
              effective=pending.effective_sizes)
        return value
    stack.enter_context(patch.object(PendingInputs,'configure',schedule))
    a.dimensions_report=write


def require_for_test(root,kind):
    meta=json.loads((root/'qa-daily-87.json').read_text('utf8'))
    if not (meta['synthetic'] is True and meta['live_platform'] is False and meta['prep_fault']==kind
            and root.is_absolute() and root.resolve()==root
            and (root/'synthetic.json').is_file() and kind in ('exit-worker','stop-read','stop-core')):
        raise RuntimeError('需要原隔离试验资料')


def child_edge(root,owner,kind,*args):
    import multiprocessing
    import prep_timing,scheduled_reads
    from operating_data.blocks import Reader
    require_for_test(root,kind)
    parent=multiprocessing.parent_process()
    if not parent or parent.pid!=owner or os.getpid()==owner:
        raise RuntimeError('必须为原验收进程的隔离计算子进程')
    reading=kind=='stop-read'
    code=args[0].store if reading else args[1]
    calculate=scheduled_reads.prepare if reading else prep_timing.timed_store
    if code!='QA87002':
        return calculate(*args)
    obj,field=(Reader,'sealed') if reading else (prep_timing,'core')
    real=getattr(obj,field)
    def edge(*a,**kw):
        flag=root/'edge.json'
        if not flag.exists():
            from aoxiang_directory import atomic_json
            atomic_json(flag,dict(tag=kind,store=code,worker=os.getpid(),owner=owner,clock=time.perf_counter_ns()))
            if kind=='exit-worker':
                # This child owns no DB writes, and only runs in the isolated fixture.
                os._exit(72)
            time.sleep(2.7)
        return real(*a,**kw)
    with patch.object(obj,field,edge):
        return calculate(*args)


def through_failure(a):
    from daily_continuity_smoke import visible
    h=a.win
    f=a.root/'edge.json'
    kind=a.spec['prep_fault']
    a.wait(lambda:f.is_file() or not h.worker,'模拟条件达到',40)
    if not f.is_file():
        raise AssertionError(('未触发',kind,h.status.text(),h.states))
    record=json.loads(f.read_text('utf8'))
    if kind!='exit-worker':
        if h.pages.currentIndex()!=2:a.press(h.nav[2])
        a.press(a.wait(lambda:visible(h,'停止剩余任务'),'原位停止',4))
        record['request_ns']=time.perf_counter_ns()
    a.wait(lambda:not h.worker,'安全停止',70)
    a.restore_edge()
    a.shot(h,'保留已完成门店')
    # A disk-backed view retains just its most recently selected store.
    # Verify the committed record and the entire reloaded result, not the
    # lifetime of that one cache slot. In-memory results must stay identical.
    def receipt(key):
        from manual_checkpoint import Reference
        from contextlib import closing
        import work_repository
        ref=getattr(h.results,'refs',{}).get(key)
        if not isinstance(ref,Reference) or key in getattr(h.results,'overrides',{}):
            return None
        assert ref.name=='result:'+key
        with closing(work_repository.read_connection(ref.path)) as db:
            row=db.execute('SELECT rowid,digest FROM manual_values WHERE run_id=? AND name=?',
                           (ref.run,ref.name)).fetchone()
        assert row and row[1]==ref.digest
        return ref.run,ref.name,row[0],ref.digest
    done=dict(h.results)
    stamps={k:receipt(k) for k in done}
    phases={s:v['state'] for s,v in h.states.items()}
    left=[k for k in phases if k not in done]
    a.mark('停止或进程退出后部分结果保留',
           bool(left) and all(phases[k] in ('计算失败','已停止') for k in left)
           and (kind!='exit-worker' or '计算失败' in phases.values()),
           marker=record,phases=phases,ready=list(done),status=h.status.text())
    if h.pages.currentIndex()!=2:a.press(h.nav[2])
    for state in ('计算失败','已停止'):
        n=sum(row['state']==state for row in h.states.values())
        if n:
            text=f'重试本批失败门店（{n}家）' if state=='计算失败' else f'继续本轮已停止的 {n} 家'
            a.press(a.wait(lambda:visible(h,text),text,8))
            a.wait(lambda:not h.worker and all(row['state']!=state for row in h.states.values()),'仅继续未成功店',150)
    stable=all((h.results.get(k) is v) if stamps[k] is None else
               (stamps[k]==receipt(k) and h.results.get(k)==v) for k,v in done.items())
    a.mark('原批已成功门店未被重算',stable,
           before=list(done),after=list(h.results),committed=stamps)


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
