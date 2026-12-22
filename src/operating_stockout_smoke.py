"""Additional isolated hub observations. Called only by the guarded Qt driver."""
import json
from datetime import date,timedelta


def observations(win,out,store,wh_run,request,wait,require):
    """Check original scope and version retention in real worker processes."""
    query=dict(start=(date.fromisoformat(store['day'])-timedelta(days=1)).isoformat(),end=store['day'])
    entry=win.stockout
    before=request(entry,'query',{'query':query})
    plan=request(entry,'run_action_preview',dict(run=store['id'],action='recalculate',mode='original'))
    require(plan['missing']==1 and len(plan['snapshots'])==1,'保留未完成门店，不补齐缺失观察')
    version=plan['snapshots'][0]['version_evidence']
    require(version['observed'].endswith('T12:00:00+08:00') and
            all(i['version_evidence']['operating']['mode']=='active' for i in plan['catalog_files']),
            '补算预览沿原仓资料、原观测和原设置')
    result=request(entry,'recalculate',{'plan':plan})
    after=request(entry,'query',{'query':query})
    require(len(after['coverage'])==1 and after['coverage'][0]['completed']==1 and
            after['coverage'][0]['selected']==2 and result['state']=='PARTIAL',
            '两天区间只覆盖一天，两个门店只完成一个')
    require(before['total']==after['total'] and after['total']['base']==2
            and after['total']['zero']==1 and after['total']['removed_base']==2,
            '重算前后分子、分母和剔除数相同')
    keys=('sku','store','stock','warehouse','observed','day','source_sha')
    def identity(data):
        return [[i.get(k) for k in keys] for i in data['details']['items']]
    require(identity(before)==identity(after) and len(identity(after))==2 and
            all(i[4]==version['observed'] for i in identity(after)),
            '有效观测只用中午版，同日早晚版均未混入')
    entry.page.refresh()
    wait()
    win.grab().save(str(out/'store-replay.png'))
    win.stockout_hub.page.tabs.setCurrentIndex(1)
    wait()
    wh=win.warehouse_stockout
    original=request(wh,'query',query)
    again=request(wh,'recalculate',{'run':wh_run})
    revised=request(wh,'query',query)
    require(original==revised and set(again['ready'])=={'河北仓','山东仓'} and
            revised['base']==4 and revised['zero']==2 and revised['excluded']==4,
            '两仓补算仍用历史观测，分母四款，缺两款')
    win.grab().save(str(out/'warehouse-replay.png'))
    (out/'replay.json').write_text(json.dumps(dict(original=store['id'],revision=result['id'],
        data=identity(after),totals=after['total'],coverage=after['coverage'],query=query,
        wh_run=wh_run,wh_again=again,wh_query=revised),ensure_ascii=False,indent=2),'utf-8')


def unavailable(win,out,request,wait,require):
    """The test controller has already made one version unavailable offline."""
    replay=json.loads((out/'replay.json').read_text('utf-8'))
    wh=win.warehouse_stockout
    before=request(wh,'query',replay['query'])
    rows=[]
    wh.start('recalculate',{'run':replay['wh_run']},rows.append)
    wait()
    error=getattr(wh.page,'last_error','')
    require(not rows and bool(error),'原依据不可用时禁止按其他仓或当天资料补算')
    win.grab().save(str(out/'warehouse-unavailable.png'))
    after=request(wh,'query',replay['query'])
    other=request(wh,'query',dict(replay['query'],filters={'warehouse':['河北仓']}))
    require(after==before==replay['wh_query'] and other['base']==2 and other['zero']==1 and
            [i['warehouse'] for i in other['coverage']]==['河北仓'],'旧结果不变，河北仓可独立查询')
    (out/'unavailable.json').write_text(json.dumps(dict(error=error,before=before,
        after=after,unaffected=other),ensure_ascii=False,indent=2),'utf-8')
