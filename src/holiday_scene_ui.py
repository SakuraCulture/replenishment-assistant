"""Holiday setup and store/SKU reconciliation for the daily workbench."""
import copy
import csv
from datetime import date
from pathlib import Path

from PySide6.QtCore import QDate, Qt
from PySide6.QtWidgets import (QComboBox, QDateEdit, QDialog, QDialogButtonBox, QDoubleSpinBox,
    QFileDialog, QFormLayout, QHBoxLayout, QHeaderView, QLabel, QLineEdit, QTabWidget,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from admission import tags
from business_ui import run
from holiday_scenes import COLUMNS, all_scenes, attach_prior, connection, read_history, reference, save
from policy_editor_ui import Picker
from result_semantics import fmt, order_quantity
from ui_controls import button


HEADERS=('门店','商品','SKU','活动幅度','幅度基数供货','日常含趋势建议','其中趋势已调供货（件）',
         '场景净调（件）','本轮建议（件）','趋势系数','趋势影响需求（件）','活动覆盖天数','场景目标供货','说明',
         '幅度基数','最低持有','幅度调整后','最低持有再补','设置依据')


def grid():
    view=QTableWidget(0,len(HEADERS))
    view.setHorizontalHeaderLabels(HEADERS)
    view.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    header=view.horizontalHeader()
    header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
    # Keep the ordinary, trend and net quantities side by side even for long store and SKU names.
    for column,width in ((0,148),(1,192)):
        header.setSectionResizeMode(column,QHeaderView.ResizeMode.Interactive)
        view.setColumnWidth(column,width)
    for position,column in enumerate((0,1,3,5,6,7,8)):
        header.moveSection(header.visualIndex(column),position)
    return view


def display(view, records):
    view.setSortingEnabled(False)
    view.setRowCount(len(records))
    for i,values in enumerate(records):
        for j,value in enumerate(values):
            cell=QTableWidgetItem(str(value))
            cell.setToolTip(cell.text())
            view.setItem(i,j,cell)


def report_rows(result):
    rows=[]
    for d in result.get('rows',()):
        info=d.get('_holiday_scene') or {}
        for p in info.get('parts',()):
            note='；'.join(filter(None,(p.get('reason'),p.get('floor_reason')))) or (
                '原单已抵扣 '+fmt(p['prior_used'])+' 件' if p.get('prior_used') else
                '日常已覆盖' if not info['delta'] else '按箱规调整')
            rows.append((result['store_name'],d.get('D'),d['E'],f"{p['pct']:+g}%",fmt(p.get('reference')),
                fmt(info['ordinary']),fmt(info.get('trend_supply')),fmt(info['delta']) if 'delta' in p else '待核',
                fmt(order_quantity(d)),fmt(info.get('trend'),4),fmt(info.get('trend_demand')),fmt(p['days']),
                fmt(info['target']),f"{p['title']} V{p['version']} · {note}",
                '本轮去趋势日常' if p.get('basis')=='neutral' else '历史平日对照',
                fmt(p.get('minimum') or None),fmt(info.get('after_pct')),fmt(p.get('floor_added')),p.get('note','')))
    return rows


def preview_loaded(loaded,jobs,profile,progress,cancel):
    from batch_service import calculate_store
    result=[]
    for store,settings in jobs.items():
        calculated=calculate_store(loaded,store,settings,profile,progress,cancel)
        result.extend(report_rows(calculated))
    return result


def result_filters(owner,layout,view):
    from joined_filter_ui import readonly_table
    from joined_filter import Field
    return readonly_table('scene.preview',owner,layout,view,HEADERS,scope='场景明细 · 供货按全部已设店品',
           mapping={i:Field('metric'+str(i),HEADERS[i],'number') for i in (*range(3,13),15,16,17)})


def show_results(host):
    dialog=QDialog(host)
    dialog.setWindowTitle('本轮场景核对')
    dialog.resize(1190,550)
    layout=QVBoxLayout(dialog)
    view=grid()
    rows=[]
    for code in host.selected_codes() or list(host.results):
        if code in host.results:
            rows.extend(report_rows(host.results[code]))
    layout.addWidget(QLabel(f'本轮已计算的场景明细 {len(rows)} 行' if rows else '本轮已计算的所选门店按日常供货，未命中场景。'))
    result_filters(dialog,layout,view)
    layout.addWidget(view)
    display(view,rows)
    close=QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
    close.rejected.connect(dialog.reject)
    layout.addWidget(close)
    dialog.exec()


class SceneDialog(QDialog):
    def __init__(self,host):
        super().__init__(host)
        self.host=host
        self.path=host.work_repository.path
        self.setWindowTitle('节假日与活动')
        self.resize(1150,730)
        self.lines={}
        self.series={}
        self.source=''
        self.current={}
        self.approved=None
        from policy_targets import Catalog
        catalog=self.catalog=Catalog(self.path)
        self.stores={s:(r.get('name') or s,r.get('region') or '',r.get('tags') or r.get('门店标签') or '') for s,r in catalog.stores.items()}
        loaded=host.loaded or {}
        for s,name in loaded.get('stores',{}).items():
            self.stores[s]=(name,*self.stores.get(s,('', '', ''))[1:])
        self.products={}
        self.local={}
        for sku,variants in catalog.products.items():
            vals=list(variants.values())
            self.products[sku]=(vals[0].get('商品名称') or sku, {tag for v in vals for tag in tags(v.get('商品标签'))})
        for d,m in loaded.get('normalized',()):
            sku=d['E']
            self.local[d['B'],sku]=(d.get('D') or sku,set(tags(m.get('product_tags'))))
            if sku not in self.products:
                self.products[sku]=(d.get('D') or sku,set())
            self.products[sku][1].update(tags(m.get('product_tags')))
        v=QVBoxLayout(self)
        row=QHBoxLayout()
        self.library=QComboBox()
        row.addWidget(self.library,1)
        row.addWidget(button('打开场景',self.open_existing))
        row.addWidget(button('新建场景',self.reset))
        self.disable=button('停用此场景',self.stop_scene)
        row.addWidget(self.disable)
        v.addLayout(row)
        form=QFormLayout()
        self.title=QLineEdit()
        form.addRow('场景名称',self.title)
        dates=QHBoxLayout()
        for attr,title in [('prep','最早备货'),('start','活动开始'),('end','活动结束（含）')]:
            w=QDateEdit(QDate.fromString(host.job_day,'yyyy-MM-dd'))
            w.setCalendarPopup(True)
            w.setDisplayFormat('yyyy-MM-dd')
            setattr(self,attr,w)
            dates.addWidget(QLabel(title))
            dates.addWidget(w)
        form.addRow(dates)
        v.addLayout(form)
        self.tabs=QTabWidget()
        v.addWidget(self.tabs,1)
        self.shops=Picker('门店',('名称','编码','区域 / 商圈','标签'))
        self.shops.set_rows((s,(name,s,region,tag)) for s,(name,region,tag) in self.stores.items())
        self.tabs.addTab(self.shops,'选门店')
        self.skus=Picker('商品',('名称','编码','商品标签'))
        self.tag=QComboBox()
        self.tag.addItem('全部商品标签')
        self.tag.addItems(sorted({t for n,ts in self.products.values() for t in ts}))
        self.skus.filters.addWidget(self.tag)
        self.skus.predicate=lambda k: not self.tag.currentIndex() or self.tag.currentText() in self.products[k][1]
        self.tag.currentIndexChanged.connect(self.skus.rebuild)
        self.skus.joined_sites=self.item_sites
        self.skus.joined.scope_note='标签在同一仓档判断 · 批量设置按勾选并复核实际供货仓'
        self.skus.set_rows((k,(n,k,'、'.join(sorted(ts)))) for k,(n,ts) in self.products.items())
        self.tabs.addTab(self.skus,'按标签选商品')
        manage=QWidget()
        mv=QVBoxLayout(manage)
        self.targets=QTableWidget(0,9)
        self.targets.setHorizontalHeaderLabels(('门店','商品','SKU','幅度 %','幅度基数','最低持有','历史平日参照','历史活动涨跌 %','设置依据'))
        self.targets.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.targets.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        from joined_filter_ui import readonly_table
        from joined_filter import Field
        self.target_query=readonly_table('scene.assigned',manage,mv,self.targets,
             [self.targets.horizontalHeaderItem(i).text() for i in range(9)],scope='仅定位 · 预览按全部已设店品',
             mapping={i:Field('metric'+str(i),self.targets.horizontalHeaderItem(i).text(),'number') for i in (3,5,7)})
        mv.addWidget(self.targets)
        mv.addWidget(button('从草稿移除选中行',self.remove_rows))
        self.tabs.addTab(manage,'已设店品')
        self.preview_table=grid()
        preview_page=QWidget()
        previews=QVBoxLayout(preview_page)
        self.preview_query=result_filters(preview_page,previews,self.preview_table)
        previews.addWidget(self.preview_table,1)
        self.tabs.addTab(preview_page,'供货预览')
        actions=QHBoxLayout()
        self.basis=QComboBox()
        self.basis.addItem('本轮去趋势日常','neutral')
        self.basis.addItem('历史平日对照','history')
        actions.addWidget(QLabel('幅度基数'))
        actions.addWidget(self.basis)
        self.pct=QDoubleSpinBox()
        self.pct.setRange(-100,10000)
        self.pct.setSuffix(' %')
        actions.addWidget(QLabel('供货增减幅'))
        actions.addWidget(self.pct)
        self.minimum=QDoubleSpinBox()
        self.minimum.setRange(0,999999999)
        self.minimum.setSpecialValueText('不设置')
        actions.addWidget(QLabel('最低持有（件）'))
        actions.addWidget(self.minimum)
        self.note=QLineEdit()
        self.note.setPlaceholderText('设置依据（选填）')
        actions.addWidget(self.note,1)
        actions.addWidget(button('批量应用到勾选店品',lambda:self.assign(False)))
        v.addLayout(actions)
        history_tools=QHBoxLayout()
        history_tools.addWidget(QLabel('可选历史对照'))
        history_tools.addWidget(button('下载销量参照模板',self.template))
        history_tools.addWidget(button('导入可比日销量',self.import_history))
        history_tools.addWidget(button('批量采用各行历史幅度',lambda:self.assign(True)))
        history_tools.addStretch()
        v.addLayout(history_tools)
        foot=QHBoxLayout()
        self.status=QLabel()
        self.status.setWordWrap(True)
        foot.addWidget(self.status,1)
        foot.addWidget(button('预览供货变化',self.preview))
        self.enable=button('确认启用',self.publish,True)
        foot.addWidget(self.enable)
        foot.addWidget(button('关闭',self.reject))
        v.addLayout(foot)
        for edit in (self.prep,self.start,self.end):
            edit.dateChanged.connect(self.invalidate)
        self.title.textChanged.connect(self.invalidate)
        self.refresh_library()
        self.reset()

    def refresh_library(self):
        with connection(self.path) as db:
            self.saved=all_scenes(db)
        self.library.clear()
        for body in self.saved:
            self.library.addItem(f"{body['title']} · V{body['version']} · "+('启用' if body['enabled'] else '停用'),body['id'])

    def invalidate(self,*_):
        self.approved=None
        self.enable.setEnabled(False)
        self.preview_table.setRowCount(0)

    def reset(self):
        self.current={}
        self.lines={}
        self.series={}
        self.source=''
        self.title.clear()
        self.basis.setCurrentIndex(0)
        self.pct.setValue(0)
        self.minimum.setValue(0)
        self.note.clear()
        self.shops.clear()
        self.skus.clear()
        self.disable.setEnabled(False)
        self.render()
        self.tabs.setCurrentIndex(0)
        self.status.setText('选择门店和商品，可同时填写供货增减幅和最低持有。手填幅度默认使用本轮去趋势日常建议。')

    def open_existing(self):
        pos=self.library.currentIndex()
        if pos<0:return
        body=self.saved[pos]
        self.reset()
        self.current=body
        self.title.setText(body['title'])
        for k in ('prep','start','end'):
            getattr(self,k).setDate(QDate.fromString(body[k],'yyyy-MM-dd'))
        self.lines={(r['store'],r['sku']):dict(r) for r in body['lines']}
        self.disable.setEnabled(body['enabled'])
        self.render()
        self.tabs.setCurrentIndex(2)

    def stop_scene(self):
        try:
            self.current=save(self.path,{**self.current,'enabled':False})
            self.refresh_library()
            self.disable.setEnabled(False)
            self.invalidate()
            self.status.setText('已停用。新作业按日常计算，原任务保留冻结版本。')
        except (ValueError,RuntimeError) as e:self.status.setText(str(e))

    def template(self):
        path,_=QFileDialog.getSaveFileName(self,'保存销量参照模板','场景店品销量.csv','CSV (*.csv)')
        if path:
            try:
                with open(path,'w',encoding='utf-8-sig',newline='') as f:csv.writer(f).writerow(COLUMNS)
                self.status.setText('类型填「平日」或「历史活动」，每个门店、SKU、日期一行。无销量填 0，未知日留待核。')
            except OSError as e:self.status.setText(str(e))

    def import_history(self):
        path,_=QFileDialog.getOpenFileName(self,'导入可比日销量','','CSV (*.csv)')
        if not path:return
        try:
            self.series,self.source=read_history(path)
            self.invalidate()
            self.status.setText(f'已读取 {len(self.series)} 个店品的参照。批量设置时采用，已设店品可重新勾选更新。')
        except (ValueError,OSError) as e:self.status.setText(str(e))

    def item_fact(self,sku,values):
        from joined_fields import fact, column_key
        result=fact(self.skus.joined.fields,self.skus.keys[sku],offset=1)
        result[column_key('商品标签')]=values
        return result

    def item_sites(self,sku):
        tag=self.tag.currentText() if self.tag.currentIndex() else None
        groups=[tags(v['商品标签']) if v.get('商品标签') is not None else None
                for v in self.catalog.products.get(sku,{}).values()]
        if not groups:
            groups=[v[1] for (store,k),v in self.local.items() if k==sku]
        return [self.item_fact(sku,v) for v in groups if not tag or tag in (v or ())] or None

    def assign(self,history):
        try:
            if not self.shops.checked or not self.skus.checked:raise ValueError('请至少勾选一家门店和一款商品')
            updates={}
            from joined_fields import column_key
            skipped=pending=0
            plan=self.skus.joined.plan
            verify=column_key('商品标签') in plan.used
            basis=self.basis.currentData()
            minimum=self.minimum.value()
            if not (history or minimum or self.pct.value()):
                raise ValueError('请填写供货增减幅或最低持有量')
            for s in self.shops.checked:
                for sku in self.skus.checked:
                    if self.tag.currentIndex() or verify:
                        try:
                            _,item=self.catalog.supply(s,sku)
                            matched=tags(item['商品标签']) if item.get('商品标签') is not None else None
                        except ValueError:
                            matched=self.local.get((s,sku),('',None))[1]
                        ok=plan.test(self.item_fact(sku,matched)) if verify else True
                        if (self.tag.currentIndex() and self.tag.currentText() not in (matched or ())) or ok is not True:
                            pending+=int(matched is None or ok is None)
                            skipped+=1
                            continue
                    old=self.lines.get((s,sku),{})
                    observations=self.series.get((s,sku),{})
                    rates,growth=old.get('rates',[None]*7),old.get('historical')
                    if observations and (history or basis=='history'):
                        rates,growth=reference(observations,self.prep.date().toString('yyyy-MM-dd'))
                    else:
                        observations={}
                    pct=growth if history else self.pct.value()
                    if pct is None or (not pct and not minimum):
                        skipped+=1
                        continue
                    updates[s,sku]=dict(store=s,store_name=self.stores[s][0],sku=sku,name=self.products[sku][0],
                        pct=pct,basis=basis,minimum=minimum,note=self.note.text().strip(),
                        rates=rates,historical=growth,last_reference=max(observations,default=old.get('last_reference','')),
                        source=self.source if observations else old.get('source',''))
            self.lines.update(updates)
            self.render()
            self.tabs.setCurrentIndex(2)
            self.status.setText(f'勾选 {len(self.shops.checked)*len(self.skus.checked)} 个店品，本次设置 {len(updates)} 行，跳过 {skipped} 行（其中标签待核 {pending}）。可继续选择其他标签并设置不同幅度。')
        except ValueError as e:self.status.setText(str(e))

    def render(self):
        self.invalidate()
        self.targets.setRowCount(len(self.lines))
        for i,line in enumerate(self.lines.values()):
            for j,value in enumerate((line['store_name'],line['name'],line['sku'],fmt(line['pct']),
                '本轮去趋势日常' if line.get('basis')=='neutral' else '历史平日对照',fmt(line.get('minimum') or None),
                '无需导入' if line.get('basis')=='neutral' or not line['pct'] else
                f"{sum(r is not None for r in (line.get('rates') or []))}/7 天有参照",fmt(line.get('historical')),line.get('note',''))):
                self.targets.setItem(i,j,QTableWidgetItem(str(value)))

    def remove_rows(self):
        keys=list(self.lines)
        for i in {index.row() for index in self.targets.selectedIndexes() if not self.targets.isRowHidden(index.row())}:
            self.lines.pop(keys[i])
        self.render()

    def body(self):
        return dict(id=self.current.get('id'),version=self.current.get('version',0),title=self.title.text().strip(),
            prep=self.prep.date().toString('yyyy-MM-dd'),start=self.start.date().toString('yyyy-MM-dd'),
            end=self.end.date().toString('yyyy-MM-dd'),enabled=True,lines=list(self.lines.values()))

    def preview(self):
        try:
            body=self.body()
            if not body['title'] or not body['lines'] or not body['prep']<=body['start']<=body['end']:
                raise ValueError('请填写场景名称、有效日期并设置店品幅度')
            self.invalidate()
            host=self.host
            day=max(body['prep'],host.job_day)
            if day>body['end']:day=body['start']
            jobs={}
            available=(host.loaded or {}).get('stores',{}) if not host.input_dirty else {}
            with connection(self.path) as db:
                from holiday_scenes import previous
                pending=previous(db,{r['store'] for r in body['lines']},day,body['prep'])
            for r in body['lines']:
                s=r['store']
                if s not in available:continue
                if s not in jobs:jobs[s]=copy.deepcopy(host.selected_settings(s))
                item={**r,**{k:body[k] for k in ('title','start','end','prep')},'id':body['id'] or 'preview','version':body['version']+1,'prior':{}}
                attach_prior(item,pending.get((s,r['sku']),()))
                jobs[s].setdefault('holiday_scenes',{'items':{},'day':day})['items'][r['sku']]=[item]
            rows=run(self,preview_loaded,(host.loaded,jobs,host.profile),'预览场景供货') if jobs else []
            covered={(x[0],x[2]) for x in rows}
            pending_count=0
            for line in body['lines']:
                if (line['store_name'],line['sku']) not in covered:
                    pending_count+=1
                    rows.append((line['store_name'],line['name'],line['sku'],str(line['pct'])+'%',*['—']*9,
                                '本轮未取得该店品的日常建议或未覆盖活动日，运行补货时重新核对',
                                '本轮去趋势日常' if line.get('basis')=='neutral' else '历史平日对照',
                                fmt(line.get('minimum') or None),'—','—',line.get('note','')))
            display(self.preview_table,rows)
            self.tabs.setCurrentIndex(3)
            self.approved=body
            self.enable.setEnabled(True)
            message=f'按 {day} 预览。'
            if pending_count:
                message+=f'{pending_count} 个店品尚无本轮件数。可以先启用，手动或定时补货取到本轮资料后计算。'
            else:
                message+='场景净调为相对日常的件数，最低持有只补幅度调整后的缺口。'
            self.status.setText(message)
        except Exception as e:self.status.setText(str(e))

    def publish(self):
        if self.approved is None:return
        try:
            self.current=save(self.path,self.approved)
            self.refresh_library()
            self.approved=None
            self.enable.setEnabled(False)
            self.disable.setEnabled(True)
            self.status.setText(f"已启用「{self.current['title']}」V{self.current['version']}，手动和定时新作业按有效期采用。")
        except Exception as e:self.status.setText(str(e))


def open_scenes(host):
    try:SceneDialog(host).exec()
    except Exception as e:host.failed('节假日与活动 · '+str(e))
