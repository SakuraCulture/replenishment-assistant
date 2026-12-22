"""Bounded recovery for the application's existing login owner. Never dispatch business commands."""
from datetime import datetime
import json
from pathlib import Path
import time

NAME = '翱象'
STEPS = (3, 15, 45)
REASONS = {
    'JOB_PAGE_CLOSED': '助手作业页已关闭，优先复用原浏览器',
    'EDGE_DISCONNECTED': '助手与 Edge 的连接已中断',
    'WORKER_EXITED': '作业进程已退出',
    'WORKER_IPC_ERROR': '作业通道中断',
    'COMPONENT_EXITED': '翱象组件已退出',
    'BROWSER_DISCONNECTED': '原连接已断开',
    'READ_WORKER_TIMEOUT': '原查询长时间无响应',
    'WORKER_RESPONSE_UNKNOWN': '操作回执未确认，仅恢复连接，请核对原任务，勿重复提交',
    'RECEIPT_STATE_WRITE_FAILED': '导出回执保存失败，保留原任务待核',
    'IMPORT_RECEIPT_WRITE_FAILED': '采购回执保存失败，保留原上传记录待核',
    'IDENTITY_RESPONSE_TIMEOUT': '登录身份响应超时',
    'IDENTITY_CHECK_FAILED': '登录身份暂未核实',
    'SETUP_STEP_TIMEOUT': '连接核验超时',
    'HANDOFF_RECHECK': '作业交接未收到回复，正在原连接确认',
    'HANDOFF_CONFIRMED': '原连接交接已确认',
    'HANDOFF_DRAIN': '再次未收到回复，等待原组件安全退出',
    'RESTORED': '原连接已恢复，原任务按已有记录办理',
    'READ_SLOW': '只读查询较慢，正在等待原回复',
    'WAIT_BROWSER_SETUP': '需要在原 Edge 中允许连接',
    'WRONG_IDENTITY': '商家或账号不一致',
    'WAIT_LOGIN': '需要登录',
    'CONNECTED': '已接通浏览器',
    'VERIFIED': '登录已核验',
    'PAUSED': '已让出操作权',
}
USER_REQUIRED = {'IMPORT_RECEIPT_WRITE_FAILED','RECEIPT_STATE_WRITE_FAILED','WAIT_BROWSER_SETUP',
                 'WRONG_IDENTITY','WRONG_ACCOUNT','WAIT_LOGIN','MACHINE_REBIND_REQUIRED','WRONG_PROFILE'}
TEMPORARY = {'SETUP_STEP_TIMEOUT','IDENTITY_RESPONSE_TIMEOUT','IDENTITY_CHECK_FAILED','READ_WORKER_TIMEOUT',
             'COMPONENT_EXITED','BROWSER_DISCONNECTED','RESPONSE_UNKNOWN','COMPONENT_DISCONNECTED',
             'WORKER_RESPONSE_UNKNOWN','COMPONENT_BUSY','PURCHASE_CREATE_BUSY','TEMPLATE_BUSY'}


def trace(folder, code):
    # Keep only fixed reason identifiers; this file cannot contain platform payloads.
    if code not in REASONS:
        return
    try:
        path=Path(folder)/'connection-host.jsonl'
        if path.exists() and path.stat().st_size>=131072:
            path.replace(path.with_suffix('.previous'))
        with path.open('a', encoding='utf8') as f:
            f.write(json.dumps({'at':datetime.now().astimezone().isoformat(timespec='seconds'),'code':code})+'\n')
    except OSError:
        pass


class Recovery:
    def __init__(self, clock=time.monotonic):
        self.clock=clock
        self.attempt=0
        self.due=None
        self.armed=False
        self.strict=False
        self.reason=''
        self.last=''

    def manual(self):
        self.attempt=0
        self.due=None
        self.armed=self.strict=False

    def note(self, code):
        self.last=datetime.now().strftime('%H:%M:%S')+'  '+REASONS.get(code,'连接待核')+'  '+code

    def observe(self, record):
        state=record.get('state')
        code=record.get('code','')
        if state=='READY':
            if self.strict:
                self.note('RESTORED')
                self.last+=' · 起因 '+REASONS.get(self.reason,'原连接中断')
            self.armed=True
            self.attempt=0
            self.strict=False
            self.due=None
            return
        if state in ('WRONG_ACCOUNT','CONFIG_REQUIRED','LOGIN_REQUIRED') or code in USER_REQUIRED:
            self.due=None
            self.armed=False
            return
        if state=='DISCONNECTED' or state=='FAILED' and code in TEMPORARY:
            if self.armed and self.due is None:
                self.strict=True
                self.reason=code or 'BROWSER_DISCONNECTED'
                self.note(self.reason)
                if self.attempt<len(STEPS):
                    self.due=self.clock()+STEPS[self.attempt]
                else:
                    self.armed=False

    def describe(self, record):
        if self.due is not None:
            remaining=max(0,int(self.due-self.clock()+.99))
            when=f'约 {remaining} 秒后复核' if remaining else '等待原作业安全交接'
            return {**record,'state':'RECOVERING','code':self.reason,
                    'message':REASONS.get(self.reason,'连接中断')+f'。{when}（第 {self.attempt+1}/{len(STEPS)} 次），仅核验原身份，不重发业务。'}
        if self.attempt>=len(STEPS) and record.get('state') in ('FAILED','DISCONNECTED'):
            return {**record,'message':'自动恢复已达上限，请核对原 Edge 许可并点“重新检查”。原任务未重发。'}
        return record
