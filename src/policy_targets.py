"""Policy-order import templates and selection data."""
from collections import Counter, defaultdict
import csv
from contextlib import closing
import json
from pathlib import Path

from app_defaults import WAREHOUSES
from aoxiang_directory import Directory, load_for_settings
from jst_allocation import number, status_issue, text
import warehouse_catalog
import work_repository as work

PRODUCT_COLUMNS = ('商品编码', '商品名称')
BINDINGS = {'聚水潭企业编码':'account','聚水潭店铺编码':'shop','翱象商家编码':'merchant','供应商编码':'supplier'}
DETAIL_COLUMNS = ('门店编码', '商品编码')


def detail_columns(mode, daily):
    return (*DETAIL_COLUMNS, *(() if daily else ('库存单位',)), quantity_label(mode))


ALIASES = {
    '商品编码': 'sku', '商品名称': 'name', '门店编码': 'store',
    '库存单位': 'unit', '供货仓': 'warehouse',
    '新增数量': 'target', '目标持有量': 'target', '目标数量': 'target',
    '门店确认上限': 'target', '每款持有门槛': 'target', **BINDINGS,
}


def quantity_label(mode):
    return {'固定新增': '新增数量', '持有下限': '目标持有量',
            '任选款': '每款持有门槛', '门店确认量': '门店确认上限'}[mode]


def _cell_text(value, name):
    if not isinstance(value, str) or not value.strip() or value.startswith('='):
        raise ValueError(f'{name}须填写文本编码')
    return value.strip()


def _read(path):
    if Path(path).suffix.lower() == '.csv':
        with open(path, encoding='utf-8-sig', newline='') as source:
            rows = csv.reader(source)
            yield from enumerate(rows, 1)
        return
    from openpyxl import load_workbook
    workbook = load_workbook(path, read_only=True, data_only=False, keep_links=False)
    try:
        if len(workbook.worksheets) != 1:
            raise ValueError('请选择仅含一个数据工作表的模板')
        sheet = workbook.worksheets[0]
        sheet.reset_dimensions()
        yield from enumerate(sheet.iter_rows(values_only=True), 1)
    finally:
        workbook.close()


def read_import(path, *, detail, mode, daily=True):
    rows = _read(path)
    try:
        first = next(rows, None)
        if not first:
            raise ValueError('文件没有表头')
        raw_headers = [str(h or '').strip() for h in first[1]]
        names = [ALIASES.get(h, h) for h in raw_headers]
        if any(count > 1 for name, count in Counter(names).items() if name):
            raise ValueError('表头含重复字段')
        required = {'store', 'sku', 'target'} if detail else {'sku'}
        if detail and not daily:required.add('unit')
        if not required.issubset(names):
            display = detail_columns(mode, daily) if detail else PRODUCT_COLUMNS[:1]
            raise ValueError('此入口需要字段：' + '、'.join(display))
        if not detail and {'store', 'target', 'warehouse', *BINDINGS.values()}.intersection(names):
            raise ValueError('含门店、供货仓或数量的表请从「导入门店执行明细」进入')
        if detail:
            source = raw_headers[names.index('target')]
            if source not in ('target', '目标数量', quantity_label(mode)):
                raise ValueError(f'本政策的数量列应为「{quantity_label(mode)}」')
        result = []
        for row_number, cells in rows:
            if all(v is None or v == '' for v in cells):
                continue
            raw = dict(zip(names, cells))
            item = {'source_row': row_number}
            try:
                if any(v not in ('', None) for v in cells[len(names):]):
                    raise ValueError('数据超出表头列')
                item['sku'] = _cell_text(raw.get('sku'), '商品编码')
                if detail:
                    item['store'] = _cell_text(raw.get('store'), '门店编码')
                    if not daily:item['unit'] = _cell_text(raw.get('unit'), '库存单位')
                    item['target'] = text(number(raw.get('target'), quantity_label(mode)))
                    if raw.get('warehouse'):
                        item['warehouse'] = _cell_text(raw['warehouse'], '供货仓')
                    for label,key in BINDINGS.items():
                        if raw.get(key) not in ('',None):
                            item[key]=_cell_text(raw[key],label)
                else:
                    item['name'] = str(raw.get('name') or '')
            except ValueError as exc:
                item['error'] = str(exc)
            result.append(item)
        if not result:
            raise ValueError('文件没有商品或执行明细')
        return result
    finally:
        rows.close()


def template(path, *, detail, mode, daily=True):
    fields = (*detail_columns(mode, daily), '供货仓') if detail else PRODUCT_COLUMNS
    if detail and not daily:
        fields += tuple(BINDINGS)
    if Path(path).suffix.lower() == '.csv':
        with open(path, 'w', encoding='utf-8-sig', newline='') as target:
            csv.writer(target).writerow(fields)
        return
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.worksheet.datavalidation import DataValidation
    book = Workbook()
    sheet = book.active
    sheet.title = '门店执行明细' if detail else '纯商品'
    sheet.append(fields)
    sheet.row_dimensions[1].height = 25
    for col in sheet.columns:
        cell = col[0]
        optional = cell.value in ('供货仓', '商品名称', *BINDINGS)
        cell.font = Font(name='微软雅黑', size=10, bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='50687A' if optional else '11665F')
        cell.alignment = Alignment(horizontal='center', vertical='center')
        sheet.column_dimensions[cell.column_letter].width = 26 if cell.column <= 2 else 18
        if cell.value in ('门店编码', '商品编码', *BINDINGS):
            sheet.column_dimensions[cell.column_letter].number_format = '@'
    if detail:
        quantity = DataValidation(type='decimal', operator='greaterThanOrEqual', formula1='0',
                                  showErrorMessage=True, showInputMessage=True)
        quantity.promptTitle = mode+' · '+quantity_label(mode)
        quantity.prompt = {
            '固定新增':'填写政策期新增数量。日常默认可抵扣，额外补请在软件中勾选。' if daily else '填写本政策的新增数量。',
            '持有下限':'填写希望持有的总量。系统计算缺口，无需手动减去现货和在途。',
            '任选款':'填写本款的持有门槛。每店任选款数在软件中设置。',
            '门店确认量':'填写可确认的上限。发布后还需门店确认。',
        }[mode]
        if daily:quantity.prompt = '按 SKU 最小单位填写。'+quantity.prompt
        quantity.error = '请填写非负数量。'
        sheet.add_data_validation(quantity)
        code = sheet.cell(1, fields.index(quantity_label(mode))+1).column_letter
        quantity.add(f'{code}2:{code}1048576')
        wh = DataValidation(type='list', formula1='"'+','.join(WAREHOUSES)+'"', allow_blank=True,
                            showErrorMessage=True, showInputMessage=True)
        wh.promptTitle = '供货仓可留空'
        wh.prompt = '留空跟随日常实际供货仓。指定仓请从下拉列表选择。' if daily else '可留空或选择指定仓。'
        wh.error = '请选择山东仓或河北仓，或留空。'
        sheet.add_data_validation(wh)
        code = sheet.cell(1, fields.index('供货仓')+1).column_letter
        wh.add(f'{code}2:{code}1048576')
    sheet.freeze_panes = 'A2'
    try:
        book.save(path)
    finally:
        book.close()


def import_review(rows, *, detail, stores, products):
    groups = defaultdict(list)
    for row in rows:
        if 'error' not in row:
            key = (row['store'], row['sku']) if detail else row['sku']
            groups[key].append(row)
    for key, group in groups.items():
        if detail and key[0] not in stores:
            for row in group:
                row['error'] = '门店编码未在本机门店资料中找到'
        elif group[0]['sku'] not in products:
            for row in group:
                row['error'] = '两仓商品档案未找到该编码'
        elif detail:
            choices = {tuple(i.get(k) for k in ('unit','target','warehouse',*BINDINGS.values())) for i in group}
            if len(choices) > 1:
                for row in group:
                    row['conflict'] = '同店同款的目标或供货资料有冲突，请选定原表行'
            else:
                for row in group[1:]:
                    row['duplicate'] = True
        else:
            for row in group[1:]:
                row['duplicate'] = True
    return rows


class Catalog:
    def __init__(self, path):
        folder = Path(path).parent
        repository = warehouse_catalog.Repository(folder)
        self.routes = repository.routes()
        self.warehouses = repository.catalogs()
        self.stores = {}
        self.shop_bindings={}
        if Path(path).is_file():
            self.stores = work.Repository.open_existing(path).stores()
            self.shop_bindings=verified_shop_bindings(path)
        config=folder/'aoxiang/component-state/config/portable.config.json'
        self.merchant=''
        if config.is_file():
            saved=json.loads(config.read_text(encoding='utf-8'))
            if saved.get('enabled'):
                self.merchant=str(saved.get('tenantBinding',{}).get('merchantCode') or '')
        directory = load_for_settings(folder) or {}
        for info in directory.get('items', []):
            code = info['code']
            self.stores[code] = {**info, **self.stores.get(code, {})}
        self.suppliers = Directory(folder / 'aoxiang').suppliers()
        self.products = defaultdict(dict)
        for warehouse, catalog in self.warehouses.items():
            for sku, data in catalog['items'].items():
                self.products[sku][warehouse] = data

    def route(self, store):
        return self.routes.get(store) or self.stores.get(store, {}).get('ui') or {}

    def supply(self, store, sku, requested=None):
        by_warehouse = self.products.get(sku, {})
        route = self.route(store)
        candidates = [route.get(k) for k in ('primary', 'secondary') if route.get(k)]
        if requested:
            if requested not in WAREHOUSES or candidates and requested not in candidates:
                raise ValueError('指定仓与门店供货关系不符')
            candidates = [requested]
        if not candidates:
            raise ValueError('缺少门店供货仓，请补资料或指定本行供货仓')
        entries = [(w, by_warehouse[w]) for w in candidates if w in by_warehouse]
        if not entries:
            raise ValueError('门店供货仓缺少该商品档案')
        usable = [(w, item) for w, item in entries if not status_issue(item)]
        return (usable or entries)[0]

    def target(self, row, scopes, *, daily=False):
        route, item = self.supply(row['store'], row['sku'], row.get('warehouse'))
        if daily:
            return {**row,'warehouse':route,'unit':'','auto_warehouse':not row.get('warehouse')}
        unit = item.get('商品单位')
        if row.get('unit') and unit and row['unit'] != unit:
            raise ValueError('库存单位与供货仓档案不一致')
        binding=self.shop_bindings.get((row['store'],route),{})
        fields={**scopes.get(route,{}),**binding,**row,'warehouse':route,'unit':row.get('unit') or unit}
        for key, label in (('unit', '库存单位'), ('account', '聚水潭企业编码'), ('shop', '聚水潭店铺编码'),
                           ('merchant', '翱象商家编码'), ('supplier', '供应商编码')):
            if not fields.get(key):
                raise ValueError('缺少'+label)
        return fields


def verified_shop_bindings(path):
    from jst_auto_order_store import exists
    from payment_shop_names import key as mapping_key
    with closing(work.read_connection(path)) as db:
        if not exists(db) or not exists(db,'lifecycle_mappings'):
            return {}
        names={key:work.loads(raw) for key,raw in db.execute(
            "SELECT name,payload FROM lifecycle_mappings WHERE stage='payment'")}
        result={}
        sql="""SELECT warehouse,json_extract(payload,'$.head.store'),json_extract(payload,'$.shop.version'),
                      json_extract(proof,'$.binding') FROM jst_auto_orders
               WHERE internal IS NOT NULL AND json_valid(proof)
                 AND stage IN ('IMPORTED','AUDITED') ORDER BY updated DESC"""
        for warehouse,store,version,raw in db.execute(sql):
            if not store or not raw or (store,warehouse) in result:
                continue
            name=names.get(mapping_key(store,warehouse),{})
            value=work.loads(raw)
            if (name.get('version')==version and name.get('name')==value.get('shop')
                    and value.get('warehouse')==warehouse and value.get('coid') and value.get('shop_id')):
                result[store,warehouse]={'account':str(value['coid']),'shop':str(value['shop_id'])}
        return result
