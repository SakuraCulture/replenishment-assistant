"""Reopen the same r12 acceptance warehouse order through the Windows workbench."""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import sys

from verify_payment_preview_exe import ROOT, launch, write


def read_json(path):
    return json.loads(path.read_text('utf-8'))


def bindable_native(path, head, online):
    import jst_auto_order_store as orders
    import jst_order_store as allocations
    import work_repository as wr
    from sqlite_write import begin
    with closing(orders.connection(path)) as db,db:
        begin(db,None)
        order=orders.read(db,online)
        gid=order['gid']
        generation={'gid':gid,'head':head,'basis':{'dependencies':{}},
                    'rows':[{'sku':'0001','name':'隔离商品','base_quantity':'7'}],
                    'summary':{'quantity':'7','amount':'12.25'}}
        digest=allocations.digest(generation)
        allocations.schema(db)
        db.execute('INSERT INTO jst_generations VALUES(?,?,?,?,?,?,?,?,?)',
                   (gid,'isolated-proof',head['oid'],head['revision'],head['warehouse'],head['day'],wr.now(),
                    wr.dumps(generation),digest))
        db.execute('INSERT INTO jst_headers VALUES(?,?)',(gid,wr.dumps({
            'summary':generation['summary'],'return':None,'demand_stage':'operations',
            'revision':head['revision'],'saved':wr.now()})))
        db.execute('INSERT INTO jst_active VALUES(?,?,?)',(head['oid'],head['warehouse'],gid))
        payload={**order['payload'],'head':head,'shop':{'name':'测试店'},
                 'lines':[['0001','7','1.75']],'stats':{'quantity':'7','amount':'12.25'},
                 'generation':{'digest':digest}}
        db.execute('UPDATE jst_auto_orders SET payload=?,digest=? WHERE online=?',
                   (wr.dumps(payload),orders.token(payload),online))
        orders.update(db,orders.read(db,online),'IMPORTED',internal='1342801',
                      proof={'binding':{'warehouse':head['warehouse'],'shop':'测试店','company':'QA',
                                        'coid':'QA-CO','uid':'QA-UID','shop_id':'QA-SHOP','version':1}})


def seed(root, source, mode):
    import openpyxl
    import lifecycle_io as io
    import order_lifecycle as lc
    from order_redo_platform_fixture import new_receipt
    from test_lifecycle import LifecycleTests
    from aoxiang_directory import file_hash
    from work_repository import read_connection
    assert read_json(source/'synthetic.json')['live_platform'] is False
    root.mkdir()
    shutil.copytree(source/'settings',root/'settings',ignore=shutil.ignore_patterns('component-state'))
    folder,=(root/'settings/aoxiang/purchase-packages').iterdir()
    intent_file=folder/'采购任务.json'
    intent=read_json(intent_file)
    frozen=read_json(folder/'付款采购依据.json')
    path=root/'settings/workbench.sqlite3'
    r12=read_json(source/'fixture.json')['cancelled_payment']
    head=frozen['head']
    po='PO-ISOLATED-20261129-01'
    # Rebase the retained index and upload workbook paths to the isolated copy.
    intent['file']['path']=str(folder/Path(intent['file']['path']).name)
    write(intent_file,intent)
    index=folder/'本地任务索引.json'
    data=read_json(index)
    data.update(package_file=str(intent_file),package_sha256=file_hash(intent_file),
                plan_file=str(folder/'付款采购依据.json'))
    write(index,data)
    statefile=source/'settings/aoxiang/component-state/state.sqlite'
    with closing(sqlite3.connect(statefile.as_uri()+'?mode=ro',uri=True)) as db:
        record=json.loads(db.execute('SELECT payload FROM purchase_creates WHERE id=?',(intent['id'],)).fetchone()[0])
    record.update(intent=intent,basis=intent['basis'],active=False)
    if mode=='binding':
        record.update(state='MANUAL_HANDOFF',binding=None)
    else:
        record.update(state='BOUND',binding={'orderId':po,'status':'待提交'})
    observations={}
    if mode in ('auto','amount'):
        observations[intent['id']]=new_receipt(root,record)
        if mode=='auto':
            observations[intent['id']]['state']='IDLE'
    ax={'records':{intent['id']:record},'receipts':observations,'uploads':[],
        'ack_attempts':[],'acknowledged':[]}
    write(root/'controlled-ax.json',ax)
    component=root/'settings/aoxiang/component-state/state.sqlite'
    component.parent.mkdir()
    with closing(sqlite3.connect(component)) as db,db:
        db.execute('CREATE TABLE purchase_creates(id TEXT PRIMARY KEY,state TEXT,platform_order TEXT,payload TEXT)')
        db.execute('INSERT INTO purchase_creates VALUES(?,?,?,?)',
                   (intent['id'],record['state'],po if record['binding'] else None,json.dumps(record,ensure_ascii=False)))
    if mode=='amount':
        sheet=LifecycleTests()
        sheet.root,sheet.path,sheet.h,sheet.count=root,path,head,0
        sheet.save('payment',[{'付款单商品数量':7,'实际金额':13.25}])
    if mode=='manual':
        book=openpyxl.Workbook()
        sheet=book.active
        sheet.title='门店实际收货单'
        fields=io.fields('receipt')
        sheet.append(fields)
        values={'补货单号':head['number'],'签发修订':head['revision'],'门店编码':head['store'],
                '供货仓':head['warehouse'],'商品编码':'0001','商品名称':'隔离商品','数量单位':'库存单位',
                io.QUANTITIES['receipt']:7,io.DOCNUM['receipt']:po,io.DOCDATE['receipt']:head['day'],'实际金额':12.25}
        sheet.append([values.get(column) for column in fields])
        book.save(root/'实际收货.xlsx')
        book.close()
    if mode=='native':
        bindable_native(path,head,r12['successor'])
    with closing(read_connection(path)) as db:
        payment=lc.current(db,head,'payment')
        assert payment['version']==(3 if mode=='amount' else 2)
        assert not lc.current(db,head,'return') and not lc.current(db,head,'operations')
    config={'configured':True,'enabled':True,'account_binding':frozen['account_binding'],
            'store_mapping_version':frozen['store_mapping_version'],'purchase_pipeline':True,
            'targets':[frozen['platform_store']]}
    write(root/'synthetic.json',{'synthetic':True,'live_platform':False,'mode':mode,'ax_config':config,
        'warehouse':head['warehouse'],'po':po,'purchase_id':intent['id'],'intent_file':str(intent_file),
        'payment_version':payment['version'],'payment_digest':payment['digest'],'online':r12['successor'],
        'native':{'found':True,'contact_ok':True,'buyer_check':'verified','native_status':'已客审待财审',
                  'items':[{'sku':'0001','qty':'7','price':'1.75','amount':'12.25'}],
                  'detail_count':1,'freight':'0','amount':'12.25','currency':'CNY'}})


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source',type=Path,required=True)
    parser.add_argument('--out',type=Path,required=True)
    parser.add_argument('--exe',type=Path)
    parser.add_argument('--cases',nargs='+',choices=('auto','manual','amount','native','binding'),
                        default=['auto','manual','amount','native','binding'])
    args=parser.parse_args()
    source, out=args.source.resolve(),args.out.resolve()
    out.mkdir(parents=True,exist_ok=False)
    command=[str(args.exe.resolve())] if args.exe else [sys.executable,str(ROOT/'src/app.py')]
    result={'passed':False,'live_platform':False,'cases':{},'errors':{},
            'exe_sha256':hashlib.sha256(args.exe.read_bytes()).hexdigest() if args.exe else None,
            'starting_db_sha256':hashlib.sha256((source/'settings/workbench.sqlite3').read_bytes()).hexdigest()}
    for mode in args.cases:
        case=out/mode
        try:
            seed(case,source,mode)
            result['cases'][mode]=launch(case,command,'--receipt-continuation-smoke',mode,100)
        except Exception as error:
            result['errors'][mode]=str(error)
            print(mode,str(error),flush=True)
        write(out/'实机报告.json',result)
    result['passed']=not result['errors']
    write(out/'实机报告.json',result)
    return 0 if result['passed'] else 1


if __name__=='__main__':
    sys.exit(main())
