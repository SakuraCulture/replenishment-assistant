"""Isolated, UI-driven issued-file and return retry checks on sealed QA87 data."""
from contextlib import closing
from decimal import Decimal
from pathlib import Path
import hashlib
import json
import shutil
import sqlite3
import time
from unittest.mock import patch

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QToolButton, QMessageBox
import openpyxl
from aoxiang_directory import file_hash
from daily_continuity_smoke import visible, require
from lifecycle_batch_ui import BatchImport


def documents(path):
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as db:
        db.execute('BEGIN')
        versions = db.execute('SELECT oid,revision,digest FROM normal_revisions ORDER BY oid,revision').fetchall()
        events = db.execute("SELECT count(*) FROM normal_events WHERE action='确认归档'").fetchone()[0]
        exports = db.execute("SELECT count(*) FROM normal_events WHERE action='带号导出'").fetchone()[0]
        return dict(versions=hashlib.sha256(repr(versions).encode()).hexdigest(), events=events, exports=exports)


def saved(w):
    with closing(sqlite3.connect(w.path.as_uri()+'?mode=ro',uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='lifecycle_versions'").fetchone():
            return False
        return bool(w.stage_count('return'))


def digest_map(path):
    return {f.name: [file_hash(f),f.stat().st_mtime_ns] for f in path.glob('*.xlsx')}


def watch(w, dialog):
    name=dialog.windowTitle()
    if isinstance(dialog,QMessageBox) and name=='导出签发单':
        w.last_modal=dialog
        require('原修订' in dialog.text(),dialog.text())
        require(all(h['number'] in dialog.text() for h in w.page.action_heads()),'核对范围不全')
        w.shot(dialog,'核对原签发范围')
        w.press(dialog.button(QMessageBox.StandardButton.Yes),decision=True)
        return True
    if name=='签发单已导出':
        w.last_modal=dialog
        w.shot(dialog,'核实导出列表')
        w.delivery_notice=True
        QTest.keyClick(dialog,Qt.Key.Key_Escape)
        return True
    return False


def replay(w, destination):
    w.stage='签发再导'
    w.delivery_notice=False
    original=digest_map(w.export)
    before=digest_map(destination)
    state=documents(w.path)
    page=w.page
    tool=next(b for b in page.findChildren(QToolButton) if b.text()=='导出' and b.isVisible())
    menu=tool.menu()
    start=time.perf_counter()
    w.log('原签发再导进入菜单 '+str(len(before)))
    with patch('export_locations.initial_directory',return_value=str(destination)):
        menu.popup(tool.mapToGlobal(tool.rect().bottomLeft()))
        w.wait(menu.isVisible,'导出菜单',10)
        choice=next(a for a in menu.actions() if a.text()=='导出原签发单')
        require(choice.isEnabled(),'导出签发单不可操作')
        w.shot(menu,'原修订导出入口')
        QTest.mouseClick(menu,Qt.MouseButton.LeftButton,pos=menu.actionGeometry(choice).center())
        w.wait(lambda:w.delivery_notice,'原签发导出可读',450)
    elapsed=time.perf_counter()-start
    actual=digest_map(destination)
    after=documents(w.path)
    w.mark('完整复制或保持原件，不产生新签发或新取数',
           len(actual)==w.n and original==digest_map(w.export) and original.keys()==actual.keys()
           and all(original[k][0]==v[0] for k,v in actual.items())
           and (not before or before==actual)
           and all(state[k]==after[k] for k in ('versions','events'))
           and after['exports']==state['exports']+w.n,
           seconds=elapsed, before=state,after=after,inputs=len(before),outputs=actual)


def verify(w, dlg, label, action):
    w.stage='回传复核'
    w.log(label+' 交给工作台')
    st=time.perf_counter()
    action()
    w.wait(lambda:not dlg.busy and dlg.pages.currentIndex()==1,label,270)
    elapsed=time.perf_counter()-st
    rows={}
    for doc in dlg.plan['plans']:
        h=doc['head']
        for line in doc['payload']['rows']:
            identity=(h['number'],line['sku'])
            require(identity not in rows,identity)
            rows[identity]=Decimal(str(line['base_quantity']))
    w.mark(label,len(dlg.plan['plans'])==w.n and not dlg.issues and not saved(w),
           items=len(rows), qty=str(sum(rows.values())),seconds=elapsed,
           sha=hashlib.sha256(repr(sorted(rows.items())).encode()).hexdigest())
    w.shot(dlg,label)
    return rows


def exercise(w):
    require(w.scenario=='io-repeat' and w.n in (2,15,60),'仅固定隔离验收')
    if w.phase=='exercise':
        w.sign()
    else:
        first=json.loads((w.root/'exercise-result.json').read_text('utf8'))
        require(first['passed'] and first['exe_sha256']==w.result['exe_sha256'],'同一回放程序')
    w.stage='重开签发'
    w.press(w.win.navigation.buttons['tracking'])
    w.wait(lambda:w.desk.nav['return'].isVisible(),'正常工作台订单入口')
    w.press(w.desk.nav['return'])
    w.wait(lambda:w.desk.stage=='return' and getattr(w.desk.current,'count',None)==w.n and w.desk.current.table.isEnabled(),
           '本批等待回传')
    w.page=w.desk.current
    w.bridge=w.page.layout_bridge
    if len(w.page.action_heads())!=w.n:
        w.press(w.bridge.select_all)
    w.wait(lambda:len(w.page.action_heads())==w.n,'跨页实际仓单已选')
    w.shot(w.win,'原签发单与待回传')
    copied=w.root/'replay'
    copied.mkdir(exist_ok=True)
    replay(w,copied)
    if w.phase=='exercise':
        replay(w,copied)
    else:
        w.selection=[str(p) for p in sorted(w.returns.glob('*.xlsx'))]
    require(len(w.selection)==w.n,'完整回传范围')
    pictures=w.root/'renamed'
    if w.phase=='exercise':
        pictures.mkdir()
        for i,path in enumerate(w.selection):
            shutil.copyfile(path,pictures/f'回传改名-{i:03d}.xlsx')
        w.selection=list(map(str,sorted(pictures.glob('*.xlsx'))))
    w.press(w.page.primary_actions[0])
    dlg=w.wait(lambda:w.view(BatchImport),'打开回传导入',25)
    rows=verify(w,dlg,'原文件核对' if w.phase=='exercise' else '重开换名复核',
                lambda:w.press(visible(dlg,'选择文件')))
    if w.phase=='exercise':
        def reread(label):
            w.press(visible(dlg,'返回文件范围'))
            w.wait(lambda:dlg.pages.currentIndex()==0,'返回文件范围')
            return verify(w,dlg,label,lambda:w.press(visible(dlg,'重新读取全部文件')))
        w.mark('重复读取明细一致',reread('同一回传再次核对')==rows)
        index=min(16,w.n-1)
        changed=Path(w.selection[index])
        original=file_hash(changed)
        book=openpyxl.load_workbook(changed)
        sheet=book['中心仓动销补货清单']
        sku=str(sheet.cell(2,5).value)
        old=sheet.cell(2,17).value
        sheet.cell(2,17).value=int(old)+1
        book.save(changed)
        book.close()
        rest=reread('单文件单款有变化')
        delta=[(k,str(rest[k]-v)) for k,v in rows.items() if rest[k]!=v]
        w.mark('同名文件改一款，预览准确更新',rows.keys()==rest.keys() and len(delta)==1
               and delta[0][0][1]==sku and Decimal(delta[0][1])==1,delta=delta,path=changed.name,
               sheet='中心仓动销补货清单',row=2,column=17,old=old,before=original,after=file_hash(changed))
        w.press(visible(dlg,'返回文件范围'))
        w.press(visible(dlg,'取消')) if visible(dlg,'取消') else dlg.close()
        w.mark('未确认不保存',not saved(w))
    else:
        restored=next(c for c in first['checks'] if c['name']=='原文件核对')
        w.mark('重启后改名文件仍与原表一致',restored['sha']==w.result['checks'][-1]['sha'])
        if dlg.review.complete.isVisible() and not dlg.review.complete.isChecked():
            w.press(dlg.review.complete)
        w.press(dlg.review.save,decision=True)
        w.wait(lambda:w.stage_count('return')==w.n and not w.view(BatchImport),'保存核实的原回传',180)
        w.mark('仅按核实的原回传保存，无下单',w.stage_count('return')==w.n
               and not w.stage_count('operations') and not w.jst.orders and not w.ax.state['uploads'])
        w.shot(w.win,'回传明细核实保存')
