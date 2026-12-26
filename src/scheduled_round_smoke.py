"""Offline AX transport exercising the actual scheduler's per-command protocol."""
import copy
import json
import time
from datetime import datetime

from aoxiang_directory import atomic_json
from aoxiang_jobs import Jobs, fingerprint
from scheduled_smoke import ControlledCollection, RetryPlatforms
from scheduled_replenishment import TZ
from daily_continuity_smoke import require


class Response(ControlledCollection):
    def __init__(self,a,files):
        self.walk=a
        self.folder=a.path.parent/'aoxiang'
        self.anchor=a.root/'isolated-round.json'
        self.receipt=json.loads(self.anchor.read_text('utf8')) if self.anchor.is_file() else None
        self.codes=[p.stem for p in files]
        cfg=json.loads((self.folder/'component-state/config/portable.config.json').read_text('utf8'))
        require(cfg['tenantBinding']['merchantCode']=='QA-ODC' and
                all(code.startswith('QA87') for code in self.codes),'仅支持本轮合成对照')
        self.config=dict(configured=True,enabled=True,account_binding=dict(account_id='QA-AX-A',
                         merchant_code='QA-ODC'),store_mapping_version=1,
                         targets=[dict(t,mappingVerifiedAt='2026-11-25') for t in cfg['targets']])
        old=Jobs(self.folder/'jobs.sqlite3').get('qa-frozen-ax')['record']['items']
        self.sources={i['warehouse_code']:dict(i['result']) for i in old}
        for p in files:
            src=self.sources[p.stem]
            require(a.sample['hashes']['sales/'+p.name]==src['sha256'],'合成依据变化')
            src['file']=str(p)
        self.observed=a.result['schedule_reads'].setdefault('protocol',[])

    def event(self,kind,**data):
        row=dict(action=kind,ns=time.perf_counter_ns(),**data)
        self.observed.append(row)
        with (self.walk.root/'scheduled-protocol.jsonl').open('a',encoding='utf8') as f:
            f.write(json.dumps(row,ensure_ascii=False)+'\n')

    def succeed(self,item):
        super().succeed(item)
        now=datetime.now(TZ)
        item['result'].update(collected_at=now.isoformat(),acquisition_date=now.date().isoformat())
        self.event('download',store=item['warehouse_code'],task=item['task_id'])

    def request(self,action,**kw):
        cid=kw.get('command_id') or kw.get('command',{}).get('command_id')
        self.event('preflight' if action=='configuration' and not getattr(self,'sales_step',False)
                   else action,command=cid)
        if action=='configuration' and not getattr(self,'sales_step',False):return self.config
        from aoxiang_client import ComponentError
        variant=self.walk.spec['round_test']
        if action=='configuration':
            count=sum(x['action']==action for x in self.observed)
            cap={'first-timeout':1,'twice-timeout':2}.get(variant,0)
            if count<=cap:
                self.event('identity-timeout',attempt=count)
                raise ComponentError('IDENTITY_RESPONSE_TIMEOUT','隔离模拟：确认前身份核对超时')
            return self.config
        if action=='reserve':
            require(self.receipt is None and not self.anchor.exists(),'原模拟任务不能重发')
            command=kw['command']
            codes=command['scope']['warehouse_codes']
            require(set(codes)==set(self.codes) and len(codes)==len(self.codes),'非原模拟范围')
            fail=self.walk.spec['round_test']=='defer-one'
            self.receipt=dict(id=cid,fingerprint=fingerprint(command),request=command,sequence=1,
                     state='NEEDS_REVIEW' if fail else 'SUCCEEDED',items=[])
            for i,code in enumerate(codes):
                item=dict(index=i,warehouse_code=code,run_id=cid+'-run-'+code,
                          task_id=cid+'-task-'+code,result=None)
                self.event('accepted',store=code,task=item['task_id'])
                if fail and i==len(codes)-1:
                    item.update(state='INTERRUPTED',error={'code':'TASK_NOT_FOUND','message':'隔离原回执尚未定位'})
                else:self.succeed(item)
                self.receipt['items'].append(item)
            if variant=='lost-ack':
                self.receipt['sequence']=2
                atomic_json(self.anchor,self.receipt)
                self.event('lost-reply',command=cid)
                raise ComponentError('BROWSER_DISCONNECTED','隔离模拟：受理后连接中断，先查询原任务')
            atomic_json(self.anchor,self.receipt)
            return {'record':copy.deepcopy(self.receipt)}
        require(self.receipt and self.receipt['id']==cid,'非原任务不查')
        if action=='status':
            returned=copy.deepcopy(self.receipt)
            if variant=='lost-ack' and sum(x['action']==action for x in self.observed)==2:
                returned.update(sequence=1,state='RUNNING')
                for item in returned['items']:
                    item.update(state='WAIT_TASK',result=None)
                self.event('late',command=cid,sequence=1)
            return returned
        require(action=='collection.continue' and self.walk.spec['round_test']=='complete-one',action)
        failed=[item for item in self.receipt['items'] if item['state']!='SUCCEEDED']
        require(len(failed)==1,'补办范围不一致')
        self.event('original',store=failed[0]['warehouse_code'],task=failed[0]['task_id'])
        self.succeed(failed[0])
        self.receipt.update(sequence=self.receipt['sequence']+1,state='SUCCEEDED')
        atomic_json(self.anchor,self.receipt)
        return copy.deepcopy(self.receipt)


def platforms(a,manager,catalogs,files,calls):
    response=Response(a,files)
    converted={k:(dict(v,operating=dict(v['operating'],use='scheduled'))
                  if v.get('operating') else v) for k,v in catalogs.items()}
    class Observed(RetryPlatforms):
        def sales(self,runner,basis):
            response.sales_step=True
            try:
                return super().sales(runner,basis)
            finally:
                response.sales_step=False
    def open_transport(cancel):
        backend=Observed(manager.repo,converted,{'files':list(response.sources.values())},
                               cancel,calls,response)
        # Replace only the protocol, not the production unattended quota.
        backend.resources=manager.catalog_owner.resources
        return backend
    return open_transport


def monitor(a,mm):
    require(a.spec.get('round_test') in ('timer','resume37'),'未知自动续办')
    a.result['click_ns']=a.result['opened_ns']
    rows=a.wait(lambda:mm.repo.list(limit=4)['items'],'原计划自动交接',60)
    require(len(rows)==1,'多次派发计划')
    row=rows[0]
    if a.spec['round_test']=='timer':
        require(row['trigger']=='timer','未按计划发起')
    else:
        require(row['id']==a.spec['prep_probe'],'未沿原任务')
    a.mark('自动调度沿原计划',rid=row['id'],trigger=row['trigger'],epoch=row['epoch'],
           state=row['state'],stage=row['stage'],ready=sum(s['state']=='READY' for s in row['stores']))
    return row
