"""The preparation desk's local stock list. Never submits work on open or refresh."""
from __future__ import annotations

import shutil
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QDialog,QHBoxLayout,QLineEdit,QMessageBox,QVBoxLayout

from business_ui import GridModel, grid, run
from runtime_support import Cancelled
from ui_controls import button, label
from .audit import ReviewRequired
from .availability import LABELS, snapshot, summary
from .eligibility import local_authority
from .scope import Request, REUSE, FILL, UPDATE, frozen_reports, format_time, eligible, catalog_impact
from .store import Center
from .ui import guarded


def _line(layout):
    line=QHBoxLayout()
    layout.addLayout(line)
    return line


class Stores(GridModel):
    changed=Signal()

    def __init__(self,*args):
        self.selected=set()
        super().__init__(*args)

    def flags(self,index):
        flags=super().flags(index)
        return flags|Qt.ItemFlag.ItemIsUserCheckable if index.column()==0 else flags

    def data(self,index,role=Qt.ItemDataRole.DisplayRole):
        if index.isValid() and index.column()==0 and role==Qt.ItemDataRole.CheckStateRole:
            code=self.rows[self.indices[index.row()]][1]
            return Qt.CheckState.Checked if code in self.selected else Qt.CheckState.Unchecked
        return super().data(index,role)

    def setData(self,index,value,role=Qt.ItemDataRole.EditRole):
        if index.isValid() and index.column()==0 and role==Qt.ItemDataRole.CheckStateRole:
            code=self.rows[self.indices[index.row()]][1]
            if Qt.CheckState(value)==Qt.CheckState.Checked:
                self.selected.add(code)
            else:
                self.selected.discard(code)
            self.dataChanged.emit(index,index,[role])
            self.changed.emit()
            return True
        return False


def local_list(root,day,use,codes,fixed,repo,cache,progress,cancel):
    from .impact import published_catalogs
    rows=snapshot(root,day,use,codes,progress,cancel,frozen=fixed)
    return rows,published_catalogs(repo,cache,cancel)


def _head(doc):
    return (doc or {}).get('proof',{}).get('dataset','')[:12]


def _row(doc, old, routes, impacted):
    code=doc['scope']
    fixed=doc.get('frozen')
    data=doc['version'] or (doc['sources'][0] if len(doc['sources'])==1 else {})
    track='原件' if fixed and not _head(fixed) else _head(fixed)
    stamp=format_time(data.get('observed'))
    source='正式' if data.get('mode')=='active' else '双路核对' if data else '待核'
    if not data and len(doc['sources'])>1:
        source=f"{len(doc['sources'])} 版待选"
    route=routes.get(code,{})
    return ('',code,doc['name'] or old.get('name') or code, doc['state'],doc['reason'],stamp,
            track or '—',_head(data) or '—',source,data.get('rows','—'),
            old.get('rows','待检查'),old.get('local','待检查'),
            ' / '.join(filter(None,[route.get('primary'),route.get('secondary')])) or '待核',
            '、'.join(impacted.get(code,())) or '—',data.get('account','—'),
            doc['command'],doc['task'])


class SourceDialog(QDialog):
    def __init__(self, prep):
        h=self.host=prep.host
        super().__init__(h)
        from work_repository import today
        self.prep=prep
        self.path=h.work_repository.path
        self.root=self.path.parent
        self.day=h.job_day
        self.original=h.loaded
        self.use='update' if self.original else 'daily'
        self.fixed=frozen_reports(self.original)
        self.codes=prep.updates.scope() or None
        self.epoch=prep.updates.epoch
        self.rows=[]
        self.next=None
        self.catalog_cache={}
        self.dependencies={}
        self.setWindowTitle('本批经营资料 · '+self.day)
        self.setObjectName('reusableSources')
        self.resize(1200,690)
        layout=QVBoxLayout(self)
        head=_line(layout)
        self.title=label('正在核对本地版本','section')
        head.addWidget(self.title,1)
        head.addWidget(button('刷新列表',self.reload))
        head.addWidget(button('资料设置与回补',self.manage))
        self.warehouse=label('','muted')
        layout.addWidget(self.warehouse)
        tools=_line(layout)
        self.query=QLineEdit()
        self.query.setClearButtonEnabled(True)
        self.query.setPlaceholderText('筛选店号、名称、状态或采集号')
        tools.addWidget(self.query,1)
        tools.addWidget(button('勾选筛选内',lambda:self.change(True)))
        tools.addWidget(button('清空勾选',lambda:self.change(False)))
        tools.addWidget(button('勾选店许可',self.configure))
        self.table,self.model=grid(self,('选','门店编码','门店名称','资料状态','原因和下一步',
            '本地观测时间','已采用版','可选版','读取方式','候选源行','已检查商品','其中地采',
            '本批供货仓','共享变化','账号摘要','原采集号','平台任务'),
            preferred_widths=(46,125,175,95,238,202,123,123,95,91,103,92,126,120,96,224,178),model_class=Stores)
        self.table.setObjectName('reuseScope')
        self.table.doubleClicked.connect(lambda _index:self.detail())
        self.model.selected.update(prep.selected_stores())
        self.model.changed.connect(self.refresh_count)
        self.model.modelReset.connect(self.refresh_count)
        self.query.textChanged.connect(self.model.filter)
        layout.addWidget(self.table,1)
        self.scope_note=label('')
        layout.addWidget(self.scope_note)
        self.take=button(REUSE,lambda:self.proceed(REUSE),True)
        self.missing=button(FILL,lambda:self.proceed(FILL))
        self.update_stores=button(UPDATE,lambda:self.proceed(UPDATE))
        self.has_today=self.day==today()
        local=_line(layout)
        local.addWidget(label('仅本地'))
        local.addWidget(self.take)
        local.addWidget(button('查看原任务',self.detail))
        local.addWidget(button('版本变化与影响',self.impact))
        local.addStretch(1)
        remote=_line(layout)
        remote.addWidget(label('平台取数' if self.has_today else '跨日不可取数'))
        remote.addWidget(self.missing)
        remote.addWidget(self.update_stores)
        remote.addStretch(1)
        remote.addWidget(button('返回',self.reject))
        self.note=label('勾选后按可见范围办理。不同采集号请分别采用。平台取数需在下一步确认。','muted')
        layout.addWidget(self.note)

    def guard(self):
        h=self.host
        if (h.job_day!=self.day or h.loaded is not self.original or self.prep.updates.epoch!=self.epoch
                or h.work_repository.path!=self.path or h.worker or h.closing or h.readonly
                or h.input_dirty and (self.original or h.sales.paths)):
            raise ReviewRequired('本批已有变化或正在办理。请回到准备数据，先完成原检查')

    def chosen(self):
        visible=set(self.model.indices)
        return [r for i,r in enumerate(self.rows) if i in visible and r['scope'] in self.model.selected]

    def refresh_count(self):
        rows=self.chosen()
        outside=len(self.model.selected)-len(rows)
        self.scope_note.setText(summary(rows)+'  ·  筛选外勾选 '+str(outside)+' 家不办理')
        for action,widget in ((REUSE,self.take),(FILL,self.missing),(UPDATE,self.update_stores)):
            count=len(eligible(rows,action))
            widget.setEnabled(bool(count) and (self.has_today or action==REUSE))
            widget.setText(f'{action}（{count} 家）')

    def change(self, checked):
        if checked:
            self.model.selected.update(self.rows[i]['scope'] for i in self.model.indices)
        else:
            self.model.selected.clear()
        if self.model.indices:
            self.model.dataChanged.emit(self.model.index(0,0),self.model.index(len(self.model.indices)-1,0))
        self.refresh_count()

    @guarded
    def reload(self):
        self.guard()
        h=self.host
        before=self.table.currentIndex().row()
        prior=self.rows[self.model.indices[before]]['scope'] if 0<=before<len(self.model.indices) else ''
        values,cache=run(self,local_list,(self.root,self.day,self.use,self.codes,self.fixed,
                               h.catalog_repository,self.catalog_cache),'仅查询本地已核验资料')
        self.guard()
        self.routes=h.catalog_repository.routes()
        for code,settings in h.store_widgets.items():
            if settings.get('primary'):
                self.routes[code]=dict(primary=settings['primary'].currentData(),
                                       secondary=settings['secondary'].currentData())
        self.catalog_cache=cache
        self.catalogs={wh:value for wh,(_,value) in cache.items()}
        self.changed,self.impacted,self.unknown=catalog_impact(
            self.fixed,self.routes,self.prep.controls.adopted_catalogs(),self.catalogs)
        self.rows=values
        self.model.selected.intersection_update(r['scope'] for r in values)
        self.model.replace(_row(r,h.store_widgets.get(r['scope'],{}),self.routes,self.impacted) for r in values)
        self.model.filter(self.query.text())
        for i,n in enumerate(self.model.indices):
            if values[n]['scope']==prior:
                self.table.selectRow(i)
                break
        self.title.setText(summary(values).replace('已选','范围',1))
        wh='　'.join(k+' '+str(v.get('revision','待核'))[:10] for k,v in self.catalogs.items()) or '仓资料待核'
        self.warehouse.setText(f'当前仓档案　{wh}　共享资料变化涉及 {len(self.impacted)} 家。原批仍按冻结依据办理。')
        self.refresh_count()

    def manage(self):
        from .ui import open_desk
        open_desk(self.host)
        self.reload()

    @guarded
    def configure(self):
        from .identity import Access
        from .ui import Policy
        self.guard()
        codes=[r['scope'] for r in self.chosen()]
        if not codes:
            raise ReviewRequired('请勾选需要设置许可的门店')
        auth=local_authority(self.root)
        if set(codes)-auth.targets.keys():
            raise ReviewRequired('存在未核验的门店，不可扩大许可')
        scopes=[Access('ax',auth.account,c,'replenishment') for c in codes]
        center=Center(self.root)
        values=[center.features(a) for a in scopes]
        if any('compatibility' in flags for flags in values):
            raise ReviewRequired('兼容模式下保留原设置，退出后再调整')
        policy=Policy(self,scopes,values)
        policy.setWindowTitle(f'翱象 · 账号 {auth.account[:10]} · 所选 {len(codes)} 家门店')
        if not policy.exec():
            return
        self.guard()
        if local_authority(self.root)!=auth:
            raise ReviewRequired('本机绑定或门店已变化，请刷新清单')
        changes={k:b.isChecked() for k,b in policy.boxes.items() if b.isEnabled()
                 and b.checkState()!=Qt.CheckState.PartiallyChecked}
        center.configure_many(scopes,changes,actor=policy.actor.text(),reason=policy.reason.text(),expected=values)
        self.reload()

    @guarded
    def detail(self):
        from interaction_ui import show_rows
        i=self.table.currentIndex().row()
        if i<0:
            raise ReviewRequired('点选一行查看原任务，查看不取数')
        r=self.rows[self.model.indices[i]]
        data=[(v['command'],v['task'],v['day'],v['clock'],v['time'],v['rows'],v['columns'],
               '正式' if v['mode']=='active' else '双路核对',v['proof']['dataset'],v['proof']['source_sha'])
              for v in r['sources']]
        data+=[(v.get('command',''),v.get('task',''),self.day,v['reason'],'—','—','—','待核','—','—')
               for v in r['issues']]
        show_rows(self,'原任务 · '+r['scope'],['原采集号','平台任务','业务日','依据','观测时间','行','列',
                  '方式','版本','原件摘要'],data,r['reason']+'。这里只读本地记录。待核时从翱象取数记录按原号继续。')

    def impact_rows(self,targets):
        result=[]
        for row in self.rows:
            c=row['scope']
            item=row.get('version') or {}
            old=row.get('frozen') or {}
            if c not in self.impacted and c not in targets and c not in self.unknown and c not in self.dependencies:
                continue
            shared='、'.join(self.impacted.get(c,())) or ('供货待核' if c in self.unknown else '无')
            route=self.routes.get(c,{})
            scope=' / '.join(w for w in (route.get('primary'),route.get('secondary')) if w)
            if c not in targets:action='保留本批'
            elif item.get('proof',{}).get('source_sha') in old.get('files',[]):action='同摘要，再核身份'
            else:action='替换后需重算' if old else '新增检查'
            result.append([c,row['name'],_head(old) or ('原件' if old else '—'),
                           _head(item) or '—',action,shared,'、'.join(self.dependencies.get(c,())) or '—',
                           scope or '待核',row['reason']])
        return result

    def show_impact(self,targets,*,confirm=False):
        from interaction_ui import review_rows
        from .impact import details
        from parameter_schema import signature
        self.guard()
        h=self.host
        # Snapshot controls on the GUI thread. Read the database and saved
        # versions on the helper thread, only for explicit impact previews.
        memory=getattr(h,'_calculation_settings',{}) if getattr(h,'_calculation_input',None) is self.original else {}
        prior=[c for c in self.fixed if c in h.results or c in memory]
        configs={}
        for c in prior:
            if h.store_widgets.get(c,{}).get('invalid',True):
                continue
            try:
                configs[c]=dict(parameter_signature=signature(h.config_for(c)),supply_route=self.routes.get(c))
            except (ValueError,KeyError):
                continue
        self.dependencies=(run(self,details,(self.path,self.day,prior,h.results,memory,configs),
                              '仅比较本批当前规则和原快照') if prior else {})
        self.guard()
        affected=len(set(self.fixed).intersection(targets))
        note=(f'本次核对 {len(targets)} 家，原批另 {len(self.fixed)-affected} 家保留。'
              '资料更换会使对应的原计算与人工调整失效，采用后须明确重算。原签发和原草稿保留。'
              f'仓版本变化影响 {len(self.impacted)} 家，规则变动或待核 {len(self.dependencies)} 家。'
              '原批保持冻结。换用新仓请另开作业，选原资料并确认计算。')
        versions='　'.join(f'{wh} {old} → {new}' for wh,(old,new) in self.changed.items())
        return review_rows(self,'版本变化与影响',['门店编码','名称','已用版','可选版','本次','变化仓','规则变化或待核','本批供货仓','原因'],
                           self.impact_rows(targets),note+'\n'+versions,'确认采用' if confirm else '',
                           widths=(116,152,110,110,136,106,145,170,240))

    def impact(self):
        try:
            self.reload()
            self.show_impact({r['scope'] for r in eligible(self.chosen(),REUSE)})
        except Cancelled:
            self.note.setText('已停止核对，原批保留')
        except Exception as exc:
            QMessageBox.warning(self,'核对版本变化',str(exc)[:300])

    def proceed(self,action):
        try:
            self.guard()
            selected=eligible(self.chosen(),action)
            if not selected:
                raise ReviewRequired('请先勾选符合条件的门店')
            if action==REUSE:
                sources=[r['version'] for r in selected]
                if len({v['command'] for v in sources})!=1:
                    raise ReviewRequired('涉及多个原采集号。请按采集号筛选后分别办理，原勾选保留。')
                if self.original and not self.show_impact({r['scope'] for r in selected},confirm=True):
                    return
                value=run(self,confirm_recommended,(self.root,self.day,self.use,sources),'核对选定版本及许可')
                self.next=action,value
            else:
                self.next=action,Request.preview(self.root,self.day,self.use,action,selected)
            self.guard()
            self.accept()
        except Cancelled:
            self.note.setText('核对已停止，保留原批。')
        except Exception as exc:
            self.note.setText('未采用，'+str(exc)[:200])
            QMessageBox.warning(self,'请先核对经营资料',str(exc)[:300])


def confirm_recommended(root,day,use,sources,progress,cancel):
    from .picker import confirm
    return confirm(root,day,use,sources,progress,cancel,automatic=True)


def open_sources(prep):
    h=prep.host
    if h.closing or h.worker or h.readonly:
        return
    root=h.work_repository.path.parent
    try:
        if not Center.optional(root):
            from .ui import open_desk
            free=shutil.disk_usage(root).free/(1024**3)
            msg=QMessageBox(h)
            msg.setWindowTitle('启用经营资料复用')
            msg.setText(f'资料保存在 {root}\n所在磁盘可用 {free:.1f} GiB。'
                        '可先建立空索引，再按原任务核对店仓、用途和读取权限。未选范围保持原设置。')
            start=msg.addButton('查看设置与回补',QMessageBox.ButtonRole.AcceptRole)
            stay=msg.addButton('暂不启用',QMessageBox.ButtonRole.RejectRole)
            msg.setDefaultButton(stay)
            msg.exec()
            if msg.clickedButton()==start:
                open_desk(h)
            if not Center.optional(root):
                return
        dialog=SourceDialog(prep)
        try:
            dialog.reload()
            if not dialog.exec() or not dialog.next:
                return
            dialog.guard()
            action,value=dialog.next
        finally:
            dialog.deleteLater()
        if action==REUSE:
            from aoxiang_input_ui import adopt
            return adopt(h,value,merge=bool(h.loaded),stay_current=True)
        from aoxiang_fetch_ui import open_fetch
        return open_fetch(h,codes=value.codes,merge=bool(h.loaded),reuse_request=value)
    except Cancelled:
        return
    except Exception as exc:
        QMessageBox.warning(h,'经营资料待核',str(exc)[:300])
