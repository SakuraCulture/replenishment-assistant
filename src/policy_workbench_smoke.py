"""Normal policy workbench actions with a disk-backed, isolated replenishment adapter."""
import json
from types import SimpleNamespace
from unittest.mock import patch

import openpyxl
from PySide6.QtCore import QDateTime, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QDateTimeEdit

from aoxiang_client import ComponentError
from aoxiang_directory import atomic_json, file_hash
from aoxiang_jobs import fingerprint
from app_defaults import load_default_config
import special_plans as plans
import special_schedule
from policy_editor_ui import ImportReview, PolicyEditor


class Advice:
    def __init__(self, root):
        self.folder = root/'settings'/'aoxiang'
        self.state_path = root/'policy-platform.json'
        self.data = (json.loads(self.state_path.read_text('utf-8')) if self.state_path.exists()
                     else dict(records={}, calls=[], exports={}, stocks={'A':[4,2], 'B':[1,1]}, lose_b=True))
        self.session = SimpleNamespace(lease=lambda **_:self)
        self.store = SimpleNamespace(folder=self.folder)

    def start(self):
        pass

    def close(self):
        return True

    def save(self):
        atomic_json(self.state_path,self.data)

    def item(self, command, index, code):
        cid=command['command_id']
        run='fixture-'+cid+'-'+str(index)
        item=dict(index=index,warehouse_code=code,run_id=run,task_id=run,state='NEEDS_REVIEW')
        if code=='B' and self.data['lose_b']:
            return {**item,'error':'受理回执丢失，原任务可继续核对'}
        config=load_default_config()
        fields=config['sales_fields']
        sheet=openpyxl.Workbook()
        page=sheet.active
        page.title=config['interface']['sales_sheet']
        page.append([fields[k] for k in ('store_code','sku','stock','inbound')])
        available,transit=self.data['stocks'][code]
        for sku in ('HOLD','000001','000002'):
            page.append([code,sku,available,transit])
        folder=self.folder/'component-state'/'command-files'/cid
        folder.mkdir(parents=True,exist_ok=True)
        temp=folder/f'{index}-draft.xlsx'
        sheet.save(temp)
        digest=file_hash(temp)
        target=folder/f'{index}-{digest}.xlsx'
        temp.replace(target)
        return {**item,'state':'SUCCEEDED','result':dict(warehouse_code=code,run_id=run,task_id=run,
                   account_binding=command['account_binding'],file=str(target),sha256=digest,bytes=target.stat().st_size,
                   collected_at=plans.now(),acquisition_date=plans.now()[:10])}

    def request(self, action, **kw):
        self.data['calls'].append({'action':action,'command':kw.get('command_id') or kw.get('command',{}).get('command_id')})
        try:
            records=self.data['records']
            if action=='configuration':
                return dict(configured=True,enabled=True,account_binding={'account_id':'SYNTHETIC','merchant_code':'TEST-MERCHANT'},
                            store_mapping_version='fixture-1',targets=[dict(buyerWarehouseCode=c,displayName=c,mappingVerifiedAt=plans.now())
                                                                       for c in self.data['stocks']])
            if action=='status':
                cid=kw['command_id']
                if cid not in records:
                    raise ComponentError('COMMAND_NOT_FOUND','隔离原任务未登记')
                return records[cid]
            if action=='reserve':
                command=kw['command']
                cid=command['command_id']
                assert cid not in records, '同一导出被重复提交'
                items=[]
                for index,code in enumerate(command['scope']['warehouse_codes']):
                    counts=self.data['exports']
                    counts[code]=counts.get(code,0)+1
                    items.append(self.item(command,index,code))
                record=records[cid]=dict(id=cid,request=command,fingerprint=fingerprint(command),sequence=1,
                    state='SUCCEEDED' if all(i['state']=='SUCCEEDED' for i in items) else 'NEEDS_REVIEW',items=items)
                return {'record':record}
            if action=='collection.review_retry':
                record=records[kw['command_id']]
                index=kw['index']
                original=record['items'][index]
                assert original['warehouse_code']=='B' and original['state']=='NEEDS_REVIEW'
                self.data['lose_b']=False
                recovered=self.item(record['request'],index,'B')
                assert recovered['task_id']==original['task_id']
                record['items'][index]=recovered
                record['state']='SUCCEEDED'
                record['sequence']+=1
                return record
            raise AssertionError(action)
        finally:
            self.save()


def button(ui, dialog, text):
    ui.press(dialog,text)
    assert not dialog.error.text(),dialog.error.text()


def press_key(ui, picker, identifier):
    row=picker.page_keys().index(identifier)
    picker.table.setCurrentCell(row,0)
    picker.table.setFocus()
    QTest.keyClick(picker.table,Qt.Key.Key_Space)
    assert identifier in picker.checked,(identifier,picker.checked)
    ui.log_action('键盘空格勾选 '+identifier)


def search(ui, picker, value):
    picker.search.setText(value)
    QTest.qWait(160)


def wizard(ui, desk, title, stores, skus, *, mode='固定新增', quantity='1', inspect=None, import_detail=None):
    def fill(dialog):
        assert isinstance(dialog,PolicyEditor),type(dialog)
        dialog.name.setText(title)
        dialog.mode.setCurrentText(mode)
        dialog.quantity.setText(quantity)
        if import_detail:
            ui.file=str(import_detail)
            def review(review_dialog):
                assert isinstance(review_dialog,ImportReview)
                choices=[i for i,row in enumerate(review_dialog.rows) if row.get('conflict')]
                assert len(choices)==2
                review_dialog.table.setCurrentCell(choices[-1],0)
                QTest.keyClick(review_dialog.table,Qt.Key.Key_Space)
                ui.snap(review_dialog,'门店明细导入冲突的原表行')
                ui.press(review_dialog,'加入所选行')
            ui.modal(lambda:ui.press(dialog,'导入门店执行明细'),review,expect=ImportReview)
        else:
            button(ui,dialog,'下一步')
            for store in stores:
                search(ui,dialog.store_picker,store)
                press_key(ui,dialog.store_picker,store)
            assert set(dialog.store_picker.checked)==set(stores)
        button(ui,dialog,'下一步')
        if import_detail:
            assert not dialog.product_picker.checked
        elif inspect:
            inspect[0](dialog)
        else:
            for sku in skus:
                search(ui,dialog.product_picker,sku)
                press_key(ui,dialog.product_picker,sku)
        button(ui,dialog,'下一步')
        for wh,fields in dialog.scopes.items():
            fields['account'].setText('2' if wh=='山东仓' else '1')
            fields['shop'].setText('44' if wh=='山东仓' else '22')
            fields['merchant'].setText('TEST-MERCHANT')
        button(ui,dialog,'下一步')
        if inspect:
            inspect[1](dialog)
        elif import_detail:
            assert dialog.grid.rowCount()==2
        button(ui,dialog,'确认发布')
    ui.modal(lambda:ui.press(desk,'新建政策订单'),fill)
    assert desk.plans.currentText().startswith(title),desk.status.text()
    return desk.key()


def select(desk, key):
    desk.plans.setCurrentIndex(desk.plans.findData(key))
    desk.tabs.setCurrentIndex(0)


def calc(ui, desk):
    ui.press(desk,'计算或继续本轮')
    assert desk.view,desk.status.text()
    return desk.view['view']


def qty(view):
    return {(r['store'],r['sku']):(r['quantity'],r.get('observed'),r.get('reason')) for r in view['rows']}


def input_file(root, name, header, rows):
    book=openpyxl.Workbook()
    sheet=book.active
    sheet.append(header)
    for row in rows:
        sheet.append(row)
    result=root/name
    book.save(result)
    return result


def targets(ui, desk):
    from policy_targets import read_import
    def use_products(view):
        ui.snap(view,'选品填量')
        ui.file=str(input_file(ui.root,'纯商品.xlsx',['商品编码'],[['000001'],['000002'],['000002'],[3]]))
        def confirm(review):
            assert isinstance(review,ImportReview)
            assert review.rows[2]['duplicate'] and review.rows[3]['error']
            ui.snap(review,'纯商品编码核对')
            ui.press(review,'加入所选行')
        ui.modal(lambda:ui.press(view,'导入商品'),confirm,expect=ImportReview)
        assert set(view.product_picker.checked)=={'000001','000002'}
        for sku in ('000001','000002'):
            search(ui,view.product_picker,sku)
            row=view.product_picker.page_keys().index(sku)
            view.product_picker.table.item(row,4).setText('1')
        search(ui,view.product_picker,'')
        ui.wait(lambda:len(view.product_picker.matches)>50)
        QTest.mouseClick(view.product_picker.next,Qt.MouseButton.LeftButton)
        assert view.product_picker.page==1 and set(view.product_picker.checked)=={'000001','000002'}
        ui.snap(view,'选品翻页保留勾选')

    def current_wizard(title,detail=None):
        from daily_plan_editor import DailyPlanEditor
        def edit(view):
            assert isinstance(view,DailyPlanEditor)
            view.name.setText(title)
            if detail:
                ui.file=str(detail)
                def resolve(review):
                    choices=[i for i,r in enumerate(review.rows) if r.get('conflict')]
                    assert len(choices)==2
                    review.table.setCurrentCell(choices[-1],0)
                    QTest.keyClick(review.table,Qt.Key.Key_Space)
                    ui.snap(review,'门店明细导入冲突的原表行')
                    ui.press(review,'加入所选行')
                ui.modal(lambda:ui.press(view,'导入门店执行明细'),resolve,expect=ImportReview)
                assert not view.product_picker.checked
            else:
                use_products(view)
            button(ui,view,'下一步')
            if not detail:
                for store in ('A','B'):
                    search(ui,view.store_picker,store)
                    press_key(ui,view.store_picker,store)
            assert set(view.store_picker.checked)=={'A','B'}
            button(ui,view,'生成逐店计划')
            model=view.plan_model()
            if detail:
                assert model.rowCount()==2
            else:
                assert model.rowCount()==4
                indices={key:i for i,(key,_,_) in enumerate(view.review_rows)}
                for (store,sku),i in indices.items():
                    assert model.setData(model.index(i,5),'山东仓' if store=='A' else '河北仓')
                assert model.setData(model.index(indices['A','000001'],4),'2')
                last=model.index(indices['B','000002'],0)
                view.grid.setCurrentIndex(last)
                QTest.keyClick(view.grid,Qt.Key.Key_Space)
                assert last.data(Qt.CheckStateRole)==Qt.CheckState.Unchecked
            ui.snap(view,'逐店目标数量核对')
            button(ui,view,'核对发布')
            button(ui,view,'确认发布')
        ui.modal(lambda:ui.press(desk,'新建政策订单'),edit)
        assert desk.plans.currentText().startswith(title),desk.status.text()
        return desk.key()
    p=current_wizard('共享货盘')
    detailed=input_file(ui.root,'逐店明细.xlsx',['门店编码','商品编码','库存单位','新增数量','供货仓'],[
        ('A','000003','件',2,'山东仓'),('A','000003','件',3,'山东仓'),('B','000004','件',4,'河北仓')])
    assert len(read_import(detailed,detail=True,mode='固定新增'))==3
    q=current_wizard('逐店明细',detailed)
    with plans.connection(desk.path) as db:
        current,other=plans.read(db,p),plans.read(db,q)
        assert current['execution']==other['execution']=='daily'
        first=sorted(current['lines'],key=lambda r:(r['store'],r['sku']))
        second=other['lines']
    assert [(i['store'],i['sku'],i['target'],i['warehouse']) for i in first]==[
        ('A','000001','2','山东仓'),('A','000002','1','山东仓'),('B','000001','1','河北仓')],first
    assert sorted((i['store'],i['sku'],i['target']) for i in second)==[('A','000003','3'),('B','000004','4')],second
    return dict(shared=first,detail=second, keyboard=True)


def holding(ui,desk,platform):
    lower=wizard(ui,desk,'先发布的低目标',('A',),('HOLD',),mode='持有下限',quantity='8')
    higher=wizard(ui,desk,'两个门店较高目标',('A','B'),('HOLD',),mode='持有下限',quantity='10')
    pure=wizard(ui,desk,'纯增量',('C',),('HOLD',),quantity='3')
    assert qty(calc(ui,desk))['C','HOLD'][0]=='3' and not platform.data['exports']
    desk.tabs.setCurrentWidget(desk.policy_list_page)
    desk.policy_group.setCurrentIndex(1)
    assert any(row[1]=='A' and row[2]==2 for _,row in desk.pending_rows)
    ui.snap(desk,'按门店看同店两份政策')
    select(desk,lower)
    lower_view=calc(ui,desk)
    assert qty(lower_view)['A','HOLD'][:2]==('0','6') and '随政策' in qty(lower_view)['A','HOLD'][2]
    select(desk,higher)
    first=calc(ui,desk)
    assert qty(first)['A','HOLD'][:2]==('4','6') and qty(first)['B','HOLD'][0]=='0',qty(first)
    ui.snap(desk,'山东可以分配而河北待核')
    again=calc(ui,desk)
    assert first['advice']['commands']==again['advice']['commands'] and platform.data['exports']=={'A':2,'B':1}
    # Continue B on its original command. A keeps the first accepted file.
    desk.rows.selectRow(1)
    ui.press(desk,'继续选中门店取数')
    second=desk.view['view']
    assert qty(second)=={('A','HOLD'):('4','6',''),('B','HOLD'):('8','2','')},qty(second)
    assert platform.data['exports']=={'A':2,'B':1}
    assert first['advice']['commands']==second['advice']['commands']
    assert first['advice']['stores']['A']['sha256']==second['advice']['stores']['A']['sha256']
    ui.snap(desk,'原任务续取完成两仓')
    ui.claim(desk)
    stored_ids=[p['oid'] for p in desk.packages]
    desk.tabs.setCurrentIndex(0)
    ui.claim(desk)
    assert stored_ids==[p['oid'] for p in desk.packages] and len(stored_ids)==2
    platform.data['stocks']['A']=[3,2]
    platform.save()
    select(desk,lower)
    another=calc(ui,desk)
    desk.rows.selectRow(0)
    ui.press(desk,'刷新选中门店并重算')
    v=desk.view['view']
    one=qty(v)['A','HOLD']
    assert one[:2]==('0','5') and '随政策' in one[2],one
    assert another['advice']['commands']['A']!=v['advice']['commands']['A']
    ui.snap(desk,'同一个商品随较高目标处理')
    atomic_json(ui.root/'holding-keys.json',dict(plan=higher,orders=stored_ids))
    return dict(first=qty_for_json(first),recovered=qty_for_json(second),low_overlap=list(one),
                exports=platform.data['exports'],orders=stored_ids,commands=second['advice']['commands'])


def partial(ui,desk,platform):
    wizard(ui,desk,'一店异常其他门店先分配',('A','B'),('HOLD',),mode='持有下限',quantity='10')
    original=calc(ui,desk)
    assert qty(original)['A','HOLD'][0]=='4' and qty(original)['B','HOLD'][0]=='0'
    ui.claim(desk)
    assert len(desk.packages)==1 and desk.packages[0]['scope']['store']=='A'
    desk.tabs.setCurrentIndex(0)
    desk.rows.selectRow(1)
    ui.press(desk,'继续选中门店取数')
    recovered=desk.view['view']
    assert qty(recovered)=={('B','HOLD'):('8','2','')},qty(recovered)
    assert recovered['advice']['commands']['B']==original['advice']['commands']['B']
    assert platform.data['exports']=={'A':1,'B':1}
    ui.claim(desk)
    assert len(desk.packages)==2
    ui.snap(desk,'原门店任务回来后只补本店')
    return dict(first=qty_for_json(original),continued=qty_for_json(recovered),exports=platform.data['exports'])


def qty_for_json(view):
    return [{'store':store,'sku':sku,'quantity':v[0],'observed':v[1],'reason':v[2]} for (store,sku),v in qty(view).items()]


def scheduled(ui,desk,platform):
    key=wizard(ui,desk,'到点复核',('A',),('HOLD',),mode='持有下限',quantity='10')
    assert qty(calc(ui,desk))['A','HOLD'][:2]==('4','6')
    def register(dialog):
        assert dialog.findChild(QDateTimeEdit).dateTime().isValid()
        ui.press(dialog,'确认定时分配')
    ui.modal(lambda:ui.press(desk,'设置定时分配'),register)
    assert special_schedule.records(desk.path,key)[0][2]=='等待'
    platform.data['stocks']['A']=[7,2]
    platform.save()
    timer=ui.win.special_scheduler
    try:
        timer.start(150)
        ui.wait(lambda:special_schedule.records(desk.path,key)[0][2]=='待复核')
    finally:
        timer.stop()
    _,_,state,message=special_schedule.records(desk.path,key)[0]
    assert '4→1' in message and not desk.packages,(state,message)
    def choose(dialog):
        ui.snap(dialog,'到点发现差额待复核')
        ui.press(dialog,'复核所选原范围')
    ui.modal(lambda:ui.press(desk,'定时分配记录'),choose)
    assert qty(desk.view['view'])['A','HOLD'][:2]==('1','9')
    assert platform.data['exports']=={'A':2}
    ui.claim(desk)
    assert len(desk.packages)==1 and special_schedule.records(desk.path,key)[0][2]=='已处理'
    return dict(timed=state,difference=message,confirmed_quantity='1',final_ticket='已处理',exports=platform.data['exports'])


def resume(ui, desk, platform):
    expected=json.loads((ui.root/'holding-keys.json').read_text('utf-8'))
    select(desk,expected['plan'])
    assert [p['oid'] for p in desk.packages]==expected['orders']
    ui.snap(desk,'重启后仍显示原轮次两仓单')
    before=dict(platform.data['exports'])
    desk.tabs.setCurrentIndex(1)
    assert [desk.orders.item(i,7).text() for i in range(2)]==[p['online'] for p in desk.packages]
    assert platform.data['exports']==before
    return dict(original_orders=expected['orders'],exports_before=before,exports_after=platform.data['exports'])


def exercise(ui, case):
    platform=Advice(ui.root)
    with patch.object(ui.win,'aoxiang_workflows',platform):
        desk=ui.desk('policy')
        if case=='workbench-policy-targets':
            return targets(ui,desk)
        if case=='workbench-policy-holding':
            return holding(ui,desk,platform)
        if case=='workbench-policy-timed':
            return scheduled(ui,desk,platform)
        if case=='workbench-policy-partial':
            return partial(ui,desk,platform)
        if case=='workbench-policy-resume':
            return resume(ui,desk,platform)
        raise ValueError(case)
