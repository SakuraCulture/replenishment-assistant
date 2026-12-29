"""The guided Excel path keeps one immutable file and one resumable local job."""
from collections import Counter
from pathlib import Path
from sqlite3 import Error as SqliteError

from PySide6.QtCore import Qt,QSignalBlocker,QTimer
from PySide6.QtWidgets import (QDialog,QVBoxLayout,QFormLayout,QWidget,QFileDialog,
    QCheckBox,QStackedWidget,QMessageBox,QInputDialog,QPlainTextEdit,QScrollArea)
from business_ui import run
from configuration_ui import fit_dialog
from daily_desk import row
from product_strategy_ui import roster
from runtime_support import Cancelled
from strategy_tables import Table,PageBar,edit,choice,summary
from ui_controls import button,label
from work_repository import today,Conflict
import strategy_analysis as analysis
import strategy_import as flow
import strategy_import_files as files
import strategy_job as jobs
from strategy_store_scope import partition
from strategy_sources import capture_editor


def plain(text='',style=None):
    box=label(text,style)
    box.setTextFormat(Qt.TextFormat.PlainText)
    return box


def choose(parent,name):
    return QFileDialog.getSaveFileName(parent,name,name+'.xlsx','Excel (*.xlsx)')[0]


def download(parent):
    if path:=choose(parent,'商品经营策略简化模板'):
        return run(parent,files.template,(path,),'生成上下限模板')


def transfer(owner):
    if owner.mode!=1 or not owner.ready:
        raise ValueError('请切换到「全部策略记录」，选择原策略后再交接。')
    if owner.ticked-owner.lookup.keys():
        raise ValueError('有筛选外勾选，请清空勾选或重置筛选，先核对所有交接范围。')
    rows=[p for k,entries in owner.lookup.items() if not owner.ticked or k in owner.ticked for p in entries]
    if not rows:
        raise ValueError('当前没有可导出的原策略。')
    states=Counter(flow.rules.status(p,owner.day) for p in rows)
    scope='当前勾选' if owner.ticked else '全部筛选结果（含其他页）'
    until='长期' if any(not p['end'] for p in rows) else max(p['end'] for p in rows)
    note=(f"{scope} · {len({p['store'] for p in rows})} 店 · {len({p['sku'] for p in rows})} 款 · "
          f"{len(rows):,} 条原策略\n"+'　'.join(f'{s} {n}' for s,n in states.items())+
          f"\n期间范围 {min(p['start'] for p in rows)} 至 {until}\n"
          "接收方须核对企业、店品及单位。清单外不变，停用及过期另核对。\n请确认并填写所属企业范围")
    company,ok=QInputDialog.getText(owner,'导出可应用策略清单',note)
    if ok and (path:=choose(owner,'可应用策略清单')):
        out=run(owner,flow.export_scope,(path,rows,company,owner.repo,owner.stores,owner.manager.data),
                '核实原策略并导出')
        owner.message(f'已导出 {len(rows):,} 条原策略 · {out}')


def counts_text(counts):
    return '　'.join(f'{x} {counts.get(x,0):,}' for x in flow.OUTCOMES)


def period(value):
    return f"{value['start']} 至 {value['end'] or '长期'}" if value else '—'


def bounds(value):
    return flow.rules.range_text(value.get('minimum'),value.get('maximum')) if value else '—'


def receipt(owner,key=None):
    found=run(owner,lambda progress,cancel:flow.receipts(owner.repo,key),(),'查询导入回执')
    if not found:
        raise ValueError('未找到对应回执，请核对完整回执号。' if key else '尚无简表或交接作业保存回执。')
    token,stamp,actor,audit=found
    data=audit['import']
    dlg=QDialog(owner)
    dlg.setWindowTitle('最近导入回执 · 已正式保存' if not key else '原导入回执 · 已正式保存')
    layout=QVBoxLayout(dlg)
    layout.addWidget(plain(f"{stamp} · {actor} · {audit['file']['name']} · {data['options']['mode']}\n"
                           f"回执 {token} · 实际生成 {len(audit['saved']):,} 个版本"))
    layout.addWidget(plain(counts_text(data['counts'])))
    if scope:=audit.get('store_scope'):
        layout.addWidget(plain(f"作业 {audit['job'][:8]} · 原表 {scope['total']:,} 行 · "
                         f"本次办理 {len(data['ledger']):,} 行 · 当次暂缓 {len(scope['left']):,} 行（保留原稿）"))
    layout.itemAt(0).widget().setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    table=Table(dlg)
    lookup={str(n):(i,v) for n,i,v,_ in audit['saved']}
    def cells(n):
        rec=data['ledger'][n]
        old=rec.get('old') or {}
        ident,rev=lookup.get(n,(old.get('id','—'),old.get('revision','—')))
        return n,rec['state'],rec['store_name'],rec['product'],rec['why'],rec['store'],rec['sku'],ident,rev
    table.show_rows(('原表行','处理','门店','商品','办理说明','门店编码','商品编码','本机策略','版本'),
                    list(data['ledger']),cells)
    layout.addWidget(table)
    layout.addWidget(PageBar(table))
    search=edit('其他作业的完整回执号')
    layout.addLayout(row(search,button('按回执号查回',lambda:dlg.done(2)),None,button('返回管理',dlg.accept)))
    fit_dialog(dlg,1050,580)
    code=dlg.exec()
    if code==2 and search.text().strip():
        return receipt(owner,search.text().strip())


class Guided(QDialog):
    def __init__(self,owner,job=None):
        super().__init__(owner)
        self.setWindowTitle('商品经营策略 · 导入 Excel')
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint)
        self.owner=owner
        self.j=job
        self.path=None
        self.review=None
        self.busy=False
        self.saved=False
        self.catalog=None
        self.marked=set()
        self.visible_keys=[]
        self.actor=edit('实际经办人')
        self.actor.setText(job.operator if job else owner.operator)
        self.stack=QStackedWidget()
        self.head=plain('','consoleHeading')
        self.message=plain()
        self.message.setWordWrap(True)
        self.message.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout=QVBoxLayout(self)
        layout.addLayout(row(self.head,None,plain('经办人'),self.actor))
        layout.addWidget(self.stack,1)
        layout.addWidget(self.message)
        self.setup_form()
        self.setup_table()
        self.exit_btn=button('取消',self.reject)
        self.back=button('上一步',self.previous)
        self.partial=button('仅保存正常门店',lambda:self.act(lambda:self.refresh(normal_stores=True)))
        self.handled=button('已办理回执',lambda:self.act(self.read_round))
        self.directory=button('更新门店目录',lambda:self.act(self.update_directory))
        self.directory.setToolTip('增量补充门店，保留表外门店。完整同步或恢复请到门店档案')
        self.store_issues=button('按店看原因',lambda:self.act(self.show_store_issues))
        self.next_btn=button('查看差异',self.advance,True)
        layout.addLayout(row(self.exit_btn,self.handled,self.store_issues,self.directory,None,self.back,self.partial,self.next_btn))
        self.steps(1)
        fit_dialog(self,1260,745)
        if job:
            self.marked=set(job.marks)
            opts=job.form
            self.mode.setCurrentIndex(flow.MODES.index(opts['mode']))
            self.mode.setEnabled(not opts.get('rounds'))
            self.legacy_mode.setChecked(bool(opts.get('legacy_flex')))
            for key,widget in self.fields.items():
                widget.setText(opts[key])
            self.overwrite.setChecked(opts['overwrite'])
            self.file_hint.setText('续办原件 · '+job.source['file']['name'])
            self.pick.setEnabled(False)
            self.exit_btn.setText('保留草稿并返回')
            QTimer.singleShot(0,self,self.advance)

    def setup_form(self):
        page=QWidget()
        box=QVBoxLayout(page)
        box.setContentsMargins(6,2,6,4)
        self.mode=choice(('新增或更新（推荐）',*flow.MODES[1:]))
        self.hint=plain()
        self.legacy_mode=QCheckBox('旧表新增也采用箱规兼容（仅影响未指定模式的新记录）')
        box.addLayout(row(plain('1　选择业务目的','consoleHeading'),self.mode,self.legacy_mode,None))
        box.addWidget(self.hint)
        box.addSpacing(10)
        self.template=button('下载上下限模板',lambda:self.act(self.get_template))
        self.pick=button('选择 Excel 文件',self.pick_file,True)
        self.file_hint=plain('请选择填写后的 .xlsx 文件。')
        box.addLayout(row(plain('2　填写模板与统一设置','consoleHeading'),None,self.template,self.pick))
        box.addWidget(self.file_hint)
        self.instructions=plain()
        box.addWidget(self.instructions)
        self.fields={}
        self.defaults=QWidget()
        settings=QFormLayout(self.defaults)
        for key,title,hint in (('reason','统一经营原因','例如高价值商品控库存，新增行缺少原因时使用'),
                               ('start','统一生效日期','YYYY-MM-DD，新增留空按核对日'),
                               ('end','统一失效日期','YYYY-MM-DD，含当天，新增留空为长期有效')):
            self.fields[key]=edit(hint)
            settings.addRow(title,self.fields[key])
        self.overwrite=QCheckBox('更新也使用已填写的统一设置（行内明确值优先）')
        settings.addRow('',self.overwrite)
        box.addWidget(self.defaults)
        self.scope=QWidget()
        self.fields['scope']=edit('核实所属企业后，填写与来源一致的企业范围')
        self.scope.setLayout(row(plain('本机企业范围'),self.fields['scope']))
        box.addWidget(self.scope)
        box.addWidget(plain('原记录维护表可直接核对。有效上下限和失败报告仅供查阅。修正表请回到「未完成作业」回填。\n'
                            '遇到异常，可先确认保存正常门店。同店其余行随异常暂缓，保留原稿供续办。最后一步确认才改变策略。'))
        box.addStretch()
        scroll=QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setWidget(page)
        self.stack.addWidget(scroll)
        self.mode.currentIndexChanged.connect(self.describe)
        self.describe()

    def describe(self):
        i=self.mode.currentIndex()
        self.hint.setText(flow.HINTS[i])
        state=i in (3,4)
        self.scope.setVisible(i==5)
        self.legacy_mode.setVisible(i in (0,1))
        self.defaults.setVisible(i<3)
        self.template.setVisible(i!=5)
        self.instructions.setText(
            '选择来源机从「全部策略记录」导出的可应用策略清单。原编号只供追溯，空侧保留本机值。'
            if i==5 else '仅按门店编码和商品编码匹配原记录。数量及日期不变，状态重复不增版。'
            if state else '第 2 行起填门店编码、商品编码和一侧数量。编码按文本填写，不使用公式。'
            '例如上限填 1 即可。空白保留原值，0 是限制，填「清除」才移除该侧。新建默认生效，恢复只用于已停用记录。')
        if hasattr(self,'message'):
            self.message.setText('切换方式后须重新核对。变更业务目的将重置原修正，保留源表。' if self.j else '')

    def setup_table(self):
        page=QWidget()
        layout=QVBoxLayout(page)
        layout.setContentsMargins(0,0,0,0)
        self.totals={s:button(s,lambda _,state=s:self.filter_state(state)) for s in flow.OUTCOMES}
        layout.addLayout(row(*self.totals.values()))
        self.info=plain()
        self.info.setWordWrap(True)
        layout.addWidget(self.info)
        self.group=choice(['全部'])
        self.find=edit('门店、商品、编码、原因或原表行')
        self.group.currentIndexChanged.connect(self.render)
        self.find.textChanged.connect(self.render)
        self.all_btn=button('勾选筛选结果',self.mark)
        self.none_btn=button('清空勾选',self.unmark)
        self.more=button('原策略与明细',lambda:self.act(self.details))
        self.full=button('完整测算',lambda:self.act(lambda:self.refresh(exact=True)))
        layout.addLayout(row(self.group,self.find,self.more,self.all_btn,self.none_btn,self.full))
        self.table=Table(self)
        self.table.rows.checkedChanged.connect(self.counts)
        self.table.doubleClicked.connect(lambda *_:self.act(self.details))
        layout.addWidget(self.table,1)
        self.pager=PageBar(self.table)
        layout.addWidget(self.pager)
        self.scope_note=plain()
        layout.addWidget(self.scope_note)
        self.repair=QWidget()
        self.action=choice(['修改所选值','保留本机，不更改','改为新建并生效','解除旧引用','确认来源期间'])
        self.apply=button('处理勾选行',lambda:self.act(self.batch))
        self.undo=button('撤销修正',lambda:self.act(lambda:self.refresh(undo=True)))
        self.export=button('导出可修正表',lambda:self.act(self.export_fix))
        self.merge=button('回填修正表',lambda:self.act(self.import_fix))
        self.retry=button('重新核对',lambda:self.act(self.refresh))
        self.repair.setLayout(row(self.action,self.apply,self.undo,None,self.export,self.merge,self.retry))
        layout.addWidget(self.repair)
        self.impact=plain()
        layout.addWidget(self.impact)
        self.stack.addWidget(page)


    def read_round(self):
        history=self.j.form['rounds']
        index=len(history)-1
        if index:
            choices=[f"第 {i} 次 · {len(v['stores'])} 店 {v['count']:,} 行 · {v['token'][:10]}"
                     for i,v in enumerate(history,1)]
            value,ok=QInputDialog.getItem(self,'查看已办理范围','选择原回执',choices,index,False)
            if not ok:
                return
            index=choices.index(value)
        receipt(self.owner,history[index]['token'])

    def show_store_issues(self):
        from interaction_ui import review_rows
        totals=Counter()
        first={}
        for line,r in self.review['ledger'].items():
            if r['state']=='待处理':
                kind=r['group'] or '资料待核'
                key=(r['store'] or '未识别',r['store_name'],kind,
                     r['why'] if kind=='门店身份' else r['advice'])
                totals[key]+=1
                first.setdefault(key,line)
        rows=[(code,name,totals[k],kind,first[k],hint)
              for k in sorted(totals) for code,name,kind,hint in [k]]
        review_rows(self,'按店核对待处理原因',('门店编码','门店','待核行','问题','首个原表行','原因与下一步'),
                    rows,'按门店、问题和处理方法汇总。请用门店编码和问题筛选明细。\n'
                    '同店暂缓，其他正常门店可先确认。原稿保留，修正后重新核对。','',
                    widths=(163,220,72,106,96,360))

    def update_directory(self):
        from import_ui import choose
        from aoxiang_directory import import_for_settings
        paths=choose(self,'aoxiang_stores','选择翱象门店目录')
        if paths:
            run(self,import_for_settings,(self.owner.repo.path.parent,paths[0]),'同步门店目录并关联')
            self.refresh(cause='已更新门店目录')

    def steps(self,step):
        self.step=step
        continuation=bool(self.j and self.j.form.get('rounds'))
        division=self.review.get('division') if self.review else None
        held=step==3 and bool(self.review['issues'])
        self.directory.setVisible(held)
        self.store_issues.setVisible(held)
        self.partial.setVisible(held)
        self.handled.setVisible(continuation)
        self.exit_btn.setText(('保留剩余草稿' if continuation else '保留全部草稿') if self.j else '取消')
        self.stack.setCurrentIndex(int(step>=3))
        scope='正常门店' if division else '剩余门店' if continuation else '整表'
        self.head.setText({1:'导入策略',3:'3　查看差异与修正',4:'4　确认保存'+scope}[step])
        self.back.setVisible(step!=1)
        self.next_btn.setText({1:'查看差异',3:'核对'+scope,4:'确认保存'+('正常门店' if division else '')}[step])
        self.next_btn.setEnabled(step==1 or bool(self.review and not self.review['issues']))
        for w in (self.all_btn,self.none_btn,self.repair,self.full):
            w.setVisible(step==3)
        if step>=3:
            self.render()
            if division:
                self.message.setText(f"仅保存下列 {len(division['stores'])} 店 {len(division['keys']):,} 行，"
                                     f"其余 {len(division['held'])} 店 {len(division['remaining']):,} 行保留在原作业，未跳过。")
            elif step==4:
                self.message.setText(f"{scope}保存，含原编号改期 {self.review['rescheduled']:,} 条。请核对原期间和拟定期间，改期只增版本，不另建策略。")
            elif held:
                group=self.review['store_partition']
                self.partial.setEnabled(bool(group['keys']) and not group['reason'])
                self.message.setText(group['reason'] or ('同店异常暂缓整店。可先核对正常门店，再确认保存。' if group['keys']
                                      else '每店都有待处理行，请按店看原因，修正后在本作业重新核对。'))
            else:
                self.message.setText(scope+'已核对。勾选用于修正，不决定最终保存范围。')

    def previous(self):
        if self.step==4 and self.review.get('division'):
            self.act(self.refresh)
            return
        self.steps(3 if self.step==4 else 1)
        if self.step==1:
            self.message.setText('可调整统一设置，已录原表与修正仍保留。切换业务目的须重新核对。')

    def act(self,fn):
        if self.busy or self.saved:
            return
        self.busy=True
        self.message.clear()
        try:
            fn()
        except Cancelled:
            self.message.setText('已取消本次操作。正式策略未修改，可继续办理。')
        except (ValueError,OSError,SqliteError,RuntimeError) as error:
            self.message.setText(str(error))
            if self.step==4:
                self.next_btn.setEnabled(False)
                self.message.setText(str(error)+'　返回上一步重新核对。')
        finally:
            self.busy=False

    def reject(self):
        if not self.busy:
            super().reject()

    def get_template(self):
        if path:=download(self):
            self.message.setText('模板已保存至 '+str(path))

    def pick_file(self):
        path=QFileDialog.getOpenFileName(self,'选择经营策略文件','','Excel (*.xlsx)')[0]
        if path:
            self.path=path
            self.file_hint.setText('已选文件 · '+Path(path).name)
            self.message.clear()

    def advance(self):
        if self.step==1:
            self.act(self.begin)
        elif self.step==3 and not self.review['issues']:
            self.steps(4)
        elif self.step==4:
            self.act(self.save)

    def begin(self):
        opts={k:x.text().strip() for k,x in self.fields.items()}
        opts.update(mode=flow.MODES[self.mode.currentIndex()],legacy_flex=self.legacy_mode.isChecked() and self.mode.currentIndex() in (0,1),overwrite=self.overwrite.isChecked())
        if not self.j:
            if not self.path:
                self.pick_file()
            if not self.path:
                return
            job=run(self,flow.begin,(self.path,opts),'检查文件、表头及原表编码')
        else:
            job=self.j.snapshot()
            if job.edits and opts['mode']!=job.form['mode'] and QMessageBox.question(
                    self,'变更业务目的','新方式将从原表重新核对，重置本次草稿修正。确认切换？',
                    QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No)!=QMessageBox.StandardButton.Yes:
                return
        flow.set_options(job,opts)
        self.refresh(job=job)

    def inventory(self):
        h=self.owner.host
        return h.results if not h.input_dirty and h.job_day==today() else {}

    def refresh(self,*,job=None,updates=None,cause='',undo=False,exact=False,fix=None,normal_stores=False):
        current=job or self.j.snapshot()
        h=self.owner.host
        repo=self.owner.repo
        catalog=self.owner.manager.data
        if not catalog:
            self.owner.manager.schedule()
            raise ValueError('商品目录还在准备，请稍后重新核对。')
        current.operator=self.actor.text().strip()
        prior_day=current.day
        current.day=today()
        if prior_day!=current.day:
            current.rev+=1
        # Create the immutable inputs on the GUI thread. Apply file changes off it.
        if fix:
            updates=run(self,files.read_repair,(fix,current,self.review),'检查修正表')
        if updates:
            flow.correct(current,updates,cause)
        if undo:
            flow.undo(current)
        sources=capture_editor(self,current,current.stores)
        ctx=analysis.stamp(h,catalog,current.day)
        profile=h.profile
        previous=self.review
        keep=not updates and not undo
        current.marks=tuple(sorted(self.marked)) if keep else ()
        def validate(progress,cancel):
            progress('核实本机目录、相关策略及期间')
            stores=roster(repo.path)
            if fix and (current.day!=self.j.day or
                        analysis.ledger_versions(repo,self.j.stores)!=previous['store_versions'] or
                        analysis.roster_proof(stores,self.j.stores)!=previous['roster'] or
                        self.owner.manager.cache.signatures()!=self.catalog.signatures):
                raise Conflict('修正依据已变化，原草稿保留。请重新核对后导出修正表。')
            flow.recheck(current,repo,cancel)
            progress(f'核对 {len(current.active):,} 行，检查原策略与实际上下限')
            result=analysis.run_review(current,tuple(sorted(current.active)),repo,stores,catalog,sources,sources,
                profile,ctx,{},cancel,lambda i,total:progress(f'测算补货影响 · {i}/{total} 店'),
                exact=exact,normal_stores=normal_stores)
            if normal_stores:
                scope=result['division']
                if any(scope.get(k)!=v for k,v in previous['store_partition'].items()):
                    raise Conflict('可办理的门店范围已经变化，请重新核对全部再确认')
            else:
                result['store_partition']=partition(current,result['ledger'])
            progress('保留原表、修正与未完成作业')
            current.disk=jobs.save_job(repo,current,progress,cancel)
            return result
        report=run(self,validate,(),'核对导入与补货影响')
        self.j=current
        self.catalog=catalog
        self.review=report
        self.pick.setEnabled(False)
        self.file_hint.setText('作业原件 · '+current.source['file']['name'])
        self.exit_btn.setText('保留草稿并返回')
        self.marked=set(current.marks)
        self.undo.setEnabled(bool(current.form['undo']))
        cross=current.form['mode']==flow.APPLY
        self.export.setEnabled(bool(report['issues']) and not cross)
        self.merge.setEnabled(self.export.isEnabled())
        self.action.setCurrentIndex(1 if cross else 0)
        for state,x in self.totals.items():
            x.setText(f"{state} {report['counts'][state]:,}")
            x.setEnabled(bool(report['counts'][state]))
        groups=Counter(r['group'] for r in report['ledger'].values() if r['group'])
        with QSignalBlocker(self.group),QSignalBlocker(self.find):
            self.find.clear()
            self.group.clear()
            self.group.addItem(f"全部 {len(report['ledger']):,}",'')
            if report['issues']:
                self.group.addItem('待核门店全部行','待核门店')
                self.group.addItem('正常门店全部行','正常门店')
            if report['rescheduled']:
                self.group.addItem(f"原编号改期 {report['rescheduled']:,}",'改期')
            for s,n in groups.most_common():
                self.group.addItem(f'{s} {n:,}',s)
            for s in flow.OUTCOMES:
                if report['counts'][s]:
                    self.group.addItem(f'{s} {report["counts"][s]:,}',s)
        self.impact.setText(summary(report)+('　存在未来策略，当日测算不代表未来变化。' if any(
            c['values']['start']>current.day for c in report['proposal']['changes']) else ''))
        self.steps(4 if normal_stores else 3)
        if cause:
            self.message.setText(cause+f" · 已重核 {len(current.active):,} 行，待处理 {len(report['issues']):,} 行。")

    def filter_state(self,state):
        with QSignalBlocker(self.find):
            self.find.clear()
        self.group.setCurrentIndex(self.group.findData(state))
        self.render()

    def render(self,*_):
        if not self.review:
            return
        report=self.review
        ledger=report['ledger']
        group=self.group.currentData()
        word=self.find.text().strip().lower()
        split=report.get('store_partition') or report['division']
        held=set(split['held'])
        self.visible_keys=[n for n,r in ledger.items() if (not group or group in (r['group'],r['state']) or group=='改期' and r.get('rescheduled')
            or group=='待核门店' and r['store'] in held or group=='正常门店' and r['store'] not in held) and
            (not word or word in ' '.join([str(n),r['store_name'],r['product'],r['store'],r['sku'],r['why']]).lower())]
        def values(n):
            r=ledger[n]
            old,new=r['old'],r['new']
            effective=flow.rules.range_text(*r['effective']) if r['effective'] else '—'
            outcome='同店暂缓' if r['store'] in held and r['state']!='待处理' else r['state']
            return (n,outcome,r['store_name'] or r['store'],r['product'],bounds(old),bounds(new),period(old),period(new),effective,r['why'],
                    r['advice'],r['store'],r['sku'],(new or {}).get('reason',''),(old or {}).get('upper_mode','严格上限') if old else '—',(new or {}).get('upper_mode','严格上限') if new else '—')
        # Both dates must be visible even when the table recomputes widths on a step change.
        span=max(182,self.table.fontMetrics().horizontalAdvance('2000-12-31 至 2099-12-31')+22)
        widths=((49,) if self.step==3 else ())+(76,76,162,172,114,114,span,span,121,255,260,175,185,225,125,125)
        self.table.show_rows(('原表行','结果','门店','商品','原下限 / 上限','拟下限 / 上限','原期间','拟定期间','当日有效区间',
                              '处理说明','修正建议','门店编码','商品编码','经营原因','原上限方式','新上限方式'),
                             self.visible_keys,values,self.marked if self.step==3 else None,widths=widths)
        self.counts()
        changes=[c for c in report['proposal']['changes'] if ledger[c['line']]['state']!='待处理']
        zeros=sum(x['values']['maximum']==0 for x in changes)
        clears=sum((x['before'] or {}).get(side) is not None and x['values'][side] is None
                   for side in ('minimum','maximum') for x in changes)
        stage=(f"原表 {len(self.j.rows):,} 行 · 已办 {len(self.j.rows)-len(self.j.active):,} 行 · "
               f"可办理 {len(split['stores'])} 店 {len(split['keys']):,} 行 · 待核 {len(held)} 店"
               f"（错误 {len(split['errors']):,} 行 · 同店暂缓 {split['delayed']:,} 行）\n")
        self.info.setText(stage+f"{self.j.form['type']} · {self.j.form['mode']} · 核对日 {self.j.day} · 本次 {len(ledger):,} 行 · "
                           f"唯一店品 {report['unique_pairs']:,} · 重复行 {len(ledger)-report['unique_pairs']:,}（合并 {report['duplicate_rows']:,}）"
                           f" · 存量常规重复 {report['duplicate_pairs']:,} 组 · 变更 {len(changes):,} 行（原编号改期 {report['rescheduled']:,}） · 上限为零 {zeros} · "
                           f"清除 {clears} 处 · 已存草稿 {self.j.uid[:8]}")

    def counts(self):
        inside=len(self.marked.intersection(self.visible_keys))
        self.scope_note.setText(f'筛选命中 {len(self.visible_keys):,} 行　'+
            (f'已勾选 {len(self.marked):,} 行 · 筛选内 {inside:,} · 筛选外 {len(self.marked)-inside:,}　仅修正明确勾选的同类行'
            if self.step==3 else '筛选仅供查看，确认覆盖所有页及筛选外的已核对行。'))
        self.apply.setEnabled(bool(inside) and inside==len(self.marked))

    def mark(self):
        self.marked.update(self.visible_keys)
        self.render()

    def unmark(self):
        self.marked.clear()
        self.render()

    def export_fix(self):
        if path:=choose(self,'经营策略修正表'):
            out=run(self,files.export_repair,(path,self.j,self.review),'导出待处理行')
            self.message.setText('仅编辑「修正」列，保留每一行。文件已保存至 '+out)

    def import_fix(self):
        if path:=QFileDialog.getOpenFileName(self,'回填本作业修正表','','Excel (*.xlsx)')[0]:
            self.refresh(fix=path,cause='回填修正表')


    def batch(self):
        ids=sorted(self.marked)
        ledger=self.review['ledger']
        if not ids or set(ids)-set(self.visible_keys):
            raise ValueError('存在筛选外勾选，请清空勾选或恢复完整范围。')
        if len({(ledger[n]['state'],ledger[n]['group']) for n in ids})!=1:
            raise ValueError('请按同一结果、同一问题原因分别修正。')
        action=self.action.currentIndex()
        reason=ledger[ids[0]]['group'] or ledger[ids[0]]['state']
        if any(ledger[n]['locked'] for n in ids):
            raise ValueError('清单身份或单位未核准。请重新校验来源及目标档案，不能跳过此项核验。')
        title=self.action.currentText()
        scope=f"{reason} · 勾选 {len(ids):,} 行 · {len({ledger[n]['store'] for n in ids})} 店 · 原表行 "+'、'.join(map(str,ids[:6]))
        if len(ids)>6:
            scope+=' 等'
        if action==0:
            if self.j.form['mode'] in (flow.OFF,flow.ON,flow.APPLY):
                raise ValueError('状态操作及交接清单不能修改数量。请查看原策略或核对源表。')
            dlg=QDialog(self)
            dlg.setWindowTitle('修改所选值')
            form=QFormLayout(dlg)
            form.addRow(plain(scope+'\n只调整填写的字段。空白保持本次输入，填「清除」移除一侧限制。'))
            controls={}
            for field in files.FIELDS[0 if len(ids)==1 else 2:]:
                controls[field]=edit('仅改这一列')
                form.addRow(files.TITLES[field],controls[field])
            form.addRow(row(button('取消',dlg.reject),button('应用并核对',dlg.accept,True)))
            fit_dialog(dlg,590,505)
            if not dlg.exec():
                return
            delta={k:x.text().strip() for k,x in controls.items() if x.text().strip()}
            if not delta:
                raise ValueError('没有填写修正值，原输入保持不变。')
        elif action==1:
            text,ok=QInputDialog.getText(self,title,scope+'\n这些行将明确跳过，不修改本机策略。请填写保留理由')
            if not ok:
                return
            if not text.strip():
                raise ValueError('保留本机须填写理由。')
            delta={'_skip':text.strip()}
        else:
            groups={2:('恢复无目标',),3:('引用残缺','版本变化','单元格错误'),4:('来源期间',)}
            if reason not in groups[action]:
                raise ValueError('所选处理方式不适用于这些行，请按修正建议办理。')
            note={2:'新建策略默认生效。仍需核对数量和原因，不会恢复其他记录。',
                  3:'将不再使用旧编号与版本定位。重新按本机店品和期间匹配，可能新增或更新，请重新检查结果。',
                  4:'按交接清单日期采用临时或未来规则。'}[action]
            if QMessageBox.question(self,title,scope+'\n'+note,QMessageBox.StandardButton.Yes|
                    QMessageBox.StandardButton.No,QMessageBox.StandardButton.No)!=QMessageBox.StandardButton.Yes:
                return
            delta={{2:'_new',3:'_release',4:'_ack'}[action]:True}
        self.refresh(updates={n:delta.copy() for n in ids},cause=title)

    def details(self):
        n=self.table.current()
        if n is None:
            raise ValueError('请先点击要核对的原表行。')
        r=self.review['ledger'][n]
        key=(r['store'],r['sku'])
        options=self.review['current'].get(key,())
        raw=self.j.row(n)
        dlg=QDialog(self)
        dlg.setWindowTitle(f'原表第 {n} 行 · {r["state"]}')
        layout=QVBoxLayout(dlg)
        layout.addWidget(plain(f"{r['store_name']} {key[0]}　{r['product']} {key[1]}",'consoleHeading'))
        info=QPlainTextEdit()
        info.setReadOnly(True)
        lines=[r['why'],r['advice'],'本次填写　'+'　'.join(files.TITLES[k]+' '+str(raw.get(k,'空白')) for k in files.FIELDS[2:]),
               f"原值 {bounds(r['old'])}　{period(r['old'])}",f"拟定 {bounds(r['new'])}　{period(r['new'])}"]
        if self.j.form['mode']==flow.ADD and raw.get('id'):
            lines.append(f"来源编号 {raw['id']} · 版本 {raw.get('revision','未知')}（仅追溯，按目标店品办理）")
        if raw.get('origin'):
            lines.append(f"来源 {raw['origin']} V{raw['origin_revision']} · {raw.get('unit') or '单位待核'} · 空白侧保留本机")
        lines.extend(f"{i}　{'临时' if p.get('temporary') else '常规'}　{jobs.describe(p)}　{flow.rules.status(p,self.j.day)}　{p['reason']}" for i,p in enumerate(options,1))
        p=self.review['pairs'].get(key[0],{}).get(key[1],{})
        for day,old,new in p.get('range_changes',()):
            lines.append(f"{day} 起　实际 {flow.rules.range_text(*old)} → {flow.rules.range_text(*new)}")
        info.setPlainText('\n'.join(str(x) for x in lines if x))
        layout.addWidget(info)
        selector=choice(['请选择已核实的原策略']+[f"{i}　{jobs.describe(p)}" for i,p in enumerate(options,1)])
        selector.setMinimumContentsLength(8)
        selector.setSizeAdjustPolicy(selector.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        if self.step==3 and options and not r['locked']:
            layout.addWidget(selector)
            locate=button('定位这条原策略并重核',dlg.accept,True)
            locate.setEnabled(False)
            selector.currentIndexChanged.connect(lambda i:locate.setEnabled(i>0))
            layout.addLayout(row(button('返回',dlg.reject),None,locate))
        else:
            layout.addLayout(row(None,button('返回',dlg.reject)))
        fit_dialog(dlg,810,445)
        if dlg.exec() and selector.currentIndex()>0:
            target=options[selector.currentIndex()-1]
            patch={'_target':[target['id'],target['revision']],'_ack':True}
            self.refresh(updates={n:patch},cause='明确定位原策略')

    def save(self):
        actor=self.actor.text().strip()
        if not actor or len(actor)>60:
            self.message.setText('请填写实际经办人（1 至 60 字）。')
            self.actor.setFocus()
            return
        frozen=self.review
        h=self.owner.host
        j=self.j.snapshot()
        j.operator=actor
        if frozen['issues'] or frozen['stamp']!=analysis.stamp(h,self.owner.manager.data,j.day):
            raise Conflict('目录、作业或测算依据发生变化，请重新核对。')
        src=capture_editor(self,j,j.stores)
        profile=h.profile
        def submit(progress,cancel):
            from strategy_measure import verify_model
            progress('复核库存、预算、目录和策略版本')
            analysis.verify_stock(frozen,src,self.catalog,j.day,cancel)
            verify_model(j,frozen,src,src,profile,cancel)
            progress('保存已确认门店的策略、历史及原表回执')
            return jobs.commit(j,frozen,self.owner.repo,self.owner.manager.cache,self.owner.stores,
                               actor,progress,cancel)
        self.next_btn.setEnabled(False)
        saved,pending=run(self,submit,(),'保存已核对的导入作业',cancellable=False)
        self.saved=True
        note=(f"剩余 {len(j.active)-len(frozen['keys']):,} 行请从「未完成作业」续办 · " if pending else '')
        self.owner.receipt=note+f"已保存 {len(saved):,} 个版本 · {counts_text(frozen['counts'])} · 回执 {frozen['token'][:10]}"
        self.owner.operator=actor
        h.daily_desk.schedule()
        self.accept()
