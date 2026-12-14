"""Prepare a fresh, isolated UI test site. Do not submit, confirm, or sign here."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys

import openpyxl


def digest(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def fixture(root, count, *, zeros=False):
    import warehouse_catalog as wc
    from jst_one_click_fixture import SKUS, WAREHOUSES

    root.mkdir(parents=True, exist_ok=False)
    catalog = root / 'catalogs'
    catalog.mkdir()
    sales = root / 'sales'
    sales.mkdir()
    for wh in WAREHOUSES:
        book = openpyxl.Workbook()
        book.active.append([*wc.REQUIRED, '商品标签', '商品名称'])
        book.active.append([SKUS[wh], '测试', 2, 1, '启用', 20000, '', '合成商品'+wh])
        if zeros:
            book.active.append(['88'+SKUS[wh], '测试', 2, 1, '启用', 20000, '', '原单零量'+wh])
        book.save(catalog / (wh+'.xlsx'))
        book.close()
    plan = {}
    for n in range(count):
        code = f'QA87{n+1:03d}'
        store = f'隔离样本{n+1:02d}店'
        book = openpyxl.Workbook()
        sheet = book.active
        sheet.title = '补货建议'
        sheet.append(['仓库/门店名称','仓库/门店编码','商品编码','商品名称','单位类型','日销','周销',
                      '月销','可用库存','在途库存','缺货天数（天）','补货状态'])
        warehouses = WAREHOUSES if n % 2 == 0 else WAREHOUSES[:1]
        for wh in warehouses:
            sheet.append([store,code,SKUS[wh],'合成商品'+wh,'件',5,35,150,2,0,0,'正常'])
            if zeros:
                sheet.append([store,code,'88'+SKUS[wh],'原单零量'+wh,'件',5,35,150,2,0,0,'正常'])
            requested = 40 if count == 1 else 12 + n%11 + (3 if wh=='山东仓' else 0)
            supply = (17 if wh=='河北仓' else 12) if count == 1 else requested
            plan[code+'|'+wh] = dict(store=code, name=store, warehouse=wh, sku=SKUS[wh],
                                    requested=requested, allocated=supply, amount=str(supply*2))
        book.save(sales / (code+'.xlsx'))
        book.close()
    shutil.copyfile(Path(__file__).resolve().parents[1]/'components/aoxiang/test/fixtures/purchase-import-template.xlsx',
                    root/'purchase-template.xlsx')
    value = dict(stores=count, orders=plan,
                 hashes={p.relative_to(root).as_posix():digest(p) for p in sorted(root.rglob('*.xlsx'))})
    (root/'frozen.json').write_text(json.dumps(value,ensure_ascii=False,indent=2),encoding='utf8')


def seed(root, source, mode, scenario):
    from aoxiang_directory import Directory, atomic_json
    import jst_auto_order as automatic
    import payment_shop_names
    import replenishment_plans
    import store_parameter_import as spi
    import warehouse_catalog as wc
    import work_repository as wr

    info = json.loads((source/'frozen.json').read_text(encoding='utf8'))
    for file, sha in info['hashes'].items():
        if (source/file).resolve().is_relative_to(source) is False or digest(source/file) != sha:
            raise ValueError('冻结样本不一致')
    shutil.copytree(source, root/'sample')
    work = wr.Repository(root/'settings')
    catalogs = wc.Repository(root/'settings')
    names = {x['store']:x['name'] for x in info['orders'].values()}
    for file in (root/'sample/catalogs').glob('*.xlsx'):
        catalogs.save(wc.import_catalog(file,file.stem))
    presets = {}
    for code in names:
        record = spi.base()
        record['ui'].update(mode=1,primary='河北仓',secondary='山东仓')
        presets[code] = record
    work.save_stores(presets)
    for code in names:
        catalogs.save_route(code, {'primary':'河北仓','secondary':'山东仓'})
    patches = []
    for row in info['orders'].values():
        code, wh = row['store'], row['warehouse']
        if scenario != 'warehouse-tasks' or code != 'QA87001':
            patches.append(dict(store=code,warehouse=wh,value=code+wh+'隔离店铺'))
        if scenario in ('allocation-refresh', 'allocation-version'):
            continue
        automatic.save_profile(work.path, code, wh, dict(buyer='00012345',recipient='合成收货人',
             phone='01234567890',province='山东省',city='济南市',district='历下区',address='合成测试路1号'), None)
    payment_shop_names.save(work.path, payment_shop_names.prepare({'names':names,'records':{}}, patches))
    Directory(root/'settings/aoxiang').save_suppliers({'河北仓':'SYNHB','山东仓':'SYNSD'})
    schedule = None
    if mode == 'scheduled' or scenario == 'handoff':
        plan = replenishment_plans.Repository(work.path).save({'name':'隔离早班',
            'stores':[dict(code=c,name=n) for c,n in names.items()],
            'config':spi.base()['preset']['config'],'parameter_fields':[]})
        schedule = dict(stores=plan['stores'],plan_id=plan['id'],kind='weekly',weekdays=list(range(7)),
                        time='05:30',name='隔离早班',workers=2,catalog_source='refresh',
                        enabled=False,reuse_verified_bindings=True)
    atomic_json(root/'controlled-ax.json',dict(records={},receipts={},uploads=[],acknowledged=[],ack_attempts=[]))
    atomic_json(root/'synthetic.json',dict(synthetic=True,live_platform=False,case='daily-continuity'))
    atomic_json(root/'qa-daily-87.json',dict(case='daily-continuity',synthetic=True,live_platform=False,
                frozen_sha256=digest(source/'frozen.json'),mode=mode,scenario=scenario,schedule=schedule))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('root',type=Path)
    parser.add_argument('frozen',type=Path)
    parser.add_argument('count',type=int,choices=(1,2,10,40))
    parser.add_argument('mode', choices=('manual','scheduled'))
    parser.add_argument('scenario', choices=('clean','partial','restart','preview-fault','preview-ack',
                                            'parallel','unknown','no-id','receipt-wait','selection','busy',
                                            'handoff','merge-wait','zero-rows','payment-entry','no-demand','mixed-payment','large-return',
                                            'allocation-refresh','warehouse-tasks','allocation-version'))
    args = parser.parse_args()
    root = args.root.resolve()
    root.mkdir(parents=True,exist_ok=False)
    for var,folder in [('REPLENISHMENT_DATA_DIR','settings'),('LOCALAPPDATA','local'),('APPDATA','roaming'),
                       ('TEMP','temp'),('TMP','temp')]:
        (root/folder).mkdir(exist_ok=True)
        os.environ[var]=str(root/folder)
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
    source = args.frozen.resolve()
    if args.scenario == 'large-return':
        source = source.with_name(source.name+'-returns')
        if not (source/'frozen.json').is_file():
            raise ValueError('缺少脱敏回传样本')
    zeros = args.scenario == 'zero-rows'
    if zeros:
        source = source.with_name(source.name+'-zeros')
    if not source.exists():
        fixture(source, args.count, zeros=zeros)
    if json.loads((source/'frozen.json').read_text('utf8'))['stores'] != args.count:
        raise ValueError('门店数与样本不一致')
    seed(root, source, args.mode, args.scenario)


if __name__ == '__main__':
    main()
