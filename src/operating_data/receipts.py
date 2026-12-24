"""Pure receipt adapters. Never acquire, refresh, infer by name, or consult today."""
from __future__ import annotations
from datetime import datetime,timedelta,timezone
from pathlib import Path

from .identity import Event,Access
from .audit import ReviewRequired,token


SHANGHAI=timezone(timedelta(hours=8))


def _required(obj,*names):
    missing=[k for k in names if not str(obj.get(k) or '').strip()]
    if missing:
        raise ReviewRequired('原始回执缺少'+ '、'.join(missing)+'，须沿原任务核实')


def ax_access(command,context,code):
    binding=command['account_binding']
    _required(binding,'account_id','merchant_code')
    return Access('ax',token(binding),code,context.get('purpose') or 'replenishment')


def ax_event(job,index,*,origin='auto'):
    cmd=job['command']
    ctx=job['context']
    rec=job['record']
    codes=cmd['scope']['warehouse_codes']
    item=rec['items'][index]
    r=item.get('result') or {}
    _required(r,'task_id','run_id','collected_at','bytes','rows','columns','sha256')
    if (rec['id']!=job['id'] or cmd['command_id']!=rec['id'] or rec['request']!=cmd
            or len(codes)!=len(rec['items']) or item.get('state')!='SUCCEEDED'
            or type(index) is not int or index<0 or index!=item['index']
            or item['warehouse_code']!=codes[index] or codes[index]!=r['warehouse_code']
            or item['run_id']!=r['run_id'] or cmd['account_binding']!=r['account_binding']
            or item.get('task_id')!=r['task_id'] and not (r.get('reused') is True and not item.get('task_id'))):
        raise ReviewRequired('翱象命令、任务项、绑定或门店不一致')
    access=ax_access(cmd,ctx,codes[index])
    # Explicitly preserve both calendar clocks. A reused observation never
    # becomes a new observation at the time of adoption.
    return Event(access,job['id'],str(index),str(r['task_id']),ctx['day'],r['collected_at'],
                 r['collected_at'],r['sha256'],r['bytes'],
                 token(cmd,index,r['run_id'],r.get('acquisition_date'),r.get('reused')),
                 r['rows'],origin,str(r.get('semantic_version') or ''),r['columns'])


def jst_access(account,purpose):
    _required(account,'warehouse','expectedCoid','expectedUid')
    return Access('jst',token(account['expectedCoid'],account['expectedUid']),account['warehouse'],purpose)


def jst_purpose(batch):
    # The manual allocation preview uses default_catalog on the wire.
    # Keep the original wire purpose in the receipt and classify only an
    # explicitly identified, single-purpose allocation refresh as stock.
    if batch.get('allocationPreview') is True and batch['purpose']=='default_catalog':
        return 'allocation_baseline'
    return batch['purpose']


def jst_event(batch,item,*,origin='auto',day=None):
    r=item['receipt']
    a=item['account']
    native=item['native']
    if 'items' in batch and [x for x in batch['items'] if x['id']==item['id']]!=[item]:
        raise ReviewRequired('聚水潭原始回执不一致，请核对原批次内的任务项和查询依据')
    s=native['scope']
    _required(native,'file','sha256','nativeTaskRef','bytes','completedAt','expectedRows')
    _required(s,'coid','uid','queriedAt','company')
    access=jst_access(a,jst_purpose(batch))
    if (r['warehouse']!=access.scope or r['source_sha256']!=native['sha256']
            or r.get('status')!='VALIDATED' or r.get('validator')!='catalog.v1'
            or (s['coid'],s['uid'])!=(a['expectedCoid'],a['expectedUid'])
            or (a.get('expectedCompany') and a['expectedCompany']!=s['company'])
            or Path(native['file'])!=Path(r['source'])
            or r.get('raw_rows',r['rows'])!=native['expectedRows']
            or s.get('expectedRows',native['expectedRows'])!=native['expectedRows']):
        raise ReviewRequired('聚水潭原任务、企业、仓、范围或原始回执不一致')
    observed=s['queriedAt']
    t=datetime.fromisoformat(observed)
    if t.utcoffset() is None:
        raise ReviewRequired('聚水潭查询时间缺少时区')
    return Event(access,batch['id'],item['id'],str(native['nativeTaskRef']),
                 day or t.astimezone(SHANGHAI).date().isoformat(),observed,native['completedAt'],
                 native['sha256'],native['bytes'],token(s,native.get('nativeExportScope'),a.get('binding'),
                 batch.get('operation_id'),batch['purpose'],batch.get('allocationPreview') is True),native['expectedRows'],origin,str(a.get('bindingVersion','')),
                 template='legacy_catalog' if origin=='history' and not r.get('source_format') else 'current')
