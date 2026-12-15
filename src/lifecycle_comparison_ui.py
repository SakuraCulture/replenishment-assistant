"""Two focused summary export actions; exact selected or full queried scope."""
import copy
from datetime import datetime
from PySide6.QtWidgets import QDialog,QVBoxLayout,QHBoxLayout,QComboBox,QMessageBox
from ui_controls import label,button
from business_ui import run
import export_locations,lifecycle_comparison as service

class Scope(QDialog):
    def __init__(self,parent,level,selected,count):
        super().__init__(parent);self.setObjectName('lifecycleComparisonScope');self.setWindowTitle('导出'+('收货进度' if level=='progress' else '订单级对比' if level=='order' else '门店级对比'));self.resize(720,280)
        v=QVBoxLayout(self);v.addWidget(label('入库数量、金额为观察值。正式实收另列归档状态。' if level=='progress' else '货值统一按签发价比较；实际付款金额单列。未导入与已确认0分开。','section'))
        self.scope=QComboBox()
        if selected:self.scope.addItem(f'仅勾选的 {selected} 张订单（含跨页勾选）','selected')
        if count:self.scope.addItem(f'当前查询筛选的全部 {count} 张订单（跨所有页）','filtered')
        v.addWidget(self.scope);v.addWidget(label('每张仓单一行，只读本机最近同步记录。' if level=='progress' else '门店汇总仅包含上述范围内的订单，同时附门店分仓、订单对比和差异商品。' if level=='store' else '每张店仓单一行，附差异商品和实际付款金额；不拆成多个文件。','muted'))
        row=QHBoxLayout();back=button('取消',self.reject);back.setDefault(True);row.addWidget(back);row.addWidget(button('选择保存位置并导出',self.accept,True));v.addLayout(row)

def check_filtered_heads(heads, count, expected):
    from order_keys import execution_reference
    if len(heads) != count:
        raise ValueError('当前筛选订单数量已变化，请刷新后重新导出')
    if expected is not None and (len(expected) != count or
            frozenset(map(execution_reference, heads)) != expected):
        raise ValueError('筛选内仓单或签发修订、办理依据已变化，请刷新核对后重新导出')


def open_export(widget,level):
    host=widget.host
    if host.closing:return
    selected=sorted(widget.checked.values(),key=lambda h:h.get('list_position',0));request=copy.deepcopy(getattr(widget,'applied_request',None));count=getattr(widget,'count',0)
    if not selected and (not count or request is None):QMessageBox.information(widget,'暂无可导出的订单','先查询订单，再选择需要的范围。');return
    # Freeze identities before the scope chooser or the file dialog processes new events.
    expected=None
    combination=''
    if request and request.get('_joined_filter') is not None:
        expected=frozenset(tuple(ref) for ref in widget.selection_refs)
        from joined_filter import Plan, unpack
        from joined_orders import fields, SCOPES
        combination=Plan(fields(request.get('fulfillment_view') or request.get('stage_view')),
                         unpack(request['_joined_filter']),scopes=SCOPES,as_of=request.get('_joined_day')).describe()
    dialog=Scope(widget,level,len(selected),count if request else 0)
    if dialog.exec()!=QDialog.DialogCode.Accepted:dialog.deleteLater();return
    scope=dialog.scope.currentData();dialog.deleteLater()
    title='收货进度' if level=='progress' else '订单级生命周期对比' if level=='order' else '门店级生命周期对比'
    target,_=export_locations.save_file(widget,'保存'+title,title+'_'+datetime.now().strftime('%Y%m%d_%H%M%S')+'.xlsx','Excel (*.xlsx)')
    if not target:return
    def calculate(progress, cancel):
        if scope=='filtered':
            heads=service.all_heads(host.work_repository.path,host.repository.folder/'lifecycle_index.sqlite3',
                                    request,progress=progress,cancel=cancel)
            # Scope changed after the list query: do not silently export another count.
            check_filtered_heads(heads,count,expected)
            fields={'from':'开始日期','to':'结束日期','search':'搜索内容','warehouse':'仓库','status':'订单进度','stage_view':'工作环节','stage_filter':'环节筛选','lock':'锁单状态'}
            stages={'return':'回传处理','payment':'付款核对','receipt':'收货核对','jst':'聚水潭导入单'}
            scope_text='当前筛选全部；'+ '；'.join(f'{fields[k]}：{stages.get(v,v) if k=="stage_view" else v}' for k,v in request.items() if k in fields and v)
            if request.get('jst_generation'):
                from daily_batch import GENERATION_FILTERS
                scope_text+='；聚水潭生成状态：'+GENERATION_FILTERS[request['jst_generation']]
            if combination:
                scope_text+='；组合筛选：'+combination
        else:heads=selected;scope_text=f'勾选的{len(heads)}张订单（含跨页勾选）'
        return service.export(host.work_repository.path,heads,target,level,scope_text,progress=progress,cancel=cancel)

    def summary(receipt):
        if level=='progress':return f"已导出 {receipt['orders']} 张仓单的收货进度，未改变正式实收。"
        return f"{receipt['stores']} 家门店、{receipt['orders']} 张店仓单。货值按签发价。"

    if center := getattr(host,'production_tasks',None):
        exported = {}

        def view():
            if not exported:
                host.show_section(3)
                return
            from readable_ui import file_result_dialog
            path=exported['path']
            center.show_view(('comparison-export',path),
                             lambda:file_result_dialog(host,[path],'对比报表已导出',summary(exported)))

        return center.submit(calculate,(),title,scope=f'{count if scope=="filtered" else len(selected)} 张仓单',
                             success=exported.update,route=view,resources=('files',),
                             outcome=lambda receipt:('COMPLETE',summary(receipt)))

    try:
        receipt=run(widget,calculate,(),'导出'+title)
        from readable_ui import file_results
        file_results(widget,[receipt['path']],'对比报表已导出',summary(receipt))
        return receipt
    except Exception as exc:
        from runtime_support import Cancelled
        if isinstance(exc,Cancelled):host.status.setText('对比导出已取消，原订单未变。')
        else:
            from lifecycle_ui import warn
            warn(widget,exc)
