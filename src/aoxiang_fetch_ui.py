"""Choose stores, collect ordered originals, then explicitly adopt once into the workbench."""
from pathlib import Path
import time
from datetime import datetime
from uuid import uuid4
from PySide6.QtCore import QTimer, Signal
from PySide6.QtWidgets import (QVBoxLayout, QHBoxLayout, QLabel, QLineEdit, QComboBox,
                             QCheckBox, QTableWidget, QTableWidgetItem, QHeaderView,
                             QAbstractItemView, QProgressBar, QMessageBox)
from ui_controls import button, label
from aoxiang_ui_common import ComponentDialog, component_root, show_modal
from aoxiang_client import ProcessClient, ComponentError
from aoxiang_jobs import Jobs
from aoxiang_acquisition import ACTIVE, RESUMABLE, configuration_for_new, prepare, manifest, freeze_manifest

STATES = {'PREPARED': '待核对受理', 'PENDING': '等待', 'QUEUED': '等待浏览器可用', 'RUNNING': '进行中',
          'CANCELLED': '未受理请求已取消',
          'ENDED': '已结束，可新建任务',
          'PAUSE_REQUESTED': '正在安全暂停', 'PAUSED': '已暂停', 'INTERRUPTED': '中断，可继续原任务',
          'NEEDS_REVIEW': '平台受理需核对，不自动重发', 'SUCCEEDED': '已验收',
          'COMPLETED_WITH_ERRORS': '部分失败', 'FAILED': '失败'}
PHASES = {'CONNECTING': '连接 Edge，必要时请允许调试连接', 'PROFILE_VERIFIED': '浏览器配置已核对',
          'RUNNING': '查询所选门店', 'INTENT_RECORDED': '准备创建平台导出', 'ACCEPTED': '平台已受理导出',
          'WAIT_TASK': '等待平台生成文件', 'RECOVER_KNOWN_TASK': '查询原平台任务，不重复导出',
          'REVIEW_ORIGINAL_EXPORT': '正在核对这一家门店的原导出',
          'RETRY_UNSENT_EXPORT': '已核实原请求未发出，正在补发一次',
          'REFRESH_RESULT_LINK': '下载地址不可用，刷新同一原任务',
          'SAVED': '下载和文件校验完成', 'REUSED': '复用今日已验收文件', 'COMPLETE': '当前门店已完成'}


def state_text(value):
    return STATES.get(value, '原任务状态待核，请先查原号')


def _error(value):
    if isinstance(value,dict):
        return value
    return {'message':str(value)} if value else {}


def history_label(job):
    context = job['context']
    created = datetime.fromisoformat(context['created']).astimezone().strftime('%Y-%m-%d %H:%M:%S')
    names = '、'.join(i['displayName'] for i in context['stores'])
    return f'{created} · {names} · {state_text(job["state"])}'


def can_review_row(item, record):
    selection = record.get('selected_retry') or {}
    return (item['state'] == 'NEEDS_REVIEW'
            or item['state'] == 'INTERRUPTED' and _error(item.get('error')).get('code') == 'EXPORT_NOT_DISPATCHED'
            or selection.get('review_original') and item.get('index') in selection['indices']
            and item['state'] in {'PAUSED', 'RUNNING', 'INTERRUPTED', 'PENDING'})


def review_feedback(item, record, active, selected):
    error = _error(item.get('error'))
    details = error.get('details') or {}
    result = details.get('reviewResult')
    if not selected and not result:
        return ''
    if active and selected:
        if item['state'] == 'PENDING':
            return '本行已排队，等待浏览器核对。'
        return PHASES.get(item.get('phase'), '正在核对这个门店的原导出。')
    checked_at = details.get('checkedAt') or record.get('updated_at')
    try:
        checked_time = datetime.fromisoformat(checked_at).astimezone().strftime('%H:%M:%S') if checked_at else ''
    except (TypeError, ValueError):
        checked_time = ''
    completed = f'{checked_time} 核对完成' if checked_time else '核对完成'
    if item['state'] == 'SUCCEEDED':
        return completed + '，文件已验收并回填本行。'
    if item['state'] == 'PAUSED':
        return '本行核对已暂停，可沿原任务继续。'
    if not error:
        return ''
    if error.get('code') == 'SUBMISSION_UNKNOWN':
        # Older receipts contain the candidate counts without a result label.
        if result == 'not_found' or details.get('knownScope') == details.get('unknownScope') == 0:
            return completed + '，历史未找到可归属的原任务。新增导出 0 次，本行仍待核。'
        if result == 'ambiguous' or 'knownScope' in details:
            return completed + '，历史有候选记录，尚无法唯一核实门店或范围。新增导出 0 次。'
    from readable_ui import failure_message
    return '本行核对未完成。' + failure_message(str(error.get('code',''))+'：'+str(error.get('message','')))


class FetchDialog(ComponentDialog):
    adoption_available = Signal(object, bool)

    def __init__(self, parent, folder, day, *, client_factory=ProcessClient, guided=False, codes=None, original=None, reuse_request=None):
        super().__init__(parent)
        self.setWindowTitle('获取翱象补货建议')
        self.resize(1040, 760)
        self.folder = Path(folder) / 'aoxiang'
        self.day = day
        self.original = original
        self.reuse_request = reuse_request
        self.reuse_job = None
        self.adopt_scope = set(codes) if codes is not None else None
        self.init_client(parent, client_factory, control_only=True)
        self.started = False
        self.worker = None
        self._closing = self._can_close = self._close_done = False
        self.jobs = None
        self.configuration = None
        self.pending_maintenance = None
        self.plan_stores = list(codes) if codes is not None else [
            i['code'] for i in (getattr(parent,'active_plan',None) or {}).get('stores',[])]
        self.guided = guided
        self.guided_start = guided and bool(self.plan_stores)
        self.guided_job = None
        self.guided_offers = set()
        self.adoption_timer = QTimer(self)
        self.adoption_timer.setSingleShot(True)
        self.adoption_timer.setInterval(450)
        self.adoption_timer.timeout.connect(self.adopt_guided)
        self.current = None
        self.checks = []
        self.adoption = None
        self.pause_pending = False
        self.event_cursors = {}
        self.last_phase = ''
        self._checking_new_fetch=False
        self.began = time.monotonic()
        self.poll = QTimer(self)
        self.poll.setInterval(900)
        self.poll.timeout.connect(self.refresh_job)
        layout = QVBoxLayout(self)
        title = '获取本批门店资料并计算' if guided else '获取翱象补货建议'
        layout.addWidget(label(title, 'section'))
        self.identity = label('正在读取本机已保存配置…', 'muted')
        layout.addWidget(self.identity)
        row = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText('搜索已核验门店名称 / 编码')
        self.search.textChanged.connect(self.filter_stores)
        row.addWidget(self.search, 1)
        self.all_btn = button('勾选当前筛选', self.select_visible)
        self.none_btn = button('清空全部勾选', self.clear_selection)
        row.addWidget(self.all_btn)
        row.addWidget(self.none_btn)
        self.count = QLabel('已选 0 家')
        row.addWidget(self.count)
        layout.addLayout(row)
        self.stores = QTableWidget(0, 3)
        self.stores.setHorizontalHeaderLabels(['选择', '门店名称', '门店编码'])
        self.stores.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.stores.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.stores.setColumnWidth(0, 55)
        self.stores.setColumnWidth(2, 210)
        from joined_filter_ui import table_subset
        self.joined = table_subset('ax.fetch',self,layout,self.stores,self.filter_stores,
                                    scope='已核验门店 · 采集按全部勾选')
        layout.addWidget(self.stores, 1)
        options = QHBoxLayout()
        self.policy = QComboBox()
        self.policy.addItem('今日已有合格文件则复用，缺少的再获取', 'reuse')
        self.policy.addItem('重新采集最新文件（明确刷新）', 'refresh')
        if reuse_request:
            self.policy.setCurrentIndex(self.policy.findData(reuse_request.policy))
            self.setWindowTitle(reuse_request.action+' · 确认取数范围')
        options.addWidget(self.policy, 1)
        self.start_btn = button('获取所选并计算' if guided else '获取所选门店补货建议',
                                self.start_fetch, True)
        options.addWidget(self.start_btn)
        self.reexport_btn=button('结束所选旧项并另建',self.reexport_fetch)
        self.reexport_btn.setToolTip('安全结束所选门店的旧采集项，再创建新导出；其他门店、旧文件和已采用数据保留。')
        options.addWidget(self.reexport_btn)
        layout.addLayout(options)
        history = QHBoxLayout()
        history.addWidget(QLabel('本机采集记录'))
        self.history = QComboBox()
        self.history.currentIndexChanged.connect(self.choose_job)
        history.addWidget(self.history, 1)
        self.refresh_btn = button('刷新原任务状态', self.refresh_job)
        history.addWidget(self.refresh_btn)
        self.end_btn = button('结束本次采集', lambda: self.maintain('end'))
        self.delete_btn = button('删除采集记录', lambda: self.maintain('delete'))
        history.addWidget(self.end_btn)
        history.addWidget(self.delete_btn)
        self.end_btn.setToolTip('放弃本批未采用的采集，释放门店后可以新建；先预览受影响的旧任务。')
        self.delete_btn.setToolTip('删除已结束的采集记录；已采用文件、草稿和签发数据保留。')
        layout.addLayout(history)
        self.details = QTableWidget(0, 5)
        self.details.setHorizontalHeaderLabels(['门店', '状态', '数据行数', '取得方式', '说明'])
        self.details.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.details.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self.details.setColumnWidth(0, 220)
        self.details.setColumnWidth(1, 180)
        self.details.cellDoubleClicked.connect(self.show_task_detail)
        self.details.setToolTip('双击门店记录可复制完整错误与平台任务编号；不会重新提交任务。')
        layout.addWidget(self.details, 1)
        self.progress = QProgressBar()
        layout.addWidget(self.progress)
        self.status = label('采集可以暂停；已经被平台受理的任务会保留。关闭后从原采集记录继续。', 'muted')
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        actions = QHBoxLayout()
        self.pause_btn = button('停止后续取数', self.pause_fetch)
        self.resume_btn = button('继续原采集任务', self.resume_fetch)
        self.retry_items_btn=button('重跑全部失败门店',self.retry_items);actions.addWidget(self.retry_items_btn)
        self.cancel_request_btn = button('取消未受理请求', self.cancel_request)
        self.adopt_btn = button('采用已验收文件并检查', self.select_adoption, True)
        self.close_btn = button('关闭', self.close)
        for widget in [self.pause_btn, self.resume_btn, self.cancel_request_btn, self.adopt_btn, self.close_btn]:
            actions.addWidget(widget)
        layout.addLayout(actions)
        self.update_buttons()
        self.run(self.initialize, self.initialized)

    def initialize(self, progress):
        self.ensure_client()
        self.jobs = Jobs(self.folder / 'jobs.sqlite3')
        self.jobs.synchronize(self.client)
        history = self.jobs.recent(include_unfinished=True,exclude_analysis=True)
        if self.original and all(job['id'] != self.original for job in history):
            try:
                job = self.jobs.get(self.original)
            except ValueError:
                job = None
            if job is not None:
                history.insert(0, job)
        return self.client.request('configuration'), history

    def initialized(self, data):
        self.configuration, history = data
        if self.configuration.get('configured'):
            self.identity.setText(self.configuration['display_name'] + ' · ' + self.configuration['account_binding']['merchant_code'])
            original=self.configuration['targets'];by_code={t['buyerWarehouseCode']:t for t in original}
            targets=[by_code[c] for c in dict.fromkeys([*self.plan_stores,*by_code]) if c in by_code]
            if self.reuse_request:
                targets=[t for t in targets if t['buyerWarehouseCode'] in self.plan_stores]
            self.stores.setRowCount(len(targets))
            for row, target in enumerate(targets):
                check = QCheckBox()
                check.toggled.connect(self.update_buttons)
                self.checks.append(check)
                self.stores.setCellWidget(row, 0, check)
                self.stores.setItem(row, 1, QTableWidgetItem(target['displayName']))
                self.stores.setItem(row, 2, QTableWidgetItem(target['buyerWarehouseCode']))
                check.setChecked(target['buyerWarehouseCode'] in self.plan_stores)
            missing=[s for s in self.plan_stores if s not in by_code]
            if missing:self.identity.setText(self.identity.text()+'；计划门店未核验：'+'、'.join(missing)+'，请补充门店核验。')
        else:
            self.identity.setText('尚未配置。请关闭本窗口，先完成“翱象连接与门店配置”。')
        self.fill_history(history, self.original)
        original = next((job for job in history if job['id']==self.original), None)
        if original:
            self.show_job(original)
        elif self.original:
            self.status.setText('原采集记录已不存在，请按任务编号核对。')
        elif history:
            self.show_job(history[0])

    def fill_history(self, values, selected=None):
        self.history.blockSignals(True)
        try:
            self.history.clear()
            for value in values:
                self.history.addItem(history_label(value), value['id'])
            if selected:
                self.history.setCurrentIndex(self.history.findData(selected))
        finally:
            self.history.blockSignals(False)

    def filter_stores(self):
        text = self.search.text().strip().casefold()
        self.joined.restrict([row for row in range(self.stores.rowCount())
            if text in ' '.join(self.stores.item(row, c).text() for c in [1, 2]).casefold()])
        self.update_buttons()

    def select_visible(self):
        for row, check in enumerate(self.checks):
            if not self.stores.isRowHidden(row):
                check.setChecked(True)

    def clear_selection(self):
        for check in self.checks:
            check.setChecked(False)

    def selected_codes(self):
        return [self.stores.item(row, 2).text() for row, check in enumerate(self.checks) if check.isChecked()]

    def start_fetch(self):
        if self.worker or self._closing:
            return
        codes, policy = self.selected_codes(), self.policy.currentData()
        if self.reuse_request and (self.reuse_job or tuple(codes)!=self.reuse_request.codes):
            self.status.setText('范围变化或本次已有原任务。请从经营资料重新核对。')
            return
        self.guided_start = False
        if not codes:
            return
        self.poll.stop()
        self.began = time.monotonic()
        self.last_phase = ''
        self._checking_new_fetch=True
        local_first=policy=='reuse' and not self.reuse_request and not self.original
        self.progress.setRange(0,0)
        self.status.setText('正在核对本日原任务和经营资料，尚未发起取数。' if local_first else
                            '正在核验本次登录；尚未创建所选门店的采集任务。下方为历史记录。')
        use='update' if self.adopt_scope else 'daily'
        def pending_job(configuration):
            for pending in self.jobs.unfinished():
                command = pending['command']
                if (pending['purpose'] == 'replenishment'
                        and command['operation'] == 'replenishment.export'
                        and command['account_binding']['merchant_code'] == configuration.get('account_binding', {}).get('merchant_code')
                        and set(codes).intersection(command['scope']['warehouse_codes'])):
                    return (self.jobs.get(pending['id']),
                            self.jobs.recent(include_unfinished=True, exclude_analysis=True), configuration, False)

        def operation(progress):
            request=self.reuse_request
            if local_first:
                if self.guided and (pending:=pending_job(self.configuration)):
                    return pending
                from operating_data.automatic import preferred, Closing, Local
                stop=Closing(lambda:self._closing)
                request=preferred(self.folder.parent,self.day,codes,self.configuration,progress,stop,
                                  use=use,prepare_missing=True)
                if isinstance(request,Local):
                    return request
                if stop.is_set():
                    raise ValueError('已停止本次准备，未发起采集')
            self.ensure_client()
            self.jobs.synchronize(self.client)
            configuration=configuration_for_new(self.client,progress)
            if self.guided and (pending:=pending_job(configuration)):
                return pending
            if self._closing:
                raise ValueError('窗口正在关闭，未发起新采集')
            if request:
                job = request.register(self.jobs, configuration, codes, policy)
            else:
                job = prepare(self.jobs, configuration, codes, policy, day=self.day)
            try:
                self.jobs.dispatch(self.client, job['id'])
            except ComponentError:
                # The intention and transport error remain available; next action queries/replays this exact ID.
                pass
            return (self.jobs.get(job['id']),
                    self.jobs.recent(include_unfinished=True,exclude_analysis=True), configuration, True)
        self.run(operation, self.start_checked)

    def start_checked(self,data):
        self._checking_new_fetch=False
        from operating_data.automatic import Local
        if isinstance(data,Local):
            value=data.value
            if (self._closing or data.codes!=tuple(self.selected_codes()) or
                    self.day!=value['context']['day'] or self.policy.currentData()!='reuse'):
                self.status.setText('作业范围已变化，未切换资料。请重新核对。')
                return
            self.guided_job=None
            self.show_job(self.jobs.get(value['command_id']))
            self.status.setText(f'已核实本地资料 {len(data.codes)} 家 · 沿原任务，无需再次取数。')
            if getattr(self,'managed_background',False):
                self.adoption_available.emit(value,False)
            else:
                self.adoption=value
                self.close()
            return
        job, history, configuration, created = data
        if self.reuse_request:
            self.reuse_job=job['id']
        original_codes = job['command']['scope']['warehouse_codes']
        authorized = created or (job['context']['day'] == self.day and set(original_codes) == set(self.selected_codes()))
        if authorized and self.guided:
            self.guided_job = job['id']
            self.guided_offers.clear()
        self.created((job, history, configuration))
        if not created:
            self.status.setText(self.status.text() + ' · 所选门店已有未完成原采集，请在这里核对或继续。')

    def created(self, data):
        job, history, *configuration = data
        if configuration:
            self.configuration=configuration[0]
            self.identity.setText(self.configuration['display_name']+' · '+self.configuration['account_binding']['merchant_code'])
        self.fill_history(history, job['id'])
        self.show_job(job)

    def reexport_fetch(self):
        if self.worker or self._closing or not self.selected_codes():return
        codes=self.selected_codes();self.poll.stop()
        def operation(progress):
            self.ensure_client()
            from aoxiang_current_login import current_configuration
            configuration=current_configuration(self.client,progress)
            plan=self.jobs.reexport_preview(self.client,configuration,codes,progress=progress,cancel=lambda:self._closing)
            plan['configuration']=configuration
            return plan
        self.run(operation,self.maintenance_previewed)

    def choose_job(self):
        if self.worker or self._closing or not self.history.currentData():
            return
        command_id = self.history.currentData()
        self.poll.stop()
        self.last_phase = ''
        self.run(lambda _: self.jobs.get(command_id), self.show_job)

    def show_job(self, job):
        from readable_ui import failure_message
        self.current = job
        history_index = self.history.findData(job['id'])
        if history_index >= 0:
            self.history.setItemText(history_index, history_label(job))
        record = job.get('record') or {}
        items = record.get('items', [])
        if not record and job['state']=='PREPARED':
            # Display the original local scope without inventing a platform receipt.
            items=[{'warehouse_code':code,'state':'PENDING'} for code in job['command']['scope']['warehouse_codes']]
        names = {i['buyerWarehouseCode']: i['displayName'] for i in job['context']['stores']}
        selection = record.get('selected_retry') or {}
        review_indices = set(selection['indices']) if selection.get('review_original') else set()
        active = job['state'] in ACTIVE
        review_status = ''
        self.details.setRowCount(len(items))
        for row, item in enumerate(items):
            self.details.setRowHeight(row, 48)
            result, error = item.get('result') or {}, _error(item.get('error'))
            values = [names[item['warehouse_code']] + '\n' + item['warehouse_code'], state_text(item.get('state')),
                      result.get('rows', '—'), ('今日复用' if result.get('reused') else '本次下载') if result else '—',
                      failure_message(str(error.get('code',''))+'：'+str(error.get('message',''))) if error else PHASES.get(item.get('phase'), '')]
            if item['state'] == 'ENDED':
                values[4] = '本地采集已结束；旧平台任务可能继续完成，后续采集使用独立新任务。' if item.get('retained_platform_task') else '本地采集已结束，可重新获取；原错误见双击详情。'
            elif item.get('resumed_accepted_task') and not error:
                values[4] = '接续原平台任务；文件保留原采集时间。' + values[4]
            elif not record and job['state']=='PREPARED':
                values[4] = '本地请求已登记，平台受理情况尚未核对。可继续核对原任务。'
            elif not active and item['state']=='RUNNING':
                values[1] = '已停止本地取数'
            selected = item.get('index') in review_indices
            feedback = review_feedback(item, record, active, selected)
            if feedback and item['state'] != 'ENDED':
                values[4] = feedback
                if selected:
                    review_status = names[item['warehouse_code']] + ' · ' + feedback
            for column, value in enumerate(values):
                self.details.setItem(row, column, QTableWidgetItem(str(value)))
            technical = str(error) if error else '平台任务编号：'+str(item.get('task_id') or '尚未取得')
            self.details.item(row,4).setToolTip(feedback+'\n'+technical if feedback else technical)
            if self.details.columnCount()<6:self.details.setColumnCount(6);self.details.setHorizontalHeaderItem(5,QTableWidgetItem('单项操作'))
            if can_review_row(item, record):
                b = button('核对并重试', lambda checked=False, command_id=job['id'], sequence=record['sequence'],
                           index=item['index']: self.review_row(command_id, sequence, index))
                b.setToolTip('仅核对这一行的原导出。找到原任务就按原号取文件，确认未发出才补发一次。')
                self.details.setCellWidget(row, 5, b)
            elif item['state']=='FAILED':
                b=button('重跑此任务',lambda checked=False,index=row:self.retry_items([index]));self.details.setCellWidget(row,5,b)
            else:self.details.removeCellWidget(row,5)
        finished = sum(i['state'] in {'SUCCEEDED', 'FAILED', 'ENDED'} for i in items)
        self.progress.setRange(0, max(len(items), 1))
        self.progress.setValue(finished)
        error = _error(job.get('last_error') or record.get('error'))
        phase_text = review_status or self.last_phase
        if not review_status and job['state']=='NEEDS_REVIEW':
            phase_text='可在待核门店点「核对并重试」，已验收门店沿用本批结果。'
        accepted = sum(bool(i.get('task_id')) for i in items)
        self.progress.setFormat('%v / %m 家已处理')
        self.status.setText(f'{state_text(job["state"])} · 已受理导出 {accepted} 家 · 已处理 {finished}/{len(items)} 家 · {phase_text}' +
                            (f' · 本窗口已等待 {int(time.monotonic() - self.began)} 秒' if active else '') +
                            (' · '+failure_message(str(error.get('code',''))+'：'+str(error.get('message',''))) if error and not review_status else ''))
        self.status.setToolTip(str(error) if error else '')
        if job['state'] == 'ENDED':
            self.status.setText('本次采集已结束，可以重新选择门店获取。已采用文件、草稿和签发数据保留。')
        if job['state'] in ACTIVE:
            self.poll.start()
        else:
            self.poll.stop()
        self.update_buttons()

    def show_task_detail(self,row,column):
        import json
        from readable_ui import failure
        items=((self.current or {}).get('record') or {}).get('items',[])
        if 0<=row<len(items):
            item=items[row]
            raw={'平台任务编号':item.get('task_id'),'状态':STATES.get(item['state'],item['state']),'错误':item.get('error')}
            failure(self,'门店任务详情 · 只读',json.dumps(raw,ensure_ascii=False,indent=2))

    def refresh_job(self):
        if self.worker or self._closing or not self.current:
            return
        command_id = self.current['id']
        after = self.event_cursors.get(command_id, 0)
        def operation(progress):
            self.ensure_client()
            job = self.jobs.refresh(self.client, command_id)
            events = self.client.request('events', command_id=command_id, after=after, limit=100)['events']
            return job, events
        def success(data):
            job, events = data
            for event in events:
                self.event_cursors[command_id] = event['sequence']
                stage = event['detail'].get('stage')
                if stage:
                    self.last_phase = PHASES.get(stage, '正在执行当前门店步骤')
            self.show_job(job)
        self.run(operation, success)

    def pause_fetch(self):
        if not self.current:
            return
        if self.worker:
            self.pause_pending = True
            self.status.setText('已请求停止后续取数，等待当前控制请求返回。')
            return
        command_id = self.current['id']
        def operation(progress):
            self.ensure_client()
            self.jobs.observe(command_id, self.client.request('pause', command_id=command_id))
            return self.jobs.get(command_id)
        self.run(operation, self.show_job)

    def on_idle(self):
        if self.guided_start:
            self.guided_start = False
            if (self.start_btn.isEnabled()
                    and set(self.selected_codes()) == set(self.plan_stores)):
                self.start_fetch()
                return
        if self.pending_maintenance is not None:
            plan, self.pending_maintenance = self.pending_maintenance, None
            if plan['action']=='reexport':
                def operation(progress):
                    self.ensure_client();self.jobs.reexport_apply(self.client,plan)
                    job=prepare(self.jobs,plan['configuration'],plan['codes'],'refresh',day=self.day)
                    try:self.jobs.dispatch(self.client,job['id'])
                    except ComponentError:pass  # Original new ID is durable; never create another on lost acknowledgement.
                    return self.jobs.get(job['id']),self.jobs.recent(include_unfinished=True,exclude_analysis=True),plan['configuration']
                self.run(operation,self.created)
                return
            def operation(progress):
                progress('正在结束采集并释放门店…' if plan['action'] == 'end' else '正在删除采集记录，保留已采用文件…')
                job = self.jobs.maintenance_apply(self.client, plan)
                return job, self.jobs.recent(include_unfinished=True,exclude_analysis=True), plan['action']
            self.run(operation, self.maintenance_done)
            return
        if self.pause_pending:
            self.pause_pending = False
            self.pause_fetch()
            return
        self.adopt_guided()

    def adopt_guided(self):
        job = self.current
        if self.worker or self._closing or not job or job['id'] != self.guided_job:
            return
        managed = getattr(self,'managed_background',False)
        if not managed and job['state'] not in {'SUCCEEDED', 'COMPLETED_WITH_ERRORS'}:
            return
        codes = {i['warehouse_code'] for i in (job.get('record') or {}).get('items', ())
                 if i['state'] == 'SUCCEEDED'} - self.guided_offers
        if self.adopt_scope is not None:
            codes.intersection_update(self.adopt_scope)
        if not codes:
            return
        if managed:
            host = self.parentWidget()
            if host.closing or host.production_tasks.closing or not self.guided_context():
                return
            if host.worker:
                self.adoption_timer.start()
                return
        self.guided_offers.update(codes)
        self.adopt_original(job['id'], partial=managed and job['state'] in ACTIVE, only=codes)

    def resume_fetch(self):
        if not self.current:
            return
        command_id = self.current['id']
        state = self.current['state']
        def operation(progress):
            self.ensure_client()
            latest=self.jobs.refresh(self.client,command_id) if state!='PREPARED' else self.jobs.get(command_id)
            if latest['state'] == 'PREPARED':
                return self.jobs.dispatch(self.client, command_id)
            if latest['state'] not in RESUMABLE | {'NEEDS_REVIEW'}:return latest
            self.jobs.observe(command_id, self.client.request('collection.continue' if latest['state']=='NEEDS_REVIEW' else 'resume', command_id=command_id))
            return self.jobs.get(command_id)
        self.run(operation, self.show_job)

    def retry_items(self,indices=None):
        if not self.current or self.worker:return
        current=self.current;record=current.get('record') or {}
        if indices is None or isinstance(indices,bool):indices=[i['index'] for i in record.get('items',[]) if i['state']=='FAILED']
        def operation(progress):
            self.ensure_client()
            self.jobs.observe(current['id'],self.client.request('retry',command_id=current['id'],indices=indices,sequence=record['sequence']))
            return self.jobs.get(current['id'])
        self.run(operation,self.show_job)

    def review_row(self, command_id, sequence, index):
        if self.worker or self._closing or not self.current or self.current['id'] != command_id:
            return
        item = self.current['record']['items'][index]
        name = next(s['displayName'] for s in self.current['context']['stores']
                    if s['buyerWarehouseCode'] == item['warehouse_code'])
        self.began = time.monotonic()
        self.last_phase = ''
        self.details.item(index, 4).setText('正在核对原导出…')
        self.status.setText(f'正在核对 {name} 的原导出…')
        retry_id = uuid4().hex
        def operation(progress):
            self.ensure_client()
            result = self.client.request('collection.review_retry', command_id=command_id,
                                         sequence=sequence, index=index, retry_id=retry_id)
            self.jobs.observe(command_id, result)
            return self.jobs.get(command_id)
        self.run(operation, self.show_job)

    def select_adoption(self):
        if not self.current:
            return
        items = (self.current.get('record') or {}).get('items', [])
        missing = sum(i['state'] != 'SUCCEEDED' for i in items
                      if self.adopt_scope is None or i['warehouse_code'] in self.adopt_scope)
        partial = bool(getattr(self, 'managed_background', False) and self.current['state'] in ACTIVE)
        if missing and not partial and QMessageBox.question(self, '仅采用已完成门店',
                f'仍有 {missing} 家未取得合格文件，本次不会进入检查计算。是否仅采用已验收门店？',
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return
        self.adopt_original(self.current['id'], partial=partial, intentional=True, only=self.adopt_scope)

    def adopt_original(self, command_id, *, partial=False, intentional=False, only=None):
        def operation(progress):
            scoped=getattr(self,'reuse_request',None)
            if scoped and command_id!=self.reuse_job:
                raise ValueError('当前选择并非本次取数任务，未采用')
            use=scoped.use if scoped else ('update' if getattr(self,'adopt_scope',None) else 'daily')
            value = manifest(self.jobs.get(command_id), self.folder / 'component-state', allow_active=partial, only=only,
                             use=use, progress=progress)
            freeze_manifest(value, self.folder)
            return value
        def success(value):
            if getattr(self, 'managed_background', False):
                self.adoption_available.emit(value, intentional)
            else:
                self.adoption = value
                self.close()
        self.run(operation, success)

    def cancel_request(self):
        if not self.current or self.current['state'] != 'PREPARED':
            return
        command_id = self.current['id']
        self.run(lambda _: self.jobs.cancel_unaccepted(self.client, command_id), self.show_job)

    def maintain(self, action):
        if self.worker or self._closing or not self.current:
            return
        command_id = self.current['id']
        self.poll.stop()
        def operation(progress):
            self.ensure_client()
            if action=='end':
                latest=self.jobs.refresh(self.client,command_id) if self.current['record'] else self.jobs.get(command_id)
                if latest['state'] in ACTIVE:
                    self.jobs.observe(command_id,self.client.request('pause',command_id=command_id));deadline=time.monotonic()+90
                    while self.jobs.get(command_id)['state'] in ACTIVE:
                        progress('等待当前页面动作安全结束，不等待平台生成完成…')
                        if self._closing or time.monotonic()>=deadline:raise ValueError('当前动作仍在安全收尾，未强杀任务；稍后可继续结束')
                        time.sleep(.15);self.jobs.refresh(self.client,command_id)
            return self.jobs.maintenance_preview(self.client, command_id, action)
        self.run(operation, self.maintenance_previewed)

    def maintenance_previewed(self, plan):
        if self._closing:
            return
        if plan['blocked']:
            self.failure('\n'.join(f"{b['store']}：{b['reason']}" + (f"（平台任务 {b['task_id']}）" if b.get('task_id') else '') for b in plan['blocked']))
            return
        if self.confirm_maintenance(plan):
            self.pending_maintenance = plan
            if self.worker is None and not self._closing:
                QTimer.singleShot(0, self.on_idle)

    def confirm_maintenance(self, plan):
        reexport=plan['action']=='reexport'
        ending = plan['action'] in {'end','reexport'}
        title = '重新导出所选门店' if reexport else '结束本次采集' if ending else '删除采集记录'
        stores = [s['name'] for s in plan['stores']]
        text = ('结束所选门店旧采集项，并创建新的导出。' if reexport else '结束后不再继续本次本地采集，相关门店可新建任务。' if ending else '这条采集记录将从本机列表删除，不能恢复。')
        text += '\n门店：' + '、'.join(stores[:8]) + (f' 等 {len(stores)} 家（完整范围见详细信息）' if len(stores)>8 else '')
        if plan.get('related'):
            text += f"\n同时结束 {len(plan['related'])} 条旧记录中阻塞这些门店的任务；旧记录的其他门店保持不变。"
        if plan.get('retained'):
            text += '\n旧平台任务可能继续完成，重新导出可能产生重复文件；旧回执和原件保留，不会覆盖新结果。'
        text += '\n\n已采用文件、草稿、签发数据及原下载文件均保留。不会删除翱象平台任务。'
        box = QMessageBox(QMessageBox.Icon.Warning, title, text, QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, self)
        box.setDefaultButton(QMessageBox.StandardButton.No)
        box.button(QMessageBox.StandardButton.Yes).setText('确认重新导出' if reexport else '确认结束' if ending else '确认删除')
        box.button(QMessageBox.StandardButton.No).setText('取消')
        details = '\n'.join(f"{s['name']}（{s['code']}）" for s in plan['stores'])
        if plan.get('related'):
            details += '\n关联旧记录：\n' + '\n'.join(f"{r['id']}：{'、'.join(r['stores'])}" for r in plan['related'])
        box.setDetailedText(details)
        return box.exec() == QMessageBox.StandardButton.Yes

    def maintenance_done(self, data):
        job, history, action = data
        self.current = None
        self.fill_history(history, job['id'] if job else None)
        if job or history:
            self.show_job(job or history[0])
        else:
            self.details.setRowCount(0)
            self.progress.setRange(0, 1)
            self.progress.setValue(0)
        if action == 'delete':
            self.status.setText('采集记录已删除；已采用文件、草稿和签发数据保留。可重新选择门店获取。')
        self.update_buttons()

    def failure(self, text):
        self.poll.stop()
        if self._checking_new_fetch:
            self._checking_new_fetch=False;self.progress.setRange(0,1);self.progress.setValue(0)
        super().failure(text)

    def keep_work_open(self):
        return bool(getattr(self,'managed_background',False) and not getattr(self,'shutdown_view',False)
                    and not self.adoption and (self.worker or (self.current or {}).get('state') in ACTIVE))

    def update_buttons(self, *_):
        available = not self.worker and not self._closing
        state = self.current['state'] if self.current else None
        active = state in ACTIVE
        count = len(self.selected_codes())
        outside=sum(c.isChecked() and self.stores.isRowHidden(i) for i,c in enumerate(self.checks))
        self.count.setText(f'已选 {count} 家'+(f' · 筛选外 {outside}' if outside else ''))
        for widget in [self.stores, self.policy, self.all_btn, self.none_btn]:
            widget.setEnabled(available)
        self.start_btn.setEnabled(available and bool(count) and bool((self.configuration or {}).get('enabled')))
        self.reexport_btn.setEnabled(available and bool(count) and bool((self.configuration or {}).get('enabled')))
        self.history.setEnabled(available)
        self.refresh_btn.setEnabled(available and bool(self.current))
        self.end_btn.setEnabled(available and bool(self.current) and state not in {'ENDED', 'CANCELLED', 'SUCCEEDED'})
        self.delete_btn.setEnabled(available and state in {'ENDED', 'CANCELLED', 'SUCCEEDED'})
        self.pause_btn.setEnabled(not self._closing and state in {'QUEUED', 'RUNNING'} and not self.pause_pending)
        self.pause_btn.setText('已停止取数' if state in RESUMABLE else '停止后续取数')
        self.pause_btn.setToolTip('本地取数已停止。可继续原任务，也可另建独立批次。' if state in RESUMABLE else '等待当前动作安全结束，保留原平台任务。')
        self.resume_btn.setText('核对原回执 / 继续其他门店' if state == 'NEEDS_REVIEW' else '继续原采集任务')
        self.resume_btn.setToolTip('已有确切回执的项接回原任务；其余待核项保持保护，不会重发。等待中的其他门店可以继续。')
        self.resume_btn.setEnabled(available and state in RESUMABLE | {'PREPARED', 'NEEDS_REVIEW'})
        self.retry_items_btn.setEnabled(available and state in {'PAUSED','INTERRUPTED','COMPLETED_WITH_ERRORS'} and any(i['state']=='FAILED' for i in ((self.current or {}).get('record') or {}).get('items',[])))
        for row in range(self.details.rowCount()):
            action = self.details.cellWidget(row, 5)
            if action:
                retry_states = {'PAUSED', 'INTERRUPTED', 'COMPLETED_WITH_ERRORS'}
                if action.text() == '核对并重试':
                    retry_states.add('NEEDS_REVIEW')
                action.setEnabled(available and state in retry_states)
        self.cancel_request_btn.setEnabled(available and state == 'PREPARED')
        successes = any(i['state'] == 'SUCCEEDED' for i in (self.current or {}).get('record', {}).get('items', [])) if self.current and self.current.get('record') else False
        can_stream = getattr(self, 'managed_background', False) and active
        self.adopt_btn.setText('先检查已验收门店' if can_stream else '采用已验收文件并检查')
        self.adopt_btn.setEnabled(available and (not active or can_stream) and successes)
        if self.reuse_request:
            for widget in (self.policy, self.stores, self.all_btn, self.none_btn, self.reexport_btn):
                widget.setEnabled(False)
            self.start_btn.setText(f'{self.reuse_request.action}（{count} 家）' if not self.reuse_job else '本次已登记')
            if self.reuse_job or tuple(self.selected_codes())!=self.reuse_request.codes:
                self.start_btn.setEnabled(False)
            if not self.reuse_job or (self.current or {}).get('id')!=self.reuse_job:
                for widget in (self.adopt_btn,self.end_btn,self.delete_btn,self.cancel_request_btn,
                               self.pause_btn,self.resume_btn,self.retry_items_btn,self.details):
                    widget.setEnabled(False)
            else:
                self.details.setEnabled(available)
        self.close_btn.setEnabled(not self._closing)


def open_fetch(host, *, guided=False, codes=None, merge=False, original=None, reuse_request=None):
    if host.closing or not original and (host.worker or host.readonly):
        return
    host.auto_check.stop()
    if center := getattr(host,'production_tasks',None):
        if original:
            view = next((view for view in center.views.values()
                         if isinstance(view, FetchDialog) and (view.current or {}).get('id')==original),None)
            if view is not None:
                if codes is not None:
                    view.adopt_scope = set(codes)
                    view.status.setText(f'继续原任务 · 本次仅采用所选 {len(view.adopt_scope)} 家的合格资料。')
                view.show()
                view.raise_()
                return view
        def current_context():
            return host.production, host.job_day, tuple(host.sales.paths), id(host.loaded)
        context = current_context()
        key = ('ax-acquisition',original,host.job_day,tuple(codes or ()),guided,merge,reuse_request)

        def build():
            view = FetchDialog(host,host.repository.folder,host.job_day,guided=guided,codes=codes,original=original,reuse_request=reuse_request)
            adopted = set()
            view.guided_context = lambda: context == current_context()

            def adopt_ready(value, intentional):
                if host.closing or center.closing:
                    return
                same_context = context == current_context()
                changed_day = value['context']['day'] != host.job_day
                scoped = merge or view.adopt_scope is not None
                if (host.worker or host.readonly or changed_day
                        or not same_context and (not intentional or scoped)):
                    if changed_day:
                        message = '原采集的业务日期与当前草稿不同。可打开原日期草稿后再采用。'
                    elif host.worker:
                        message = '本批资料正被检查或计算，结束后可继续采用。'
                    elif scoped:
                        message = '当前草稿已切换。请在准备数据重新选择门店，采用原任务合格文件。'
                    else:
                        message = '当前草稿已切换。进入原采集记录后，可核对文件并明确采用。'
                    view.status.setText(message)
                    center.notice('门店资料已验收', message)
                    return
                incoming = {item['file'] for item in value['files']}
                checked = (host.loaded or {}).get('intake', {})
                if not host.input_dirty and all(
                        checked.get('hashes', {}).get(i['file']) == i['sha256']
                        and i['warehouse_code'] in checked.get('stores', {})
                        and any(r['path'] == i['file'] and i['warehouse_code'] in r.get('verified_stores', {})
                                for r in checked.get('files', ())) for i in value['files']):
                    view.status.setText('这些已验收文件已用于当前草稿。')
                    return
                partial = (view.current or {}).get('state') in ACTIVE
                append = same_context and (scoped or partial or bool(adopted) or bool(host.loaded and host.active_plan))
                if reuse_request and not host.loaded and not merge:
                    append=False
                start_next = guided and same_context

                def checked():
                    nonlocal context
                    context = current_context()
                    adopted.update(incoming)
                    if view._closing or view._can_close:
                        return
                    active=sum((f.get('operating') or {}).get('mode')=='active' for f in value['files'])
                    version_note=f'本次采用经营版本 {active} 份。' if active else '沿原件核对。'
                    view.status.setText(f'{len(adopted)} 份原采集文件已检查。'+version_note
                                        + ('已就绪门店进入计算，其余继续采集。' if partial and start_next else
                                           '已就绪门店进入计算。' if start_next else '可返回本批工作台继续。'))

                from aoxiang_input_ui import adopt
                if not same_context and partial:
                    view.status.setText('部分文件尚在采集。请返回原草稿，或在整批结束后核对后采用。')
                    return
                adopt(host,value,guided=start_next,merge=append,background=True,
                      on_adopted=checked,confirm_parent=view if intentional and view.isVisible() else None)

            view.adoption_available.connect(adopt_ready)
            return view
        return center.show_view(key, build)
    dialog = FetchDialog(host, host.repository.folder, host.job_day, guided=guided, codes=codes, reuse_request=reuse_request)
    may_adopt = show_modal(host, dialog)
    if may_adopt and dialog.adoption and not host.closing:
        from aoxiang_input_ui import adopt
        adopt(host, dialog.adoption, guided=guided, merge=merge)
