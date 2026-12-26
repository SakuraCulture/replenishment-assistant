"""Excel contracts for the guided operating-strategy job. Never load cached formula values."""
from contextlib import closing
from datetime import date, datetime, time
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from uuid import uuid4
from zipfile import BadZipFile
from xml.etree.ElementTree import ParseError

import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment
from openpyxl.utils import get_column_letter
from openpyxl.utils.exceptions import InvalidFileException

from export_files import publish_new
from product_strategies_io import COLUMNS, SHEET
from runtime_support import checkpoint
from xlsx_exports import stream_book, write_table

FIELDS = ('store','sku','minimum','maximum','start','end','reason')
TITLES = {v:k for k,v in COLUMNS}
MODE = '上限执行方式'
TITLES['upper_mode']=MODE
SIMPLE = (*[TITLES[k] for k in FIELDS],MODE)
TRANSFER = '可应用策略清单'
FIX = '原作业修正'
META = '交接核验'
T_KEYS = (*FIELDS,'upper_mode','store_name','product','unit','name','enabled','origin','origin_revision','barcode')
T_HEADER = (*SIMPLE,'门店名称','商品名称','库存单位','策略名称','状态','来源策略编号','来源版本','商品条码')
F_HEADER = ('原表行','问题字段','待处理原因','修正建议',*('原'+x for x in SIMPLE[:-1]),*('修正'+x for x in SIMPLE[:-1]))
TAMPER = '应用清单内容或核验信息已变化，请从来源电脑重新导出。要另行录入，请用简化模板重新核对。'
HELP = [
    (MODE,'可填箱规兼容或严格上限。新版表新增留空按箱规兼容，旧表新增按严格上限，修改留空保留原方式。'),
    ('填表位置','只读取「商品经营策略」页，第 2 行起填写。以下示例不参与导入。'),
    ('门店编码、商品编码','两列已设文本。请粘贴原始文本，保留前导零和 19 位编码。不要输入公式。'),
    ('新建并生效','示例　门店 0008　商品 0000123456789012345　最高持有量 1。经营原因可在导入窗口统一填。'),
    ('仅修改','数量空白保留原值，0 是实际数量。填写「清除」解除单侧限制。两侧都要解除时请批量停用。'),
    ('上限为 0','限制新增自动补货。数量按商品库存口径填写。'),
    ('日期','支持 Excel 日期、YYYY-MM-DD 或零点时间，失效当天仍有效。新增默认从业务日开始并长期有效。'),
    ('保留与改期','修改留空保留。新增或更新时，唯一有效常规策略可按原编号改期，确认前请核对前后日期。失效日期填「长期有效」可改为长期。'),
    ('经营原因','行内值优先。统一值只补新增空白，修改原值需在窗口明确勾选。'),
    ('停用或恢复','只需填两个编码。恢复只用于重新启用已停用的原策略。新策略默认启用。'),
    ('与其他电脑交接','请到全部策略记录导出可应用策略清单。对方收到后在导入窗口选择应用其他电脑的策略。'),
]


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',',':'),
                             default=str, allow_nan=False).encode()).hexdigest()


def publish(path, fill, cancel=None):
    target=Path(path).resolve()
    if target.suffix.lower()!='.xlsx' or target.exists():
        raise ValueError('请选用尚不存在的 .xlsx 文件名，保留原件。')
    tmp=target.with_name('.策略-'+uuid4().hex+'.xlsx')
    try:
        with stream_book() as book:
            fill(book)
            checkpoint(cancel)
            book.save(tmp)
        checkpoint(cancel)
        publish_new(tmp,target)
        return str(target)
    finally:
        tmp.unlink(missing_ok=True)


def template(path, progress=lambda _:None, cancel=None):
    def write(book):
        sheet=book.create_sheet(SHEET)
        sheet.freeze_panes='C2'
        sheet.sheet_view.showGridLines=True
        for i,width in enumerate((22,29,18,18,20,20,44,22),1):
            dim=sheet.column_dimensions[get_column_letter(i)]
            dim.width=width
            if i<=2:
                dim.number_format='@'
        sheet.row_dimensions[1].height=29
        heads=[]
        for i,name in enumerate(SIMPLE):
            cell=openpyxl.cell.WriteOnlyCell(sheet,name)
            cell.font=Font(name='微软雅黑',bold=True,color='FFFFFF',size=11)
            cell.fill=PatternFill('solid',fgColor='136960' if i<4 else '34566A')
            cell.alignment=Alignment(horizontal='center',vertical='center')
            heads.append(cell)
        sheet.append(heads)
        codes=[openpyxl.cell.WriteOnlyCell(sheet) for _ in range(2)]
        for cell in codes:
            cell.number_format='@'
        sheet.append(codes)
        write_table(book,'填写说明',('字段与示例','从第 2 行录入，示例请替换成自己的编码'),
                    HELP,style='single',widths={1:26,2:110})
    return publish(path,write,cancel)


def normalized(v):
    if isinstance(v,datetime):
        return v.date().isoformat() if v.tzinfo is None and v.time()==time.min else v.isoformat()
    if isinstance(v,date):
        return v.isoformat()
    if isinstance(v,float) and v.is_integer():
        return int(v)
    return None if v=='' else v


def special_book(path,sheet,headers,lines,meta,cancel,progress):
    def fill(book):
        # Editable cells in a repair sheet are excluded from its immutable header.
        write_table(book,sheet,headers,lines,style='single',cancel=cancel,progress=progress,
                    widths={i: (46 if '原因' in h or '建议' in h else 27) for i,h in enumerate(headers,1)},
                    formats={name:'@' for name in headers if '编码' in name or '编号' in name})
        write_table(book,META,('字段','核对依据'),list(meta.items()),style='single',widths={1:26,2:78})
        if sheet==FIX:
            write_table(book,'填写说明',('修正步骤','只对本次原作业有效'),[
                ('请保留所有行','不要删除或添加行，允许排序。只编辑标题以「修正」开头的七列。'),
                ('填写方法','修正列已带出当前内容。空白、0、清除遵循导入模板规则。原值、原表行及核验页请勿修改。'),
                ('回到原作业','点击「回填修正表」。原策略定位、解除旧引用和跳过请在工作台办理。')],style='single',widths={1:24,2:108})
    return publish(path,fill,cancel)


def transfer(path,rows,scope,progress=lambda _:None,cancel=None):
    scope=scope.strip()
    if not scope or len(scope)>100 or not rows:
        raise ValueError('请确认交接的企业范围和要导出的原策略。')
    payload=[tuple(normalized(r.get(k)) for k in T_KEYS) for r in rows]
    header=T_HEADER
    if any(r.get('temporary') for r in rows):
        header=(*T_HEADER,'策略类型')
        payload=[(*p,'临时调整' if r.get('temporary') else '常规') for r,p in zip(rows,payload)]
    meta={'格式':'经营策略交接/1','企业范围':scope,'导出批次':uuid4().hex,'规则数':len(payload)}
    meta['内容摘要']=digest([meta,payload])
    return special_book(path,TRANSFER,header,payload,meta,cancel,progress)


def _book(content):
    try:
        return openpyxl.load_workbook(BytesIO(content),read_only=True,keep_links=False,data_only=False)
    except (KeyError,BadZipFile,InvalidFileException,ParseError,OSError) as ex:
        raise ValueError('无法读取工作簿，请检查文件是否为完整的 .xlsx 文件。') from ex


def _strict(cells):
    if any(c.data_type in ('f','e','b') for c in cells):
        raise ValueError('专用表不能使用公式、错误值或布尔值。请保留原件并换回实际值。')
    return tuple(normalized(c.value) for c in cells)


def _metadata(book):
    if META not in book:
        raise ValueError('缺少交接核验页，请使用原始导出文件。')
    sheet=book[META]
    sheet.reset_dimensions()
    lines=[_strict(r) for r in sheet.rows]
    if not lines or lines[0]!=('字段','核对依据') or any(len(x)!=2 for x in lines):
        raise ValueError('交接核验页结构已变化，请重新导出。')
    meta=dict(lines[1:])
    if len(meta)!=len(lines)-1:
        raise ValueError('交接核验页字段重复，请重新导出。')
    return meta


def _transfer(book,sheet,lines,scope,cancel):
    meta=_metadata(book)
    signature=meta.pop('内容摘要',None)
    header=_strict(next(lines,()))
    old=header==T_HEADER[:7]+T_HEADER[8:]
    typed=header==(*T_HEADER,'策略类型')
    fields=T_KEYS[:7]+T_KEYS[8:] if old else (*T_KEYS,'role') if typed else T_KEYS
    if (meta.get('格式')!='经营策略交接/1' or set(meta)!={'格式','企业范围','导出批次','规则数'}
            or (not old and not typed and header!=T_HEADER)):
        raise ValueError(TAMPER)
    values=[]
    for cells in lines:
        checkpoint(cancel)
        row=_strict(cells)
        if len(row)>len(fields):
            raise ValueError(TAMPER)
        values.append(row+(None,)*(len(fields)-len(row)))
    if not values or digest([meta,values])!=signature or meta['规则数']!=len(values):
        raise ValueError(TAMPER)
    if not scope.strip() or scope.strip()!=meta['企业范围']:
        raise ValueError('请核实并填写本机所属的企业范围，须与来源企业一致。没有核准前不能应用。')
    result={}
    for i,row in enumerate(values,2):
        r=dict(zip(fields,row))
        if typed and r['role'] not in ('临时调整','常规'):
            raise ValueError(TAMPER)
        if (not all(isinstance(r[k],str) and r[k].strip() for k in
                    ('store','sku','store_name','product','origin','start')) or
                type(r['origin_revision']) is not int or r['origin_revision']<1 or r['enabled'] not in ('启用','停用')):
            raise ValueError(TAMPER)
        result[i]={k:v for k,v in r.items() if v is not None}
    meta['内容摘要']=signature
    return result, meta


def load(content, applying, scope, progress, cancel, *, provenance=None):
    with closing(_book(content)) as book:
        names=set(book.sheetnames)
        if '店品达成' in names or '范围与汇总' in names:
            raise ValueError('这是库存达成核查的只读结果，请下载简化模板或导出可应用策略清单。')
        if '失败记录' in names:
            raise ValueError('这是失败记录，只有原表行、编码和待处理原因，缺少可执行的数量或操作。请找回原维护表，或在此下载简化模板重新填写。')
        if '有效上下限' in names:
            raise ValueError('这是合并后的有效结果。请在「全部策略记录」导出原策略或可应用策略清单。')
        if FIX in names:
            raise ValueError('这是修正表，请从「未完成作业」进入原作业，在第 3 步点「回填修正表」。')
        if TRANSFER in names or META in names:
            if not applying:
                raise ValueError('已识别可应用策略清单。请先选择「应用其他电脑的策略」。')
            if TRANSFER not in names or names!={TRANSFER,META}:
                raise ValueError(TAMPER)
            sheet=book[TRANSFER]
            sheet.reset_dimensions()
            rows,meta=_transfer(book,sheet,iter(sheet.rows),scope,cancel)
            return '交接清单',rows,meta
        if applying:
            raise ValueError('此方式需要来源电脑从「全部策略记录」导出的可应用策略清单。')
        if SHEET not in names:
            raise ValueError('找不到「商品经营策略」数据页。请选择原维护表或下载简化模板。')
        sheet=book[SHEET]
        sheet.reset_dimensions()
        records=iter(sheet.rows)
        header=next(records,())
        headings=[str(c.value or '').strip() for c in header]
        mapping={**dict(COLUMNS),MODE:'upper_mode','截止日期':'end','状态':'_source_state'}
        keys=[mapping.get(h) for h in headings]
        used=[k for k in keys if k]
        if (any(c.data_type in ('f','e') for c in header) or
                len(used)!=len(set(used)) or len(set(filter(None,headings)))!=len(list(filter(None,headings)))):
            raise ValueError('数据页表头重复或含公式。请使用第 1 行的原始列名，保留每列一次。')
        if set(headings)&{'原表行','待处理原因','有效最低持有量','有效最高持有量','来源策略编号'}:
            raise ValueError('检测到失败报告、结果或交接字段，请使用原维护表或对应专用入口。')
        missing=[TITLES[k] for k in FIELDS[:2] if k not in used]
        if missing:
            raise ValueError('缺少必填列「'+'、'.join(missing)+'」，请下载简化模板。')
        unknown=[h for h in headings if h and h not in mapping and h not in ('状态','维护人','创建时间','更新时间')]
        if unknown:
            raise ValueError('无法识别表头「'+'、'.join(unknown[:4])+'」。请先和下载模板核对列名。')
        kind='原记录导出' if '状态' in headings else '旧维护表' if set(used)-set(FIELDS)-{'upper_mode'} else '简化表'
        result={}
        legacy={}
        for i,cells in enumerate(records,2):
            if i%256==0:
                progress(f'读取{kind} · 第 {i:,} 行')
                checkpoint(cancel)
            if not any(c.value not in (None,'') for c in cells):
                continue
            row={'_mode_column':True} if MODE in headings else {}
            errors={}
            for col,c in enumerate(cells):
                if c.value in (None,''):
                    continue
                if col>=len(keys) or not headings[col]:
                    raise ValueError(f'第 {i} 行 {get_column_letter(col+1)} 列有内容却没有表头，请核对文件。')
                key=keys[col]
                if not key:
                    continue
                v=normalized(c.value)
                if provenance is not None and isinstance(c.value,datetime) and v!=c.value.isoformat():
                    # The immutable source and r126 correction ledger used full timestamps.
                    legacy.setdefault(i,{})[key]=c.value.isoformat()
                # Keep r125 content fingerprints for ordinary active exports.
                if key=='_source_state' and v in ('生效中','待生效','即将到期'):
                    continue
                row[key]=v
                if c.data_type in ('f','e','b'):
                    errors[key]=f'{get_column_letter(col+1)} 列含公式或错误值，请改为实际值'
                elif key in ('store','sku') and (not isinstance(v,str) and
                        (type(v)!=int or abs(v)>=10**15 or '00' in c.number_format.split('.')[0])):
                    errors[key]=f'{get_column_letter(col+1)} 列数值编码可能丢失精度或前导零，请换回可信文本'
            if errors:
                row['_bad']=errors
            result[i]=row
        if not result:
            raise ValueError('数据页没有记录，请从第 2 行起填写。')
        if legacy:
            provenance['original_key']=digest([(n,{**row,**legacy.get(n,{})}) for n,row in result.items()])
        return kind,result,{}



def repair_data(job,review):
    lines=[]
    for n in sorted(review['issues']):
        rec=review['ledger'][n]
        orig=job.rows[n]
        now=job.row(n)
        def fields(raw):
            return [None if raw.get(k) is None else str(raw[k]) for k in FIELDS]
        lines.append((n,rec['field'],rec['why'],rec['advice'],*fields(orig),*fields(now)))
    if not lines:
        raise ValueError('当前没有未处理的问题行。')
    meta={'格式':'经营策略修正/1','作业':job.uid,'修订':job.rev,'原表摘要':job.source['file']['sha'],
          '核对日':job.day,'依据':review['guard'],'原值摘要':digest([r[:11] for r in lines])}
    return lines,meta


def export_repair(path,job,review,progress,cancel):
    lines,meta=repair_data(job,review)
    return special_book(path,FIX,F_HEADER,lines,meta,cancel,progress)


def read_repair(path,job,review,progress,cancel):
    progress('核对原作业、问题行及修正内容')
    lines,expected=repair_data(job,review)
    by_line={r[0]:r for r in lines}
    changes={}
    seen=set()
    with closing(_book(Path(path).read_bytes())) as book:
        if FIX not in book or _metadata(book)!=expected:
            raise ValueError('修正表与原作业、修订、业务日或核对依据不符。请重新导出，原草稿已保留。')
        sheet=book[FIX]
        sheet.reset_dimensions()
        rows=iter(sheet.rows)
        if _strict(next(rows,()))!=F_HEADER:
            raise ValueError('修正表列已改变，请恢复原始列。')
        for i,cells in enumerate(rows,2):
            checkpoint(cancel)
            row=_strict(cells)
            if not any(c is not None for c in row):
                continue
            row=row+(None,)*(len(F_HEADER)-len(row))
            n=row[0]
            if type(n)!=int or n not in by_line or len(row)!=len(F_HEADER) or row[:11]!=by_line[n][:11]:
                raise ValueError(f'修正表第 {i} 行原始内容或行号不符，请重新导出。')
            if n in seen:
                raise ValueError(f'修正表重复引用原表第 {n} 行。')
            seen.add(n)
            diff={}
            for k,v,old in zip(FIELDS,row[11:],by_line[n][11:]):
                if k in ('store','sku') and v is not None and not isinstance(v,str):
                    raise ValueError(f'修正表第 {i} 行编码须为原始文本。')
                if v!=old:
                    diff[k]=v
            if diff:
                changes[n]=diff
    if seen!=by_line.keys():
        raise ValueError(f'修正表缺少 {len(by_line.keys()-seen)} 行，请保留全部问题行。')
    if not changes:
        raise ValueError('修正列没有新内容。请在「修正」列填写实际值。')
    return changes
