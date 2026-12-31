"""Fresh signed files: render privately, publish and register in selection order."""
from contextlib import closing
from dataclasses import dataclass
import os
from pathlib import Path
import tempfile

from export_files import explain_error, sha256
import export_receipts as receipts
from host_admission import MIB
from io_stages import timed, trace
import local_io_lanes
import normal_exports
import normal_orders
from runtime_support import Cancelled, checkpoint
import signed_delivery_files as history
import storage_chunks
from store_consumables import current_codes
import warehouse_execution as execution
import work_repository as wr


@dataclass(frozen=True)
class Request:
    index: int
    path: str
    head: dict
    profile: dict
    temporary: Path


def _profile(head, protection, path):
    return normal_exports.output_profile(head, protection, current_codes(path))


@timed
def render(work, cancel):
    """Open one immutable revision on a fresh read-only connection in this worker."""
    head = work.head
    repo = normal_orders.read_repository(work.path)
    import signed_product_index
    with closing(repo.work.connect()) as db:
        db.execute('BEGIN')
        history.check_order(db, head)
        trace('读取签发仓单', ordinal=work.index)
        order = execution.get_order(repo, head, export_io=True, db=db)
        entry = signed_product_index.index(db, work.path, head)
    if not order or any(order.get(k) != head[k] for k in
                        ('oid', 'revision', 'digest', 'warehouse', 'snapshot_digest', 'store', 'day')):
        raise wr.Conflict('原签发修订不符，未生成替代文件')
    signed_product_index.remember(entry, order)
    restricted = current_codes(work.path)
    protection = work.profile['issued_protection']
    if normal_exports.output_profile(order, protection, restricted) != work.profile:
        raise wr.Conflict('签发文件保护或耗材范围已变化，请按原修订重新核对')
    # The coordinator owns the one host grant. Do not request it again here.
    normal_exports.export(order, work.temporary, cancel, lambda _: None, warehouse=head['warehouse'],
                           resources=None, monthly_new_sheet_editable=False, issued_protection=protection,
                           _lifecycle_template=False, restricted_skus=restricted, _private=True)
    return sha256(work.temporary)


def _reservation(database, head):
    with closing(wr.read_connection(database)) as db:
        if not execution.has_parent(db, head['oid']):
            return 512 * MIB
        _, digest, _, raw = execution.active_snapshot_source(db, head)
        if digest != head['snapshot_digest']:
            raise wr.Conflict('原签发快照已变化，请重新核对')
        size = storage_chunks.require_manifest(raw)['size']
        if type(size) is not int or size < 0:
            raise wr.Conflict('原签发快照大小不可靠')
    return 512 * MIB + 6 * size


def deliver(repo, records, receipt, progress, cancel):
    database = repo.work.path
    protection = receipt['issued_protection']
    total = len(records)
    lanes = local_io_lanes.width(receipt['render_lanes'], total)
    files = receipt['files']
    if not total or len(files) != total:
        raise ValueError('签发文件范围为空或已变化')
    private = set()
    completed = []
    failures = []

    def report(index, stage):
        name = files[index-1]['head']['number']
        progress(f'签发已保存 · {stage} {index}/{total} · 已核验 {len(completed)} 份 · '
                 f'待重试 {len(failures)} 份 · {name}')

    def failed(index, exc):
        item = files[index-1]
        if item['state'] != '待核发布':
            item.update(stage='待按原修订补导', state='未完成')
        item['error'] = explain_error(exc)
        failures.append((item['head']['number'], item['error']))
        receipts.update(database, receipt)
        report(index, '待核')

    def prepare():
        restricted = current_codes(database)
        for index, (_, item) in enumerate(records, 1):
            checkpoint(cancel)
            target = Path(item['path'])
            try:
                head = item['head']
                item['output_profile'] = normal_exports.output_profile(head, protection, restricted)
                if target.exists():
                    raise FileExistsError('同名文件已保留，请通过导出任务与恢复补导到空目录')
                amount = _reservation(database, head)
                fd, name = tempfile.mkstemp(prefix='.sign-' + receipt['id'][:10] + '-',
                                            suffix='.tmp', dir=target.parent)
                os.close(fd)
                temporary = Path(name)
                private.add(temporary)
                yield Request(index, str(database), head, item['output_profile'], temporary), amount
            except (OSError, ValueError, wr.Conflict) as exc:
                failed(index, exc)

    def started(request):
        item = files[request.index-1]
        item.update(stage='制表中', state='正在写出')
        report(request.index, '制表')

    receipt['state'] = '已核实归档，正在制表'
    trace('签发表进入队列', files=total, requested=receipt['render_lanes'], lanes=lanes)
    jobs = local_io_lanes.ordered(prepare(), render, lanes, 'export', cancel, progress,
                                  label='签发表', started=started)
    try:
        with closing(jobs):
            for request, outcome in jobs:
                checkpoint(cancel)
                index = request.index
                item = files[index-1]
                temporary = request.temporary
                try:
                    if outcome.error:
                        raise outcome.error
                    if _profile(item['head'], protection, database) != request.profile:
                        raise wr.Conflict('导出范围已变化，请沿原任务核对')
                    if not outcome.value or sha256(temporary) != outcome.value:
                        raise wr.Conflict('待发布的签发文件已改变，请重新导出原修订')
                    path = history.publish(repo, receipt, item, Path(item['path']), outcome.value,
                                           '签发制表', cancel, temporary=temporary)
                    completed.append(path)
                    trace('导出事件已登记', ordinal=index, task=receipt['id'])
                    report(index, '完成')
                    progress(receipts.progress_summary(receipt))
                except Cancelled:
                    raise
                except Exception as exc:
                    failed(index, exc)
                finally:
                    temporary.unlink(missing_ok=True)
                    private.discard(temporary)
    finally:
        for temporary in private:
            temporary.unlink(missing_ok=True)
    if failures:
        number, reason = failures[0]
        raise RuntimeError(f'{len(completed)} 份已核验，{len(failures)} 份需核对或补导。'
                           f'{number} · {reason}。请从订单跟踪的「导出任务与恢复」接续，勿重新签发。')
    if len(completed) != total or not all(receipts.finished_file(x) for x in files):
        raise RuntimeError('签发已保存，部分文件尚无完整回执，请核对原任务')
    return completed
