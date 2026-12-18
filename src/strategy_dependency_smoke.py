"""Isolated store-dependency checks. Generate both independent formal controls for each click."""
from copy import deepcopy
from datetime import timedelta,date
from decimal import Decimal as D
from hashlib import sha256

from app_defaults import WAREHOUSES
from batch_service import calculate_store
from product_catalog import Catalog
from strategy_admission_smoke import prepare
from strategy_analysis import freeze
from strategy_cycle_smoke import Driver,plain
from strategy_impact_smoke import reopen,apply_all,measure
from strategy_job import drafts
from strategy_trial_store import packed, signature
from strategy_trial_worker import serial_line
from warehouse_catalog import revision


def compare(ui,d,report,raw,opts,profile,name,expected):
    """Check the actual proposed business rows against the unmodified signable entry."""
    stores=set(opts)
    assert report['complete']==stores,(report['model_errors'],report['coverage'])
    calls={s:[c['side'] for c in item['calls']] for s,item in report['audit'].items() if item['calls']}
    assert calls=={s:['base','future'] for s in expected},(name,calls,expected)
    evidence=ui.report.setdefault('dependencies',{})
    evidence[name]=dict(calls=calls,stores={},net=plain(report['summary']['net']))
    for s in sorted(stores):
        item=report['audit'][s]
        rules=[dict(c['values'],id='formal-'+str(c['line']),revision=1) for c in report['changes'][s]]
        future=dict(opts[s],product_holding=freeze(s,rules,d.j.day))
        docs=evidence[name]['stores'][s]=dict(modes=item['mode'],input=item['input_sha'],model=item['model_sha'],
                                            prices=item['price_sha'],signature=[],rows=[],costs=[])
        for side,settings in enumerate((opts[s],future)):
            result=calculate_store(raw,s,settings,profile)
            sums={}
            for wh in WAREHOUSES:
                lines=[serial_line(v) for v in result['rows'] if v['AU']==wh]
                if not lines:
                    assert wh not in item['ledger'][side]
                    continue
                expected_sha=sha256(packed(lines)).hexdigest()
                actual=item['ledger'][side][wh]
                assert expected_sha==actual['signature'] and sum(t[13] for t in lines)==actual['qty'],(name,s,wh)
                values=[D(str(v[13]))*d.catalog.products[v[2]].sites[wh].purchase.amount for v in lines]
                cost=sum(v.quantize(D('.01')) for v in values)
                assert cost==D(item['prices'].get(wh,['0','0'])[side])
                sums[wh]=str(cost)
                docs['signature'].append([wh,side,expected_sha,actual['signature']])
                docs['rows'].extend([[side,*v] for v in lines])
            docs['costs'].append(sums)
    ui.check(True,name+' · 逐店原拟模型、来源和采购金额一致')


def exercise(win,ui,d,day):
    import new_product_focus as focus
    import new_product_sources as news
    import first_fill
    import warehouse_newness
    a,b,c='QA01','QA02','QA03'
    raw=win.loaded
    opts={s:deepcopy(res['effective_settings']) for s,res in win.results.items()}
    old=win.results
    original=signature(old)
    cats=win.catalog_repository.catalogs()
    wh,other=WAREHOUSES
    sku='000001'
    def review(name,expected=(),*,oldref=False):
        if not oldref:
            win.results={s:calculate_store(raw,s,cfg,win.profile) for s,cfg in opts.items()}
        current=signature(raw,win.results)
        ui.click(d.recalc)
        ui.ready(d,'更新依据 · '+name)
        r=measure(ui,d,name)
        compare(ui,d,r,raw,opts,win.profile,name,expected)
        assert current==signature(raw,win.results) and signature(old)==original
        return r
    apply_all(ui,d,12,24)
    start=measure(ui,d,'控制组')
    compare(ui,d,start,raw,opts,win.profile,'控制组',opts)
    win.results=deepcopy(old)
    win.results[a]['rows'][0]['AW']=999
    win.results[a]['preissue']=dict(fake='manual')
    r=review('同内容替换及人工量',oldref=True)
    assert r['audit'][a]['manual_input'] and start['summary']==r['summary']
    opts[a]['budget']=72
    r=review('甲店预算',[a])
    ui.check(r['summary']['net']!=start['summary']['net'],'甲店预算改变后全店建议随之改变，乙丙两店复用')
    ui.shot('依赖-01-预算',d)

    def recatalog(field,value):
        cats[wh]['items'][sku][field]=value
        cats[wh]['revision']=revision(cats[wh]['items'])
        d.catalog_change(Catalog(deepcopy(cats),{},day,None))
    recatalog('采购单价',4)
    r=review('采购单价')
    assert r['details'][a,sku]['price']==4 and all(t['mode'] in ('revalue','reused') for t in r['audit'].values())
    recatalog('标准装箱数量',24)
    r=review('展示箱规')
    assert (r['details'][a,sku]['step'],r['details'][a,sku]['box'])==(6,24)
    def replace_data(field,value):
        recatalog(field,value)
        ui.click(d.recalc)
        stale=ui.ready(d,field+'原版依据待核')
        assert not stale['complete'] and all(not stale['details'][s,sku].get('net') for s in opts)
        for row,m in raw['normalized']:
            if row['AU']==wh:
                m['product_revision']=cats[wh]['revision']
                if row['E']==sku:
                    row['O' if field=='出库箱规' else 'V']=value
        from priority_list import catalog_profile
        win.profile=catalog_profile(cats)
        return review(field,opts)
    r=replace_data('出库箱规',3)
    assert r['details'][a,sku]['step']==3
    r=replace_data('基本售价',5)
    assert r['details'][a,sku]['sale']==5 and r['details'][a,sku]['price']==4
    row,meta=next((v,m) for v,m in raw['normalized'] if (v['B'],v['E'])==(a,sku))
    row.update(AU=other,O=6,V=3)
    meta.update(routing={'assigned':other},product_revision=cats[other]['revision'])
    opts[a]['supply_route']=dict(primary=other,secondary=wh)
    r=review('主从仓调整',[a])
    ui.check((r['details'][a,sku]['wh'],r['details'][a,sku]['position'],r['details'][a,sku]['price'])==(other,1,2),
             '同码双仓仅采用实际仓库存和采购价')
    ui.shot('依赖-02-主从仓',d)
    # Change a non-target SKU with the same store's budget.
    target,meta=next((v,m) for v,m in raw['normalized'] if (v['B'],v['E'])==(b,'000003'))
    target.update(H=2,I=14,J=60,K=0,L=0)
    review('未编辑商品销量',[b])
    opts[b]['daily_policies']=[dict(id='QA-P',title='受控政策',mode='逐款',plan='P',sku='000003',warehouse=wh,
        binding=['QA',b],used=0,quantity_basis='sku_min',chosen=12,kind='extra',pending=False,reached=False,maintain=True)]
    review('同店政策',[b])
    opts[c]['holiday_scenes']=dict(day=day,items={sku:[dict(id='TEST',version=1,title='受控活动',basis='neutral',
                                                              start=day,end=day,pct=30,minimum=12)]})
    review('活动生效',[c])
    del opts[c]['holiday_scenes']
    # A previous same-day combination is allowed to be restored exactly, without a new invocation.
    review('活动退出还原')
    arrival,m=next((v,m) for v,m in raw['normalized'] if (v['B'],v['E'])==(c,'000004'))
    arrival.update(H=0,I=0,J=0,K=0,L=0)
    m.update(first_fill=first_fill.basis(cats[other],other,'000004'),
             first_inbound_source=warehouse_newness.source(cats[other],cats[other]['items']['000004']))
    listing=focus.empty(day[:7])
    listing.update(name='受控清单',items=[dict(sku='000004',focused=True)])
    listing['revision']=focus.revision(listing)
    opts[c]['warehouse_new_day']=day
    def switch(mode):
        opts[c]['monthly_first_fill']=news.freeze(day,{w:mode for w in WAREHOUSES},listing,cats)
    switch(news.STATIC)
    review('新品静态',[c])
    listing['items'].append(dict(sku=sku,focused=True))
    listing['revision']=focus.revision(listing)
    switch(news.STATIC)
    review('新品换版',[c])
    switch(news.DYNAMIC)
    review('新品动态',[c])
    raw['config']=deepcopy(raw['config'])
    raw['config']['parameters']['moq_days']+=1
    review('公共参数',opts)
    ui.shot('依赖-03-活动政策与新品',d)
    ui.check(signature(old)==original,'模拟切换依据未改原始日常输入结果')
    tomorrow=(date.fromisoformat(day)+timedelta(days=1)).isoformat()
    from unittest.mock import patch
    with patch('strategy_configure.today',return_value=tomorrow):
        ui.click(d.recalc)
        stale=ui.ready(d,'跨日重新核对')
        ui.check(not stale['complete'] and not stale.get('audit') and stale['summary']['stock_unknown']==len(d.j.active),
                 '次日没有新依据，不沿用昨日库存和整店金额')
        ui.shot('依赖-04-次日缺资料',d)


def start(win,repo,day,root,modal,check,wait,shot,report,mode):
    ui=Driver(root,report,modal,check,wait,shot)
    m=prepare(win,repo,day,ui,3)
    def visit(d):
        exercise(win,ui,d,day)
        ui.all_written(d)
        ui.click(d.quit_btn)
    try:
        reopen(ui,m,visit)
        ui.check(not repo.list() and len(drafts(repo))==1,'保留配置草稿，不提交策略')
    finally:
        ui.finish()
