"""Merchant template: central-warehouse rows; audit detail stays in the archive."""
from io_stages import timed
import hashlib,json,os,re,tempfile
from pathlib import Path
from secrets import token_hex
from unicodedata import east_asian_width
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, Color, PatternFill, Protection
from openpyxl.formatting.rule import FormulaRule
from openpyxl.comments import Comment
from openpyxl.packaging.custom import StringProperty
import export_settings
import result_semantics as sem
import new_products
import new_product_focus as focus
import export_progress as ep
from io_stages import stage, trace
from contextlib import closing
from openpyxl.cell import WriteOnlyCell
from adaptive_resources import Budget

HEADERS=['仓库/门店名称','仓库/门店编码','供应商编码','商品名称','商品编码','商品条码','基础单位','日销','周销','月销','可用库存','在途库存','在途库存天数','缺货天数（天）','箱规','中心仓价格','补货数量','黑名单状态','所属仓','商品等级']
AUDIT_HEADERS=['补货单号','决策理由']
MERCHANT_AUDIT_HEADERS=['决策理由']
BUSINESS_HEADERS=HEADERS+MERCHANT_AUDIT_HEADERS
MARK_HEADER='标记'
SHEETS=list(sem.SIGNED_GROUPS)
TEMPLATE_SHA256='1cc7a8e9f99fec764d17286c6b0a028a7ea79416add7178a64e91512f311f7c6'
FORMAT_VERSION='merchant-signing-5'
STORE_INPUT_VERSIONS=('merchant-signing-3','merchant-signing-4',FORMAT_VERSION)
STRUCTURE_PROTECTED_VERSIONS=('merchant-signing-2','merchant-signing-3','merchant-signing-4')
PROTECTION_NOTE = {
    export_settings.READ_ONLY: 'A–U 列供查看',
    export_settings.QUANTITY_ONLY: '门店可修改商品行 Q 列',
    export_settings.UNPROTECTED: '整页可编辑',
}


def signed_business_width(title, headers, properties):
    if title in (*SHEETS,'政策单') and (properties.get('签发输出格式') in STORE_INPUT_VERSIONS
                            or headers[:len(BUSINESS_HEADERS)+1] == BUSINESS_HEADERS+[MARK_HEADER]):
        return len(BUSINESS_HEADERS)
    return None


def prepare_issued_sheet(ws, row_count, unlocked):
    ws.protection.autoFilter = False
    ws.protection.sort = False
    ws.protection.formatCells = False
    ws.protection.formatColumns = False
    ws.protection.selectLockedCells = False
    ws.freeze_panes = 'A2'
    ws.sheet_format.defaultRowHeight = 16
    # Filter arrows need space beside the existing field names.
    widths = {'A':18, 'B':18, 'C':13, 'D':44, 'E':19, 'F':19, 'K':12, 'L':12,
              'M':15, 'N':17, 'P':13, 'Q':12, 'S':11, 'T':13, 'V':11}
    for column, width in widths.items():
        ws.column_dimensions[column].width = width
    # A single column style record also covers the otherwise empty rows.
    ws.column_dimensions.group('W', 'XFD', outline_level=0)
    custom = ws.column_dimensions['W']
    custom.width = ws.sheet_format.defaultColWidth
    custom.protection = unlocked
    last = row_count + 1
    ws.auto_filter.ref = f'A1:U{last}'
    if row_count:
        ws.conditional_formatting.add(f'A2:U{last}', FormulaRule(
            formula=['$V2<>""'], fill=PatternFill(bgColor='FFFFF2CC')))


def product_name_height(name):
    if not isinstance(name, str) or len(name) <= 18 and '\n' not in name:
        return None
    # Leave room for word wrapping in the 44-character column at 11 pt.
    lines = sum(max(1, (sum(2 if east_asian_width(c) in 'WF' else 1
                            for c in line) + 35) // 36) for line in name.split('\n'))
    return min(409.5, 17 * lines + 4) if lines > 1 else None


def protection_property(protection):
    return json.dumps(protection, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def output_profile(order, protection, restricted_skus=()):
    return {'format_version': FORMAT_VERSION, 'template_sha256': TEMPLATE_SHA256,
            'excluded_consumables_digest': hashlib.sha256(json.dumps(sorted(restricted_skus)).encode()).hexdigest(),
            'issued_protection': protection.copy(),
            'monthly_new_sheet_editable': protection['本月新品'] != export_settings.READ_ONLY,
            'revision_state': '历史修订' if order['revision'] != order['current_revision'] else '当前修订'}


def filename(order,warehouse=None,*,store_name=None):
    if store_name is None:
        store_name = order['payload']['result']['store_name']
    name=re.sub(r'[<>:"/\\|?*\x00-\x1f]','_',store_name).rstrip(' .')[:100] or order['store']
    if warehouse:
        from warehouse_orders import child_number
        child_number('',warehouse)
    return order['day']+name+'（精简版'+('·'+warehouse if warehouse else '')+'）.xlsx'


groups=sem.signed_groups


def decision(d):
    """Short explanation of existing decisions only; never changes quantity."""
    daily = ordinary_decision(d)
    scene = sem.scene_decision(d)
    if not scene:
        return daily
    if daily not in ('动销补货','必卖补货','补货建议'):
        return daily + ' · ' + scene
    return scene


def visible_decision(d):
    # Retain the original compact category for old reports. Show only
    # evidence supporting the effective quantity in this revision.
    if d.get('_signing_block') or sem.exclusion_reason(d) or sem.issue_text(d):
        return d.get('_signing_block') or decision(d)
    correction=d.get('_signed_correction')
    edit=correction or d.get('_preissue') or {}
    reason=str(edit.get('reason') or '').strip()
    if (reason and edit.get('quantity')==sem.order_quantity(d)
            and (correction or edit.get('kind')=='manual' and edit.get('delta'))):
        return reason
    if d.get('_daily_policy'):
        from daily_policy import note
        return note(d)
    if new_products.long_previous(d) and not sem.orderable(d) and decision(d)=='新品未选':
        return '往期新品待选'
    return decision(d)


def ordinary_decision(d):
    excluded=sem.exclusion_reason(d)
    if '二类医疗资质' in excluded:return '资质不符'
    if '商品标签资料不完整' in excluded:return '资料待核'
    if '门店拒收' in excluded:return '门店拒收'
    if '日配' in excluded:return '日配不补'
    if '禁采' in excluded:return '禁采不补'
    if excluded:return '禁用不补' if '禁用' in excluded else '停采不补'
    if sem.issue_text(d):return '资料待核'
    if d.get('_daily_policy'):
        from daily_policy import contribution
        return '政策加量' if contribution(d) else '日常主导'
    adjustment=d.get('_preissue',{})
    if adjustment.get('delta'):
        if adjustment['kind']=='manual':return '人工不补' if adjustment['quantity']==0 else '人工增量' if adjustment['delta']>0 else '人工减量'
        return {'new':'新品补足','plan':'计划补足','promotion':'活动补足'}[adjustment['kind']]
    if adjustment.get('kind')=='manual' and adjustment.get('quantity')==0:return '人工不补'
    if d.get('_product_limit', {}).get('reason'):return '指定最高持有量'
    if d.get('_product_holding', {}).get('arranged_extra', 0)>0:return '指定最低持有量'
    if d.get('_budget_overrun'):return '预算补足'
    if d.get('_budget_gap',0)>0:return '预算限量' if sem.orderable(d) else '预算暂缓'
    if d.get('_mandatory_holding',{}).get('added_quantity',0)>0 and sem.orderable(d):return '必采最低持有'
    if new_products.is_new(d):
        if d.get('_new_requested',0)>0:return '必卖首铺' if d.get('_must_sell') else '新品首铺'
        return '新品未选'
    if d.get('_audit',{}).get('applied'):return '一箱恢复'
    if d.get('AW')=='极端缺货自动拉回':return '极端恢复已关闭' if d.get('_extreme_restore',{}).get('enabled') is False else '极端缺货恢复'
    from model import floor_reason
    reason=floor_reason(d)
    if reason:return ('必卖补货' if d.get('_must_sell') else '动销补货') if reason=='正常需求补货' else reason
    # Counterfactual quantity without the holding floor, from persisted model
    # intermediates. Do not re-run prediction or infer from AS == BQ alone.
    keys=('AR','BI','BP','BQ','BR','BU','AS')
    if all(sem.numeric(d.get(k)) for k in keys):
        ordinary=d['AR'] if d['BI']==1 else 0
        without_floor=max(0,min(ordinary,d['BU']))
        raised=d['AS']>without_floor and (d['BQ']>without_floor or d['BP']>ordinary)
        if raised:
            if d.get('J')==0 and sem.numeric(d.get('N')) and d['N']>0:return '零销恢复'
            return '最低持有' if d['BQ']>without_floor else '断货保底'
    elif sem.numeric(d.get('BQ')) and d['BQ']>0:return '补货建议'
    return '必卖补货' if d.get('_must_sell') else '动销补货'


class _ExportPressure(Exception):
    pass


@timed
def _write_workbook(order,grouped,path,cancel,progress,warehouse,resources,streamed,
                    *, issued=True, return_book=False, protection=None):
    from engine import checkpoint
    from xlsx_exports import stream_book
    owner=stream_book() if streamed else closing(Workbook())
    rev=f"V{order['revision']:03d}";historical=order['revision']!=order['current_revision'];font=Font(name='宋体',sz=11,charset=134,scheme='minor',color=Color(theme=1))
    headers = BUSINESS_HEADERS+[MARK_HEADER] if issued else BUSINESS_HEADERS
    remaining=sum(len(rows)+1 for rows in grouped.values())*len(headers)
    with owner as wb:
        styles={}
        unlocked=Protection(locked=False)
        name_alignment=Alignment(wrap_text=True, vertical='center')
        if not streamed:wb.remove(wb.active)
        edit_note = '「本月新品」的 A–U 列供查看，其他两张业务表可填写商品行的 Q 列。'
        if issued:
            if protection['lock_structure']:
                wb.security.lockStructure = True
                wb.security.set_workbook_password(token_hex(7))
            modes = {**protection, '政策单': export_settings.QUANTITY_ONLY}
            edit_note = '。'.join(name + ' ' + PROTECTION_NOTE[modes[name]] for name in grouped)
            edit_note += '。V 列填写标记可高亮该行，W 列起可填写自算公式和备注。'
        wb.properties.title=order['number']+' '+rev;wb.properties.subject='内部签发建议，非实际采购订单'
        wb.properties.description='仅中心仓商品。'+edit_note+'数量为库存单位，价格为基本售价。'
        for key,value in [('补货单号',order['number']),('修订',rev),('模板SHA256',TEMPLATE_SHA256),('版本状态','历史修订' if historical else '当前修订')]:wb.custom_doc_props.append(StringProperty(name=key,value=value))
        if issued:
            profile = output_profile(order, protection)
            for key, value in [('签发输出格式', FORMAT_VERSION),
                               ('本月新品可编辑', '是' if profile['monthly_new_sheet_editable'] else '否'),
                               ('签发单保护', protection_property(protection))]:
                wb.custom_doc_props.append(StringProperty(name=key,value=value))
        if warehouse:
            parent=order['parent_number']
            for key,value in [('门店正常单号',parent),('供货仓',warehouse)]:wb.custom_doc_props.append(StringProperty(name=key,value=value))
        detail_sheet = next((name for name, rows in grouped.items() if rows), None)
        for name,rows in grouped.items():
            ep.rows(progress,name,0,len(rows));ws=wb.create_sheet(name);ws.sheet_format.defaultColWidth=9;ws.sheet_format.defaultRowHeight=13.5
            if name == detail_sheet:
                wb.active = ws
            mode = modes[name] if issued else (
                export_settings.READ_ONLY if name == '本月新品' else export_settings.UNPROTECTED)
            if mode != export_settings.UNPROTECTED:
                ws.protection.set_password(token_hex(7))
                ws.protection.objects=True
                ws.protection.scenarios=True
            ws.oddHeader.center.text=order['number']+' '+rev+(' 历史修订' if historical else '')
            ws.column_dimensions['P'].width=12;ws.column_dimensions['R'].width=14;ws.column_dimensions['U'].width=14
            if any((r.get('_holiday_scene') or {}).get('calculation_version')==2
                   or r.get('_daily_policy') or r.get('_preissue') or r.get('_signed_correction') for r in rows):
                ws.column_dimensions['U'].width=48
            ws.print_options.horizontalCentered=False
            if issued:
                prepare_issued_sheet(ws, len(rows), unlocked)
            def append(values,rn,comments=None,*,edit_quantity=False,edit_mark=False,scene_row=False):
                cells=[]
                for col,value in enumerate(values,1):
                    cell=WriteOnlyCell(ws,value) if streamed else ws.cell(rn,col,value)
                    number_format=('0.00' if col==16 else '@') if rn>1 and col in (16,18) else None
                    # Binding a date/time may already have set a number format.
                    # Preserve that base style, and never share IDs across books.
                    editable=(edit_quantity and col==17) or (edit_mark and col==22)
                    wrap_name=issued and (col==4 or scene_row and col==21)
                    key=(tuple(cell._style) if cell._style is not None else None,number_format,editable,wrap_name)
                    cached=styles.get(key)
                    if cached is None:
                        cell.font=font
                        if number_format is not None:cell.number_format=number_format
                        if editable:cell.protection=unlocked
                        if wrap_name:cell.alignment=name_alignment
                        styles[key]=cell._style
                    else:cell._style=cached  # Complete arrays are read-only after caching.
                    if isinstance(value,str):cell.data_type='s'
                    if comments and col in comments:cell.comment=Comment(comments[col],'补货助手')
                    cells.append(cell)
                if streamed:ws.append(cells)
            if mode == export_settings.READ_ONLY:
                quantity_note = f'签发执行数量（库存单位）。{name}的 A–U 列供查看。未选择或预算未安排的新品为0。'
            else:
                separator = '。' if issued else '；'
                quantity_note = ('签发执行数量（库存单位）' + separator
                                 + '未选择或预算未安排的新品为0。门店可修改本列，原签发建议保存在应用历史归档。箱规品请填写箱规倍数。')
            append(headers,1,{
                1:order['number']+' '+rev+'；业务日期 '+order['day']+'；'+('历史修订' if historical else '当前修订'),
                17:quantity_note,
                16:'取商品资料基本售价；缺价保持空白或待核，不补造0。'})
            remaining-=len(headers)
            for rn,d in enumerate(rows,2):
                checkpoint(cancel);qty=sem.order_quantity(d) if sem.orderable(d) else 0
                reason=sem.exclusion_reason(d);status=d.get('AT')
                if status=='未提供（不作为数量拦截）':status='未提供'
                visible=[d.get(k) for k in 'A B C D E F G H I J K L M N'.split()]+[d.get('BD'),d.get('V'),qty,status,d.get('AU'),d.get('AV')]
                sku=d.get('E')
                actual=sku is not None and bool(str(sku).strip())
                values=visible+[visible_decision(d)]
                if issued:
                    values.append(None)
                    height=product_name_height(d.get('D'))
                    if height is not None:
                        ws.row_dimensions[rn].height=height
                scene_row=(d.get('_holiday_scene') or {}).get('calculation_version')==2
                notes={}
                rich=bool(scene_row or d.get('_daily_policy') or d.get('_preissue') or d.get('_signed_correction'))
                if rich or reason or qty==0:
                    notes[17]=sem.explanation(d,signed=issued)
                if rich:
                    notes[21]=notes[17]
                    if issued:ws.row_dimensions[rn].height=max(ws.row_dimensions[rn].height or 0,32,product_name_height(values[20]) or 0)
                append(values,rn,notes,scene_row=rich,
                       edit_quantity=issued and actual and mode == export_settings.QUANTITY_ONLY,
                       edit_mark=issued and actual)
                remaining-=len(headers)
                if (rn-1)%500==0:
                    ep.rows(progress,name,rn-1,len(rows))
                    if not streamed and not resources.export_fits(remaining):raise _ExportPressure()
                    if streamed:resources.refresh()
            ep.rows(progress,name,len(rows),len(rows));progress(name+'：整理格式…')
        import order_identity
        identities=[order_identity.entry(order,warehouse,name) for name in grouped]
        order_identity.write(wb,identities)
        if return_book:
            return wb
        progress('数据行写入完成，正在压缩保存确认单；此阶段暂不能中断…')
        with stage('压缩保存 Excel（完成后响应取消）',progress):wb.save(path)
    return identities


def returned_template(order, warehouse, progress, cancel, *, restricted_skus=()):
    """Reuse the signed layout in memory when one warehouse workbook fits."""
    from warehouse_orders import child_number, partitions
    result, profile = order['payload']['result'], order['payload'].get('new_focus')
    focus.require_for(profile, order['day'], [result])
    grouped = partitions(result, profile, for_order=True, restricted_skus=restricted_skus).get(warehouse)
    if grouped is None:
        raise ValueError('该修订没有可导出的' + warehouse + '商品')
    resources = Budget()
    cells = sum(len(rows) + 1 for rows in grouped.values()) * len(HEADERS + MERCHANT_AUDIT_HEADERS)
    if not resources.export_fits(cells):
        return None
    child = {**order, 'parent_number': order['number'], 'number': child_number(order['number'], warehouse)}
    try:
        return _write_workbook(child, grouped, None, cancel, progress, warehouse, resources,
                               False, issued=False, return_book=True)
    except (_ExportPressure, MemoryError):
        return None


def export(order,path,cancel=None,progress=lambda s:None,*,warehouse=None,resources=None,
           monthly_new_sheet_editable=False, issued_protection=None, _lifecycle_template=False, restricted_skus=(), _private=False):
    from host_admission import admitted, MIB
    # The existing workbook budget is still authoritative for streaming.
    # This reservation is held through publication, independently of other windows.
    from contextlib import nullcontext
    from local_io_lanes import granted
    # Private, bounded renders already hold a grant in the coordinator.
    guard = nullcontext() if _private and granted('export') else admitted('export',384*MIB,cancel,progress)
    with guard:
        return _export(order,path,cancel,progress,warehouse=warehouse,resources=resources,
            monthly_new_sheet_editable=monthly_new_sheet_editable,issued_protection=issued_protection,
            _lifecycle_template=_lifecycle_template,restricted_skus=restricted_skus,private=_private)


@timed
def _export(order,path,cancel,progress,*,warehouse,resources,monthly_new_sheet_editable,
            issued_protection,_lifecycle_template,restricted_skus,private=False):
    # The old single-sheet flag is retained for legacy callers. New exports use the full setting.
    from engine import checkpoint
    protection = None
    if not _lifecycle_template:
        protection = export_settings.validate_issued_protection(
            export_settings.DEFAULT_ISSUED_PROTECTION if issued_protection is None else issued_protection)
    path=Path(path);checkpoint(cancel);result=order['payload']['result'];profile=order['payload'].get('new_focus');focus.require_for(profile,order['day'],[result])
    if warehouse:
        from warehouse_orders import partitions,child_number
        grouped=partitions(result,profile,for_order=True,restricted_skus=restricted_skus).get(warehouse)
        if grouped is None:raise ValueError('该修订没有可导出的'+warehouse+'商品')
        order={**order,'parent_number':order['number'],'number':child_number(order['number'],warehouse)}
    else:grouped=groups(result,profile,for_order=True,restricted_skus=restricted_skus)
    resources=resources or Budget()
    columns=len(BUSINESS_HEADERS)+(not _lifecycle_template)
    streamed=not resources.export_fits(sum(len(rows)+1 for rows in grouped.values())*columns)
    path.parent.mkdir(parents=True,exist_ok=True)
    fd,temp=tempfile.mkstemp(prefix='.normal-',suffix='.xlsx',dir=path.parent);os.close(fd)
    try:
        while True:
            progress('导出资源自适应：'+('逐行写入' if streamed else '内存写入')+'；'+resources.description())
            retry=False
            try:identities=_write_workbook(order,grouped,temp,cancel,progress,warehouse,resources,streamed,
                                           issued=not _lifecycle_template, protection=protection)
            except (_ExportPressure,MemoryError) as exc:
                if streamed:raise
                if isinstance(exc,MemoryError):resources.emergency()
                retry=True
            if not retry:break
            # Only an unpublished, private workbook is rebuilt. Signed records,
            # output publication and other batch members are never replayed.
            import gc
            gc.collect();checkpoint(cancel);streamed=True
            progress('可用内存减少，当前文件改为逐行写入；已签发记录和已有文件保持。')
        checkpoint(cancel)
        from export_files import verify_identity
        progress('核验文件中的补货单号、店仓与签发修订…');verify_identity(temp,identities);checkpoint(cancel)
        # The complete temporary workbook lives on the destination volume.
        # Never remove/truncate the previous signed file before publication.
        trace('签发表核验完成')
        try:os.replace(temp,path)
        except PermissionError as exc:
            raise PermissionError('无法写入签发单：'+str(path)+'；如文件正被占用，请关闭 Excel/WPS 后重试，并确认目录有写入权限。已有文件未替换。') from exc
        trace('签发表私有文件完成' if private else '签发表发布完成')
    except BaseException as exc:
        try:exc.resource_budget=resources.stats()
        except Exception:pass
        raise
    finally:
        if os.path.exists(temp):os.unlink(temp)
        if resources.mode!='ample':
            # Closed openpyxl books contain worksheet/parent reference cycles.
            # Reclaim them between files under pressure, before the caller loads
            # the next archive. Live order rows are untouched.
            import gc
            gc.collect()
    return str(path)
