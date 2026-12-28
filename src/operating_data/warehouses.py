"""Read a warehouse by its original receipt. Never select a refresh here."""

from __future__ import annotations
from contextlib import closing
import copy
import json
from pathlib import Path

from runtime_support import Cancelled
from .audit import ReviewRequired,token
from .bridge import jst_source,observe_jst,selected,warn
from .catalog import mapped
from .compare import equal
from .readers import _scope
from .receipts import jst_access,jst_purpose
from .store import Center,event_record

USES={'default_catalog':'daily','stockout_analysis':'stockout',
      'scheduled_replenishment':'scheduled','allocation_baseline':'allocation'}


def check_path(center,event,path):
    parent=center.root/'jst_catalog_sync/downloads'
    folder=parent/event.operation/event.item
    actual=mapped(center.root,path)
    if (folder.parent.parent!=parent or not folder.is_relative_to(parent)
            or not actual.is_relative_to(folder) or actual==folder):
        raise ReviewRequired('原件与本仓采集任务项不符')
    return actual


def table(root,path,warehouse,choice,required,alternate,cancel):
    center,ref,access,use,event=_scope(choice,root,'jst')
    if warehouse!=access.scope:
        raise ReviewRequired('不得借用其他仓资料')
    check_path(center,event,path)
    return event.source_sha,center.read_table(ref,access,use,required,alternate=alternate,
                                               cancel=cancel,shadow=choice.get('mode')=='shadow')


def projection(expected,actual):
    """Replay the exact two earlier catalog layouts (before 45a158f5 and
    7db27b4a). A projection is accepted only if every key, quarantine entry
    and the original revision match. The raw month store is never edited.
    """
    import warehouse_catalog as wc
    if 'purchase_price_fields' in expected:
        return actual
    fields=('采购单价','采购价','成本价','颜色及规格','商品规格','商品属性','属性1-整箱/拆零',
            '是否实体','小包装数量','整箱中包sku','整箱中包69码','一级类目','二级类目','三级类目',
            '一级分类','二级分类','三级分类') if 'catalog_details' in expected else ()
    omit=set(wc.CATALOG_DETAILS)-set(fields)
    def adapt(row):
        return {k:v for k,v in row.items() if k not in omit}
    replay={k:v for k,v in actual.items() if k not in ('catalog_details','purchase_price_fields')}
    if fields:
        replay['catalog_details']=[k for k in fields if k in actual['catalog_details']]
    replay['items']={k:adapt(row) for k,row in actual['items'].items()}
    if 'quarantined' in actual:
        replay['quarantined']=[adapt(r) for r in actual['quarantined']]
    replay['revision']=wc.revision(replay['items'])
    return replay


def compare_catalog(expected,actual):
    # imported_at belongs to the original acceptance, not the readback time.
    def stable(d):
        return {k:v for k,v in d.items() if k not in ('imported_at','source_path','operating')}
    equal(stable(expected),stable(projection(expected,actual)),'商品档案、原始观察及待核明细')


def candidate(root,batch,item,progress,cancel,*,day=None):
    """No callbacks to clients. Original catalog.v1 JSON is a hashed
    compatibility check. It alone never authorizes a missing spreadsheet.
    """
    import catalog_sync_validation as validation
    import warehouse_catalog as wc
    receipt=item['receipt']
    center=Center.optional(root)
    if center is None:
        return validation.candidate(receipt)
    use=USES[jst_purpose(batch)]
    access=jst_access(item['account'],jst_purpose(batch))
    flags=center.features(access)
    if use not in flags and 'shadow' not in flags:
        old=validation.candidate(receipt)
        observe_jst(root,batch,item,progress,day=day)
        return old
    old=None if use in flags else validation.candidate(receipt)
    try:
        event,path=jst_source(root,batch,item,day=day)
        from .effective import inherited
        if inherited(center,event.access):
            from .eligibility import warehouse_authority
            warehouse_authority(root,[event])
        choice=selected(center,event,path,use,progress=progress,cancel=cancel)
        if not choice:
            return old if old is not None else validation.candidate(receipt)
        scope=item['native']['scope']
        if (str(scope.get('taskId'))!=event.task or scope.get('warehouse')!=access.scope
                or scope.get('expectedRows')!=event.expected_rows):
            raise ReviewRequired('平台导出任务、仓别或原始行数不符')
        data=wc.import_catalog(path,access.scope,progress,cancel,evidence=scope,operating=choice,root=root)
        if old is not None:
            compare_catalog(old,data)
            progress(f"{access.scope}双路核对通过，含待核共 {data['source_rows']} 行")
            return old
        from .catalog_proof import validated
        data=validated(center,choice['ref'],receipt,data)
        data.update(operating=choice)
        return data
    except Cancelled:
        raise
    except Exception as exc:
        if old is None:
            raise
        warn(exc,progress)
        return old


def published(root,catalogs,use,progress,cancel,*,continuing=False):
    """Read only the current *product* snapshot chosen by the host.

    A newly opened, disabled consumer can use the ordinary validated
    projection on disk. It is not issued a database receipt. Previously
    adopted database references have no fallback. An allocation itself
    must always pass preview() and the fresh host receipt.
    """
    from .identity import Access,READERS
    from .catalog_proof import check_projection
    import warehouse_catalog as wc
    if use not in ('daily','strategy','update','scheduled','stockout'):
        raise ReviewRequired('商品资料不能代替本轮库存刷新')
    result={}
    to_check=[]
    for wh,c in catalogs.items():
        choice=c.get('operating')
        if not choice:
            result[wh]=c
            continue
        ref=choice['ref']
        access=Access(**ref['access'])
        if (access.platform!='jst' or access.scope!=wh or wh!=c['warehouse']
                or choice['mode']!='active' or ref['source_sha']!=c['source_sha256']):
            raise ReviewRequired('当前仓资料的来源、摘要或仓别不一致')
        if continuing and choice['use']!=use:
            raise ReviewRequired('原任务所选仓资料用途变化，未替换版本')
        center=Center(root)
        if not continuing and (use not in READERS[access.purpose] or use not in center.features(access)):
            # This is the validated business master, never a different
            # spreadsheet, a history lookup or a new inventory observation.
            check_projection(center,ref,c)
            result[wh]={k:v for k,v in c.items() if k!='operating'}
            progress(wh+' 本入口未启用库内读取，沿用已发布的同版商品资料')
            continue
        current=dict(choice,use=use)
        _,_,_,_,event=_scope(current,root,'jst',c['source_sha256'])
        to_check.append(event)
        evidence=dict(c['source_observation'],kind='jst_full_archive')
        if (str(evidence.get('taskId'))!=event.task or evidence.get('queriedAt')!=event.observed
                or evidence.get('expectedRows')!=event.expected_rows):
            raise ReviewRequired('已发布仓资料的时点、任务或总行数不符')
        restored=wc.import_catalog(c['source_path'],wh,progress,cancel,evidence=evidence,
                                   operating=current,root=root)
        compare_catalog(c,restored)
        data=projection(c,restored)
        data.update(imported_at=c['imported_at'],operating=current)
        check_projection(center,ref,data)
        result[wh]=data
    from .eligibility import warehouse_authority
    warehouse_authority(root,to_check)
    return result


def retain(dbpath,catalog,progress,cancel,*,capture_fn=None):
    from source_archive import capture
    choice=catalog.get('operating')
    path=catalog['source_path']
    expected=catalog['source_sha256']
    if choice and choice['mode']=='active':
        center,ref,a,use,event=_scope(choice,Path(dbpath).parent,'jst',expected)
        if a.scope!=catalog['warehouse']:
            raise ReviewRequired('档案仓别与版本不符')
        path=check_path(center,event,path)
        from .retention import skip_duplicate
        if path.exists() and skip_duplicate(center,event,ref,path):
            center.verify(ref,a,use,cancel=cancel)
            progress('新仓档案已核验，保留受管暂存原件，未追加二进制副本')
            return
        if not path.exists():
            center.verify(ref,a,use,cancel=cancel)
            progress('原件缺席，沿用已核验的仓资料版本及原采集回执')
            return
    (capture_fn or capture)(dbpath,path,expected,progress,cancel)


class Balances:
    """A parallel allocation has no transaction, file, lock or platform handle."""
    def __init__(self,versions,progress):
        self.versions=versions
        self.balances={}
        self.progress=progress

    def apply(self,warehouse,rows,opening,material):
        from jst_allocation import allocate
        if warehouse not in self.versions:
            return None
        if warehouse not in self.balances:
            self.balances[warehouse]=dict(opening)
        return allocate(copy.deepcopy(rows),self.versions[warehouse]['items'],
                        self.balances[warehouse],material=material)

    def check(self,warehouse,first,second,balances):
        if second is not None:
            equal(second,first,'逐单分配')
            equal(self.balances[warehouse],balances,'实配结余')
            self.progress(f'{warehouse} 分配双路逐行一致，共 {len(first)} 项')


def preview(path,stocks,receipts,progress,cancel):
    """Start from this refresh's validated host ack, never an inventory date.
    Lookups happen before the order reader and outside write transactions.
    """
    import warehouse_catalog as wc
    from work_repository import read_connection
    if not receipts:
        return None
    root=Path(path).parent
    center=Center.optional(root)
    if not center:
        if any(b['catalog'].get('operating') for b in stocks.values()):
            raise ReviewRequired('库存刷新回执对应的经营资料目录缺失，请恢复原数据')
        return None
    versions={}
    for wh,b in stocks.items():
        ack=receipts[wh]
        c=b['catalog']
        registered=c.get('operating')
        if not ack.get('apply_id'):
            if registered:
                raise ReviewRequired('缺少本次刷新采用单号')
            continue
        with closing(read_connection(path)) as db:
            row=None
            if db.execute("SELECT 1 FROM sqlite_schema WHERE name='catalog_sync_applies'").fetchone():
                row=db.execute("""SELECT batch_id,item_id,payload,warehouse,source_sha,state,purpose
                               FROM catalog_sync_applies WHERE id=?""",(ack['apply_id'],)).fetchone()
        if not row:
            if registered:
                raise ReviewRequired('本次刷新采用记录缺失')
            continue
        payload=json.loads(row[2])
        access=jst_access(payload['account'],'allocation_baseline')
        flags=center.features(access)
        active='allocation' in flags
        if not active and 'shadow' not in flags and not registered:
            continue
        try:
            if (access.scope!=wh or row[3]!=wh or row[4]!=c['source_sha256'] or row[5]!='APPLIED'
                    or not (row[6]=='allocation_baseline' or
                            row[6]=='default_catalog' and payload.get('allocation_preview') is True) or
                    any(ack.get(k)!=payload['ack'].get(k) for k in ('apply_id','source_sha256','revision','warehouse','purpose'))):
                raise ReviewRequired('本仓资料与最新刷新回执不一致')
            with center.reader() as db:
                record=db.execute('SELECT * FROM intake_event WHERE id=?',(token('jst',row[0],row[1]),)).fetchone()
            if not record:
                raise ReviewRequired('本次库存刷新尚未完成本地核对')
            event=event_record(record)
            if (event.access!=access or event.source_sha!=row[4] or event.task!=str(payload['native_task_id'])):
                raise ReviewRequired('本次库存、账号或原生导出标识不同')
            ref=center.reference(event,'allocation')
            choice=dict(ref=ref,use='allocation',mode='active' if active else 'shadow')
            if active:
                from .inventory import check_applied
                if not payload.get('operating'):
                    raise ReviewRequired('本批采用库存缺少经营资料回执')
                check_applied(path,dict(id=ack['apply_id'],batch_id=row[0],item_id=row[1],
                    payload=row[2],warehouse=row[3],source_sha=row[4]))
                b['stock_apply_id']=ack['apply_id']
            if active and registered!=choice:
                raise ReviewRequired('仅可采用本次重新刷新的仓库存，不能替换原快照')
            if not active and registered:
                raise ReviewRequired('分配入口已关闭，请先核对原刷新及兼容条件')
            evidence=dict(c['source_observation'],kind='jst_full_archive')
            data=wc.import_catalog(payload['receipt']['source'],wh,progress,cancel,
                                   evidence=evidence,operating=choice,root=root)
            compare_catalog(c,data)
            data=projection(c,data)
            if active:
                b['catalog']={**data,'operating':choice,'imported_at':c['imported_at']}
            else:
                versions[wh]=data
        except Cancelled:
            raise
        except Exception as exc:
            if active or registered:
                raise
            warn(exc,progress)
    return Balances(versions,progress) if versions else None
