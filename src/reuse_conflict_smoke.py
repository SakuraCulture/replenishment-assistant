"""Offline workbench cases. All gestures go through the production picker and its confirmation."""
from __future__ import annotations

import json
from unittest.mock import patch

from PySide6.QtTest import QTest
from PySide6.QtWidgets import QLineEdit,QMessageBox,QTableView
from daily_continuity_smoke import require
from reuse_ui_smoke import modal,press


def _guard(a):
    p=a.path.parent/'aoxiang/component-state/config/portable.config.json'
    data=json.loads(p.read_text('utf8'))
    t=data['tenantBinding']
    require(t['merchantCode']=='QA-ODC' and t['accountId']=='QA-AX-A'
            and all(x['buyerWarehouseCode'].startswith('QA87') for x in data['targets']),
            '只操作隔离范围')


def _shadow(a,stack,missing):
    import input_adapter
    from operating_data import readers
    prior=readers.checked
    adapter=input_adapter.read_table
    checks=a.result['comparison']=[]
    def inject(path,sheet,required,*,_cells=None,include=None):
        if missing and _cells is not None and path is None and '可用库存' in required:
            head,values=_cells
            headers=list(head)
            column=headers.index('可用库存')
            headers[column]='隔离模拟缺列'
            checks.append(dict(missing='可用库存',column=column+1,sheet=sheet))
            _cells=(headers,values)
        return adapter(path,sheet,required,_cells=_cells,include=include)
    def observe(*args,**kwargs):
        value=prior(*args,**kwargs)
        checks.append(dict(proof=value.get('_shadow',{}).get('proof'),error=value.get('_shadow_error'),
                           actual=value['report'].get('operating'),file=value['report'].get('path')))
        return value
    stack.enter_context(patch.object(input_adapter,'read_table',inject))
    stack.enter_context(patch.object(readers,'checked',observe))
    return checks


def run(a,stack,flag):
    from operating_data.store import Center
    from operating_data.availability import snapshot
    _guard(a)
    ui=a.win
    base=a.path.parent
    touched=[]
    center=Center(base)
    shadow=flag.startswith('mirror')
    missing=flag=='mirror-diff'
    if shadow:
        checks=_shadow(a,stack,missing)
    def visit(d):
        from operating_data.identity import Access
        from PySide6.QtWidgets import QPushButton
        table=d.findChild(QTableView)
        ok=next(x for x in d.findChildren(QPushButton) if x.text()=='采用所选资料')
        model=table.model()
        press(a,d,'选中筛选结果')
        rows=[list(row) for row in model.rows]
        a.mark('原任务可选范围',bool(rows),rows=rows)
        a.shot(d,'同时选择')
        if flag in ('revoke','mixed'):
            a.mark('不能混合多个原任务',not ok.isEnabled() and len(set(r[4] for r in rows))>1)
            QTest.keyClicks(d.findChild(QLineEdit),'qa-newer')
            a.pump(55)
            press(a,d,'选中筛选结果')
            require(ok.isEnabled() and model.rowCount()==2,'按原任务核对')
            a.shot(d,'按原采集号')
            if flag=='mixed':
                press(a,d,'取消')
                return
            scope=snapshot(base,ui.job_day,codes=['QA87002'])[0]
            policy=Access(**next(x for x in scope['sources'] if x['command']=='qa-newer')['proof']['access'])
            require(policy.platform=='ax' and policy.scope=='QA87002','仅撤销合成范围')
            center.configure(policy,{'daily':False},actor='隔离模拟',reason='在另一个窗口撤销本入口')
            a.mark('确认前撤销一家日常权限','daily' not in center.features(policy))
        a.press(ok,decision=True)
    def show():
        modal(a,lambda:press(a,ui,'选择经营版本'),visit,lambda d:d.objectName()=='operatingSelection')
    if flag=='mixed':
        show()
        a.mark('取消未采用',not ui.loaded and not ui.results)
        return
    def warning(box):
        a.shot(box,'采用受阻')
        touched.append(box.text())
        a.press(box.button(QMessageBox.StandardButton.Ok))
    if flag=='revoke':
        modal(a,show,warning,lambda d:isinstance(d,QMessageBox))
        a.mark('撤权后整批未采用',not ui.loaded and not ui.results and any('变化' in s for s in touched),errors=touched)
        return
    if flag in ('damaged','invalid'):
        show()
        a.wait(lambda:not ui.worker,'业务检查结束')
        a.shot(ui,'采用受阻')
        notices=[ui.status.text()]+[x.message for x in a.center.items[:10]]
        problems=snapshot(base,ui.job_day)
        a.mark('受损未换源',not ui.loaded and not ui.results
               and any('分区' in msg and 'QA87001' in msg for msg in notices)
               and any(not row['version'] and '分区' in row['reason'] for row in problems),
               errors=notices,problems=problems)
        if len(problems)>1:
            show()
            a.wait(lambda:not ui.worker,'其他资料检查结束')
            a.shot(ui,'未受影响门店')
            a.mark('独立版本继续',ui.loaded and list(ui.loaded['stores'])==['QA87002'],
                   stores=list((ui.loaded or {}).get('stores',{})))
        return
    require(shadow,'隔离分支')
    show()
    a.wait(lambda:ui.loaded and not ui.worker,'双路检查',100)
    reports=ui.loaded['intake']['files']
    a.shot(ui,'双路结果')
    values=[x for x in checks if 'proof' in x]
    a.mark('始终沿原件且不擅自升级',
           len(reports)==len(values)==1 and not reports[0].get('operating') and
           (bool(values[0]['error']) and any(x.get('missing') for x in checks) if missing else
            bool(values[0]['proof']) and values[0]['proof']['differences']==0),
           reports=reports,checks=checks)
