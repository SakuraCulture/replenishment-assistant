"""Transport observation plus separately verified startup-login status."""
import time
import shiboken6
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QWidget, QHBoxLayout, QLabel, QToolButton
from console_layout import ResponsiveGrid
from aoxiang_ui_common import Call

INTERVAL_MS=3000
TIMEOUT=1.5
STATES={
    'CONNECTED':('已连接','#16805d'),
    'NOT_CONNECTED':('未连接','#73838b'),
    'CONNECTING':('连接中','#a26b12'),
    'DISCONNECTED':('已断开','#ba4242'),
    'UNKNOWN':('待确认','#a26b12'),
}
NAMES={'ax':['翱象'],'jst':['山东仓','河北仓']}


def states_for(kind,data):
    if kind=='ax':
        state=data.get('state','UNKNOWN')
        return {'翱象':state if state in STATES else 'UNKNOWN'}
    items=data.get('connections')
    if not isinstance(items,list):return {name:'UNKNOWN' for name in NAMES[kind]}
    result={name:'NOT_CONNECTED' for name in NAMES[kind]}
    for name in result:
        found=[r for r in items if r.get('warehouse')==name]
        if len(found)>1:result[name]='UNKNOWN'
        elif found:result[name]=found[0].get('state') if found[0].get('state') in STATES else 'UNKNOWN'
    return result


class BrowserStatus(QWidget):
    def __init__(self,host):
        super().__init__(host)
        self.host=host;self.workers={};self.dots={};self.labels={};self.states={}
        self.paused=False;self.close_requested=False
        self.setObjectName('browserConnectionIndicators')
        self.console = None
        row = QHBoxLayout(self)
        row.setContentsMargins(5, 1, 5, 1)
        startup = getattr(host, 'browser_startup', None)
        details = startup.open_details if startup else None
        self.transport = self.link('浏览器状态待读取', details)
        indicators = [self.transport]
        for name in ('翱象', '山东仓', '河北仓'):
            entry = QWidget()
            status = QHBoxLayout(entry)
            status.setContentsMargins(1, 0, 1, 0)
            status.setSpacing(4)
            dot = QLabel('●')
            dot.setFixedWidth(11)
            text = self.link(name, details)
            status.addWidget(dot)
            status.addWidget(text)
            status.addStretch()
            self.dots[name], self.labels[name] = dot, text
            self.set_state(name, 'NOT_CONNECTED')
            indicators.append(entry)
        self.ai = self.link('AI 协助未连接', self.open_ai)
        self.background = self.link('后台状态待读取', self.open_background)
        indicators.extend([self.ai, self.background])
        if startup:
            indicators.append(self.link('连接检查／修复', details))
            startup.changed.connect(self.render)
        row.addWidget(ResponsiveGrid(indicators, len(indicators), 98, spacing=3))
        host.statusBar().setSizeGripEnabled(False)
        host.statusBar().addPermanentWidget(self, 1)
        gateway = getattr(host, 'automation', None)
        if gateway:
            gateway.changed.connect(self.set_ai)
            self.set_ai()
        self.timer=QTimer(self);self.timer.setInterval(INTERVAL_MS);self.timer.timeout.connect(self.refresh);self.timer.start()
        self.initial=QTimer(self);self.initial.setSingleShot(True);self.initial.timeout.connect(self.refresh);self.initial.start(0)

    def link(self, title, command):
        control = QToolButton()
        control.setObjectName('consoleStatusLink')
        control.setText(title)
        control.setToolTip(title)
        if command is not None:
            control.clicked.connect(command)
        return control

    def bind_console(self, console):
        self.console = console

    def open_ai(self):
        from automation_ui import settings
        if hasattr(self.host, 'automation'):
            settings(self.host)

    def open_background(self):
        if self.console is not None:
            self.console.show_jobs()

    def set_ai(self):
        g = self.host.automation
        title = 'AI 作业中' if g.active else 'AI 接口已启用' if g.enabled else 'AI 协助未连接'
        self.ai.setText(title)
        self.ai.setToolTip(title + ' · 点击打开 AI 协助。接口启用后由客户端核对当前作业。')

    def set_background(self, running, queued, known, error=''):
        if error:
            text = '后台队列需处理'
        elif running:
            text = f'后台运行 {running} 项'
        else:
            text = '后台有待运行任务' if queued else '后台空闲' if known else '后台状态待读取'
        self.background.setText(text)
        self.background.setToolTip(' · '.join(filter(None, (text, error, '点击查看后台作业中心。'))))

    def set_transport(self):
        states = list(self.states.values())
        if not states:
            return
        checked = states.count('CONNECTED')
        if checked:
            text = '浏览器已连接' if checked == len(states) == 3 else f'浏览器已连接 {checked}/3'
        else:
            text = '浏览器' + next(STATES[s][0] for s in ('CONNECTING', 'UNKNOWN', 'DISCONNECTED', 'NOT_CONNECTED') if s in states)
        self.transport.setText(text)
        self.transport.setToolTip('浏览器传输状态。' + '、'.join(f'{n} {STATES[s][0]}' for n, s in self.states.items()) +
                                  '。平台身份核验见各仓和翱象状态。')

    def owner(self,kind):
        manager=getattr(self.host,'aoxiang_workflows' if kind=='ax' else 'catalog_sessions',None)
        return getattr(manager,'session',None)

    def set_state(self,name,state):
        if not shiboken6.isValid(self) or not shiboken6.isValid(self.dots[name]):return
        state=state if state in STATES else 'UNKNOWN';self.states[name]=state
        text,color=STATES[state]
        tip=name+'：'+text+'。约每3秒更新；仅表示浏览器连接，不代表网站登录有效或业务核验通过。'
        startup=getattr(self.host,'browser_startup',None)
        owner=self.owner('ax' if name=='翱象' else 'jst')
        checked=startup.presentation(name,state,getattr(owner,'client',None)) if startup else None
        if checked:
            text,color,detail=checked;tip=name+'：'+detail+'\n登录核验仅代表最近检查时刻；业务执行前仍核验账号与范围。'
        elif state == 'CONNECTED':
            text += ' · 待核验'
        self.set_transport()
        self.dots[name].setStyleSheet(f'color:{color};font-size:12px;')
        self.labels[name].setText(name+' '+text);self.labels[name].setAccessibleName(name+'浏览器连接'+text)
        if state=='DISCONNECTED' and not checked:tip+='\n请点击“连接检查 / 修复”查看原因并重试；原任务不会自动重发。'
        elif state=='UNKNOWN' and not checked:tip+='\n暂未取得可靠状态，不据此停止或重发业务任务。'
        self.labels[name].setToolTip(tip);self.dots[name].setToolTip(tip)

    def render(self):
        if not shiboken6.isValid(self) or self.paused:return
        for name,state in list(self.states.items()):self.set_state(name,state)

    def set_group(self,kind,state):
        for name in NAMES[kind]:self.set_state(name,state)

    def refresh(self):
        if not shiboken6.isValid(self) or self.paused:return
        startup=getattr(self.host,'browser_startup',None)
        if hasattr(startup,'restore_if_due'):startup.restore_if_due()
        for kind in NAMES:
            owner=self.owner(kind);client=getattr(owner,'client',None)
            if client is None or not client.running or kind=='ax' and getattr(client,'_failure',None):
                if kind=='ax' and hasattr(startup,'observe_ax') and startup.recovery.armed:
                    startup.observe_ax({'state':'DISCONNECTED','reason':'COMPONENT_EXITED'},client)
                self.set_group(kind,'NOT_CONNECTED' if client is None else 'DISCONNECTED')
                continue
            if not getattr(owner,'started' if kind=='ax' else 'ready',False):
                self.set_group(kind,'UNKNOWN');continue
            if kind in self.workers:
                if time.monotonic()-self.workers[kind][2]>INTERVAL_MS/1000+TIMEOUT:self.set_group(kind,'UNKNOWN')
                continue
            # Capture exactly this transport. A late old-process result cannot paint a new one green.
            task=Call(lambda _,c=client:c.request('session.health',timeout=TIMEOUT),self)
            self.workers[kind]=(task,client,time.monotonic())
            checks = getattr(self.host, 'browser_startup', None)
            captured = checks.records.get('翱象') if checks and kind == 'ax' else None
            def apply(data,k=kind,c=client,at_request=captured):
                if self.paused or getattr(self.owner(k),'client',None) is not c:return
                try:states=states_for(k,data)
                except (TypeError,AttributeError):self.set_group(k,'UNKNOWN');return
                startup=getattr(self.host,'browser_startup',None)
                if (k=='ax' and startup and (data.get('login_state') or data.get('state')=='DISCONNECTED')
                        and startup.records.get('翱象') is at_request
                        and 'ax' not in getattr(startup, 'workers', {})):
                    startup.observe_ax(data,c)
                for name,state in states.items():self.set_state(name,state)
            def failed(_text,k=kind,c=client):
                if not self.paused and getattr(self.owner(k),'client',None) is c:self.set_group(k,'UNKNOWN' if c.running else 'DISCONNECTED')
            def finished(k=kind,t=task):
                self.workers.pop(k,None);t.deleteLater()
                if self.close_requested and not self.workers:QTimer.singleShot(0,self.host.close)
            task.succeeded.connect(apply);task.failed.connect(failed);task.finished.connect(finished);task.start()

    def prepare_close(self):
        self.paused=self.close_requested=True;self.timer.stop();self.initial.stop()
        return not self.workers

    def resume(self):
        self.paused=self.close_requested=False;self.timer.start();self.refresh()
