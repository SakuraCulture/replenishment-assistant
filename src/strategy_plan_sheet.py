"""Round-trip guarded local adjustments. Never infer membership from a label."""
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from zipfile import BadZipFile
from uuid import uuid4

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from runtime_support import checkpoint
from xlsx_exports import stream_book, write_table
import strategy_plan as plan
import product_strategies as rules

HEADER=('门店编码','商品编码','常态编号','常态版本','依据校验','独立下限','下限单位','独立上限','上限单位','经营原因',
        '策略名称','门店','商品','当前独立下限','当前独立上限')


def export(path,headers,rows,progress,cancel):
    path=Path(path)
    tmp=path.with_name('.'+uuid4().hex+'.xlsx')
    try:
        with stream_book() as book:
            write_table(book,'店品清单',headers,rows,progress=progress,cancel=cancel)
            checkpoint(cancel)
            book.save(tmp)
        checkpoint(cancel)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def template(pairs,active,ledger,stores):
    for s,k in pairs:
        p=active.get((s,k)) or {}
        group=p.get('managed')
        if not group:continue
        own=group['own']
        yield (s,k,group['gid'],group['version'],plan.stamp(rules.pair_version(ledger[s,k])),
            None,'件',None,'件',None,group['label'],stores.get(s,{}).get('name',s),p['product'],
            *(plan.display(own[side]) if side in own else '跟随' for side in plan.SIDES))


def read(path,progress,cancel):
    path=Path(path)
    data=path.read_bytes()
    source=dict(name=path.name,sha=sha256(data).hexdigest())
    changes={}
    try:
        wb=load_workbook(BytesIO(data),read_only=True,data_only=False)
    except (BadZipFile,InvalidFileException,KeyError) as exc:
        raise ValueError('请使用本机导出的独立调整清单') from exc
    try:
        rows=wb.worksheets[0].iter_rows()
        if tuple(c.value for c in next(rows,()))!=HEADER:raise ValueError('请使用独立调整清单，保留原表头')
        for i,cells in enumerate(rows,2):
            if not i%250:checkpoint(cancel)
            if not any(c.value is not None for c in cells):continue
            if any(c.data_type in ('f','e') for c in cells):raise ValueError(f'第{i}行有公式或错误值')
            s,k,gid,version,expected,low,lu,high,hu,why,*_=tuple(c.value for c in cells)
            if not (isinstance(s,str) and isinstance(k,str) and s and k):raise ValueError(f'第{i}行请保留文本编码')
            if (s,k) in changes:raise ValueError(f'店品重复，原表行 {i}')
            item=changes[s,k]=dict(expected=expected or '',owner=[gid,version],line=i,terms={},reset=[],
                                     row_reason=str(why or '').strip())
            for t,value,u in ((plan.LOW,low,lu),(plan.HIGH,high,hu)):
                if value in (None,''):continue
                if value=='恢复跟随':item['reset'].append(t)
                elif value=='清除':item['terms'][t]=None
                else:
                    try:item['terms'][t]=plan.quantity(value,u or plan.FIXED)
                    except ValueError as exc:item['error']=f'原表行 {i} · {exc}'
            if not (item['terms'] or item['reset'] or item.get('error')):item['skip']=True
    finally:
        wb.close()
    if not changes:raise ValueError('没有店品行')
    return changes,source,data
