"""Observe joint rule results and replay the saved store replies on a private site."""
import json
import sqlite3
from contextlib import closing
from decimal import Decimal
import openpyxl


def fill(w,files):
    from order_identity import SHEET
    from aoxiang_directory import atomic_json
    from result_semantics import order_quantity
    data=w.result['model']={}
    for code,body in w.win.results.items():
        for row in body['rows']:
            k=code+'|'+row['AU']
            data[k]=dict(qty=order_quantity(row),sku=row['E'],carton=row['BD'],price=row['V'],
                         candidate=row.get('_candidate_qty'),scene=row.get('_holiday_scene'),policy=row.get('_daily_policy'))
    atomic_json(w.root/'combined-model.json',data)
    test=data['QA87001|河北仓']
    signed_qty={'QA87001|河北仓':112,'QA87002|河北仓':68,'QA87001|山东仓':76}
    w.mark('门店1河北日常68，最低持有90扣可用2至88，政策补到109，箱规4补至112',
           {k:m['qty'] for k,m in data.items()}==signed_qty and test['scene']['ordinary']==68
           and test['scene']['gain']==20 and test['policy']['daily']==88 and test['policy']['goal']==109
           and all(z['carton']==4 and z['price']==2 for z in data.values()),signed=signed_qty)
    lines=w.result['signed_rows']={}
    for file in files:
        book=openpyxl.load_workbook(file)
        found=[]
        for sheet in book:
            if sheet.title==SHEET:continue
            for row in list(sheet.rows)[1:]:
                if len(row)>=17 and str(row[4].value) in ('0001','0002'):
                    found.append((sheet.title,str(row[1].value),row[4].value,row[16]))
        assert len(found)==1,(file,found)
        name,store,sku,cell=found[0]
        k=store+'|'+('河北仓' if sku=='0001' else '山东仓')
        assert k not in lines and cell.value==data[k]['qty']
        lines[k]=dict(page=name,sku=sku,quantity=cell.value,description=cell.comment.text if cell.comment else '')
        if name=='政策单':cell.value-=1
        book.save(w.returns/file.name)
        book.close()
    w.selection=[str(p) for p in sorted(w.returns.glob('*.xlsx'))]
    w.mark('店仓SKU各一行，政策净增单独归页，回传政策行少一件',len(lines)==3 and
           {k for k,v in lines.items() if v['page']=='政策单'}=={'QA87001|河北仓'},details=lines)


def preview(w,d):
    plans=d.plan['payload']['plans']
    w.result['combo_plans']=[(p['head']['number'],p['rows']) for p in plans]
    w.press(d.generate_btn,decision=True)
    from jst_ui import GenerationDialog
    w.wait(lambda:not w.view(GenerationDialog),'分配完成自动返回',50)
    w.wait(lambda:w.idle() and w.bridge.next_scope.isEnabled() and '核对并下单' in w.bridge.next_scope.text(),
           '指定三张单均已准备制表或预览，未授权不得提交平台',60)
    with closing(sqlite3.connect(w.path.as_uri()+'?mode=ro',uri=True)) as db:
        rows=[json.loads(z) for z, in db.execute('SELECT payload FROM jst_generations ORDER BY rowid')]
        out={r['head']['store']+'|'+r['head']['warehouse']:r['rows'] for r in rows}
        w.result['generated_rows']=out
        held={gid:{sku:q for sku,q in db.execute('SELECT sku,quantity FROM jst_reservations WHERE gid=?',(gid,))} for gid, in db.execute('SELECT gid FROM jst_generations')}
        w.result['reserved']=held
        events=[gid for gid, in db.execute("SELECT json_extract(detail,'$.gid') FROM jst_events WHERE action='生成聚水潭订单'")]
        previews=list(map(list,db.execute('SELECT gid,stage,internal FROM jst_auto_orders')))
        w.mark('库存扣减、生成事件与预览逐单唯一，未授权不提交',
               len(rows)==len(held)==len(events)==len(previews)==3 and set(events)==set(held)=={x[0] for x in previews}
               and all(r[1]=='PREVIEWED' and not r[2] for r in previews)
               and all(held[r['gid']]=={z['sku']:z['quantity'] for z in r['rows']} for r in rows)
               and not w.jst.orders and not w.ax.state['uploads'],held=held,events=events,preview=previews)
    w.shot(w.win,'日常政策和场景共同参与分配')
    fields=('demand','step','carton_demand','ordinary_reserved','scene_gain','policy_gain','quantity','amount','missing','after')
    expected={'QA87001|河北仓':[111,4,112,68,20,8,96,192,15,68],
              'QA87002|河北仓':[68,4,68,68,0,0,68,136,0,0],
              'QA87001|山东仓':[76,4,76,0,0,0,76,152,0,124]}
    actual={k:[float(Decimal(v[0].get(name,'0'))) for name in fields] for k,v in out.items()}
    w.mark('库存不足时两店普通需求优先，政策和场景为各自净增',
           expected==actual and all(len(v)==1 for v in out.values()),fields=fields,expected=expected,actual=actual)
