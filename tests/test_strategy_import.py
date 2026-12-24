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

    def test_execution_mode_legacy_and_edit(self):
        self.j=self.read([['001',self.sku,1,2]],files.SIMPLE[:-1])
        self.assertEqual(self.save(self.check())[0].get('upper_mode','严格上限'),'严格上限')
        self.j=self.read([['001',self.sku,1,3]])
        self.assertEqual(self.save(self.check())[0].get('upper_mode','严格上限'),'严格上限')
        self.j=self.read([['001',self.sku,1,4,None,None,None,'箱规兼容']])
        self.assertEqual(self.save(self.check())[0]['upper_mode'],'箱规兼容')
        self.j=self.read([['001',self.sku,1,5]],files.SIMPLE[:-1])
        self.assertEqual(self.save(self.check())[0]['upper_mode'],'箱规兼容')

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
