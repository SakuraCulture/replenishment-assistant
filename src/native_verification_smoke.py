"""Native, packaged D16/D17 evidence on the closed daily exercise fixture."""
import json
import subprocess
import time

from aoxiang_ui_common import component_root


def observe(w,key,args,event,function):
    r=w.ax.state['records'][key]
    if r['state']=='BOUND':
        return function('purchase.start',**args)
    assert r['taskId']==args['expected_task_id']
    seq=w.ax.state['uploads'].index(key)+1
    ax=component_root()
    cmd=[ax/'runtime/node.exe',ax/'src/verification-smoke.mjs',key,str(seq),r['taskId']]
    check=subprocess.run(cmd,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0),timeout=25,cwd=w.root,
                         stdout=subprocess.PIPE,stderr=subprocess.PIPE)
    if check.returncode:
        w.log(check.stderr.decode('utf8',errors='replace')[-1500:])
        raise RuntimeError('隔离组件未完成原采购核实')
    proof=json.loads(check.stdout.decode('utf8'))
    assert proof['taskId']==r['taskId'] and proof['candidate']['orderId']==proof['po']==f'PO-EXE-{seq:03d}'
    proof['at']=time.time()
    w.result.setdefault('native_verification',[]).append(proof)
    event.update(candidate=proof['po'],native=proof['runs'])
    if proof['failed']:
        assert proof['failed']['code']=='PURCHASE_RESPONSE_LOST'
        r.update(candidateOrderId=proof['po'],error=proof['failed'],sequence=r['sequence']+1)
        w.ax.persist(r)
        w.ax.calls.append(['purchase.start',key])
        return dict(r)
    assert proof['verified']['orderId']==proof['po'] and proof['verified']['taskId']==r['taskId']
    r.pop('error',None)
    n=r['sequence']
    result=function('purchase.start',**args)
    assert result['binding']['orderId']==proof['po']
    r.update(binding=proof['verified'],sequence=n+1)
    w.ax.persist(r)
    return dict(r)


def check(w):
    w.wait(lambda:len(w.result.get('native_verification',()))>=2,'原采购导出受理后恢复',60)
    w.pump(200)
    w.shot(w.win,'原采购号与已受理核对任务')
    w.wait(lambda:len(w.result['native_verification'])>=6,'双仓恢复原导出',75)
    for key in w.ax.state['uploads']:
        reports=[r for r in w.result['native_verification'] if r['key']==key]
        runs=[r['runs'][0] for r in reports]
        events=[e for r in reports for e in r['events']]
        w.mark('核对从原采购明细续办，浏览器详情丢失只回退一次',
               len(reports)==3 and len({r['taskId'] for r in reports})==1
               and len({r['id'] for r in runs})==1 and runs[-1]['status']=='SUCCEEDED'
               and sum(e['action']=='detail.lost' for e in events)==1
               and w.ax.state['uploads'].count(key)==1,
               key=key,po=reports[0]['po'],run=runs[0]['id'],import_task=reports[0]['taskId'])
        for index,s in enumerate(('D16','D17')):
            actions=[e for e in events if e.get('sourceId')==s]
            submit,=[e for e in actions if e['action']=='export.submit']
            read=[e['taskId'] for e in actions if e['action']=='export.lookup']
            download=[e['taskId'] for e in actions if e['action']=='export.download']
            current=runs[-1]['exports'][s]
            w.mark(s+'受理后断线仅恢复原任务，无重复导出',
                   all(e['taskId']==submit['taskId'] for e in actions) and len(read)==1
                   and download==[submit['taskId']] and current['sha'] and current['stage']=='SUCCEEDED'
                   and runs[index]['exports'][s]['stage']=='ACCEPTED' and current['id']==submit['taskId']
                   and sum(e['action']=='transport.lost' for e in actions)==1,
                   key=key,task=submit['taskId'],sent=1,extra=0,read=len(read),download=len(download),sha=current.get('sha'))
