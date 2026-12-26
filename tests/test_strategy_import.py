"""Excel import invariants. All storage stays inside TemporaryDirectory."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from types import SimpleNamespace
from unittest.mock import patch

import openpyxl
import product_strategies as rules
import strategy_import as flow
import strategy_import_files as files
from strategy_analysis import check_rules
from strategy_job import commit,save_job,load_job,drafts
from work_repository import Repository,Conflict,today


def silent(*_):
    pass


class GuidedImportTests(TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base=Path(self.tmp.name)
        self.repo=rules.Repository(Repository(self.base).path)
        self.shops={'001':dict(name='甲店')}
        self.sku='0100000000000000000'
        self.product=dict(name='甲商品',unit='件')
        self.goods={self.sku:self.product}
        self.cat=SimpleNamespace(products={},validation=lambda skus:self.goods,signatures=None)
        self.opts=dict(mode=flow.AUTO,scope='',start='',end='',reason='试行',overwrite=False)
        self.j=self.read([['001',self.sku,None,1]])

    def read(self,rows,heads=files.SIMPLE):
        path=self.base/'test.xlsx'
        book=openpyxl.Workbook()
        sheet=book.active
        sheet.title=files.SHEET
        sheet.append(heads)
        for r in rows:
            sheet.append(r)
        book.save(path)
        return flow.begin(path,self.opts.copy(),silent,None)

    def check(self):
        flow.recheck(self.j,self.repo,None)
        return check_rules(self.j,tuple(self.j.rows),self.repo,self.shops,self.cat,{},None,None)

    def save(self,report):
        self.j.operator='经办'
        with patch('product_strategy_ui.roster',return_value=self.shops):
            return commit(self.j,report,self.repo,None,self.shops,'经办',silent,None)[0]

    def test_native_date_and_draft_strict_midnight(self):
        from datetime import datetime
        from product_strategies_io import import_day,DateError
        self.j=self.read([['001',self.sku,2,None,datetime(2026,12,26),datetime(2099,12,26)]])
        self.assertEqual(self.j.rows[2]['start'],'2026-12-26')
        legacy={**self.j.rows[2],'start':'2026-12-26T00:00:00','end':'2099-12-26T00:00:00'}
        self.assertEqual(self.j.form['original_key'],files.digest([(2,legacy)]))
        self.j.rows[2]=legacy
        with self.assertRaises(Conflict):
            self.check()
        # Reconstruct the independent r126 draft fingerprint.
        self.j.form['raw']=self.j.form.pop('original_key')
        self.assertEqual(self.check()['counts'],{'新增':1})
        self.assertTrue(legacy['start'].endswith('T00:00:00'))
        for suffix in ('','T00:00:00',' 00:00:00.000',' 00:00'):
            self.assertEqual(import_day('2028-02-29'+suffix,'生效日期'),'2028-02-29')
        for bad in ('2026-02-29','2026-13-01','2026-12-26T00:00:00Z','2026-12-26 00:00:00.0000001',
                    datetime(2026,12,26,12,1),'2026-12-26T00:00:01'):
            with self.assertRaises(DateError):
                import_day(bad,'生效日期')

    def test_inverted_and_repair_date(self):
        from datetime import datetime
        self.j=self.read([['001',self.sku,3,None,datetime(2099,12,30),datetime(2099,12,10)]])
        review=self.check()
        self.assertIn('早于',review['ledger'][2]['why'])
        path=self.base/'repair.xlsx'
        files.export_repair(path,self.j,review,silent,None)
        wb=openpyxl.load_workbook(path)
        wb[files.FIX].cell(2,16).value=datetime(2026,12,26)
        wb.save(path)
        edits=files.read_repair(path,self.j,review,silent,None)
        flow.correct(self.j,edits,'修正起始日期')
        self.assertEqual(self.check()['counts'],{'新增':1})

    def test_date_only_nonoverlap_same_identity(self):
        self.j=self.read([['001',self.sku,2,None,today(),today()]])
        p,=self.save(self.check())
        new_day=rules.after_end(today())
        self.j=self.read([['001',self.sku,None,None,new_day,'长期有效']])
        report=self.check()
        self.assertEqual(report['rescheduled'],1)
        self.assertEqual(self.repo.list(),[p])
        q,=self.save(report)
        self.assertEqual((q['id'],q['revision'],q['start'],q['end'],q['minimum']),(p['id'],2,new_day,None,2))
        self.assertEqual(len(self.repo.history(p['id'])),2)
        self.assertEqual(len(self.repo.list()),1)

    def test_reschedule_with_temporary_and_stale_preview(self):
        p,=self.save(self.check())
        req=dict(store='001',sku=self.sku,temporary=True,maximum=3,start=today(),end=rules.after_end(today()),reason='临时')
        temp,=self.repo.save(self.repo.preview([req],self.shops,self.goods),self.shops,self.goods,'测试')
        self.j=self.read([['001',self.sku,None,4,None,'2099-12-31']])
        old_job=self.j
        old=self.check()
        self.j=self.read([['001',self.sku,None,5,None,'2099-12-30']])
        q,=self.save(self.check())
        self.assertEqual((q['id'],q['revision'],q['start'],q['maximum']),(p['id'],2,p['start'],5))
        self.j=old_job
        with self.assertRaises(Conflict):
            self.save(old)
        self.assertEqual(self.repo.history(temp['id']),[temp])
        self.assertEqual(len(self.repo.list()),2)
        self.j=self.read([['001',self.sku,None,6,None,'2020-01-01']])
        self.assertEqual(self.check()['counts'],{'待处理':1})

    def test_execution_mode_legacy_and_edit(self):
        self.j=self.read([['001',self.sku,1,2]],files.SIMPLE[:-1])
        self.assertEqual(self.save(self.check())[0].get('upper_mode','严格上限'),'严格上限')
        self.j=self.read([['001',self.sku,1,3]])
        self.assertEqual(self.save(self.check())[0].get('upper_mode','严格上限'),'严格上限')
        self.j=self.read([['001',self.sku,1,4,None,None,None,'箱规兼容']])
        self.assertEqual(self.save(self.check())[0]['upper_mode'],'箱规兼容')
        self.j=self.read([['001',self.sku,1,5]],files.SIMPLE[:-1])
        self.assertEqual(self.save(self.check())[0]['upper_mode'],'箱规兼容')

    def original(self,ident,revision=1,operation='启用',status='生效中',unit='件'):
        self.j=self.read([['001',self.sku,7,ident,revision,operation,status,unit]],
            ('门店编码','商品编码','最高持有量','策略编号','版本','操作','状态','库存单位'))

    def test_add_foreign_id_and_skip_target(self):
        self.shops['002']=dict(name='乙店')
        self.j=self.read([['002',self.sku,None,3]])
        source,=self.save(self.check())
        self.opts.update(mode=flow.ADD)
        self.original(source['id'],9)
        target,=self.save(self.check())
        self.assertNotEqual(target['id'],source['id'])
        self.original(source['id'])
        self.assertEqual(self.check()['counts'],{'跳过':1})
        self.assertEqual(self.repo.history(source['id']),[source])
        self.assertEqual(self.repo.history(target['id']),[target])
        self.original('external',unit='箱')
        self.assertEqual(self.check()['counts'],{'待处理':1})

    def test_source_disabled_never_revived(self):
        self.opts.update(mode=flow.ADD)
        for op,state in [('停用','生效中'),('启用','已停用'),('启用','临时·生效中')]:
            self.original('external',operation=op,status=state)
            self.assertEqual(self.check()['counts'],{'待处理':1})
        self.assertFalse(self.repo.list())

    def test_stale_id_cannot_edit(self):
        item,=self.save(self.check())
        for mode in (flow.AUTO,flow.EDIT,flow.OFF,flow.ON):
            self.opts.update(mode=mode)
            self.original(item['id'],2)
            self.assertEqual(self.check()['counts'],{'待处理':1})
        self.assertEqual(self.repo.list(),[item])

    def test_period_collision_and_same_rows(self):
        for mode in (flow.AUTO,flow.ADD):
            self.opts.update(mode=mode)
            self.j=self.read([['001',self.sku,2,None,'2025-01-01',end]
                              for end in ('2029-12-31','2030-01-01')])
            self.assertEqual(self.check()['counts'],{'待处理':2})
            self.assertFalse(self.repo.list())
            self.j=self.read([['001',self.sku,2]]*2)
            review=self.check()
            self.assertEqual((review['counts'],review['unique_pairs'],review['duplicate_rows']),
                             ({'新增':1,'跳过':1},1,1))

    def test_regular_temporary_and_disabled(self):
        item=dict(store='001',sku=self.sku,reason='限时',maximum=8,start=today(),
                  end=rules.after_end(today()),temporary=True)
        def save(item):
            return self.repo.save(self.repo.preview([item],self.shops,self.goods),self.shops,self.goods,'测试')[0]
        temp=save(item)
        for mode in (flow.AUTO,flow.ADD):
            self.j.form['mode']=mode
            self.assertEqual(self.check()['counts'],{'待处理':1})
        regular=save(dict(store='001',sku=self.sku,maximum=9,reason='常规'))
        self.j.form['mode']=flow.AUTO
        saved,=self.save(self.check())
        self.assertEqual((saved['id'],saved['revision']),(regular['id'],2))
        self.assertEqual(self.repo.history(temp['id']),[temp])
        save(dict(id=regular['id'],expected=2,enabled=False))
        self.j.form['mode']=flow.ADD
        self.assertEqual(self.check()['counts'],{'待处理':1})

    def test_concurrent_and_overlapping_restore(self):
        req=dict(store='001',sku=self.sku,minimum=2,reason='常规')
        def preview(**delta):
            return self.repo.preview([{**req,**delta}],self.shops,self.goods)
        def write(report):
            return self.repo.save(report,self.shops,self.goods,'操作员')[0]
        a=preview()
        b=preview(name='不同名称',start=rules.after_end(today()))
        p=write(a)
        with self.assertRaises(Conflict):write(b)
        self.assertTrue(preview(name='临时',end=today())['notices'])
        self.assertTrue(preview(temporary=True)['notices'])
        write(preview(id=p['id'],expected=1,enabled=False))
        write(preview(name='新身份'))
        self.assertTrue(preview(id=p['id'],expected=2,enabled=True)['notices'])
        write(preview(temporary=True,start=today(),end=rules.after_end(today())))
        self.assertTrue(preview(temporary=True,start=rules.after_end(today()),end='2099-12-31')['notices'])
        self.assertEqual(len(self.repo.list(day=today())),2)

    def test_legacy_temporary_needs_evidence_and_transfer_cannot_change_role(self):
        import sqlite3
        from contextlib import closing
        from strategy_job import TEMP, ARCHIVE, pack
        item=dict(store='001',sku=self.sku,reason='活动',maximum=8,start=today(),end=rules.after_end(today()))
        p,=self.repo.save(self.repo.preview([item],self.shops,self.goods),self.shops,self.goods,'测试')
        self.assertFalse(self.repo.list()[0].get('temporary'))
        with closing(sqlite3.connect(self.repo.path)) as db, db:
            db.execute(f'CREATE TABLE {ARCHIVE}(stamp TEXT,details BLOB)')
            db.execute(f'INSERT INTO {ARCHIVE} VALUES(?,?)',(p['created'],pack(dict(operation=TEMP,saved=[[1,p['id'],1,'新建']]))))
        marked=self.repo.list()[0]
        self.assertTrue(marked['temporary'])
        path=self.base/'transfer.xlsx'
        flow.export_scope(path,[marked],'甲',self.repo,self.shops,self.cat,silent,None)
        self.opts.update(scope='甲',mode=flow.APPLY)
        self.repo=rules.Repository(Repository(self.base/'target').path)
        self.j=flow.begin(path,self.opts,silent,None)
        self.assertEqual(self.check()['ledger'][2]['group'],'来源临时安排')

    def test_transaction_guard_rolls_back_duplicate(self):
        import sqlite3
        from contextlib import closing
        one,=self.save(self.check())
        with closing(sqlite3.connect(self.repo.path)) as db:
            with self.assertRaises(Conflict),db:
                rules.write_version(db,dict(one,id='second'))
                rules.guard_versions(db,['second'])
            self.assertEqual(db.execute('SELECT COUNT(*) FROM product_holding_versions').fetchone()[0],1)
        self.assertEqual(self.repo.list(),[one])

    def test_old_duplicate_isolated_and_visible(self):
        import sqlite3
        one,=self.save(self.check())
        from contextlib import closing
        with closing(sqlite3.connect(self.repo.path)) as db, db:
            rules.write_version(db,dict(one,id='historical',name='历史第二条'))
        self.j.form['mode']=flow.ADD
        review=self.check()
        self.assertEqual(review['duplicate_pairs'],1)
        self.assertEqual(review['counts'],{'待处理':1})
        self.assertEqual(len(self.repo.list()),2)

    def test_idempotent_and_recover(self):
        self.j.disk=save_job(self.repo,self.j)
        self.j=load_job(self.repo,self.j.uid)
        r=self.check()
        saved=self.save(r)
        self.assertEqual(saved,self.save(r))
        self.assertEqual(1,len(self.repo.history(saved[0]['id'])))
        self.assertFalse(drafts(self.repo))
        self.assertEqual('箱规兼容',saved[0]['upper_mode'])
        self.assertEqual('001',saved[0]['store'])
        self.assertEqual(self.sku,saved[0]['sku'])
        self.j=self.read([['001',self.sku,None,1]])
        again=self.check()
        self.assertEqual({'无变化':1},again['counts'])
        self.assertEqual([],self.save(again))
        self.assertEqual(again['token'],flow.receipts(self.repo)[0])

    def test_prevent_subset_and_changed_selection(self):
        self.j=self.read([['001',self.sku,None,2]]*2)
        r=self.check()
        self.assertEqual({'新增':1,'跳过':1},r['counts'])
        with self.assertRaises(Conflict):
            self.save(dict(r,keys=(2,)))
        r['ledger'][3]['why']='意外改变'
        with self.assertRaises(Conflict):
            self.save(r)
        self.assertEqual([],self.repo.list())

    def test_invalid_and_same_file_conflict(self):
        self.j=self.read([['001',self.sku,None,v] for v in [2,1,'=1+2',-1]])
        r=self.check()
        self.assertEqual(4,len(r['issues']))
        self.assertEqual('同表冲突',r['ledger'][2]['group'])
        self.assertIn('D 列',r['issues'][4])
        with self.assertRaises(Conflict):
            self.save(r)

    def test_legacy_enable_is_not_add(self):
        self.j=self.read([['001',self.sku,None,1,None,None,None,'启用']],(*files.SIMPLE[:-1],'操作'))
        self.assertEqual('恢复无目标',self.check()['ledger'][2]['group'])
        flow.correct(self.j,{2:{'_new':True}},'明确转新增')
        self.assertEqual({'新增':1},self.check()['counts'])
        flow.undo(self.j)
        self.assertEqual({'待处理':1},self.check()['counts'])

    def test_stop_resume_and_explicit_clear(self):
        first=self.save(self.check())[0]
        self.j=self.read([['001',self.sku,0,'清除']])
        new=self.save(self.check())[0]
        self.assertEqual((0,None),(new['minimum'],new['maximum']))
        for mode in (flow.OFF,flow.ON):
            self.j=self.read([['001',self.sku,5,6]])
            self.j.form['mode']=mode
            changed=self.save(self.check())[0]
            self.assertEqual((first['id'],0,None,mode==flow.ON),
                             (changed['id'],changed['minimum'],changed['maximum'],changed['enabled']))

    def test_equal_explicit_target_but_opposite_intents(self):
        self.save(self.check())
        self.j=self.read([['001',self.sku,t] for t in ('启用','停用')],('门店编码','商品编码','操作'))
        self.assertEqual(['同表冲突']*2,[x['group'] for x in self.check()['ledger'].values()])

    def test_cross_modified_target(self):
        p=self.save(self.check())[0]
        path=self.base/'cross.xlsx'
        flow.export_scope(path,[p],'甲',self.repo,self.shops,self.cat,silent,None)
        self.opts.update(scope='甲',mode=flow.APPLY)
        self.repo=rules.Repository(Repository(self.base/'elsewhere').path)
        self.j=flow.begin(path,self.opts,silent,None)
        target=self.save(self.check())[0]
        self.assertNotEqual(target['id'],p['id'])
        q=dict(id=target['id'],expected=1,maximum=8)
        self.repo.save(self.repo.preview([q],self.shops,self.goods),self.shops,self.goods,'本机')
        self.j=flow.begin(path,self.opts,silent,None)
        self.assertEqual('本机后改',self.check()['ledger'][2]['group'])
        self.assertEqual(8,self.repo.list()[0]['maximum'])

    def test_header_and_report(self):
        with self.assertRaisesRegex(ValueError,'重复'):
            self.read([],['商品编码','商品编码'])
        with self.assertRaisesRegex(ValueError,'缺少'):
            self.read([],['最高持有量'])
        path=self.base/'simple.xlsx'
        files.template(path)
        book=openpyxl.load_workbook(path)
        self.addCleanup(book.close)
        self.assertEqual(files.SIMPLE,tuple(c.value for c in book.active[1]))
        self.assertEqual(['@','@'],[book.active.column_dimensions[k].number_format for k in 'AB'])
