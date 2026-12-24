"""Closed synthetic Qt/sign/export acceptance; never a live platform operation."""
import copy,json,time,traceback
from pathlib import Path
from PySide6.QtCore import QTimer,Qt
from PySide6.QtTest import QTest
from version_info import diagnostic,MODEL_VERSION


def start_smoke(app,win,args):
    out=Path(args[0]);out.mkdir(parents=True,exist_ok=True);checks=[];report={};dialogs=[]
    def require(ok,text):
        if not ok:raise AssertionError(text)
        checks.append(text)
    def wait(predicate):
        until=time.monotonic()+20
        while not predicate() and time.monotonic()<until:QTest.qWait(15)
        require(predicate(),'Background task completed')
    def exercise():
        nonlocal report
        try:
            import admission,export_locations,export_receipts,normal_delivery,normal_orders,order_identity
            import result_semantics as sem
            from unittest.mock import patch
            from preissue_ui import FinalListDialog, NAME, QUANTITY
            from final_list_filter_ui import FilterDialog
            from final_list_bulk_ui import BulkDialog
            from readable_ui import failure_message
            from store_consumables import CATEGORY, GROUP, REASON
            def row(store,sku,step,qty,cat,week,month,price=2):
                names={'drink':'饮用水 550mL', 'premium':'无糖气泡水', 'food':'原味燕麦',
                       'missing':'销售资料缺失商品', 'bad-price':'基本售价待核商品'}
                return dict(B=store,E=sku,D=names.get(sku,sku),AU='山东仓',G='包',BD=step,V=price,S='启用',H=1,I=week,J=month,K=0,L=0,N=0,
                    U='快销',_category=cat,AN=2,AM=1,BH=10,BN=10,AS=qty,BV=qty*price,_source='资料匹配',
                    _meta={'blocking':[],'notes':[],'product_tags_known':True},_audit={},
                    _preview=False,_candidate_qty=qty,_candidate_amount=qty*price,_must_sell=False)
            win.results={}
            for s in ['QA1','QA2']:
                rows=[row(s,'drink',24,24,'饮料',10,30,price=2.25),row(s,'premium',24,24,'饮料',10,30,price=5.51),
                      row(s,'food',12,12,'食品',1,5),row(s,'missing',1,0,None,0,None),
                      row(s,'bad-price',1,1,'日用品',8,30,price=0)]
                rows[0]['_meta']['product_tags']='饮品，常规'
                rows[1]['_meta']['product_tags']='饮品；夏季'
                rows[0].update(AP=36,AL=12,L=12)
                rows[-1].update(BV=None,_candidate_amount=None)
                supply=row(s,'tape',1,20,CATEGORY,8,15,price=.5)
                supply.update(D='封箱胶带（门店耗材）')
                supply['_meta']['execution_exclusions']=[REASON]
                rows.append(supply)
                context=admission.snapshot(win.work_repository.path,s)
                for product in rows:
                    product['_meta']['admission']=admission.check(context,product['E'],product['_meta'])
                win.results[s]={'rows':rows,'store':s,'store_name':'验收门店'+s,'config':{'parameters':{'cap_days':21}},'budget':{'enabled':False},
                                'summary':sem.summarize(rows),'sources':{'fixture':'synthetic'},'effective_settings':{'admission':context}}
            win.states={s:{'state':'已完成','name':r['store_name'],'error':None} for s,r in win.results.items()};win.preissue_drafts={};win.input_dirty=False
            before=copy.deepcopy(win.results);d=FinalListDialog(win,list(win.results));dialogs.append(d);d.show();QTest.qWait(100)
            QTest.mouseClick(d.select_btn, Qt.MouseButton.LeftButton)
            require(len(d.model.checked)==10 and all(key[1]!='tape' for key in d.model.checked),
                    '全部工作商品批量勾选排除门店耗材')
            d.grab().save(str(out/'01-普通商品批量勾选.png'))
            QTest.mouseClick(d.quick_items[GROUP], Qt.MouseButton.LeftButton)
            require([d.proxy.index(i,3).data() for i in range(d.proxy.rowCount())]==['tape','tape'],
                    '门店耗材分组按门店单独展示，保留供货仓和商品信息')
            d.selection_scope.setCurrentIndex(1)
            require(not d.select_btn.isEnabled() and not d.bulk_btn.isEnabled() and not d.use_listing.isEnabled()
                    and not d.chosen(), '耗材分组只读，包含筛选外的批量范围也不可操作')
            d.grab().save(str(out/'02-门店耗材独立分组.png'))
            d.selection_scope.setCurrentIndex(0)
            QTest.mouseClick(d.quick_items['all'], Qt.MouseButton.LeftButton)
            d.scope.setCurrentText('全部记录（含排除）')
            require(all(d.proxy.index(i,3).data()!='tape' for i in range(d.proxy.rowCount())),
                    '全部记录（含排除）依然排除门店耗材')
            d.scope.setCurrentIndex(0)
            modal_errors=[]
            shortage=d.quick_items['stock_shortage']
            d.quick_list.ensureWidgetVisible(shortage)
            QTest.mouseClick(shortage, Qt.MouseButton.LeftButton)
            d.table.setCurrentIndex(d.display.index(0, NAME))
            require(d.column_view.currentText()=='库存数量'
                    and [d.proxy.index(i,3).data() for i in range(d.proxy.rowCount())]==['drink','drink'],
                    '快捷分组按数量查出补后低于目标的两款明细，并显示库存数量字段')
            QTest.qWait(25)
            require(d.bulk_btn.geometry().right() < d.restore_btn.geometry().left(),
                    '补后库存视图的批量调整与恢复按钮各自完整可见')
            d.grab().save(str(out/'03-补后库存缺口.png'))
            QTest.mouseClick(d.review_buttons['execution_blocked'], Qt.MouseButton.LeftButton)
            issue_rows=[i for i,(_,r) in enumerate(d.model.entries) if r['E']=='bad-price']
            require(len(issue_rows)==2 and all(d.model.qty(i)==0 and not d.model.flags(d.model.index(i,QUANTITY)) & Qt.ItemFlag.ItemIsEditable
                        for i in issue_rows), '商品阻断分组中的无有效售价商品显示 0，禁止改成正量')
            d.grab().save(str(out/'04-商品阻断.png'))
            d.quick_list.ensureWidgetVisible(d.quick_items['all'])
            QTest.mouseClick(d.quick_items['all'], Qt.MouseButton.LeftButton)
            def preview_zero():
                b=app.activeModalWidget()
                if not isinstance(b,BulkDialog):QTimer.singleShot(20,preview_zero);return
                try:
                    b.mode.setCurrentIndex(b.mode.findData('zero'))
                    b.reason.setText('隔离验收：批量清零');b.preview()
                    rows=b.prepared['rows']
                    blocked=[row for row in rows if row[2]=='bad-price']
                    require(len(blocked)==2 and all(row[4:8]==[0,0,0,0] and '商品阻断，签发量已为 0' in row[17]
                                for row in blocked), '混合批量清零不会把售价待核商品报成无法清零')
                    require(b.fill.isEnabled() and any(row[2]=='drink' and row[4:6]==[24,0] for row in rows),
                            '同批正常商品可继续批量改量')
                    b.grab().save(str(out/'05-批量清零混合预览.png'))
                except Exception:modal_errors.append(traceback.format_exc())
                finally:b.reject()
            QTimer.singleShot(20,preview_zero);d.bulk()
            require(not modal_errors,'批量清零通过真实预览并可取消')
            def configure_filters():
                f=app.activeModalWidget()
                if not isinstance(f,FilterDialog):QTimer.singleShot(20,configure_filters);return
                try:
                    tags=f.lists['tags']
                    for i in range(tags.count()):
                        if tags.item(i).text()=='饮品':tags.item(i).setCheckState(Qt.CheckState.Checked)
                    w=f.lists['categories']
                    for i in range(w.count()):w.item(i).setCheckState(Qt.CheckState.Checked if w.item(i).text()=='饮料' else Qt.CheckState.Unchecked)
                    op,low,high=f.numbers['month'];op.setCurrentIndex(op.findData('ge'));low.setText('30')
                    op,low,high=f.numbers['available'];op.setCurrentIndex(op.findData('le'));low.setText('0')
                    op,low,high=f.numbers['price'];op.setCurrentIndex(op.findData('between'));low.setText('2.25');high.setText('5.50')
                    op,low,high=f.numbers['stock_shortage'];op.setCurrentIndex(op.findData('ge'));low.setText('12')
                    op,low,high=f.numbers['held'];op.setCurrentIndex(op.findData('le'));low.setText('36')
                    f.grab().save(str(out/'01-filter-editor.png'));f.accept()
                except Exception:modal_errors.append(traceback.format_exc());f.reject()
            QTimer.singleShot(20,configure_filters);d.business_btn.click()
            matched=[d.proxy.index(i,3).data() for i in range(d.proxy.rowCount())]
            require(not modal_errors and matched==['drink','drink'],'Actual decimal unit-price, category, monthly-sales and stock conditions select the two matching rows')
            require(len(d.model.checked)==10 and len(d.chosen())==2 and '筛选外 8 条' in d.metrics.text(),'Hidden checked products preserved and default batch scope excludes them')
            d.grab().save(str(out/'02-filtered-final-list.png'))
            def configure_bulk(cancel=False):
                b=app.activeModalWidget()
                if not isinstance(b,BulkDialog):QTimer.singleShot(20,lambda:configure_bulk(cancel));return
                try:
                    b.reason.setText('隔离验收：按动销补货');b.amount.setText('1');b.preview()
                    require(b.prepared is not None and b.table.model().rowCount()==2,'Batch dialog previews every selected row and its amount change')
                    b.grab().save(str(out/('03-batch-cancel.png' if cancel else '04-batch-preview.png')))
                    if cancel:b.reject()
                    else:b.fill.click()
                except Exception:modal_errors.append(traceback.format_exc());b.reject()
            QTimer.singleShot(20,lambda:configure_bulk(True));d.bulk();require(not d.model.edits['QA1'] and win.results==before,'Cancelling batch preview leaves edits and original results unchanged')
            QTimer.singleShot(20,configure_bulk);d.bulk();require(not modal_errors,'Actual batch modal completes without errors')
            require(all(d.model.edits[s]['drink']['quantity']==48 and len(d.model.edits[s])==1 for s in win.results),'Batch adds each product own minimum pack, writes reason, and protects hidden products')
            QTest.qWait(50)
            require(d.proxy.rowCount()==0, '批量填入后缺口即时收敛，原缺口与补后持有量组合筛选自动更新')
            from PySide6.QtWidgets import QMessageBox
            d.reset_filters()
            d.tags_button.click()
            panel=d.joined.panel
            panel.lookup.setText('夏')
            require(panel.listing.count()==1 and panel.listing.item(0).text()=='夏季','常驻商品标签入口可搜索归属仓标签')
            panel.listing.item(0).setCheckState(Qt.CheckState.Checked)
            QTest.qWait(80)
            d.grab().save(str(out/'07-标签快捷入口.png'))
            panel.apply_button.click()
            require(set(d.shown())=={(s,'premium') for s in win.results},'常驻标签筛选与高级筛选一致')
            d.reset_filters()
            def find_season():
                f=app.activeModalWidget()
                if not isinstance(f,FilterDialog):QTimer.singleShot(20,find_season);return
                try:
                    tags=f.lists['tags']
                    for i in range(tags.count()):
                        if tags.item(i).text()=='夏季':tags.item(i).setCheckState(Qt.CheckState.Checked)
                    f.grab().save(str(out/'07-商品标签.png'))
                    f.accept()
                except Exception:modal_errors.append(traceback.format_exc());f.reject()
            QTimer.singleShot(20,find_season);d.business_btn.click()
            require(set(d.shown())=={(s,'premium') for s in win.results},'按夏季标签只命中两店对应商品')
            def agree_skip():
                box=app.activeModalWidget()
                if isinstance(box,QMessageBox) and box.windowTitle()=='确认本批不补':
                    box.grab().save(str(out/'08-排除影响.png'))
                    box.button(QMessageBox.StandardButton.Ok).click()
            QTimer.singleShot(50,agree_skip)
            next(a for a in d.skip_button.menu().actions() if '将当前筛选结果' in a.text()).trigger()
            d.reset_filters()
            d.check_visible(True)
            require(len(d.model.checked)==8 and all(k[1]!='premium' for k in d.model.checked),'重置并重新全选仍排除两店夏季品及耗材')
            next(a for a in d.skip_button.menu().actions() if '查看本批手动排除' in a.text()).trigger()
            QTest.qWait(80)
            require(len(d.shown())==2 and not d.bulk_btn.isEnabled() and not d.select_btn.isEnabled(),
                    '手动排除组只读，仍可核对排除原因')
            d.grab().save(str(out/'09-本批不补.png'))
            d.preview();wait(lambda:d.task is None);require(d.prepared is not None,'Final budget/risk review succeeds after batch reason assignment')
            d.confirm_all.setChecked(True);require(d.apply_btn.isEnabled(),'Apply enabled only after successful review and risk acknowledgement')
            d.apply_btn.click();wait(lambda:d.task is None);require(d.outcome['action']=='apply','Actual apply produces final results')
            win.results=d.outcome['results'];d.deleteLater();dialogs.clear()
            payload={'schema':1,'day':win.job_day,'model_version':MODEL_VERSION,'input_dirty':False,'new_focus':None,'states':win.states,'results':win.results}
            blocked=copy.deepcopy(payload);blocked['preissue_drafts']={'QA1':{'status':'待核对'}}
            repository=normal_orders.Repository(win.work_repository);old_receipts=export_receipts.recent(win.work_repository.path)
            try:normal_delivery.prepare_batch(repository,normal_delivery.probe_payload(blocked,['QA1']),['QA1']);raise AssertionError('Pending draft passed')
            except ValueError as error:require('待核对' in str(error),'Real projected export preflight blocks pending adjustment before signing')
            require(repository.headers()==[] and export_receipts.recent(win.work_repository.path)==old_receipts,'Blocked export creates neither signed order nor misleading export receipt')
            require('关闭占用文件' not in failure_message('门店尚有待核对的签发前调整：QA1'),'Pending-adjustment message does not advise closing Excel')
            from PySide6.QtWidgets import QMessageBox, QTableView
            win.preissue_drafts={'QA1':{'status':'待核对','edits':{'premium':{'quantity':48,'reason':'待核验收'}}}};messages=[]
            controller=QTimer(win);controller.setInterval(30)
            def close_message():
                modal=app.activeModalWidget()
                if isinstance(modal,QMessageBox):
                    messages.append(modal.text()+'\n'+modal.informativeText());modal.grab().save(str(out/'05-pending-export-blocked.png'));modal.reject()
            controller.timeout.connect(close_message);controller.start()
            try:win.export_current(['QA1'])
            finally:controller.stop();win.preissue_drafts={}
            (out/'main-entry-messages.json').write_text(json.dumps(messages,ensure_ascii=False,indent=2),'utf-8')
            require(bool(messages) and '应用最终数量' in messages[-1] and '关闭占用文件' not in messages[-1],'Actual main-window sign/export entry stops at preflight with actionable pending-adjustment message')
            require(repository.headers()==[] and export_receipts.recent(win.work_repository.path)==old_receipts,'Actual blocked GUI export creates no signed revision, file or export receipt')
            exports=out/'exports';exports.mkdir()
            confirmed=[]
            def sign_or_close():
                dialog=app.activeModalWidget()
                if dialog is None:
                    return
                if dialog.objectName()=='deliveryConfirm':
                    confirmed.append(dialog.text())
                    table=dialog.findChild(QTableView)
                    if table is not None:
                        model=table.model()
                        if any(model.index(i,2).data()=='tape' for i in range(model.rowCount())):
                            modal_errors.append('签发差异混入门店耗材')
                    dialog.grab().save(str(out/'06-签发确认.png'))
                    button=next(b for b in dialog.buttons() if b.text()=='确认签发并导出')
                    QTest.mouseClick(button,Qt.MouseButton.LeftButton)
                elif '导出结果' in dialog.windowTitle():
                    dialog.accept()
                elif isinstance(dialog,QMessageBox) and dialog.windowTitle()=='操作未完成':
                    modal_errors.append(dialog.text()+'\n'+dialog.informativeText());dialog.reject()
            controller.timeout.disconnect(close_message)
            controller.timeout.connect(sign_or_close);controller.start()
            try:
                with patch.object(export_locations,'directory',return_value=str(exports)):
                    win.export_current(['QA1','QA2'])
            finally:controller.stop()
            require(not modal_errors and bool(confirmed) and '商品资料阻断，签发量按 0' in confirmed[0],
                    '从主工作台签发确认可见行级归零说明，签发差异排除门店耗材'+str(modal_errors))
            paths=list(exports.glob('*.xlsx'))
            require(len(paths)==2, '从主工作台确认签发后，两家隔离门店均成功导出')
            import openpyxl
            from lifecycle_batch import export_signed
            from normal_exports import HEADERS, SHEETS
            originals=out/'original-signed';originals.mkdir()
            from contextlib import closing
            import warehouse_execution
            with closing(win.work_repository.connect()) as db:
                selected=warehouse_execution.heads(db)
            for head in selected:
                parent=repository.get(head['day'],head['store'])
                omitted=next(row for row in parent['payload']['result']['rows'] if row['E']=='premium')
                require(sem.order_quantity(omitted)==0 and omitted['_preissue']['batch_skip']
                        and omitted['_preissue']['automatic_quantity']==24,'排除商品签发量为零，原始数量可追溯')
                blocked=next(row for row in parent['payload']['result']['rows'] if row['E']=='bad-price')
                require(sem.order_quantity(blocked)==0 and blocked['AS']==1 and '基本售价' in blocked['_signing_block'],
                        '签发归档的异常商品数量为 0，原始模型数量和阻断理由均可追溯')
            reexports=export_signed(win.work_repository.path,selected,originals)
            require(len(reexports)==2,'Export of the two original signed revisions succeeds')
            for path in [*paths, *reexports]:
                book=openpyxl.load_workbook(path,read_only=True)
                try:
                    require(bool(order_identity.read(book)),'Export retains hidden signed identity')
                    require(book.active.title==SHEETS[-1] and next(book.active.iter_rows(min_row=2, values_only=True),None),
                            'Signed workbook opens on a sheet with product details')
                    codes={row[HEADERS.index('商品编码')] for sheet in SHEETS for row in
                           book[sheet].iter_rows(min_row=2, values_only=True)}
                    require('drink' in codes and not {'tape','bad-price','premium'} & codes,'签发与补导文件包含正常商品，排除夏季品、门店耗材和签发量为 0 的售价异常商品')
                finally:book.close()
            report={'passed':True,**diagnostic(),'checks':checks,'synthetic':True,'live_platform':False}
        except Exception:report={'passed':False,'checks':checks,'error':traceback.format_exc()}
        finally:
            for d in dialogs:d.dirty=False;d.reject();d.deleteLater()
            (out/'report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),'utf-8')
            win.results={};win.preissue_drafts={};win.job_dirty=False;win._discard_close=True;win.close();QTimer.singleShot(150,lambda:app.exit(0 if report.get('passed') else 1))
    QTimer.singleShot(150,exercise)
