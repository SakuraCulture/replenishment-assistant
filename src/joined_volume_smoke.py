"""Isolated packaged regression. A third, independent truth table checks both paths."""
import csv
import hashlib
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from joined_filter import Field,Plan,Group,Rule
fields=[Field('wh','仓','enum'),Field('tags','标签','tags'),Field('available','可用','number'),
        Field('inbound','在途','number'),Field('price','价格','money'),Field('mandatory','必卖','flag')]
rule=Group((
    Rule('wh','in',('山东仓',)),
    Group((
        Group((Rule('tags','all',('饮料','节庆')),Rule('available','le',('0',)))),
        Group((Rule('inbound','eq',('0',)),Rule('mandatory','yes'),Rule('price','between',('1.00','9.99'))))
    ),mode='or')
))
def wh(i):return '河北仓' if i%3==2 else '山东仓'
def generate(i):
    return (i,wh(i),('饮料,节庆','节庆',None,'','饮料','节庆,饮料,主推','食品')[i%7],
            None if i%23==5 else i%5-2, None if i%13==4 else i%4, None if i%11==0 else f'{i%14}.{i%100:02d}',
            None if i%17==2 else (i//4)%2,(i*7+15)%1307)
def expected(row):
    i,site,tags,qty,flying,price,must,_=row
    if site!='山东仓':return 0
    # Encode complete truth tables as 0=false, 1=unknown, 2=true.
    def flag(x,fn):return 1 if x is None else 2*bool(fn(x))
    a=min(flag(tags,lambda s:'节庆' in s.split(',') and '饮料' in s.split(',')),flag(qty,lambda q:q<=0))
    b=min(flag(flying,lambda x:x==0),flag(must,lambda x:x==1),flag(price,lambda x:100<=int(x.replace('.',''))<=999))
    return max(a,b)
def rec(i,cents,size):
    per=15000 if size==600000 else 500
    return f'QA{i//per+1:02}',wh(i),f'{1+i%per:06}',str(cents)
def clock():return time.perf_counter()
def t(start):return round((clock()-start)*1000,3)
def fingerprint(keys):
    return hashlib.sha256(','.join(str(i) for i in keys).encode()).hexdigest()
def write_csv(out,size,pairs,mode):
    p=out/(str(size)+'-'+mode+'.csv')
    with p.open('w',encoding='utf-8-sig',newline='') as f:
        wr=csv.writer(f)
        wr.writerow(['门店','仓','商品编码','金额分'])
        wr.writerows(rec(i,amt,size) for i,amt in pairs)
    return hashlib.sha256(p.read_bytes()).hexdigest()
def one(size,out,t0=0):
    spans=[]
    def stage(label):
        point=round(time.monotonic()-t0,4)
        if spans:
            spans[-1]['end']=point
        if label:
            spans.append(dict(name=label,start=point))
    stage('构造独立样本')
    start=clock()
    plan=Plan(fields,rule)
    compile_ms=t(start)
    with closing(sqlite3.connect(':memory:')) as db:
        db.execute('CREATE TABLE t(id INTEGER PRIMARY KEY,wh TEXT,tags TEXT,available INTEGER,inbound INTEGER,price TEXT,mandatory INTEGER,cents INTEGER)')
        db.executemany('INSERT INTO t VALUES(?,?,?,?,?,?,?,?)',(generate(i) for i in range(size)))
        db.commit()
        table=db.execute('SELECT COUNT(*),COUNT(DISTINCT id) FROM t').fetchone()
        assert table==(size,size)
        stage('本地判定')
        fkeys=tuple(f.key for f in fields)
        start=clock()
        picked=plan.select((i,dict(zip(fkeys,row))) for i,*row in db.execute('SELECT * FROM t ORDER BY id'))
        local=t(start)
        stage('本地排序')
        start=clock()
        local_pairs=sorted(((i,(i*7+15)%1307) for i in picked.hits),key=lambda a:(-a[1],a[0]))
        local_sort=t(start)
        stage('SQLite全量判定及排序')
        start=clock()
        expression,params=plan.sql(db,dict(zip(fkeys,fkeys)))
        query='SELECT id,cents,'+expression+' AS matches FROM t ORDER BY cents DESC,id'
        cursor=db.execute(query,params)
        first=cursor.fetchmany(200)
        sql_first=t(start)
        remaining=cursor.fetchall()
        sql_ms=t(start)
        stage('分区与逐条独立验算')
        actual=first+remaining
        sqlite_pairs=[(i,c) for i,c,m in actual if m==1]
        sqlite_pending=sorted(i for i,c,m in actual if m is None)
        sqlite_miss=sorted(i for i,c,m in actual if m==0)
        expected_pairs=[]
        pending=[]
        miss=[]
        for i in range(size):
            row=generate(i)
            result=expected(row)
            if result==2:expected_pairs.append((i,row[-1]))
            elif result==1:pending.append(i)
            else:miss.append(i)
        expected_pairs.sort(key=lambda a:(-a[1],a[0]))
        assert local_pairs==sqlite_pairs==expected_pairs
        assert list(picked.pending)==sqlite_pending==pending
        assert sqlite_miss==miss and picked.misses==len(miss)
        assert len(set(picked.hits)|set(picked.pending)|set(miss))==size
        stage('双份导出与校验')
        start=clock();local_sha=write_csv(out,size,local_pairs,'本地'); export_t=t(start)
        start=clock();sql_sha=write_csv(out,size,sqlite_pairs,'SQLite');sql_t=t(start)
        assert local_sha==sql_sha
        data=dict(rows=size,hit=len(local_pairs),unknown=len(pending),miss=len(miss),
                  cents=sum(a[1] for a in sqlite_pairs),sorted_sha256=local_sha,pending_sha256=fingerprint(pending),
                  miss_sha256=fingerprint(miss),compile_ms=compile_ms,local_ms=local,sort_ms=local_sort,
                  sql_first_raw_200_ms=sql_first,sql_all_sorted_ms=sql_ms,local_csv_ms=export_t,sqlite_csv_ms=sql_t,
                  checks=['命中键与全局顺序','待核键','未命中键','三分区无交叉','金额分与逐行导出字节相同'])

        stage(None)
        data['spans']=spans
        return data


def exercise(run):
    from joined_filters_cases import catalog_seed, settled
    from joined_filters_smoke import click, apply, pause, dump
    browser=catalog_seed(run,11)
    bar=browser.joined
    run.report.update(entry='商品目录 → 组合筛选与清除，同时在本进程后台核验同一筛选引擎',
                      sample='前台双仓11款，后台独立合成1000、20000、600000行，本地与内存SQLite逐键核')
    metrics=run.report.setdefault('volume',[])
    with ThreadPoolExecutor(max_workers=1) as pool:
        for count in (1000,20000,600000):
            run.log(f'校验 {count} 行')
            start=len(run.beats)
            job=pool.submit(one,count,run.root,run.t0)
            if count==600000:
                apply(bar,'tags','all','饮料','节庆')
                settled(run,bar)
                run.wait(lambda:not browser.query_pending,'前台筛选完成')
                run.check('60万核验期间前台命中',[1,9],sorted(map(int,browser.keys)))
                run.check('60万核验期间前台待核',[6],sorted(map(int,bar.session.result.pending)))
                run.check('前台筛选先于后台完成',False,job.done())
                run.shot('01-后台比对时仍可操作')
                click(bar.clear_button)
                settled(run,bar)
                run.wait(lambda:not browser.query_pending,'前台清除完成')
                run.check('前台完整恢复',11,len(browser.keys))
            run.wait(job.done,'后台逐键核对',280)
            data=job.result()
            pause(50)
            data['front_max_interval_ms']=max((x[1] for x in run.beats[start:]),default=0)
            for span in data['spans']:
                # For a delayed GUI tick retain every stage overlapping its interval.
                span['max_tick_ms']=max((ms for t,ms in run.beats[start:]
                                         if t>=span['start'] and t-ms/1000<=span['end']),default=0)
            metrics.append(data)
            run.check(f'{count} 行分区完整',count,data['hit']+data['unknown']+data['miss'])
            for field in ('local_ms','sort_ms','sql_first_raw_200_ms','sql_all_sorted_ms','local_csv_ms','sqlite_csv_ms'):
                run.report.setdefault('timings_ms',[]).append(dict(name=f'{count} {field}',elapsed_ms=data[field],
                                                                  max_tick_ms=data['front_max_interval_ms']))
        run.check('60万行命中、待核及未命中',[88154,50415,461431],
                  [data['hit'],data['unknown'],data['miss']])
    dump(run.root/'打包引擎逐键核对.json',dict(expression=Plan(fields,rule).describe(),results=metrics,
          sha256=run.report['sha256'],pid=run.report['pid'],sqlite=sqlite3.sqlite_version))
    run.shot('02-完成时前台未改变')
