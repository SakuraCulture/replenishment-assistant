"""Single lazy navigation with independently loaded store/warehouse pages."""
from stockout_entry import Entry as BaseEntry


class Child(BaseEntry):
    def __init__(self,host,hub,kind):
        self.hub,self.kind=hub,kind
        super().__init__(host,navigation=False,schedule=False)
    def enter(self):self.hub.enter_kind(self.kind)
    def section_changed(self,index):pass  # The containing hub owns page disposal.
    def arm(self):self.hub.arm()
    def busy(self):return bool(self.hub.worker) or super().busy()
    def make_page(self):
        if self.kind=='warehouse':
            from warehouse_stockout_ui import Page
        else:
            from stockout_ui import Page
        return Page(self.host,self)
    def trigger(self):
        if self.kind=='warehouse':import warehouse_stockout_trigger as trigger
        else:import stockout_trigger as trigger
        return trigger
    def make_task(self,operation,args):
        if self.kind=='store':return super().make_task(operation,args)
        from stockout_task import Task,Bridge
        from warehouse_stockout_worker import serve
        class WarehouseBridge(Bridge):AX_ACTIONS=set()
        return Task(self.host,operation,args,bridge_factory=WarehouseBridge,worker_target=serve)
    def finished(self):
        super().finished()
        if self.hub.page:self.hub.page.controls()
    def begin(self,request):
        super().begin(request)
        if self.hub.page:self.hub.page.controls()
    def status(self,message):
        super().status(message)
        if self.hub.page:
            self.hub.page.note.setText(('门店：' if self.kind=='store' else '大仓：')+message);self.hub.page.controls()


class Entry(BaseEntry):
    nav_text='缺货率'
    def __init__(self,host):
        from stockout_common import read_json
        self.preferences=host.repository.folder/'analysis'/'stockout-background.json'
        self.manual_background=False
        self.selected_run=None
        self.view_preferences = {}
        if self.preferences.is_file():
            try:self.manual_background=read_json(self.preferences,8192).get('continue_after_leaving') is True
            except (ValueError,OSError,AttributeError):pass
        self.children={};super().__init__(host,schedule=False)
        self.children={'store':Child(host,self,'store'),'warehouse':Child(host,self,'warehouse')}
        host.stockout=self.children['store'];host.warehouse_stockout=self.children['warehouse']
    def set_manual_background(self,value):
        from stockout_common import atomic_json
        self.manual_background=value
        if self.worker and self.worker.operation=='hub_collect':
            self.background=value
        try:atomic_json(self.preferences,{'continue_after_leaving':value})
        except OSError as exc:self.status(str(exc))
    def make_page(self):
        from stockout_hub_ui import Page
        return Page(self.host,self)
    def make_task(self,operation,args):
        from stockout_task import Task
        from stockout_hub_worker import serve
        return Task(self.host,operation,args,worker_target=serve)
    def enter_kind(self,kind):
        self.initial_kind=kind
        self.enter()
        if self.page:self.page.tabs.setCurrentIndex(0 if kind=='store' else 1)
    def section_changed(self,index):
        if self.page is not None and index!=self.index:
            self.view_preferences = self.page.snapshot_view()
            self.initial_kind = self.page.current
            for child in self.children.values():
                if child.page:
                    child.discard_pending('已离开缺货率',foreground_only=True)
                    if child.worker and not child.background:child.pause('离开缺货率，正在安全暂停')
                    child.page=None;child.index=None;child.generation+=1;child.callback=None
        super().section_changed(index)
    def finished(self):
        task=self.worker;super().finished()
        if self.page and task and task.operation in ('hub_collect','hub_scheduled','hub_end','hub_reuse'):self.page.refresh_metadata()
        if task and task.operation=='hub_scheduled' and getattr(self.host,'scheduled',None):
            self.host.scheduled.poll()
    def settle_schedule(self,state,message='',*,retry=False):
        if self.worker and self.worker.operation=='hub_scheduled' and getattr(self,'scheduled_claim',None):
            from stockout_schedule_queue import Queue
            claim=self.scheduled_claim
            next_check=None
            if retry:
                from scheduled_wait import retry_at
                from scheduled_replenishment import stamp
                next_check=retry_at(stamp(),claim['epoch']-1)
            Queue(self.host.repository.folder).finish(claim['id'],claim['epoch'],'QUEUED' if retry else state,
                                                       message,next_check=next_check)
            self.scheduled_claim=None
    def success(self,result):
        if isinstance(result,dict):
            waits=result.get('waits') or {}
            errors=result.get('errors') or {}
            self.settle_schedule(result.get('state','REVIEW'),'；'.join((waits or errors).values()),retry=bool(waits))
        else:self.settle_schedule('REVIEW')
        super().success(result)
    def failure(self,message):
        cancelled=getattr(self.worker,'cancel_requested',False)
        reason=getattr(self.worker,'cancel_reason','')
        if cancelled:
            retry='安全让行' in reason or '安全结束后退出' in reason
        else:
            retry=getattr(self.worker,'retryable',False)
        self.settle_schedule('PAUSED' if cancelled else 'REVIEW',message,retry=retry)
        super().failure(message)
    def arm(self):
        manager=getattr(self.host,'scheduled',None)
        if manager:manager.poll()

    def due(self):
        self.arm()

    def manual_pause(self):
        claim=getattr(self,'scheduled_claim',None)
        if self.worker and self.worker.operation=='hub_scheduled' and claim:
            from stockout_schedule_queue import Queue
            try:
                Queue(self.host.repository.folder).pause_claim(claim['id'],claim['epoch'])
            except Exception as exc:
                self.status('暂停未登记，请刷新并重试：'+str(exc))
                return False
            self.worker.cancel_reason='经办人已请求暂停，保留原采集任务'
            self.worker.cancel.set()
            self.status(self.worker.cancel_reason)
        else:
            self.pause()
        return True

    def pause(self,message='已请求安全暂停；原任务和原件保留'):
        super().pause(message)
        for child in self.children.values():
            if child.worker or child.queued:child.pause(message)
    def prepare_close(self):
        ready=super().prepare_close()
        for child in self.children.values():ready=child.prepare_close() and ready
        return ready
    def resume_after_cancelled_close(self):
        for child in self.children.values():child.closing=False
        super().resume_after_cancelled_close()


def install(host):host.stockout_hub=Entry(host)
