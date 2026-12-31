"""Exercise only the isolated, validated daily-continuity fixture."""
import time
from daily_safety_smoke import click_at, navigate, pick
from daily_continuity_smoke import visible, require


def exercise(a, manager):
    automatic=a.spec.get('round_test') in ('timer','resume37')
    if automatic:
        from scheduled_round_smoke import monitor
        original=monitor(a,manager)
        rid=a.result['schedule_id']=original['id']
    else:
        rid=a.result['schedule_id']=a.spec['prep_probe']
        original=manager.repo.get(rid)
        allowed='REVIEW' if a.spec.get('round_test')=='complete-one' else 'PAUSED'
        require(original['state']==allowed and original['schedule']['enabled'] is False,
                ('仅使用隔离原任务',original['state'],original.get('message')))
    a.stage = '核对定时任务'
    navigate(a, 'timed')
    page = a.wait(lambda:a.win.timed_workbench.window,'定时工作台',15)
    tabs = page.tabs.tabBar()
    click_at(a,tabs,tabs.tabRect(2).center(),'全部运行')
    a.wait(lambda:any(x[4]==rid for x in page.collect_rows) and not page.collect_filter.session.pending,
           '原运行可见',30)
    row = next(i for i,x in enumerate(page.collect_rows) if x[4]==rid)
    pick(a,page.collect_runs,row,'选择原批次')
    require(page.collection_row()[4]==rid,'批次不一致')
    a.shot(page,'原运行')
    check_resume=a.spec.get('round_test') in ('twice-timeout','lost-ack','first-timeout')
    if check_resume:
        manager.timer.start()
    if not automatic:
        a.result['click_ns']=time.perf_counter_ns()
        a.press(visible(page,'继续原运行'))
    a.stage='计算与保存'
    probes=a.result['switches']=[]
    deadline=time.monotonic()+2400
    probe_time=time.monotonic()
    started=False
    while True:
        a.pump(40)
        a.check_running()
        if a.modal_error:
            raise AssertionError(a.modal_error)
        if manager.worker:
            started=True
        if not manager.reader and not manager.worker:
            run=manager.repo.get(rid)
            if run['state'] in ('COMPLETE','REVIEW','ENDED') or (started and run['state']=='PAUSED'):
                break
            if check_resume and run['state']=='WAITING' and 'first_wait' not in a.result:
                a.result['first_wait']={k:run.get(k) for k in ('stage','message','next_check','state','automatic_retry','wait_code')}
                page.refresh_collections()
                a.shot(page,'受阻已保留原作业')
        if time.monotonic()>deadline:
            raise TimeoutError(page.note.text())
        if len(probes)<30 and time.monotonic()>=probe_time:
            idx=0 if page.tabs.currentIndex()==2 else 2
            start=time.perf_counter_ns()
            click_at(a,tabs,tabs.tabRect(idx).center(),'切换'+page.tabs.tabText(idx))
            a.wait(lambda:page.tabs.currentIndex()==idx and page.tabs.widget(idx).isVisible(),'切换页面',10)
            probes.append([start,time.perf_counter_ns()])
            probe_time=time.monotonic()+0.85
            if len(probes)==6:
                a.shot(page,'办理中')
    a.result.update(complete_ns=time.perf_counter_ns(),state=run['state'],
                    ready=sum(s['state']=='READY' for s in run['stores']))
    page.refresh_collections()
    a.wait(lambda:any(x[4]==rid and x[5]['state']==run['state'] for x in page.collect_rows),'回执',30)
    a.result['visible_ns']=time.perf_counter_ns()
    a.shot(page,'本批结果')
    if a.spec.get('round_test')=='defer-one':
        a.mark('一店未取件其余已就绪',run['state']=='REVIEW' and a.result['ready']==a.sample['stores']-1,
               state=run['state'],message=run.get('message'),stores=run['stores'])
        page.close()
        return
    if check_resume:
        manager.timer.stop()
        steps=a.result['schedule_reads']['protocol']
        actions=[s['action'] for s in steps]
        case=a.spec['round_test']
        a.mark('故障与原号接续', actions.count('identity-timeout')==
               {'first-timeout':1,'twice-timeout':2,'lost-ack':0}[case]
               and actions.count('configuration')==({'first-timeout':2,'twice-timeout':3,'lost-ack':1}[case])
               and ('first_wait' in a.result)==(case!='first-timeout')
               and actions.count('late')==int(case=='lost-ack') and actions.count('reserve')==1
               and actions.count('accepted')==actions.count('download')==a.sample['stores']
               and len({s['command'] for s in steps if s.get('command')})==1,
               variant=case,steps=steps)
    a.mark('逐店计算结果已保存',run['state']=='COMPLETE' and a.result['ready']==a.sample['stores'],
           state=run['state'],message=run.get('message'))
    page.close()

