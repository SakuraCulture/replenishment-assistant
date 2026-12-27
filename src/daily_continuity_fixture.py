"""Closed, synthetic platform transports for --daily-continuity-smoke only."""
import json
import os
from pathlib import Path
import sqlite3
import threading
from contextlib import closing

from aoxiang_directory import atomic_json, file_hash
from aoxiang_ui_common import component_root
from catalog_sync_client import ComponentError
from order_redo_platform_fixture import Ax, load
from platform_import_manual_fixture import JstManual


RECOVERY_CASES={'io-cut','io-repeat','restart','allocate-kill','load-kill','publish-kill','alloc-pause','alloc-change',
                'alloc-stock','order-restart','receipt-rollback','ax-restart','alloc-ready','alloc-evidence'}


def validate(win, root, phase):
    spec = load(root/'qa-daily-87.json')
    sample = root/'sample'
    paired=(spec.get('scenario')=='draft-race' and phase in ('left','right','reader')
            and (root/'exercise-result.json').is_file() and load(root/'exercise-result.json').get('passed') is True)
    overlap=(spec.get('scenario')=='work-overlap' and phase in ('heavy-sd','heavy-hb','compute')
             and (root/'exercise-result.json').is_file() and load(root/'exercise-result.json').get('passed') is True)
    if ((phase not in ('exercise','recover') and not paired and not overlap) or spec['case']!='daily-continuity'
            or spec.get('live_platform') is not False or spec.get('synthetic') is not True
            or any(Path(os.environ[k]).resolve() != root/v for k,v in (
                ('LOCALAPPDATA','local'),('APPDATA','roaming'),('REPLENISHMENT_DATA_DIR','settings')))
            or Path(win.work_repository.path).resolve() != root/'settings/workbench.sqlite3'
            or (root/(phase+'-result.json')).exists()
            or file_hash(sample/'frozen.json') != spec['frozen_sha256']):
        raise ValueError('仅限独立合成样本目录')
    data = load(sample/'frozen.json')
    stores = {r['store'] for r in data['orders'].values()}
    capacity=((spec.get('prep_probe') and spec['mode']=='scheduled') or
              (spec.get('manual_probe') in (1,2,4,'auto') and spec['mode']=='manual'
               and spec.get('scenario')=='draft-race' and phase=='exercise'))
    # Only the independently frozen 120-store, 180-order local acceptance set.
    # Never change the limit for ordinary files, recovery jobs or connected accounts.
    if (spec.get('io_capacity') is True and spec['scenario']=='clean' and phase=='exercise'
            and spec['mode'] in ('manual','scheduled') and data['stores']==120
            and spec['frozen_sha256']=='9a108788281e2257150df6ec7ee80c4260427ce803a24682fab2d4895c35b15a'
            and len(data.get('orders',{}))==180 and len(data['hashes'])==123):
        capacity=True
    if stores != {f'QA87{n+1:03d}' for n in range(data['stores'])} or not 1 <= len(stores) <= (120 if capacity else 40):
        raise ValueError('非隔离门店')
    for name, digest in data['hashes'].items():
        if spec.get('odc',{}).get('absent') and name.startswith(('sales/','catalogs/')):
            from operating_acceptance import verify_absent
            verify_absent(root,spec,sample,name,digest)
            continue
        if not (sample/name).resolve().is_relative_to(sample) or file_hash(sample/name) != digest:
            raise ValueError('原样本变化')
    with closing(sqlite3.connect(win.work_repository.path.resolve().as_uri()+'?mode=ro',uri=True)) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='normal_orders'").fetchone():
            saved = {r[0] for r in db.execute('SELECT DISTINCT store FROM normal_orders')}
            if overlap and (stores!={'QA87001'} or saved!=stores):
                raise ValueError('须为隔离多窗任务的原签发记录')
            history=spec.get('prior_sha256') and spec['scenario'] in ('alloc-one','alloc-except')
            if history:
                if (file_hash(root/'qa-history/verified.json')!=spec['prior_sha256']
                        or db.execute("SELECT 1 FROM normal_orders WHERE oid NOT LIKE 'qa-profile-QA87%'").fetchone()
                        or db.execute("SELECT 1 FROM jst_auto_orders WHERE stage<>'PREVIEWED' OR internal IS NOT NULL").fetchone()):
                    raise ValueError('历史样本须为只预览的隔离订单')
            if saved and ((phase=='exercise' and not history) or paired or saved != stores):
                raise ValueError('已有非本轮数据')
    if phase=='recover' and (spec['scenario'] not in RECOVERY_CASES or not (root/'exercise-result.json').exists()):
        raise ValueError('仅可恢复本组断点样本')
    return spec, data


class Jst(JstManual):
    scheduled_waiting = False

    def __init__(self, root, scenario, count, phase):
        super().__init__(root/'component')
        self.scenario = scenario
        self.snapshot = root/'jst-originals.json'
        self.stock = {'河北仓':17,'山东仓':12} if count == 1 else {'河北仓':20000,'山东仓':20000}
        self.blocked = set()
        self.unblock = False
        self.drop_import_response = scenario == 'unknown'
        if phase == 'recover' and self.snapshot.is_file():
            self.orders = load(self.snapshot)

    def acquire_wait(self, warehouses, cancel, progress):
        return self.acquire()

    def order(self, action, spec, args):
        if action == 'order.preview' and self.scenario == 'partial' and not self.unblock:
            key = spec['online']
            if key in self.blocked or len(self.blocked)<5:
                self.blocked.add(key)
                raise ComponentError('PREVIEW_CHANGED','隔离异常：原平台预览暂不可用')
        if action == 'order.import' and self.orders:
            self.drop_import_response = False
        return super().order(action, spec, args)

    def ship(self):
        for record in self.orders.values():
            record['native_status'] = '发货中(打单拣货)'
        atomic_json(self.snapshot, self.orders)


class Aoxiang(Ax):
    def __init__(self, root, spec, orders, phase):
        component = component_root()
        file = root/'sample/purchase-template.xlsx'
        contract = load(component/'assets/purchase-import-template-contract.json')
        template = dict(status='SUPPORTED',contractVersion=contract['version'],schema=contract['schema'],
                        sha256=file_hash(file),file=str(file),uiProductLimit=None,
                        identity=dict(accountId='A',merchantCode='M'),attemptId='isolated-87',
                        recordFile=str(root/'isolated-template.json'))
        atomic_json(template['recordFile'],template)
        stores = {row['store']:row['name'] for row in orders.values()}
        config = dict(configured=True,enabled=True,purchase_pipeline=True,purchase_rebuild=True,
                      account_binding=dict(account_id='A',merchant_code='M'),store_mapping_version='mapping-1',
                      targets=[dict(buyerWarehouseCode=k,displayName=v) for k,v in stores.items()])
        super().__init__(root, dict(ax_config=config,template=template), component, phase)
        self.scenario = spec['scenario']
        self.hold = self.scenario in ('receipt-wait','receipt-rollback')
        self.interrupted = False
        self.delayed = threading.Event()
        self.proceed = threading.Event()

    def request(self, action, **args):
        key = args.get('purchase_id')
        if action=='purchase.start' and self.scenario=='parallel' and not self.delayed.is_set():
            self.delayed.set()
            if not self.proceed.wait(145):
                raise TimeoutError('隔离测试中第一批未放行')
        if action=='receipt.synced':
            self.data['warehouse'] = self.state['records'][key]['basis']['warehouse']
        if self.hold and action in ('receipt.status','receipt.start'):
            self.calls.append([action,key])
            item = self.state['receipts'][key]
            return dict(id=key,state='IDLE',active=False,terminal=False,scope=item['scope'],
                        basis=item['basis'],summary={'status':'待提交'})
        response = super().request(action, **args)
        if action=='purchase.submit' and self.scenario in ('unknown','no-id') and not self.interrupted:
            from aoxiang_client import ComponentError as AxError
            self.interrupted = True
            if self.scenario=='no-id':
                record = self.state['records'][key]
                self.lost = (key,record['taskId'])
                record.update(taskId=None,state='SUBMISSION_UNKNOWN')
                self.persist(record)
            raise AxError('RESPONSE_UNKNOWN','隔离异常：平台受理后回执通道中断')
        return response

    def publish_late_reply(self):
        key, task = self.lost
        record = self.state['records'][key]
        record.update(taskId=task,state='ACCEPTED')
        self.persist(record)
