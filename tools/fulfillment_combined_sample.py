"""Freeze a two-store shared-stock example; only writes the isolated QA site."""
from datetime import timedelta
from pathlib import Path
import json
import openpyxl


def combined(path):
    from daily_continuity_sample import fixture, digest
    fixture(path,2)
    for p in (path/'catalogs').glob('*.xlsx'):
        book=openpyxl.load_workbook(p)
        book.active.cell(2,4).value=4
        book.save(p)
        book.close()
    data=json.loads((path/'frozen.json').read_text('utf8'))
    data['hashes']={file:digest(path/file) for file in data['hashes']}
    data['policy']=dict(store='QA87001',sku='0001',target='109',warehouse='河北仓',goal_type='新增数量',quantity_basis='sku_min')
    data['scene']=dict(store='QA87001',sku='0001',pct=0,minimum=90,basis='neutral')
    data['stock']={'河北仓':164,'山东仓':200}
    (path/'frozen.json').write_text(json.dumps(data,ensure_ascii=False,indent=2),'utf8')


def activate(root):
    from special_plans import publish, set_enabled, LINE_PLAN, now, instant
    import holiday_scenes
    import work_repository as wr
    path=wr.Repository(root/'settings').path
    data=json.loads((root/'sample/frozen.json').read_text('utf8'))
    at=instant(now())
    day=at.date().isoformat()
    assert root.name and root.resolve().parent.name=='qa-data' and data['stores']==2
    set_enabled(path,'policy',True)
    publish(path,dict(kind='policy',mode=LINE_PLAN,execution='daily',title='同仓日常优先',
        stores=['QA87001'],lines=[data['policy']],start=(at-timedelta(days=2)).isoformat(),
        end=(at+timedelta(days=2)).isoformat()),'隔离核对')
    holiday_scenes.save(path,dict(title='店一最低持有90',lines=[data['scene']],prep=day,start=day,end=day))
