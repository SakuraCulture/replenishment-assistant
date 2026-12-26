"""Ordered immutable replenishment acquisition manifests; no calculation or platform selectors."""
import hashlib
import re
import uuid
from pathlib import Path

from aoxiang_directory import atomic_json, file_hash
from aoxiang_jobs import encoded, now

ACTIVE = {'QUEUED', 'RUNNING', 'PAUSE_REQUESTED'}
RESUMABLE = {'PAUSED', 'INTERRUPTED'}
BROWSER_BUSY = {'COMPONENT_BUSY', 'PURCHASE_CREATE_BUSY', 'TEMPLATE_BUSY', 'SETUP_BUSY'}


class PendingAcquisition(ValueError):
    def __init__(self,blockers):
        self.blockers=blockers
        rows=[]
        for item in blockers:
            stores={s['buyerWarehouseCode']:s['displayName'] for s in item.get('stores',[])}
            names='、'.join(stores.get(code,code)+'（'+code+'）' for code in item['overlap'])
            state={'PREPARED':'本地意向，受理待核','NEEDS_REVIEW':'受理结果待核','INTERRUPTED':'中断，原任务可继续','PAUSED':'已暂停'}.get(item.get('state'),item.get('state','状态待核'))
            rows.append(f"{item.get('day') or '日期未留存'} · {names} · {state} · {item['id']}")
        super().__init__('所选门店还有未完成或待核对的原采集，不能另建任务。\n'+'\n'.join(rows)+
                         '\n已定位原记录。可继续原采集，或点击“重新导出所选门店”，核对范围后结束所选旧项并获取新文件。')


def prepare(jobs, configuration, codes, freshness, *, day, purpose=None, owner=None, independent=False):
    command, context = export_intent(jobs, configuration, codes, freshness, day=day,
                                     purpose=purpose, owner=owner, independent=independent)
    return jobs.register(command, context)


def export_intent(jobs, configuration, codes, freshness, *, day, purpose=None, owner=None, independent=False):
    """Validate and freeze the request without creating a dispatchable job."""
    if not configuration.get('configured') or not configuration.get('enabled'):
        raise ValueError('请先核验并保存翱象连接与门店')
    if freshness not in {'reuse', 'refresh'}:
        raise ValueError('取数方式无效')
    available = {item['buyerWarehouseCode']: item for item in configuration['targets']}
    if not codes or len(codes) > 256 or len(set(codes)) != len(codes):
        raise ValueError('请选择1至256家门店，不能重复')
    if any(not isinstance(code, str) or code not in available for code in codes):
        raise ValueError('所选门店不在已核验绑定中，请重新核验')
    if purpose == 'stockout_analysis' and not independent:
        blockers = []
        for pending in jobs.unfinished():
            old = pending['command']
            if (old['operation'] == 'replenishment.export'
                    and old['account_binding']['merchant_code'] == configuration['account_binding']['merchant_code']
                    and pending.get('purpose') == purpose
                    and set(codes).intersection(old['scope']['warehouse_codes'])):
                blockers.append({**pending, 'overlap': [code for code in codes if code in old['scope']['warehouse_codes']]})
        if blockers:
            raise PendingAcquisition(blockers)
    command = {'protocol_version': 1, 'command_id': 'rep-' + uuid.uuid4().hex,
               'operation': 'replenishment.export', 'account_binding': configuration['account_binding'],
               'scope': {'warehouse_codes': list(codes)},
               'basis_versions': {'store_mapping': configuration['store_mapping_version']},
               'policy': {'freshness': freshness}}
    command['consumer']={'purpose':purpose or 'replenishment'}
    if owner:command['consumer']['owner']=owner
    if independent and purpose=='stockout_analysis':command['consumer']['independent']=True
    context = {'day': day, 'created': now(), 'stores': [available[code] for code in codes]}
    if purpose is not None:
        if purpose != 'stockout_analysis' or not isinstance(owner,str) or not owner:
            raise ValueError('分析采集需要明确用途与任务拥有者')
        context.update(purpose=purpose,owner=owner)
    return command, context


def configuration_for_new(client, progress, cancel=None):
    from aoxiang_client import ComponentError
    from aoxiang_current_login import current_configuration
    from runtime_support import checkpoint
    try:
        return current_configuration(client, progress, cancel)
    except ComponentError as error:
        if error.code not in BROWSER_BUSY:
            raise
    # The component still verifies the frozen account and each store before any export.
    checkpoint(cancel)
    progress('等待浏览器可用')
    return client.request('configuration')


def manifest(job, state_root, *, allow_empty=False, allow_active=False, only=None, use=None,
             progress=lambda _:None, cancel=None, explicit_intake=False):
    """Accept only complete validated files in the command's original order, even after interruption."""
    record, command = job.get('record'), job['command']
    if not record or record['state'] in ACTIVE and not allow_active:
        raise ValueError('请等待完成或安全暂停，再采用已验收文件')
    if record.get('id') != job['id'] or record.get('request') != command:
        raise ValueError('作业回执关联不符')
    codes = command['scope']['warehouse_codes']
    items = record['items']
    if len(items) != len(codes):
        raise ValueError('门店检查结果不完整')
    files, omitted = [], []
    for index, (code, item) in enumerate(zip(codes, items)):
        if type(item['index']) is not int or item['index'] != index or item['warehouse_code'] != code:
            raise ValueError('门店顺序或编码变化，未采用')
        if item['state'] != 'SUCCEEDED':
            entry={'index':index,'warehouse_code':code,'state':item['state'],'error':item.get('error')}
            if allow_empty:
                entry.update(error=entry['error'] or record.get('error'),task_id=item.get('task_id'))
            omitted.append(entry)
            continue
        if only is not None and code not in only:
            continue
        result = item['result']
        if (result['warehouse_code'] != code or result['run_id'] != item['run_id'] or
                result['account_binding'] != command['account_binding']):
            raise ValueError('文件身份、门店或原作业关联不符')
        digest = result['sha256']
        if not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest):
            raise ValueError('文件校验值无效')
        expected = Path(state_root).resolve() / 'command-files' / job['id'] / f'{index}-{digest}.xlsx'
        if expected.parent.parent!=Path(state_root).resolve()/'command-files' or expected.resolve()!=expected:
            raise ValueError('原件任务目录不符')
        actual = Path(result['file']).resolve()
        if actual != expected.resolve() and use:
            from operating_data.catalog import mapped
            actual=mapped(Path(state_root).resolve().parent.parent,result['file'])
        if actual != expected.resolve():
            raise ValueError('命令原件位置不符或缺失，不能猜测同日文件')
        present=actual.is_file()
        if present:
            from operating_data.activity import record as activity
            activity('file_hash',root=Path(state_root).resolve().parent.parent,
                     size=actual.stat().st_size,ref=digest,use=use or '')
        if present and (actual.stat().st_size != result['bytes'] or file_hash(actual) != digest):
            raise ValueError('已验收文件变化，未采用')
        entry=dict(result,index=index)
        # Only this application can add a local authority reference.
        entry.pop('operating',None)
        if actual!=Path(result['file']).resolve():
            entry['file']=str(actual)
        files.append(entry)
    build=use!='strategy' or explicit_intake
    if use and files and build:
        from operating_data.intake_pool import prepare
        prepare(Path(state_root).resolve().parent.parent,job,files,use,cancel,progress)
    for entry in files:
        actual=Path(entry['file']).resolve()
        choice=None
        if use:
            from operating_data.readers import choose_ax
            choice=choose_ax(Path(state_root).resolve().parent.parent,job,entry['index'],actual,use,
                             progress=progress,cancel=cancel,allow_new=build)
        if not actual.is_file() and (not choice or choice['mode']!='active'):
            raise ValueError('命令原件位置不符或缺失，不能猜测同日文件')
        if choice:
            entry['operating']=choice
    if not files and not allow_empty:
        raise ValueError('本次没有可采用的已验收文件')
    return {'schema': 1, 'command_id': job['id'], 'request': command,
            'context': job['context'], 'sequence': record['sequence'], 'files': files, 'omitted': omitted}


def freeze_manifest(value, folder):
    digest = hashlib.sha256(encoded(value).encode('utf-8')).hexdigest()
    target = Path(folder) / 'manifests' / (value['command_id'] + '-' + digest + '.json')
    if target.exists():
        import json
        if json.loads(target.read_text(encoding='utf-8')) != value:
            raise ValueError('原文件采用清单已变化')
    else:
        atomic_json(target, value)
    return str(target)


def verify_loaded(value, loaded, *, extra_paths=()):
    hashes = loaded['intake']['hashes']
    reports = loaded['intake']['files']
    expected = [item['file'] for item in value['files']]
    if [r['path'] for r in reports] != expected + list(extra_paths):
        raise ValueError('检查后的文件顺序变化，原工作区保留')
    for item, report in zip(value['files'], reports):
        choice=item.get('operating')
        if report.get('operating')!=(choice if choice and choice.get('mode')=='active' else None):
            raise ValueError('原任务采用版本与实际读取不一致，原工作区保留')
        if ('verified_stores' in report and set(report['verified_stores']) != {item['warehouse_code']}):
            raise ValueError('采集文件门店编码与原任务不一致，原工作区保留：'+item['warehouse_code'])
        if report['error'] or hashes.get(item['file']) != item['sha256']:
            raise ValueError('已下载文件未通过原检查或校验值变化，原工作区保留：' + (report['error'] or item['warehouse_code']))
    return loaded
