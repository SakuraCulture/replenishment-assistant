"""Business-facing warehouse maintenance controls for the batch workbench."""
from pathlib import Path
from collections import Counter
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame,QVBoxLayout,QHBoxLayout,QCheckBox,QFileDialog,QDialog,QTableWidget,QTableWidgetItem,QLineEdit,QAbstractItemView,QComboBox,QMessageBox
from ui_controls import label,button,FileCard
import result_semantics as semantics
from app_defaults import supply_route_choices
import engine,warehouse_catalog
import warehouse_newness as newness

class WarehouseUi:
    def make_warehouse_panel(self):
        panel=QFrame();panel.setObjectName('card');v=QVBoxLayout(panel);v.addWidget(label('分仓商品资料 · 分别维护','section'));self.catalog_labels={};self.catalog_buttons={}
        self.catalog_sync_btn=button('聚水潭连接设置 / 刷新仓资料',self.open_catalog_sync);v.addWidget(self.catalog_sync_btn)
        for wh in warehouse_catalog.WAREHOUSES:
            row=QHBoxLayout();row.addWidget(label(wh,'section'));row.addStretch()
            pick=button('导入'+wh+'资料',lambda checked=False,w=wh:self.choose_catalog(w))
            self.catalog_buttons[wh]=pick;row.addWidget(pick)
            row.addWidget(button('查看'+wh+'资料',lambda checked=False,w=wh:self.show_catalog(w)))
            recent=button('45天新品',lambda checked=False,w=wh:self.show_recent(w))
            recent.setObjectName('warehouseRecent'+wh);row.addWidget(recent);v.addLayout(row)
            text=label('尚未导入','muted');self.catalog_labels[wh]=text;v.addWidget(text)
        self.new_product_layout=QVBoxLayout()
        v.addLayout(self.new_product_layout)
        from business_flow_ui import disclosure
        toggle,maintenance,mv=disclosure('恢复与旧版资料兼容',panel);v.addWidget(toggle);v.addWidget(maintenance)
        self.catalog_maintenance_toggle=toggle;self.catalog_maintenance_layout=mv
        mv.addWidget(button('恢复以前保存的仓资料',self.restore_catalog))
        self.master_legacy=QCheckBox('兼容0.4混合资料（不启用主从仓）');mv.addWidget(self.master_legacy)
        self.products=FileCard('旧版混合商品资料','仅用于兼容已有“仓归属”资料');self.products.hide();mv.addWidget(self.products)
        self.master_legacy.toggled.connect(lambda checked:toggle.setChecked(True) if checked else None)
        self.master_legacy.toggled.connect(self.products.setVisible);self.master_legacy.toggled.connect(self.file_changed);self.products.changed.connect(self.file_changed)
        self.refresh_catalog_labels();return panel
    def open_catalog_sync(self):
        from catalog_sync_ui import open_sync
        open_sync(self)
    def refresh_catalog_labels(self):
        for wh,text in self.catalog_labels.items():
            c=self.catalogs.get(wh)
            self.catalog_buttons[wh].setText(('更新' if c else '导入')+wh+'资料')
            if not c:text.setText('尚未导入；表内不需要仓库标识');continue
            kind='全商品档案' if c.get('kind')=='jst_full_archive' else '普通商品资料'
            pending=f" · 档案待核 {c['quarantine_count']} 行" if c.get('quarantine_count') else ''
            text.setToolTip('资料版本：'+c['revision'])
            text.setText(f"{kind} · {len(c['items']):,}款{pending}\n{Path(c['source_path']).name} · 导入 {c['imported_at']}")
        if hasattr(self,'refresh_focus'):self.refresh_focus()
    def choose_catalog(self,warehouse):
        from import_ui import choose
        paths=choose(self,'catalog','导入到'+warehouse+'（全商品档案或普通商品资料）');path=paths[0] if paths else None
        if path:self.import_catalog_path(path,warehouse)
    def restore_catalog(self):
        if self.worker or getattr(self,'readonly',False):return
        d=QDialog(self);d.setWindowTitle('恢复仓商品资料');v=QVBoxLayout(d);choices=QComboBox();v.addWidget(choices)
        v.addWidget(label('将所选历史快照发布为该仓当前资料。新补货和新分配将使用该快照的库存，请核对库存时间。'))
        for wh in warehouse_catalog.WAREHOUSES:
            for entry in self.catalog_repository.history_entries(wh):
                c=entry['metadata'];choices.addItem(f"{wh} · {c['imported_at']} · {c['count']}款 · {c['revision']}",entry)
        row=QHBoxLayout();row.addWidget(button('取消',d.reject));go=button('下一步：核对恢复范围',d.accept);go.setEnabled(choices.count()>0);row.addWidget(go);v.addLayout(row)
        if d.exec()==QDialog.DialogCode.Accepted:
            try:
                entry=choices.currentData();expected=self.catalog_repository.current_digest(entry['warehouse'])
                catalog=self.catalog_repository.read_history_entry(entry)
            except Exception as exc:self.failed('历史仓资料未恢复：'+str(exc));return
            self.catalog_imported(catalog,expected_digest=expected)
    def import_catalog_path(self,path,warehouse):
        try:expected=self.catalog_repository.current_digest(warehouse)
        except Exception as exc:self.failed('当前仓资料读取失败：'+str(exc));return
        self.job(warehouse_catalog.import_catalog,(path,warehouse),lambda c:self.catalog_imported(c,expected_digest=expected))
    def catalog_imported(self,catalog,**options):
        from interaction_ui import confirm
        old=self.catalogs.get(catalog['warehouse'])
        message=catalog['warehouse']+f"：{len(old['items']) if old else 0} → {len(catalog['items'])} 款\n原版本：{old['revision'] if old else '未导入'}\n新版本：{catalog['revision']}\n将完整更新并保存，跨批次复用；本次须重新检查，历史快照不变。"
        warning=warehouse_catalog.execution_warning(catalog)
        if warning:message+='\n\n'+warning
        manual=(catalog.get('source_observation') or {}).get('scope')=='manual'
        if catalog.get('quarantine_count'):
            message+=f"\n{catalog['quarantine_count']} 行档案资料缺失，单列待核。"
        if manual:
            message+='\n\n请核对聚水潭报表的发货仓为'+catalog['warehouse']+'，销量无限制、状态全部、已取消排除零数据，并保留排除发货前取消商品。'
        if not confirm(self,'确认更新并保存仓资料',message):return
        if manual:
            catalog['source_observation'].update(scope='manual_confirmed',reportWarehouse=catalog['warehouse'],
                query={'sales':'unlimited','enabled':'all','excludeZero':False,
                       'excludeCancelledBeforeShipment':True,'reportedBy':'导入人确认'})
        try:self.catalog_repository.save(catalog,**options)
        except Exception as exc:self.failed('仓资料保存失败，原资料保留：'+str(exc));return
        self.current_warehouse_adopted(catalog)
        self.status.setText(catalog['warehouse']+f"资料已保存 {len(catalog['items']):,} 款；请重新检查本次补货建议。"+warning)
    def current_warehouse_adopted(self,catalog):
        if getattr(self,'closing',False) or getattr(self,'readonly',False):return
        wh=catalog['warehouse']
        if public := getattr(self, 'public_products', None):
            public.schedule()
        if self.catalogs.get(wh)==catalog:return
        self.catalogs={**self.catalogs,wh:catalog};self.refresh_catalog_labels()
        desk = getattr(self,'daily_desk',None)
        if desk is not None:
            desk.review.catalogs_current = None
            desk.schedule()
        if self.loaded and getattr(self,'_calculation_input',None) is self.loaded:
            # Checks and retries of the accepted calculation still own the old inputs.
            return
        self.refresh_current_priority()
        # A background publication updates the default catalog. Never create
        # an unsaved work item on an empty, untouched workbench.
        if (catalog.get('operating') and not self.loaded and not self.sales.paths
                and not self.results and not self.active_plan and not self.job_dirty
                and not self.saved_time and not self.worker):
            self.update_controls()
            return
        self.file_changed()
    def show_catalog(self,warehouse,*,catalogs=None):
        catalog=(self.catalogs if catalogs is None else catalogs).get(warehouse)
        if not catalog:QMessageBox.information(self,'尚未导入',warehouse+'尚无保存的商品资料。');return
        dialog=QDialog(self);dialog.setWindowTitle(warehouse+' · 已保存资料');dialog.resize(1040,650);v=QVBoxLayout(dialog)
        counts=Counter(str(r.get('商品状态')) for r in catalog['items'].values());v.addWidget(label(f"{warehouse} · {len(catalog['items']):,}款 · {' · '.join(k+' '+str(n)+'款' for k,n in counts.items())}",'section'))
        v.addWidget(label(f"文件：{Path(catalog['source_path']).name} · 导入：{catalog['imported_at']}。库存为导入时快照。",'muted'));toggle,technical=__import__('readable_ui').technical(dialog,'原位置：'+catalog['source_path']+'\n资料版本：'+catalog['revision']);v.addWidget(toggle);v.addWidget(technical)
        search=QLineEdit();search.setPlaceholderText('搜索商品名称 / 编码');v.addWidget(search)
        rows=list(catalog['items'].values());fields=['商品编码','商品名称','商品状态','可用数','基本售价','出库箱规','分类']
        table=QTableWidget(len(rows),len(fields));table.setHorizontalHeaderLabels(fields);table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers);table.setColumnWidth(0,180);table.setColumnWidth(1,320);v.addWidget(table,1)
        for i,r in enumerate(rows):
            for j,k in enumerate(fields):table.setItem(i,j,QTableWidgetItem(semantics.fmt(r.get(k))))
        from joined_filter_ui import readonly_table, Field
        filters=readonly_table('warehouse.saved',dialog,v,table,fields,index=v.indexOf(table),
            scope=warehouse+' · 已保存的仓资料快照',mapping={3:Field('available','可用数','number')},
            base=lambda i:search.text().casefold() in (str(rows[i].get('商品编码',''))+' '+str(rows[i].get('商品名称',''))).casefold())
        search.textChanged.connect(filters.refresh_rows)
        v.addWidget(button('关闭',dialog.accept));dialog.exec()
    def show_recent(self,warehouse,*,catalogs=None):
        from warehouse_new_ui import NewWarehouseProducts
        from work_repository import today
        value=(self.catalogs if catalogs is None else catalogs).get(warehouse)
        NewWarehouseProducts(self,warehouse,value,today()).exec()
    def install_route_widgets(self, store, saved):
        from daily_tables import ChoiceValue
        choices = tuple((wh if wh in self.catalogs else wh+'（未导入）', wh)
                        for wh in warehouse_catalog.WAREHOUSES)
        primary = ChoiceValue((('请选择主仓', None), *choices))
        secondary = ChoiceValue((('无从仓', None), *choices))
        route = saved.get(store, {})
        for field, name in ((primary, 'primary'), (secondary, 'secondary')):
            field.setCurrentIndex(max(0, field.findData(route.get(name))))
            field.setEnabled(bool(self.loaded.get('catalogs')))
            field.currentIndexChanged.connect(lambda *_: self.route_changed(store))
        self.store_widgets[store].update(primary=primary, secondary=secondary)
    def route_changed(self,store):
        if self.initializing:return
        self.invalidate([store])
        if hasattr(self,'refresh_parameter_label'):self.refresh_parameter_label(store)
        self.selection_changed(changed={store})
    def route_for(self,store):
        w=self.store_widgets[store]
        return warehouse_catalog.validate_route({'primary':w['primary'].currentData(),'secondary':w['secondary'].currentData()},self.loaded['catalogs'])
    def bulk_routes(self):
        codes=self.selected_codes()
        if not codes or not self.loaded.get('catalogs'):QMessageBox.information(self,'选择门店','请在分仓资料模式下先勾选门店。');return
        dialog=QDialog(self);dialog.setWindowTitle('批量设置门店主从仓');v=QVBoxLayout(dialog);v.addWidget(label(f'设置所选 {len(codes)} 家门店的供货顺序；主从仓不能相同。'))
        choices=supply_route_choices()
        combo=QComboBox()
        for text,value in choices:combo.addItem(text,value)
        v.addWidget(combo);v.addWidget(button('应用到所选门店',dialog.accept,True));v.addWidget(button('取消',dialog.reject))
        if dialog.exec()==QDialog.DialogCode.Accepted:
            route=combo.currentData()
            for s in codes:
                for key in ['primary','secondary']:
                    widget=self.store_widgets[s][key];widget.setCurrentIndex(widget.findData(route[key]))
