"""Warehouse data and rule controls for the existing preparation stage."""
from PySide6.QtCore import QTimer, Signal, Slot
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QFrame, QVBoxLayout

from app_defaults import WAREHOUSES
from aoxiang_ui_common import Call
from daily_desk import Brief, menu_button, row
from ui_controls import button, label
import new_product_focus as focus
import new_product_sources as sources
import warehouse_newness as newness


def short_revision(value):
    revision = (value or {}).get('revision')
    return revision[:10] if revision else '未留存'


def time_caption(stamp):
    return str(stamp).replace('T', ' ')[:16] if stamp else '时间未留存'


def compact(control, *, accent=False):
    control.setObjectName('dailyPrepareAction')
    control.setIcon(QIcon())
    control.setMinimumSize(0, 0)
    if accent:
        control.setProperty('accent', True)
    return control


def refresh_requested(host, owner, warehouses, scope, progress, cancel):
    from browser_startup import yield_startup
    from catalog_sync_ui import collect_scoped
    yield_startup(host, 'jst', progress=progress, cancel=cancel)
    return collect_scoped(owner, host.repository.folder, host.work_repository.path, warehouses,
                          'default_catalog', None, scope, progress, cancel, report_unavailable=True)


class DataControls(QFrame):
    catalog_refresh_changed = Signal(str, str, str)

    def __init__(self, desk, legacy_details):
        super().__init__()
        self.desk, self.host = desk, desk.host
        self.legacy_details = legacy_details
        self.setObjectName('dailyPrepareControls')
        self.catalog_rows = {}
        self.refresh_scope = ()
        self.final_warehouses = set()
        self.preview = None
        self.preview_worker = None

        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(8, 6, 8, 6)
        self.body.setSpacing(2)
        h = self.host
        self.refresh_all = compact(button('一键刷新双仓', lambda: self.start_refresh(WAREHOUSES)), accent=True)
        self.section('仓库商品资料', self.refresh_all)
        for warehouse in WAREHOUSES:
            self.add_warehouse(warehouse)

        recent = menu_button('45天新品', [
            (warehouse, lambda name=warehouse: self.show_catalog(name, recent=True)) for warehouse in WAREHOUSES
        ])
        self.product_menu = menu_button('更多操作', [
            ('确认空清单', h.focus_empty_btn),
            ('查看准备采用的清单', h.view_sources),
            ('恢复与旧版资料兼容', self.legacy_details),
        ])
        self.section('新品来源', recent, self.product_menu)
        h.source_card.hide()
        selectors = []
        self.product_rows = {}
        for warehouse in WAREHOUSES:
            combo = h.source_selectors[warehouse]
            combo.activated.connect(self.desk.schedule)
            selectors.extend((label(warehouse), combo))
            self.product_rows[warehouse] = Brief()
        self.body.addLayout(row(*selectors, None, spacing=4))
        self.view_products_button = compact(button('查看本次新品清单', self.view_products))
        self.body.addLayout(row(compact(h.focus_import_btn, accent=True), self.view_products_button, None))
        for value in self.product_rows.values():
            self.body.addWidget(value)
        self.source_scope = Brief()
        self.body.addWidget(self.source_scope)

        self.priority_button = compact(button('查看各仓清单', h.show_priority))
        priority_menu = menu_button('更多操作', [('备份必卖清单', h.backup_priority),
                                              ('旧版资料与维护', self.legacy_details)])
        self.section('必卖清单', self.priority_button, priority_menu)
        self.priority_rows = {warehouse: Brief() for warehouse in WAREHOUSES}
        for value in self.priority_rows.values():
            self.body.addWidget(value)

        self.section('本次作业规则')
        self.body.addLayout(row(label('补货计划', 'consoleRowTitle'), None, compact(h.plan_btn)))
        self.plan_note = Brief()
        self.body.addWidget(self.plan_note)
        self.body.addLayout(row(label('适用活动', 'consoleRowTitle'), None, compact(h.scene_btn)))
        self.scene_note = Brief()
        self.body.addWidget(self.scene_note)
        from product_holding_workbench import open_batch
        self.strategy_button = compact(button('查看本批生效策略', lambda: open_batch(h, self.strategy_stores)))
        self.strategy_stores = ()
        self.body.addLayout(row(label('商品经营策略', 'consoleRowTitle'), None, self.strategy_button))
        self.strategy_note = Brief()
        self.body.addWidget(self.strategy_note)
        self.body.addStretch()

    def section(self, name, *actions):
        if self.body.count():
            divider = QFrame()
            divider.setObjectName('consoleJobDivider')
            divider.setFixedHeight(1)
            self.body.addWidget(divider)
        title = label(name, 'consoleHeading')
        title.setWordWrap(False)
        self.body.addLayout(row(title, None, *actions, spacing=4))

    def add_warehouse(self, warehouse):
        h = self.host
        refresh = compact(button('刷新资料', lambda: self.start_refresh((warehouse,))))
        refresh.setAccessibleName(warehouse + '刷新资料')
        view = compact(button('查看资料', lambda: self.show_catalog(warehouse)))
        view.setAccessibleName(warehouse + '查看资料')
        more = menu_button('更多', [
            ('查看资料版本与来源', lambda: self.catalog_detail(warehouse)),
            ('复制当前资料版本', lambda: self.copy_version(warehouse, current=True)),
            ('复制本批资料版本', lambda: self.copy_version(warehouse, current=False)),
            (None, None),
            ('导入仓商品原始资料', h.catalog_buttons[warehouse]),
            ('聚水潭连接设置与原任务', lambda: self.catalog_settings(warehouse)),
            ('恢复历史仓资料', h.restore_catalog),
            ('恢复与旧版资料兼容', self.legacy_details),
        ])
        more.setAccessibleName(warehouse + '更多操作')
        name = label(warehouse, 'consoleRowTitle')
        name.setWordWrap(False)
        self.body.addLayout(row(name, None, refresh, view, more, spacing=4))
        latest, adopted = Brief(), Brief()
        status = Brief('未刷新')
        status.setObjectName('dailyPrepareStatus')
        self.body.addWidget(latest)
        self.body.addLayout(row(adopted, status))
        self.catalog_rows[warehouse] = {'refresh': refresh, 'view': view, 'latest': latest,
                                        'adopted': adopted, 'status': status}
        menu = more.menu()
        menu.aboutToShow.connect(lambda: self.version_actions(menu, warehouse))

    def showEvent(self, event):
        super().showEvent(event)
        self.desk.schedule()

    def latest_catalogs(self):
        if (self.host.loaded or {}).get('intake', {}).get('frozen'):
            return self.desk.review.catalogs_current
        return self.host.catalogs

    def adopted_catalogs(self):
        return (self.host.loaded or {}).get('catalogs', {})

    def version_actions(self, menu, warehouse):
        current = (self.latest_catalogs() or {}).get(warehouse) or {}
        adopted = self.adopted_catalogs().get(warehouse) or {}
        for action, catalog in zip(menu.actions()[1:3], (current, adopted)):
            action.setEnabled(bool(catalog.get('revision')))

    def copy_version(self, warehouse, *, current):
        catalogs = (self.latest_catalogs() or {}) if current else self.adopted_catalogs()
        if revision := (catalogs.get(warehouse) or {}).get('revision'):
            QApplication.clipboard().setText(revision)
            self.host.status.setText(warehouse + ('当前资料' if current else '本批资料') + '完整版本已复制')

    def catalog_detail(self, warehouse):
        from interaction_ui import show_rows
        current = (self.latest_catalogs() or {}).get(warehouse) or {}
        adopted = self.adopted_catalogs().get(warehouse) or {}
        show_rows(self.host, warehouse+' · 商品资料版本', ['范围', '完整版本', '更新时间', '原文件', 'SHA-256'],
                  [[scope, data.get('revision', '未留存'), data.get('imported_at', '未留存'),
                    data.get('source_path', '未留存'), data.get('source_sha256', '未留存')]
                   for scope, data in (('当前最新', current), ('本批留存', adopted))])

    def catalog_settings(self, warehouse):
        from catalog_sync_ui import open_sync
        open_sync(self.host, [warehouse])

    def show_catalog(self, warehouse, *, recent=False):
        from business_ui import run
        from runtime_support import Cancelled
        h = self.host
        try:
            catalogs = run(h, lambda progress, cancel: h.catalog_repository.snapshots((warehouse,))[0],
                           (), '读取'+warehouse+'当前商品资料')
        except Cancelled:
            return
        except Exception as error:
            h.failed('仓商品资料未读到 · '+str(error))
            return
        if recent:
            h.show_recent(warehouse, catalogs=catalogs)
        else:
            h.show_catalog(warehouse, catalogs=catalogs)

    def start_refresh(self, warehouses):
        from catalog_session_ui import manager
        from interaction_ui import confirm
        from unattended_resources import configured

        h = self.host
        if h.worker or h.readonly or h.closing or getattr(h, '_large_io_dialog', None):
            return False
        if h.results and not confirm(h, '刷新当前仓商品资料',
                '将更新所选仓的当前商品资料。已有结果沿用本批留存依据，换用最新资料需重新检查。'):
            return False
        if h.worker or h.readonly or h.closing:
            return False
        self.refresh_scope = tuple(warehouses)
        self.final_warehouses.clear()
        for warehouse in warehouses:
            self.set_status(warehouse, '准备刷新')
        scope = warehouses if configured(h.repository.folder) else ()
        h.job(refresh_requested, (h, manager(h).session, warehouses, scope), self.sync_complete,
              business_event=self.sync_event, on_failed=self.sync_failed, on_cancelled=self.sync_cancelled)
        return True

    def set_status(self, warehouse, text, *, tone='', detail='', final=False):
        status = self.catalog_rows[warehouse]['status']
        status.update_text(text)
        status.setToolTip(detail or text)
        if status.property('tone') != tone:
            status.setProperty('tone', tone)
            status.style().unpolish(status)
            status.style().polish(status)
        if final:
            self.final_warehouses.add(warehouse)
        self.catalog_refresh_changed.emit(warehouse, text, detail)

    @Slot(object)
    def sync_event(self, event):
        kind = event['kind']
        if kind == 'adopted':
            warehouse = event['ack']['warehouse']
            if event['catalog']:
                self.host.current_warehouse_adopted(event['catalog'])
            self.set_status(warehouse, '已刷新', tone='ready', final=True)
        elif kind == 'unavailable':
            self.set_status(event['warehouse'], '连接待核', tone='review',
                            detail=event['message'], final=True)
        elif kind == 'status':
            state = event['state']
            phase = (state.get('active') or {}).get('phase', {})
            self.update_sync_rows(state['batches'][0], phase, event.get('adoption_errors', {}))

    def update_sync_rows(self, batch, phase, errors):
        from catalog_sync_ui import STAGES

        for item in batch['items']:
            warehouse = item['account']['warehouse']
            if warehouse not in self.refresh_scope:
                continue
            error = item.get('adoption_error') or errors.get(item['id']) or (item.get('error') or {}).get('message')
            stage = item.get('stage', '')
            if item.get('adoption'):
                self.set_status(warehouse, '已刷新', tone='ready', final=True)
            elif error:
                self.set_status(warehouse, '刷新待核', tone='review', detail=error, final=True)
            elif stage == 'CANCELLED_BEFORE_SUBMIT':
                self.set_status(warehouse, '已停止', final=True)
            elif warehouse not in self.final_warehouses:
                detail = phase.get('message', '') if phase.get('warehouse') == warehouse else ''
                status = STAGES.get(stage, '正在刷新')
                if stage == 'QUEUED' and detail:
                    status = '正在刷新'
                self.set_status(warehouse, status, detail=detail or status)

    @Slot(object)
    def sync_complete(self, result):
        if result is not None:
            self.update_sync_rows(result['batch'], {}, result.get('adoption_errors', {}))
        stopped = bool(result and result.get('stopped'))
        self.finish_refresh('已停止' if stopped else '刷新待核',
                            '可从聚水潭连接设置查看原采集任务')

    @Slot(str)
    def sync_failed(self, message):
        self.finish_refresh('刷新待核', message)
        if not self.host.closing:
            if getattr(self.host, 'production_tasks', None):
                self.host.status.setToolTip(message)
            else:
                self.host.failed(message)

    @Slot()
    def sync_cancelled(self):
        self.finish_refresh('已停止', '可查看原采集任务')

    def finish_refresh(self, status, detail):
        for warehouse in self.refresh_scope:
            if warehouse not in self.final_warehouses:
                self.set_status(warehouse, status, tone='review' if status == '刷新待核' else '',
                                detail=detail, final=True)
        labels = [warehouse + ' ' + self.catalog_rows[warehouse]['status'].original
                  for warehouse in self.refresh_scope]
        self.refresh_scope = ()
        self.host.status.setText(' · '.join(labels))
        self.desk.schedule()

    def frozen_sources(self):
        settings = getattr(self.host, '_calculation_settings', {})
        for state in settings.values():
            context = state.get('monthly_first_fill')
            if sources.is_source_context(context):
                return context
        return None

    def view_products(self):
        from interaction_ui import show_rows

        context = self.frozen_sources()
        if context is not None:
            show_rows(self.host, '本次新品清单 · 本批留存',
                      ['项目', '模式 / 商品编码', '日期 / 仓', '版本 / 依据'], sources.list_rows(context))
        elif self.host.readonly:
            show_rows(self.host, '本次新品清单', ['状态'], [['该作业未留存分仓新品清单']])
        else:
            self.host.view_sources()

    def preview_sources(self):
        h = self.host
        if h.readonly:
            return self.frozen_sources()
        catalogs, profile = h.catalogs, h.offered_focus
        key, modes = h.source_context_basis(catalogs)
        cache = getattr(h, '_source_context_cache', None)
        if cache is not None and cache[0] == key:
            return cache[1]
        if self.preview is not None and self.preview[0] == key:
            return self.preview[1]
        if self.preview_worker is None and self.isVisible() and not h.closing:
            day = h.job_day
            worker = self.preview_worker = Call(lambda _: (
                key, sources.freeze(day, modes, profile, catalogs)), self)
            worker.succeeded.connect(self.accept_preview)
            worker.failed.connect(lambda message: self.accept_preview((key, {'error': message})))
            worker.finished.connect(self.preview_finished)
            worker.start()
        return None

    @Slot(object)
    def accept_preview(self, result):
        self.preview = result

    @Slot()
    def preview_finished(self):
        worker, self.preview_worker = self.preview_worker, None
        worker.deleteLater()
        if self.host.closing:
            if self.host.worker is None:
                QTimer.singleShot(0, self.host, self.host.close)
        else:
            self.desk.schedule()

    def prepare_close(self):
        if self.refresh_scope:
            self.host.closing = True
            self.host.cancel_work()
            return False
        if self.preview_worker is not None:
            self.host.closing = True
            return False
        return True

    def refresh(self, loaded, plan, planned):
        h = self.host
        current = self.latest_catalogs()
        adopted = self.adopted_catalogs()
        for warehouse, controls in self.catalog_rows.items():
            latest = (current or {}).get(warehouse)
            if latest:
                count = latest.get('count', len(latest.get('items', {})))
                pending = latest.get('quarantine_count', 0)
                stamp = time_caption(latest.get('imported_at'))
                short_time = stamp[5:] if latest.get('imported_at') else stamp
                caption = f"当前 {count:,} 款 · 待核 {pending:,} 行 · {short_time} · {short_revision(latest)}"
            else:
                caption = '当前资料读取中' if current is None else '当前仓资料待获取'
            controls['latest'].update_text(caption)
            if latest:
                controls['latest'].setToolTip(caption+'\n更新时间 '+stamp+
                                              '\n完整版本 '+str(latest.get('revision', '未留存')))
            pinned = adopted.get(warehouse)
            if pinned:
                retained = '本批已冻结' if (loaded is getattr(h, '_calculation_input', None)
                                             or loaded.get('intake', {}).get('frozen')) else '本批已留存'
                controls['adopted'].update_text(retained+' · '+short_revision(pinned))
                controls['adopted'].setToolTip(retained+' · '+str(pinned.get('revision', '版本未留存')))
            else:
                controls['adopted'].update_text('本批未留存')
        self.refresh_products()
        self.refresh_rules(plan, planned)
        self.refresh_priority()

    def refresh_products(self):
        h = self.host
        context = self.preview_sources() or {}
        saved = context.get('warehouses', {})
        profile = context.get('focus') if h.readonly else h.offered_focus
        for warehouse, value in self.product_rows.items():
            source = saved.get(warehouse) or {}
            mode = source.get('mode') if h.readonly else h.source_selectors[warehouse].currentData()
            if mode == sources.STATIC:
                if profile:
                    shown = (f"{warehouse} · {profile['name']} · {len(focus.members(profile)):,} 款"
                             f" · {short_revision(profile)} · {time_caption(profile.get('saved_at'))}")
                    detail = shown+'\n有效清单 · 完整版本 '+profile['revision']
                else:
                    shown = warehouse+' · 尚无已确认的静态清单'
                    detail = shown
            elif mode == sources.DYNAMIC:
                catalog = h.catalogs.get(warehouse) or {}
                revision = source.get('catalog_revision') or catalog.get('revision')
                if source.get('issue') or not (source or newness.available(catalog)):
                    summary = '首入库资料待核'
                elif 'members' in source:
                    summary = f"首入库 0–{newness.AGE_LIMIT} 天 · {len(source['members']):,} 款"
                else:
                    summary = '读取动态新品数量中' if not context.get('error') else '动态新品数量待核'
                shown = f"{warehouse} · {summary} · {short_revision({'revision': revision})}"
                detail = (shown+'\n完整仓资料版本 '+(revision or '未留存')+
                          ('\n'+source['issue'] if source.get('issue') else '')+
                          ('\n'+context['error'] if context.get('error') else ''))
            else:
                shown = warehouse+' · 本批新品来源未留存'
                detail = shown
            value.update_text(shown)
            value.setToolTip(detail)
        self.source_scope.update_text('所选来源用于新算或重算 · 本批留存见新品清单' if self.frozen_sources() else
                                      '静态清单由两仓共用 · 来源选择自动保存')
        if h.source_defaults_error:
            self.source_scope.update_text(h.source_defaults_error)

    def refresh_priority(self):
        profile = self.host.profile or {}
        must = profile.get('warehouses', {})
        for warehouse, value in self.priority_rows.items():
            if detail := must.get(warehouse):
                missing = detail.get('missing_tag_fields', 0)
                version = detail['catalog_revision']
                line = f"{warehouse} · {detail['count']:,} 款 · " + (
                    f'标签待核 {missing:,} 款' if missing else '已读取标签')
                value.update_text(line+' · '+version[:10])
                value.setToolTip(line+'\n完整仓资料版本 '+version)
            else:
                value.update_text(warehouse+' · '+('旧版清单见明细' if profile and not must else '待同步仓资料'))

    def refresh_rules(self, plan, planned):
        h = self.host
        if plan:
            version = plan.get('revision', plan.get('version'))
            suffix = f' · V{version:03d}' if type(version) is int else f' · {version}' if version else ''
            self.plan_note.update_text(f"{plan['name']} · {len(planned)} 家{suffix}")
            self.plan_note.setToolTip(h.plan_note.toolTip() or self.plan_note.original)
        else:
            self.plan_note.update_text('未采用补货计划')
        chosen = set(h.selected_codes()) or set(planned)
        applied = []
        for scene in self.desk.review.scenes:
            if not scene['prep'] <= h.job_day <= scene['end']:
                continue
            affected = {item['store'] for item in scene['lines']} & chosen
            if affected:
                applied.append(f"{scene['title']} V{scene['version']} · {len(affected)} 家")
        summary = ' / '.join(applied) if applied else ('无适用活动' if chosen else '待确定本批门店范围')
        self.scene_note.update_text(h.job_day+' · '+summary)
        from product_holding_workbench import batch_text
        self.strategy_stores = tuple(h.selected_codes()) if h.store_widgets else tuple(planned)
        self.strategy_button.setEnabled(bool(self.strategy_stores))
        self.strategy_note.update_text(batch_text(h, self.strategy_stores))
