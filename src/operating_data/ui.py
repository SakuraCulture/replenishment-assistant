"""Operating data desk. Read-only on entry. No platform APIs."""
from __future__ import annotations

from collections import Counter
from functools import wraps
import json
from pathlib import Path

from PySide6.QtCore import Qt,QTimer
from PySide6.QtWidgets import (QCheckBox,QComboBox,QDialog,QFileDialog,QFormLayout,QHBoxLayout,
    QLineEdit,QMessageBox,QPlainTextEdit,QSpinBox,QTabWidget,QVBoxLayout,QWidget)

from business_ui import grid,run
from ui_controls import button,label
from runtime_support import Cancelled
from . import bindings,catalog,export
from .audit import ReviewRequired
from .identity import Access,READERS
from .store import Center
from .blocks import decode


PURPOSE={'default_catalog':'仓商品档案','stockout_analysis':'缺货分析','scheduled_replenishment':'定时仓档',
         'allocation_baseline':'分配库存','replenishment':'门店建议'}
MODE={'capture':'自动入库','backfill':'历史回补','shadow':'双路核对','history':'历史追溯',
      'strategy':'策略测算','stockout':'缺货分析','daily':'日常补货','update':'单店更新',
      'scheduled':'定时补货','allocation':'库存分配','retire':'允许登记新件退出范围'}
STATE={'READY':'已核验','REVIEW':'待核','WAITING':'待续写','WRITING':'写入中','CHECKING':'复核中',
       'DAMAGED':'待恢复','PARTIAL':'部分快照','CONFLICT':'冲突待核','MISSING':'缺原件',
       'RESERVED':'保留引用','APPLIED':'已采用'}
# Expose only the accepted rollout steps. Never opt a store or warehouse in by default.
AVAILABLE={'capture','backfill','history','shadow','stockout','strategy','daily','update','scheduled','allocation','retire'}


def guarded(fn):
    @wraps(fn)
    def call(self,*_):
        try:
            return fn(self)
        except Cancelled:
            self.note.setText('已停止。保留已写入的检查点，可按原采集记录继续。')
        except Exception as exc:
            self.note.setText('未完成，请核对原记录。'+str(exc)[:240])
            QMessageBox.warning(self,'经营资料待核',str(exc))
    return call


def _scope(a):
    return ' · '.join(['翱象' if a.platform=='ax' else '聚水潭',a.scope,
                       PURPOSE.get(a.purpose,a.purpose),'账号 '+a.account[:10]])


def _line(parent):
    row=QHBoxLayout()
    parent.addLayout(row)
    return row


def _plain(parent):
    view=QPlainTextEdit()
    view.setReadOnly(True)
    parent.addWidget(view)
    return view


class Detail(QDialog):
    def __init__(self,parent,center,ref,a):
        super().__init__(parent)
        self.center,self.ref,self.a=center,ref,a
        self.setWindowTitle('资料详情 · 原始坐标与类型')
        self.resize(1040,700)
        event,data=center.inspect_ref(ref,a,'history',review=True)
        with center.open(ref,a,review=True) as book:
            sheets=list(book.sheets)
        v=QVBoxLayout(self)
        v.addWidget(label(_scope(a)+'  ·  '+STATE[data['state']]+'  ·  '+event.day,'section'))
        body=_plain(v)
        body.setMaximumHeight(156)
        d=json.loads(data['detail'])
        body.setPlainText('\n'.join([
            ('历史普通档案，仅供原用途追溯    ' if event.template=='legacy_catalog' else '')+'采集号 '+event.operation+'   项 '+event.item+'   平台任务 '+event.task,
            '观察 '+event.observed+'    采集 '+event.collected+'    '+data['codec']+' / '+data['parser'],
            '版本 '+ref['dataset'],'原件 SHA-256 '+event.source_sha,
            '业务 SHA-256 '+data['business_sha'],
            '核验记录 '+('、'.join(d['issues']+d['protected']) or '原表结构及单元格逐一核对通过')]))
        row=_line(v)
        self.sheet=QComboBox()
        for s in sheets:
            state={'visible':'可见','hidden':'隐藏','veryHidden':'深度隐藏'}[s['state']]
            self.sheet.addItem(f"{s['index']}  {s['name']} · {state} · {s['max_row']} × {s['max_col']}",s['index'])
        row.addWidget(self.sheet,1)
        row.addWidget(label('原行号'))
        self.number=QSpinBox()
        self.number.setRange(1,1048576)
        self.number.setValue(2)
        row.addWidget(self.number)
        row.addWidget(button('查看原行',self.display,True))
        self.note=label('','muted')
        v.addWidget(self.note)
        self.table,self.model=grid(self,['原列','原名','同名序号','映射','类型','原值','格式','公式或参数'],
                                   preferred_widths=(66,140,84,112,94,218,100,164))
        v.addWidget(self.table,1)
        self.sheet.currentIndexChanged.connect(self.display)
        v.addWidget(button('关闭',self.reject))
        self.display()

    @guarded
    def display(self):
        n,no=self.sheet.currentData(),self.number.value()
        with self.center.open(self.ref,self.a,review=True) as book:
            seq=book.seq
            raw=book.db.execute('''SELECT * FROM source_block WHERE content=? AND sheet=? AND first_row<=?
                                   AND last_row>=?''',(seq,n,no,no)).fetchone()
            row=next((r for r in decode(raw) if r[0]==no),None) if raw else None
            fact=book.db.execute('SELECT disposition,row_sha FROM source_row WHERE content=? AND sheet=? AND row_no=?',
                                 (seq,n,no)).fetchone()
            if row is None:
                self.model.replace([])
                self.note.setText('该原行不存在。未补零或拼接相邻行。')
                return
            from .audit import stable_bytes,digest
            if not fact or fact[1].hex()!=digest(stable_bytes(row)):
                raise ReviewRequired('源行索引破损，请恢复对应版本')
            self.note.setText(' · '.join([fact[0],'隐藏行' if row[1] else '可见行','行摘要 '+fact[1].hex()]))
            cells={c[0]:c for c in row[2]}
            values=[]
            for col,name,occurrence,mapping in book.structure['maps'][n-1]['fields']:
                c=cells.get(col)
                if not c:
                    values.append([col,name or '',occurrence,mapping or '','缺列','—','',''])
                else:
                    text='空单元格' if c[2] is None else '空文本' if c[2]=='' else c[2]
                    kind={'inlineStr':'内联文本','s':'共享文本','str':'文本','n':'数值','e':'错误',
                          'd':'日期','b':'布尔'}[c[1]]
                    number,mask=book.formats[c[3]]
                    values.append([col,name or '',occurrence,mapping or '',kind+' · '+c[1],text,
                                   mask or ('常规' if not number else f'内置格式 {number}'),str(c[4] or '')])
            self.model.replace(values)


class Policy(QDialog):
    def __init__(self,parent,accesses,settings):
        super().__init__(parent)
        self.setWindowTitle('按采集范围设置')
        self.resize(610,540)
        v=QVBoxLayout(self)
        v.addWidget(label(f'本次只修改所选的 {len(accesses)} 个账号、店仓与用途组合','section'))
        v.addWidget(label('半选项维持各自设置，清空勾选会关闭。关闭新读入口会保留历史版本、采用清单和业务结果。'
                          '未单独设置自动入库时，随已许可的办理用途启用。历史原件不清退。','muted'))
        self.boxes={}
        self.touched=set()
        for key,title in MODE.items():
            if not all(key in READERS[a.purpose] or key in ('capture','backfill','retire') for a in accesses):
                continue
            box=QCheckBox(title)
            self.boxes[key]=box
            count=sum(key in active for active in settings)
            box.setTristate(0<count<len(settings))
            box.setCheckState(Qt.CheckState.Checked if count==len(settings) else
                              Qt.CheckState.PartiallyChecked if count else Qt.CheckState.Unchecked)
            box.setEnabled(key in AVAILABLE)
            box.stateChanged.connect(lambda _state,k=key:self.touched.add(k))
            line=_line(v)
            line.addWidget(box)
            line.addWidget(label(f'已开 {count}/{len(settings)}' if box.isEnabled() else '未放行','muted'))
            line.addStretch()
        form=QFormLayout()
        self.actor,self.reason=QLineEdit(),QLineEdit()
        form.addRow('经办人',self.actor)
        form.addRow('变更依据',self.reason)
        v.addLayout(form)
        row=_line(v)
        row.addWidget(button('取消',self.reject))
        row.addWidget(button('确认设置',self.accept,True))

    def changes(self):
        # Do not turn defaults into explicit grants or refusals when editing
        # another purpose. Mixed selections keep each existing setting.
        return {k:b.isChecked() for k,b in self.boxes.items() if b.isEnabled()
                and b.checkState()!=Qt.CheckState.PartiallyChecked
                and (k not in ('capture','backfill') or k in self.touched)}

    def accept(self):
        if not self.actor.text().strip() or not self.reason.text().strip():
            QMessageBox.warning(self,'缺少变更记录','请填写经办人和本次变更依据')
            return
        super().accept()


class Desk(QDialog):
    def __init__(self,root,parent=None):
        super().__init__(parent)
        self.root=Path(root)
        self.center=None
        self.sources=[]
        self.versions=[]
        self.setWindowTitle('统一经营数据中心')
        self.resize(1140,720)
        v=QVBoxLayout(self)
        head=_line(v)
        heading=label('统一经营数据中心','section')
        heading.setWordWrap(False)
        head.addWidget(heading)
        head.addStretch()
        self.create_btn=button('在当前资料目录建立索引',self.initialize,True)
        head.addWidget(self.create_btn)
        self.rescue=button('进入兼容模式',self.toggle_compatibility)
        head.addWidget(self.rescue)
        head.addWidget(button('刷新本地记录',self.refresh))
        head.addWidget(button('备份与恢复说明',self.help))
        self.summary=label('','muted')
        v.addWidget(self.summary)
        self.tabs=QTabWidget()
        v.addWidget(self.tabs,1)
        def tab(text):
            widget=QWidget()
            self.tabs.addTab(widget,text)
            return QVBoxLayout(widget)
        versions=tab('采集与版本')
        row=_line(versions)
        self.find=QLineEdit()
        self.find.setClearButtonEnabled(True)
        self.find.setPlaceholderText('按日期、店仓、账号摘要、用途、任务号或状态查找')
        row.addWidget(self.find,1)
        self.filter=QComboBox()
        self.filter.addItems(['所有状态','仅已核验','未核验或待恢复'])
        row.addWidget(self.filter)
        self.table,self.model=grid(self,['业务日','平台与范围','状态','观察时刻','原始行','单元格','版本号','平台任务号','采集号'],
                                   preferred_widths=(105,270,115,206,94,100,155,140,150))
        self.table.setSelectionMode(self.table.SelectionMode.SingleSelection)
        self.table.doubleClicked.connect(self.details)
        versions.addWidget(self.table,1)
        self.find.textChanged.connect(self.model.filter)
        self.filter.currentIndexChanged.connect(self.render)
        row=_line(versions)
        for name,fn in [('查看资料详情',self.details),('核验选中版本',self.verify),('导出原件副本',self.original),
                        ('导出业务复原表',self.copy),('查看采用记录',self.references)]:
            row.addWidget(button(name,fn))
        inputs=tab('历史回补与来源设置')
        inputs.addWidget(label('仅核对本机原采集记录，按所选记录处理。不会派发平台请求、重算订单或切换原作业依据。','muted'))
        row=_line(inputs)
        self.search=QLineEdit()
        self.search.setClearButtonEnabled(True)
        self.search.setPlaceholderText('查找待回补记录或要设置的范围')
        row.addWidget(self.search,1)
        self.scan_btn=button('读取本机采集账本',self.discover)
        row.addWidget(self.scan_btn)
        self.source_view,self.source_model=grid(self,['平台与范围','业务日','回补状态','原件摘要','当前开关','核验说明'],
                                                preferred_widths=(275,108,124,172,180,240))
        self.search.textChanged.connect(self.source_model.filter)
        inputs.addWidget(self.source_view,1)
        row=_line(inputs)
        row.addWidget(button('选中筛选结果',self.source_view.selectAll))
        row.addWidget(button('设置选中范围',self.configure))
        row.addWidget(button('按原号回补或继续',self.fill,True))
        adoption=tab('作业采用与恢复')
        self.held,self.hold_model=grid(self,['作业','修订','入口','范围','采用状态','主库操作','清单号'],
                                    preferred_widths=(185,140,105,135,100,155,220))
        adoption.addWidget(self.held,1)
        row=_line(adoption)
        row.addWidget(button('查看已冻结版本',self.view_binding))
        row.addWidget(button('查原主库回执并核对',self.reconcile,True))
        self.log=_plain(tab('核验与变更记录'))
        protection=tab('原件保护')
        protection.addWidget(label('默认保留所有原件。先在采集与版本页选择标准格式样本，再核对其来源和退出资格。\n'
            '已核实的来源须单独批准，且只对未来新件生效。退出需在离线备份与恢复入口逐件核对。','muted'))
        self.protection=_plain(protection)
        row=_line(protection)
        row.addWidget(button('检查所选版本的保留依据',self.protected))
        row.addWidget(button('登记同类新件的批准范围',self.plan_retention))
        archive=tab('月库与容量')
        archive.addWidget(label('按作业业务月分区。封存会核验旧版本并锁定已有内容。补录仍归原月，保留新旧版本。','muted'))
        self.months,self.sizes=grid(self,['业务月','状态','版本数','物理行（含重复版本）','封存后补录','文件字节数','封存时刻或说明','分区编号'],
                                   preferred_widths=(96,93,76,170,105,135,228,235))
        self.months.setSelectionMode(self.months.SelectionMode.SingleSelection)
        archive.addWidget(self.months,1)
        row=_line(archive)
        row.addWidget(button('检查月份与占用',self.inspect_months))
        row.addWidget(button('核验并封存所选月份',self.seal_month))
        self.note=label('','muted')
        v.addWidget(self.note)
        v.addWidget(button('关闭',self.reject))
        self.refresh()

    @guarded
    def protected(self):
        from .retention import _enabled
        ref,a=self.selected(True)
        event,data=self.center.inspect_ref(ref,a,'history',review=True)
        with self.center.reader() as db:
            one=db.execute('SELECT id,status,relpath,approvals FROM retention WHERE dataset_id=?',
                            (ref['dataset'],)).fetchone()
            count=db.execute('SELECT count(*) FROM ref WHERE dataset_id=?',(ref['dataset'],)).fetchone()[0]
            log=list(db.execute('SELECT action,reason,at FROM retention_log WHERE id=? ORDER BY seq',
                                (one[0],))) if one else []
        lines=[_scope(a),event.day+'    '+ref['dataset'],'原件 SHA-256    '+ref['source_sha'],
               f'业务冻结引用    {count} 项']
        if event.origin!='auto':
            lines.append('历史回补或手工资料，永久排除。')
        if data['state']!='READY':
            lines.append('核验尚未通过，保留原件。')
        try:
            _enabled(self.center,a)
            lines.append('来源开关已开。只处理通过完整核验的未来新件。')
        except ReviewRequired as exc:
            lines.append(str(exc))
        if not one:
            lines.append('本版未在采集时进入经批准的暂存范围，继续保护原件。')
        else:
            lines.extend(['清单号    '+one[0],one[2],'最早复核时刻    '+json.loads(one[3])['after']])
            state={'HELD':'保留','SKIP':'跳过','PREVIEW':'预览','RELEASING':'处置中，待核实',
                   'RELEASED':'已退出','REVIEW':'待核对'}
            lines.extend(f'{at}    {state.get(action,action)}    {reason}' for action,reason,at in log)
        self.protection.setPlainText('\n'.join(lines))

    @guarded
    def plan_retention(self):
        from .retention_ui import review_future
        ref,a=self.selected()
        key=review_future(self,self.center,ref,a)
        if key:
            self.note.setText('已登记该来源和格式的未来新件范围，未清理任何文件。编号 '+key[:16])
            self.protected()

    @guarded
    def toggle_compatibility(self):
        from .compatibility import switch
        active,_=self.fallback
        view=QDialog(self)
        title='退出兼容模式' if active else '进入兼容模式'
        view.setWindowTitle(title)
        v=QVBoxLayout(view)
        v.addWidget(label('退出后恢复切换前的范围设置。仅在确认经营库和全部采用记录可用后操作。'
                 if active else '暂停新入库、双路核对、版本选择和原件退出。新作业沿原业务路径。\n'
                 '已冻结作业只沿已确认的主库回执继续。缺少版本时须先恢复。\n'
                 '请先结束新取数和待保存工作。不会回滚单据、补发平台请求或改写付款。'))
        form=QFormLayout()
        actor,reason=QLineEdit(),QLineEdit()
        form.addRow('经办人',actor)
        form.addRow('切换依据',reason)
        v.addLayout(form)
        row=_line(v)
        row.addWidget(button('取消',view.reject))
        row.addWidget(button('确认'+title,view.accept,True))
        if view.exec()==QDialog.DialogCode.Accepted:
            switch(self.center,self.fallback,not active,actor.text(),reason.text())
            self.refresh()
            self.note.setText('已'+title+'。请核对原作业状态再继续。')

    @guarded
    def inspect_months(self):
        from .partitions import inventory
        if not self.center:
            raise ReviewRequired('请先核实索引位置')
        def check(progress,cancel):
            progress('核实经营分区及归档状态')
            return inventory(self.center)
        self.month_data=run(self,check,(),'核实月份与占用')
        self.sizes.replace(self.month_data)
        size=sum(r[5] or 0 for r in self.month_data)
        self.note.setText(f'已登记 {len(self.month_data)} 个月份。可读月库 {size:,} 字节，索引与临时文件另计。')

    @guarded
    def seal_month(self):
        from .partitions import seal
        i=self.months.currentIndex().row()
        if i<0 or not self.center:
            raise ReviewRequired('请先检查月份与占用并选择已结束的业务月')
        month=self.month_data[self.sizes.indices[i]][0]
        if QMessageBox.question(self,'封存所选月份',
            f'将核验并锁定 {month} 已保存的内容。允许按原日期补录新版本。不会删除原件或改变订单。是否继续？',
            QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)!=QMessageBox.StandardButton.Yes:
            return
        data=run(self,seal,(self.center,month),'核验并封存')
        self.inspect_months()
        self.note.setText(f"{month} 已封存 {data['sealed']} 个版本，补录 {data['late']} 个，摘要 {data['seal'][:16]}")

    def help(self):
        QMessageBox.information(self,'备份与恢复',
           '请先正常退出业务窗口。使用交付目录的“离线备份与恢复”入口，或在程序后加 --operating-recovery。'
           '整体备份含主库、分析库、采集记录及已登记分区。需另选目录外凭据。'
           '旧订单迁移包不能用作整体恢复。')

    @guarded
    def initialize(self):
        if QMessageBox.question(self,'建立经营资料索引',
             f'将在以下目录建立空索引，所有开关初始关闭。原业务资料及旧任务保持不变。\n{self.root}',
             QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,
             QMessageBox.StandardButton.No)!=QMessageBox.StandardButton.Yes:
            return
        self.center=Center.create(self.root)
        self.refresh()
        self.tabs.setCurrentIndex(1)
        self.note.setText('索引已建立。请选择本机采集记录并设置允许入库的范围。')

    @guarded
    def refresh(self):
        self.create_btn.setVisible(False)
        self.rescue.setVisible(False)
        self.center=None
        self.versions=[]
        self.model.replace([])
        self.hold_model.replace([])
        self.sizes.replace([])
        self.protection.clear()
        self.center=Center.optional(self.root)
        if not self.center:
            self.create_btn.setVisible(True)
            self.summary.setText('尚未建立索引。当前继续使用原业务流程，保留全部原件。')
            return
        from .compatibility import status
        self.fallback=status(self.center)
        self.rescue.setVisible(True)
        self.rescue.setText('退出兼容模式' if self.fallback[0] else '进入兼容模式')
        with self.center.reader() as db:
            self.versions=[dict(r) for r in db.execute('''SELECT d.*,i.platform,i.account,i.scope,i.purpose,i.day,
                i.observed,i.task,i.operation_id FROM dataset d JOIN intake_event i ON d.event_id=i.id
                ORDER BY i.day DESC,julianday(i.observed) DESC,i.created_at DESC''')]
            self.bindings=[dict(x) for x in db.execute('SELECT * FROM binding ORDER BY created_at DESC')]
            failed=[dict(x) for x in db.execute('SELECT * FROM operation WHERE reason IS NOT NULL ORDER BY updated DESC LIMIT 100')]
            incidents=[dict(x) for x in db.execute('SELECT * FROM incident ORDER BY id DESC LIMIT 100')]
            settings=[dict(x) for x in db.execute('SELECT * FROM policy_log ORDER BY id DESC LIMIT 100')]
            recognized=db.execute('SELECT count(*) FROM backfill').fetchone()[0]
        self.log.setPlainText('\n'.join([f"{x['updated']}  {x['id'][:16]}  {x['reason']}" for x in failed]+
              [f"{x['created_at']}  {x['event_id'][:16]}  {x['code']}" for x in incidents]+
              [f"{x['changed_at']}  {x['actor']}  {_scope(Access.from_row(x))}  {MODE[x['feature']]} "
               f"{'启用' if x['enabled'] else '关闭'}  {x['reason']}" for x in settings]) or '暂无核验异常或开关变更')
        self.hold_model.replace([(r['job'],r['revision'],MODE.get(r['purpose'],r['purpose']),r['scope'],
                              STATE[r['state']],r['main_op'] or '尚未核实',r['id']) for r in self.bindings])
        ready=sum(r['state']=='READY' for r in self.versions)
        prefix='兼容模式 · ' if self.fallback[0] else ''
        self.summary.setText(prefix+f'历史回补已处理 {recognized} 条回执    已登记 {len(self.versions)} 个版本'
                           f'（已核验 {ready}，待核或未完成 {len(self.versions)-ready}）    '
                           f'月份分区 {len(self.center.partitions())} 个    采用清单 {len(self.bindings)} 份    原件按范围保护')
        self.render()
        self.render_sources()

    def render(self):
        k=self.filter.currentIndex()
        self.filtered=[r for r in self.versions if not k or (r['state']=='READY')==(k==1)]
        self.model.replace([(r['day'],_scope(Access.from_row(r)),('历史普通档案' if json.loads(r['detail'] or '{}').get('template')=='legacy_catalog' and r['state']=='READY' else STATE[r['state']]),r['observed'],r['nrows'],
                             r['ncells'],r['id'],r['task'],r['operation_id']) for r in self.filtered])
        self.model.filter(self.find.text())

    def selected(self,review=False):
        row=self.table.currentIndex().row()
        if not self.center or row<0:
            raise ReviewRequired('请先选择一条完整版本记录')
        item=self.filtered[self.model.indices[row]]
        a=Access.from_row(item)
        return self.center.by_id(item['id'],a,review=review),a

    @guarded
    def details(self):
        ref,a=self.selected(True)
        Detail(self,self.center,ref,a).exec()

    @guarded
    def verify(self):
        ref,a=self.selected()
        def check(progress,cancel):
            progress('按内容、分区、坐标、去向和摘要逐一核验')
            return self.center.verify(ref,a,cancel=cancel)
        data=run(self,check,(),'核验选中版本')
        self.note.setText(f"核验通过 · {data['sheets']} 表，{data['rows']} 行，{data['cells']} 个单元格")

    def save(self,original):
        ref,a=self.selected()
        path=None
        if original:
            if not self.sources:
                self.discover()
            source=next((s for s in self.sources if s.key==ref['event'] and s.event and s.path),None)
            if not source:
                raise ReviewRequired('未定位原采集，不可用复原表替代凭据')
            path=source.path
        folder=QFileDialog.getExistingDirectory(self,'选择独立导出目录')
        if not folder:
            return
        from functools import partial
        result=run(self,partial(export.publish,original=path),(self.center,ref,a,folder),'核验并发布资料')
        self.note.setText(f"已生成 {result['name']} · SHA-256 {result['sha256']}")

    @guarded
    def original(self):
        self.save(True)

    @guarded
    def copy(self):
        self.save(False)

    @guarded
    def references(self):
        ref,a=self.selected(True)
        with self.center.reader() as db:
            keys=[r[0] for r in db.execute('SELECT binding_id FROM ref WHERE dataset_id=?',(ref['dataset'],))]
        self.hold_model.filter('')
        if keys:
            self.tabs.setCurrentIndex(2)
            self.held.selectRow(next(i for i,r in enumerate(self.bindings) if r['id']==keys[0]))
        self.note.setText(f'本版有 {len(keys)} 项冻结引用。'+('已定位首项。' if keys else '尚无主库采用记录。'))

    def binding_key(self):
        idx=self.held.currentIndex().row()
        if not self.center or idx<0:
            raise ReviewRequired('请先选择原作业')
        return self.bindings[self.hold_model.indices[idx]]['id']

    @guarded
    def view_binding(self):
        k=self.binding_key()
        intent=bindings.load(self.center,k,verify=False)
        QMessageBox.information(self,'原作业冻结依据','清单摘要 '+intent.digest+'\n参数摘要 '+intent.params_sha+
            '\n'+'\n'.join(_scope(Access(**r['access']))+'    '+r['day']+'    '+r['dataset'] for r in intent.refs))

    @guarded
    def reconcile(self):
        key=self.binding_key()
        def check(progress,cancel):
            return bindings.reconcile(self.center,key)
        op=run(self,check,(),'核对已冻结清单及主库回执',cancellable=False)
        self.refresh()
        self.note.setText('主库已提交，已核实原操作 '+op if op else '未找到原主库回执。保留冻结依据，请沿原业务入口核实。')

    @guarded
    def discover(self):
        self.sources=run(self,catalog.discover,(self.root,),'读取本机采集账本')
        self.render_sources()
        self.note.setText(f'共找到 {len(self.sources)} 条本地采集记录。读取回执不会触发下载。')

    def render_sources(self):
        states={}
        claims={}
        flags={}
        switches={}
        if self.center:
            with self.center.reader() as db:
                states={r['key']:dict(r) for r in db.execute('SELECT * FROM backfill')}
                claims=dict(db.execute('SELECT id,identity_sha FROM intake_event'))
                from .effective import effective
                from .compatibility import read as compatibility_state
                paused=compatibility_state(db,self.center.owner)[0]
                for x in db.execute('SELECT * FROM policy'):
                    switches.setdefault(Access.from_row(x),{})[x['feature']]=x['enabled']
                for access,settings in switches.items():
                    modes=effective(access,settings)
                    flags[access]=(['兼容模式 · 暂停新读取'] if paused else
                        [('随已许可用途入库' if key=='capture' and key not in settings else MODE[key])
                         for key in MODE if key in modes])
        rows=[]
        for s in self.sources:
            saved=states.get(s.key,{})
            stage,reason=catalog.receipt_status(s,saved,claims.get(s.key))
            rows.append([_scope(s.access) if s.access else '归属待核',s.event.day if s.event else '待核',
                STATE.get(stage,'未回补'),s.sha,'、'.join(flags.get(s.access,[])) or ('已关闭' if s.access in flags else '未获本地许可'),reason])
        self.source_model.replace(rows)
        self.source_model.filter(self.search.text())

    def chosen(self):
        if not self.center:
            raise ReviewRequired('尚未建立经营资料索引')
        selected=sorted(i.row() for i in self.source_view.selectionModel().selectedRows())
        if not selected:
            raise ReviewRequired('请先选定要处理的采集记录')
        return [self.sources[self.source_model.indices[n]] for n in selected]

    @guarded
    def fill(self):
        chosen=self.chosen()
        if any(s.access and 'backfill' not in self.center.features(s.access) for s in chosen):
            raise ReviewRequired('请先为选中范围启用历史回补')
        data=run(self,catalog.resume,(self.center,chosen),'按原任务回补')
        self.refresh()
        counts=Counter(STATE[r['state']] for r in data)
        self.note.setText('本次核对结果    '+'    '.join(f'{k} {n}' for k,n in counts.items()))

    @guarded
    def configure(self):
        scopes=list(dict.fromkeys(s.access for s in self.chosen() if s.access))
        if not scopes:
            raise ReviewRequired('暂无已核实的账号及店仓范围')
        values=[self.center.features(a) for a in scopes]
        if any('compatibility' in flags for flags in values):
            raise ReviewRequired('兼容模式下保持原设置，暂不接受新的开关变更')
        policy=Policy(self,scopes,values)
        if policy.exec()!=QDialog.DialogCode.Accepted:
            return
        changes=policy.changes()
        self.center.configure_many(scopes,changes,actor=policy.actor.text(),reason=policy.reason.text(),
                                   expected=values)
        self.refresh()
        self.note.setText(f'已核对并记录 {len(scopes)} 个范围的开关。原件继续保留。')


def open_desk(host):
    Desk(Path(host.work_repository.path).parent,host).exec()
