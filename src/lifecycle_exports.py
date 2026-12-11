"""Returned merchant sheets reuse the signed layout, never the signed quantities."""
import copy,json,os,tempfile,uuid
from contextlib import closing
from decimal import Decimal
from pathlib import Path
import openpyxl
from openpyxl.comments import Comment
from openpyxl.cell import WriteOnlyCell
from openpyxl.packaging.custom import StringProperty
import normal_exports as ne
import order_identity as identity
from history_read import repository
from runtime_support import checkpoint,Cancelled
from export_progress import RowProgress
from xlsx_exports import stream_book
import export_receipts as receipts


def retained_versions(path, heads, stage, cancel):
    """Freeze the selected stage versions in one view without loading other stages."""
    import archive_orders
    import lifecycle_store
    import purchases
    views = []
    title = '门店回传单' if stage == 'return' else '运营签发单'
    with closing(purchases.connect(path)) as db:
        db.execute('BEGIN')
        for head in heads:
            checkpoint(cancel)
            archive_orders.require_active(db, head['oid'], head['warehouse'])
            version = lifecycle_store.latest_version(db, head, stage) if lifecycle_store.exists(db) else None
            if version is None:
                raise ValueError(head['number'] + '尚未导入' + title)
            views.append({'head': head, 'version': version})
    return views


def validate_retained(db, views, stage):
    from archive_orders import require_active
    import lifecycle_store
    import warehouse_execution
    for view in views:
        head = view['head']
        require_active(db, head['oid'], head['warehouse'])
        if warehouse_execution.has_parent(db, head['oid']):
            warehouse_execution.active_snapshot_source(db, head)
        else:
            row = db.execute('SELECT digest FROM normal_revisions WHERE oid=? AND revision=?',
                             (head['oid'], head['revision'])).fetchone()
            if not row or row[0] != head['digest']:
                raise ValueError(head['number'] + '原签发修订已变化')
        version, digest = view['version']
        current = db.execute('SELECT digest FROM lifecycle_versions WHERE oid=? AND revision=? '
                             'AND warehouse=? AND stage=? AND version=?',
                             (*lifecycle_store.key(head), stage, version)).fetchone()
        if not current or current[0] != digest:
            raise ValueError(head['number'] + '原环节版本已变化，请重新核对')

def returned_book(path,view,folder,progress,cancel,stage='return'):
    h=view['head']
    import archive_orders
    import warehouse_execution
    repo = repository(path)
    with closing(repo.work.connect()) as db:
        db.execute('BEGIN')
        archive_orders.require_active(db, h['oid'], h['warehouse'])
        if 'version' in view:
            from lifecycle_facts import current
            version, digest = view['version']
            doc = current(db, h, stage, version)
            if not doc or doc['digest'] != digest:
                raise ValueError(h['number'] + '原环节版本已变化，请重新核对')
        else:
            doc = view['documents'][stage]
        order = warehouse_execution.get_order(repo, h, view='export', progress=progress, db=db)
    if order['digest']!=h['digest']:raise ValueError('签发修订校验失败')
    from store_consumables import current_codes, is_row as is_consumable
    restricted = current_codes(path) | {row['E'] for row in order['payload']['result']['rows'] if is_consumable(row)}
    b = ne.returned_template(order, h['warehouse'], progress, cancel, restricted_skus=restricted)
    if b is None:
        original=Path(folder)/('original-'+uuid.uuid4().hex+'.xlsx')
        try:
            ne.export(order,original,warehouse=h['warehouse'],progress=progress,cancel=cancel,_lifecycle_template=True,
                      restricted_skus=restricted)
            b=openpyxl.load_workbook(original)
        finally:
            original.unlink(missing_ok=True)
    rows={r['sku']:r for r in doc['payload']['rows']};raw_rows={r['sku']:r for r in doc['payload'].get('raw_rows',doc['payload']['rows'])};seen=set();last_rows={}
    try:
        for name in ('签发输出格式', '本月新品可编辑'):
            if name in b.custom_doc_props.names:
                del b.custom_doc_props[name]
        for ws in b:
            if ws.title==identity.SHEET:continue
            ws['Q1'].comment=Comment('补货数量为本版'+('门店确认数' if stage=='return' else '运营确认数')+'；原签发与门店回传独立保留在应用中。','补货助手')
            last_rows[ws.title] = ws.max_row
            for n in range(2,last_rows[ws.title]+1):
                checkpoint(cancel);sku=str(ws.cell(n,5).value);r=rows.get(sku);seen.add(sku)
                ws.cell(n,17).value=float(Decimal(r['base_quantity'])) if r and r['base_quantity'] is not None else None
                ws.cell(n,17).comment=None
        for r in doc['payload']['rows']:
            if r['sku'] in seen or r['sku'] in restricted:continue
            checkpoint(cancel);source_sheet=next((s['sheet'] for s in r['sources'] if s['sheet'] in (*ne.SHEETS,'政策单') and s['sheet'] in b),ne.SHEETS[-1]);ws=b[source_sheet]
            source=raw_rows.get(r['sku'],r);raw={k:v for k,v in zip(source.get('raw_headers',[]),source.get('raw_values',[]))};values=[raw.get(k) for k in ne.HEADERS+ne.MERCHANT_AUDIT_HEADERS]
            values[0]=order['payload']['result']['store_name'];values[1]=h['store'];values[3]=r['name'];values[4]=r['sku'];values[16]=float(Decimal(r['base_quantity']));values[18]=h['warehouse'];values[20]='门店追加'
            ws.append(values)
            last_rows[ws.title] += 1
            row = last_rows[ws.title]
            for i,c in enumerate(ws[row],1):
                c._style=copy.copy(ws.cell(2 if row>2 else 1,i)._style)
                if isinstance(c.value,str):c.data_type='s'
            ws.cell(row,16).number_format='0.00';ws.cell(row,18).number_format='@'
        b.custom_doc_props.append(StringProperty(name='门店回传版本' if stage=='return' else '运营签发版本',value=str(doc['version'])))
        b.custom_doc_props.append(StringProperty(name='补货助手生命周期环节',value=stage))
        b.properties.subject='门店回传单，数量为门店确认数' if stage=='return' else '运营签发单，数量为运营确认数'
        return b
    except Exception:b.close();raise


def copy_sheet_layout(source, target):
    for field in ('sheet_format', 'sheet_properties', 'views', 'protection', 'HeaderFooter',
                  'print_options', 'page_setup', 'page_margins', 'auto_filter'):
        setattr(target, field, copy.copy(getattr(source, field)))
    target.sheet_state = source.sheet_state
    for field in ('column_dimensions', 'row_dimensions'):
        dimensions = getattr(target, field)
        for key, value in getattr(source, field).items():
            dimensions[key] = copy.copy(value)
            dimensions[key].parent = target


def append_sheet(source, target, start, styles, cancel):
    for row in source.iter_rows(min_row=start):
        checkpoint(cancel)
        cells = []
        for original in row:
            cell = WriteOnlyCell(target, original.value)
            cell.data_type = original.data_type
            if original.has_style:
                key = tuple(original._style)
                if key not in styles:
                    # Style IDs are local to each source workbook.
                    for field in ('font', 'fill', 'border', 'alignment', 'number_format', 'protection'):
                        setattr(cell, field, copy.copy(getattr(original, field)))
                    styles[key] = cell._style
                else:
                    cell._style = styles[key]
            if original.comment is not None:
                cell.comment = copy.copy(original.comment)
            cells.append(cell)
        target.append(cells)


def merge_returns(path, group, temp, stage, numbers, progress, cancel):
    title = '门店回传单' if stage == 'return' else '运营签发单'
    file = Path(temp)/'returned.xlsx'
    identities = []
    with stream_book() as book:
        for index, view in enumerate(group):
            progress(RowProgress('整理'+title+' '+view['head']['number'], index, len(group)))
            with closing(returned_book(path, view, temp, progress, cancel, stage)) as part:
                identities.extend(identity.read(part))
                styles = {}
                if index == 0:
                    book.properties = copy.copy(part.properties)
                    book.custom_doc_props = copy.deepcopy(part.custom_doc_props)
                    for name in ('补货单号', '修订', '门店正常单号', '门店回传版本', '运营签发版本'):
                        if name in book.custom_doc_props.names:
                            del book.custom_doc_props[name]
                    book.custom_doc_props.append(StringProperty(name='签发修订索引', value=json.dumps(numbers, ensure_ascii=False)))
                for source in part:
                    if source.title == identity.SHEET:
                        continue
                    if index == 0:
                        dest = book.create_sheet(source.title)
                        copy_sheet_layout(source, dest)
                        dest.oddHeader.center.text = view['head']['warehouse']+' 多订单'+title
                        source['A1'].comment = Comment('按隐藏页、门店编码和仓关联；同店同仓跨日有歧义时，请在导入中划分记录并选择订单，不按行号猜测。','补货助手')
                    else:
                        dest = book[source.title]
                    append_sheet(source, dest, 2 if index else 1, styles, cancel)
        identity.write(book, identities)
        progress('压缩保存'+title+'，完成后响应取消…')
        book.save(file)
    return file, identities

def export_returns(path,views,folder,mode,progress,cancel,*,stage='return'):
    from export_files import sha256, verify_identity
    from purchases import connect
    completed=[]
    groups=[[v] for v in views] if mode=='separate' else [[v for v in views if v['head']['warehouse']==w] for w in dict.fromkeys(v['head']['warehouse'] for v in views)]
    title='门店回传单' if stage=='return' else '运营签发单'
    pending=[]
    for group in groups:
        head=group[0]['head'];description=head['number'] if mode=='separate' else '多订单'
        name=f'{title}-{head["warehouse"]}-{description}-{uuid.uuid4().hex[:8]}.xlsx'
        pending.append({'path':str((Path(folder)/name).resolve()),'heads':[v['head'] for v in group],
                        'versions':[list(v['version']) for v in group], 'state':'未执行','stage':'准备'})
    receipt=receipts.begin(path,'lifecycle-stage',pending,stage_kind=stage,mode=mode,signature=title+'按原环节版本导出')
    item=None
    try:
        for i,(group,item) in enumerate(zip(groups,pending)):
            checkpoint(cancel);numbers={}
            for v in group:
                h=v['head']
                if h['number'] in numbers:raise ValueError('同一仓单多个修订不能合并为门店表，请分别导出，避免回传关联歧义')
                numbers[h['number']]=h['revision']
            with tempfile.TemporaryDirectory(prefix='.returned-',dir=folder) as temp:
                if len(group) > 1:
                    temp_file, identities = merge_returns(path, group, temp, stage, numbers, progress, cancel)
                else:
                    temp_file = Path(temp)/'returned.xlsx'
                    with closing(returned_book(path, group[0], temp, progress, cancel, stage)) as book:
                        identities = identity.read(book)
                        identity.write(book, identities)
                        progress('压缩保存'+title+'，完成后响应取消…')
                        book.save(temp_file)
                verify_identity(temp_file, identities)
                target=Path(item['path']);digest=sha256(temp_file)
                item.update(sha256=digest,identities=identities,state='待核发布',stage='等待正式发布',
                            publish_intent={'path':str(target),'sha256':digest})
                if not receipts.update(path,receipt):
                    raise OSError('未能保存原环节导出发布意图')
                checkpoint(cancel)
                with closing(connect(path)) as db, db:
                    db.execute('BEGIN IMMEDIATE')
                    validate_retained(db,group,stage)
                    os.link(temp_file,target)
                completed.append(str(target))
                item.update(state='已完成',stage='完成')
                if not receipts.update(path,receipt):
                    raise OSError('文件已发布，请在原导出任务中补回执')
            progress(RowProgress('已导出'+title,i+1,len(groups)))
        receipt['state']='已完成';receipts.update(path,receipt)
        return {'files':completed,'cancelled':False,'error':None,'task':receipt['id']}
    except Cancelled:
        receipt['state']='已停止剩余项';receipts.update(path,receipt)
        return {'files':completed,'cancelled':True,'error':None,'task':receipt['id']}
    except Exception as exc:
        if item is not None:
            item['error']=str(exc)
        receipt['state']='导出未全部完成';receipts.update(path,receipt)
        return {'files':completed,'cancelled':False,'error':str(exc),'task':receipt['id']}
