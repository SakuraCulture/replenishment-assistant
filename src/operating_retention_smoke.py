"""Exercise the recovery dialog on files this process just manufactured.

Existing settings and paths supplied by a caller are never review targets. The
working directory, SQLite homes, XLSX bytes, command IDs and approval all come
from this run. Keep the fixture and its restored copy for independent checks.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import replace
from io import BytesIO
from pathlib import Path
import os
import secrets
import sqlite3
from unittest.mock import patch

from openpyxl import Workbook
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QLineEdit, QPlainTextEdit

from aoxiang_jobs import Jobs, fingerprint
from operating_data import bindings, bridge, retention
from operating_data.audit import file_digest, token
from operating_data.identity import READERS
from operating_data.receipts import ax_event
from operating_data.storage import now
from operating_data.store import Center
from operating_center_smoke import require


def identity(path):
    st = path.stat(follow_symlinks=False)
    require(path.is_file() and path.resolve() == path and not path.is_symlink()
            and st.st_ino and st.st_nlink == 1, '仅限本次新建的单一实体样本')
    return st.st_dev, st.st_ino, st.st_ctime_ns, st.st_mtime_ns, st.st_size, file_digest(path)


def workbook(n):
    book = Workbook()
    try:
        sheet = book.active
        sheet.title = '补货建议'
        sheet.append(['仓库/门店编码', '商品编码', '日销', '周销', '月销',
                      '可用库存', '在途库存', '缺货天数（天）', '隔离专用'])
        sheet.append(['QA87001', '000001', 1, 7, 30, n, 0, 0, '合成演练'])
        buf = BytesIO()
        book.save(buf)
        return buf.getvalue()
    finally:
        book.close()


class IsolatedFiles:
    """Never accept a target or identity from the file system or CLI."""

    def __init__(self, directory):
        self.base = directory / ('qa-only-' + secrets.token_hex(10))
        self.base.mkdir(exist_ok=False)
        require(self.base.resolve() == self.base, '隔离测试目录不能是链接')
        self.root = self.base / 'settings'
        self.root.mkdir()
        self.copy = self.base / 'recovered'
        self.pack = self.base / 'cold'
        with closing(sqlite3.connect(self.root / 'workbench.sqlite3')) as db:
            db.execute('CREATE TABLE qa_only(id INTEGER PRIMARY KEY)')
        self.center = Center.create(self.root)
        self.jobs = Jobs(self.root / 'aoxiang/jobs.sqlite3')
        self.files, self.born, self.events, self.refs = {}, {}, {}, {}

    def seed(self):
        self._one(1)
        center = self.center
        access = self.events[1].access
        require('retire' not in center.features(access), '原件退出必须默认关闭')
        flags = READERS[access.purpose] - {'shadow'} | {'retire', 'capture'}
        center.configure(access, dict.fromkeys(flags, True), actor='隔离回放', reason='单件合成试验')
        approval = retention.allow_future(
            center, self.refs[1], actor='隔离回放', ticket='QA-SYNTHETIC-ONLY',
            checks=retention.CHECKS, proof=token(self.base.name, self.refs[1]['dataset']), hold_days=0)
        QTest.qWait(20)
        for n in range(2, 7):
            self._one(n)
            require(retention.skip_duplicate(center, self.events[n], self.refs[n], self.files[n]),
                    '新自动件未按试验条件登记')
        self.manual = self.base / '仅人工原件.xlsx'
        with self.manual.open('xb') as f:
            f.write(self.files[2].read_bytes())
        self.manual_id = identity(self.manual)
        bindings.reserve(center, 'draft:qa-open', 'v1', 'daily', access.scope, 'frozen', [self.refs[3]])
        center.capture(replace(self.events[4], operation='qa-local-duplicate'), self.files[4])
        require(not retention.skip_duplicate(center, self.events[2], self.refs[2], self.manual)
                and not retention.skip_duplicate(center, self.events[1], self.refs[1], self.files[1]),
                '人工或批准前样本意外入选')
        return approval

    def _one(self, n):
        cid = f'qa-only-{n:03}'
        folder = self.root / 'aoxiang/component-state/command-files' / cid
        folder.mkdir(parents=True, exist_ok=False)
        require(folder.resolve() == folder, '本机试验目录变化')
        data = workbook(n)
        import hashlib
        digest = hashlib.sha256(data).hexdigest()
        path = folder / ('0-' + digest + '.xlsx')
        with path.open('xb') as f:
            f.write(data)
        self.files[n] = path
        self.born[n] = identity(path)
        stamp = now()
        account = dict(merchant_code='QA-ONLY', account_id='QA-OFFLINE')
        cmd = dict(protocol_version=1, command_id=cid, account_binding=account,
                   operation='replenishment.export', scope=dict(warehouse_codes=['QA87001']))
        self.jobs.register(cmd, dict(day=stamp[:10], created=stamp))
        result = dict(account_binding=account, warehouse_code='QA87001', file=str(path),
                      sha256=digest, bytes=len(data), rows=1, columns=9, run_id=cid + '-r',
                      task_id=cid + '-t', collected_at=stamp, reused=False)
        item = dict(state='SUCCEEDED', index=0, warehouse_code='QA87001',
                    run_id=result['run_id'], task_id=result['task_id'], result=result)
        # Record one synthetic platform result only. Feed the native capture
        # path synchronously so the fixture has no outstanding background writes.
        with patch.object(bridge, 'observe_ax'):
            self.jobs.observe(cid, dict(id=cid, request=cmd, fingerprint=fingerprint(cmd),
                                        state='SUCCEEDED', sequence=1, items=[item]))
        event = ax_event(self.jobs.get(cid), 0)
        self.events[n] = event
        self.refs[n] = self.center.capture(event, path)

    def swap(self, n):
        require(n in (5, 6), '仅允许更换两个合成反例')
        path = self.files[n]
        require(identity(path) == self.born[n], '受控替换前文件已变化')
        kept = self.base / f'kept-{n}.xlsx'
        require(not kept.exists() and kept.resolve() == kept, '反例留存位置已占用')
        path.rename(kept)
        with path.open('xb') as f:
            f.write(kept.read_bytes())
        require(identity(path)[-1] == self.born[n][-1] and identity(path)[1] != self.born[n][1],
                '应为同一内容、不同文件身份')

    def eligible(self, item, n):
        require(n in (2, 6) and self.root.resolve() == self.root, '不是本进程生成的样本')
        path = self.files[n]
        require(item['relpath'] == path.relative_to(self.root).as_posix()
                and item['dataset'] == self.refs[n]['dataset']
                and item['sha'] == self.born[n][-1] and item['scope'] == 'QA87001'
                and item['platform'] == 'ax' and item['purpose'] == 'replenishment'
                and identity(path) == self.born[n]
                and file_digest(self.copy / 'settings' / item['relpath']) == item['sha'],
                '预览、当前样本和恢复副本不一致')

    def verify(self):
        for n, path in self.files.items():
            if n == 2:
                require(not os.path.lexists(path), '预期退出的合成件仍在')
            elif n in (5, 6):
                require(identity(path)[-1] == self.born[n][-1]
                        and file_digest(self.base / f'kept-{n}.xlsx') == self.born[n][-1],
                        '更换样本误处理')
            else:
                require(identity(path) == self.born[n], '已有样本不可变')
            restored = self.copy / path.relative_to(self.base)
            require(file_digest(restored) == self.born[n][-1], '恢复副本不完整')
        require(identity(self.manual) == self.manual_id, '人工件变化')
        self.center.verify(self.refs[2], self.events[2].access)
        with self.center.reader() as db:
            state = dict(db.execute('SELECT status,count(*) FROM retention GROUP BY status'))
            audit = [list(v) for v in db.execute(
                'SELECT id,action,reason,at FROM retention_log ORDER BY seq')]
        require(state == {'HELD': 4, 'RELEASED': 1}, '预期四件留存、一件退出')
        return dict(state=state, audit=audit, manual_sha=self.manual_id[-1], verified_usable=True)



def exercise(driver):
    """Drive ordinary widgets only. No call to retention.release from the test."""
    require(os.name == 'nt' and driver.mode == 'trial-release', '仅隔离 Windows 回放')
    temp = driver.root / 'temp'
    require(temp == Path(os.environ['TEMP']) == temp.resolve(strict=True), '隔离临时目录不符')
    files = IsolatedFiles(temp)
    driver.report.update(fixture=files.base.name, approval=files.seed(),
                         source={i: [p.relative_to(files.base).as_posix(), files.born[i][-1]]
                                 for i, p in files.files.items()})
    d = driver.win
    d.source.setText(str(files.root))
    d.target.setText(str(files.copy))
    d.pack.setText(str(files.pack))
    for number, text in enumerate(('备份完成', '核验通过', '恢复完成，尚未切换')):
        driver.press(d, d.actions[number])
        driver.shot(d, text)
        require(d.output.toPlainText().startswith(text), d.output.toPlainText())
    files.swap(5)

    def review(v):
        require(Path(v.root) == files.root and Path(v.copy) == files.copy, '不得处理传入路径')
        driver.press(v, '生成暂存清单预览')
        driver.shot(v, '可核两件')
        require(len(v.documents) == 2 and '跳过 3 件' in v.note.toPlainText(), v.note.toPlainText())
        driver.report['preview'] = v.documents
        driver.report['reasons'] = v.note.toPlainText()
        records = {entry['sha']: entry for entry in v.documents}
        for n in (6, 2):
            entry = records[files.born[n][-1]]
            files.eligible(entry, n)
            displayed = v.model.indices.index(v.documents.index(entry))
            driver.select(v.table, displayed)

            def approve(form):
                require(form.windowTitle() == '单件退出确认', '必须先显示原有逐件确认窗口')
                text = form.findChild(QPlainTextEdit).toPlainText()
                require(all(entry[k] in text for k in ('id', 'relpath', 'sha', 'backup')), '确认对象不符')
                fields = form.findChildren(QLineEdit)
                require(len(fields) == 3, '确认字段不符')
                for edit, value in zip(fields, (entry['id'], 'QA-ONLY', f'QA-ONLY-{n:03}'), strict=True):
                    QTest.keyClicks(edit, value)
                    require(edit.text() == value, '确认输入未完成')
                driver.shot(form, '逐件确认' + str(n))
                files.eligible(entry, n)
                if n == 6:
                    files.swap(n)
                    driver.log('确认前替换合成件', digest=entry['sha'])
                driver.press(form, '复核后删除这一件')

            driver.modal(v, v.publish, approve)
            require(not driver.failed, driver.failed)
            note = v.note.toPlainText()
            driver.shot(v, '执行结果' + str(n))
            driver.log('执行前复核结果', ordinal=n, note=note)
            if n == 6:
                require('未确认完成' in note and '身份' in note and files.files[n].exists(), note)
                driver.press(v, '生成暂存清单预览')
                driver.shot(v, '保留更换件')
                require(len(v.documents) == 1 and v.documents[0]['id'] == records[files.born[2][-1]]['id'],
                        '被替换的暂存件仍可执行')
            else:
                require('本次退出已登记' in note and entry['id'] in note, note)
        driver.press(v, '生成暂存清单预览')
        driver.shot(v, '无可重复处理件')
        require(not v.documents and not v.publish.isEnabled()
                and v.note.toPlainText().startswith('可复核 0 件，跳过 4 件'), v.note.toPlainText())
        driver.press(v, '关闭')

    driver.modal(d, '受管新暂存件预览', review)
    require(not driver.failed, driver.failed)
    driver.report.update(files.verify())
