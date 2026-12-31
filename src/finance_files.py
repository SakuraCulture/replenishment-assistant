"""Financial files. Read every business sheet and keep independent, exact order IDs."""
from io_stages import timed
from datetime import date
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from zipfile import BadZipFile
import openpyxl

import purchase_io as base
from runtime_support import checkpoint
from lifecycle_io import field_key

ALIASES = {
    'internal': ('内部订单号','聚水潭内部订单号','内部单号','聚水潭内部单号'),
    'online': ('线上订单号','线上单号','聚水潭线上单号'),
    'number': ('补货单号','签发单号','仓单号'),
    'warehouse': ('供货仓','仓库','仓'), 'store': ('门店编码',),
    'shop': ('店铺名称','聚水潭店铺名称','聚水潭店铺','店铺'),
    'shop_id': ('店铺编号','店铺编码','店铺ID','店铺标识'),
    'revision': ('签发修订',), 'document': ('财务付款单号','付款单号'),
    'sku': ('商品编码','SKU','SKU编码'), 'name': ('商品名称','商品'),
    'quantity': ('付款单商品数量','数量','付款数量','实付数量','商品数量'),
    'amount': ('商品金额','实际金额','实付商品金额','实付金额','付款金额','商品金额（元）'),
    'currency': ('币种',), 'freight': ('运费','运费（元）','订单运费','实际运费'),
    'total': ('实付合计','应付合计','订单应付金额','实际应付金额','订单实付金额','整单应付'),
    'unit': ('数量单位',), 'count': ('明细行数','商品款数','订单款数'),
    'date': ('付款日期',), 'note': ('备注',),
}
KEYS = {field_key(alias).casefold():key for key,aliases in ALIASES.items() for alias in aliases}
IDENTITY = ('internal','online','number','warehouse','store','shop','shop_id','revision')
INSTRUCTIONS = ('说明','填写说明','导入说明','使用说明','填写示例')


def _columns(headers):
    result={}
    for index,h in enumerate(headers):
        key = KEYS.get(field_key(str(h or '')).casefold())
        if not key:
            continue
        if key in result:
            raise ValueError('有同义重复表头，请明确一列 · '+ALIASES[key][0])
        result[key] = index
    if not any(k in result for k in ('internal','online','number')):
        raise ValueError('请提供聚水潭内部订单号、线上订单号或补货单号')
    for key in ('sku','quantity','amount'):
        if key not in result:
            raise ValueError('缺少列 · '+ALIASES[key][0])
    return result


def _excel(path,raw):
    if path.suffix.lower()=='.xls':
        import xlrd
        book=xlrd.open_workbook(file_contents=raw,on_demand=True)
        def cells(sheet):
            for i in range(sheet.nrows):
                values=[]
                for cell in sheet.row(i):
                    if cell.ctype==xlrd.XL_CELL_ERROR:
                        raise ValueError(f'{sheet.name} 第 {i+1} 行含错误单元格')
                    values.append(cell.value)
                yield values
        try:
            for sheet in book.sheets():
                yield sheet.name,cells(sheet)
        finally:
            book.release_resources()
    else:
        book=openpyxl.load_workbook(BytesIO(raw),read_only=True,data_only=False,keep_links=False)
        try:
            for sheet in book:
                sheet.reset_dimensions()
                yield sheet.title,sheet.iter_rows(values_only=True)
        finally:
            book.close()


def _code(v):
    if v is None or not str(v).strip():
        return ''
    if isinstance(v, (int,float)) and abs(v)>=10**15:
        raise ValueError('长编码请以文本保存，防止精度丢失')
    if str(v).startswith('='):
        raise ValueError('订单标识为公式，请改用核实后的原值')
    return base.code(v)


def _numeric(v):
    if v is None or not str(v).strip():
        return None
    if isinstance(v,str) and v.startswith('='):
        raise ValueError('付款数量或金额为公式，请核对并粘贴为数值')
    return format(Decimal(base.number(v)),'f')


def _line(values, file, sheet, line, headers, cells):
    original = {k:'' for k in IDENTITY}
    error = None
    try:
        for k in IDENTITY:
            value=values.get(k)
            original[k] = (str(value or '').strip() if k in ('shop','warehouse','revision') else _code(value))
        if not any(original[k] for k in ('internal','online','number')):
            raise ValueError('无订单标识，不能推断为上一行的订单')
        if original['warehouse'] in ('山东','河北'):
            original['warehouse']+='仓'
        if original['warehouse'] and original['warehouse'] not in ('山东仓','河北仓'):
            raise ValueError('仓别不明确，请使用山东仓或河北仓')
        if original['revision']:
            original['revision']=str(int(original['revision'].lstrip('vV')))
        sku=_code(values.get('sku'))
        if not sku:
            raise ValueError('商品编码为空')
        unit=str(values.get('unit') or '').strip()
        if unit not in ('','库存单位','最小单位'):
            raise ValueError('数量单位需与原单一致，请核对折算')
        currency=str(values.get('currency') or 'CNY').strip().upper()
        if currency not in ('CNY','人民币','RMB','元','¥'):
            raise ValueError('币种不是人民币')
        quantity,amount,fee,total,count=(_numeric(values.get(k)) for k in ('quantity','amount','freight','total','count'))
        if any(a and Decimal(a)!=Decimal(a).quantize(Decimal('.01')) for a in (amount,fee,total)):
            raise ValueError('付款金额请核至分')
        if quantity is None:
            error='数量待核，数量单元格为空'
        elif Decimal(quantity)>0 and amount is None:
            error='金额待核，正数量缺少商品金额'
        elif not Decimal(quantity) and amount and Decimal(amount)!=0:
            error='零数量与非零付款金额冲突'
    except (ValueError,ArithmeticError) as exc:
        return dict(identity=original,error=str(exc),line=line,file=file,sheet=sheet,sku=str(values.get('sku') or ''))
    return dict(identity=original,sku=sku,name=str(values.get('name') or ''),quantity=quantity,amount=amount,
                freight=fee,total=total,count=count,document=_code(values.get('document')),
                note=str(values.get('note') or ''),date=str(values.get('date') or ''),
                line=line,sheet=sheet,file=file,headers=headers,cells=cells,error=error)


@timed
def read(paths,progress=lambda _:None,cancel=None,*,retained=None,database=None):
    """Unparseable files never turn into an authoritative partial invoice."""
    import fulfillment_io_policy as policy
    import fulfillment_row_cache as cache
    from io_stages import trace
    reuse = bool(database and policy.current(database).imports)
    seen=set()
    all_rows=[]
    files=[]
    for path in paths:
        checkpoint(cancel)
        info=path if retained is not None else None
        p=Path(info['name'] if info else path)
        raw=retained[info['sha']] if info else p.read_bytes()
        digest=base.digest(raw)
        if info and digest!=info['sha']:
            raise ValueError('已留存的付款原件校验失败，请重新读取')
        if digest in seen:
            continue
        seen.add(digest)
        file=info or {'sha':digest,'name':p.name,'path':str(p)}
        progress('读取并校验财务付款单 · '+p.name)
        start=len(all_rows)
        entry = None
        if reuse:
            entry = cache.address(database, 'finance', ['r130.1',openpyxl.__version__],
                                  ['xls' if p.suffix.lower()=='.xls' else 'xlsx',digest])
        saved = cache.read(entry)
        if saved:
            checkpoint(cancel)
            if not info and base.adapter.digest(p)!=digest:
                raise ValueError(p.name+' 读取期间文件有变化，请重新核对')
            for row in saved:
                row['file']=file
                all_rows.append(row)
            trace('复用财务原表行',source=digest[:12],rows=len(saved),bytes=len(raw))
            files.append(file)
            continue
        try:
            for title,iterator in _excel(p,raw):
                headers=next(iterator,None)
                if headers is None:
                    continue
                headers=[str(h or '').strip() for h in headers]
                if title in INSTRUCTIONS and not any(KEYS.get(field_key(h).casefold())=='sku' for h in headers):
                    continue
                if not any(headers) and not any(any(r) for r in iterator):
                    continue
                columns=_columns(headers)
                for i,cells in enumerate(iterator,2):
                    checkpoint(cancel)
                    if not any(v is not None and str(v).strip() for v in cells):
                        continue
                    values={key:cells[col] if col<len(cells) else None for key,col in columns.items()}
                    raw_cells=[v.isoformat() if isinstance(v,date) else v for v in cells]
                    row=_line(values,file,title,i,headers,raw_cells)
                    if not any(row['identity'][k] for k in ('internal','online','number')):
                        raise ValueError(f'{title} 第 {i} 行无法归单 · '+row['error'])
                    all_rows.append(row)
        except (ValueError,BadZipFile,KeyError,ArithmeticError,EOFError) as exc:
            raise ValueError(f'{p.name} 未完整读取，不保存任何付款或缺行数量。{exc}') from exc
        if start==len(all_rows):
            raise ValueError(p.name+' 没有财务明细，未将任何商品当作零')
        if not info and base.adapter.digest(p)!=digest:
            raise ValueError(p.name+' 读取期间文件有变化，请重新核对')
        trace('财务原件全量解析',source=digest[:12],rows=len(all_rows)-start,bytes=len(raw))
        if entry and len(all_rows)-start <= 75000:
            # Only the immutable row parse, never the current shop binding,
            # payment decision, order match or result of the prior review.
            cache.write(entry, all_rows[start:])
        files.append(file)
    if not files:
        raise ValueError('请选择财务付款单')
    return files, all_rows
