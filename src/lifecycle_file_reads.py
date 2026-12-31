"""A content-only read pass. Matching, authority, review and commit stay in lifecycle."""
from contextlib import closing
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

import openpyxl
from export_progress import RowProgress
import fulfillment_io_policy as policy
import fulfillment_row_cache as cache
from io_stages import trace, timed
import lifecycle_batch as batch
import lifecycle_io as adapter
import local_io_lanes
import purchase_io as base
from runtime_support import Cancelled, checkpoint


@dataclass(frozen=True)
class Source:
    path: str
    digest: str
    stage: str | None
    index: int
    entry: tuple | None


def _parse(source, raw, cancel):
    path = Path(source.path)
    trace('导入表头与明细视图', source=source.digest[:12], bytes=len(raw), ordinal=source.index)
    opened = [raw, None, None, None]
    try:
        book = opened[1] = openpyxl.load_workbook(BytesIO(raw), read_only=True, keep_links=False)
        info = dict(path=source.path, name=path.name, sha=source.digest, sheets=base.sheet_headers(book))
        adapter.attach_identity(info, book)
        opened[2] = info['identity']
        checkpoint(cancel)
        specs, unknown = batch.automatic_specs(info, source.stage)
        by_stage = {}
        for key, spec in specs:
            by_stage.setdefault(key, []).append(spec)
        scans = [adapter.scan(key, sheets, cancel=cancel, opened=opened) for key, sheets in by_stage.items()]
        trace('原表全量解析', source=source.digest[:12], rows=sum(len(s['rows']) for s in scans),
              sheets=len(specs), ordinal=source.index)
        return dict(scans=scans, unidentified=info if unknown else None,
                    unknown=unknown, sheets=[[s, spec['sheet']] for s, spec in specs])
    finally:
        for book in (opened[1], opened[3]):
            if book is not None:
                book.close()


@timed
def verified_read(source, cancel):
    """Never cache a target, a user's file selection or a partial parse."""
    path = Path(source.path)
    raw = path.read_bytes()
    if base.digest(raw) != source.digest:
        raise ValueError('文件在排队后有变化，请重新读取：'+path.name)
    value = cache.read(source.entry)
    hit = False
    if value is not None:
        hit = True
        for scan in value['scans']:
            scan['files'] = [dict(path=source.path, name=path.name, sha=source.digest)]
            for row in scan['rows']:
                if row['source']['sha'] != source.digest:
                    raise ValueError('已核原表来源不一致，请重新读取')
                row['source']['file'] = path.name
                # Projections from older versions may contain a broken identifier.
                adapter.checked_sku(row['sku'], row)
        trace('复用原表行', source=source.digest[:12], ordinal=source.index,
              rows=sum(len(s['rows']) for s in value['scans']))
    else:
        value = _parse(source, raw, cancel)
    checkpoint(cancel)
    if base.adapter.digest(path) != source.digest:
        raise ValueError('读取期间文件变化：'+path.name)
    if not hit and not value['unknown'] and value['scans']:
        cache.write(source.entry, value)
    return value


@timed
def read_for(database, paths, stage=None, progress=lambda _:None, cancel=None):
    options = policy.current(database)
    if not options.imports:
        return batch.read(paths, stage, progress, cancel)
    sources = list(dict.fromkeys(str(Path(p).resolve()) for p in paths))
    total = len(sources)
    size_limit = 12*cache.MiB
    # A very large or merged file belongs to a single reader. Avoid a large
    # additional process-transfer copy on either side of that boundary.
    try:
        large = any(Path(p).stat().st_size > size_limit for p in sources)
    except OSError:
        large = True
    lanes = 1 if large else local_io_lanes.width(options.lanes, total)
    results = {}
    seen = set()
    def error(i, path, msg):
        results[i] = ([], [{'path':path,'stage':stage,'message':msg}],
                      dict(path=path, name=Path(path).name, status='读取未完成', sheets=[]))

    def work():
        for i, path in enumerate(sources, 1):
            checkpoint(cancel)
            p = Path(path)
            progress(RowProgress(f'核对原表 {i}/{total} · {p.name}', i-1, total))
            try:
                size = p.stat().st_size
                digest = base.adapter.digest(p)
                trace('原表摘要核实', source=digest[:12], ordinal=i, bytes=size)
                if digest in seen:
                    results[i] = ([], [], dict(path=path, name=p.name, status='内容完全重复，未重复读取', sheets=[]))
                    continue
                seen.add(digest)
                entry = cache.address(database, 'lifecycle-automatic',
                                      ['r130.1',openpyxl.__version__], [stage,digest])
                yield Source(path, digest, stage, i, entry), 256*cache.MiB + size*36
            except (OSError, ValueError) as exc:
                error(i, path, str(exc))

    jobs = local_io_lanes.ordered(work(), verified_read, lanes, 'import', cancel, progress, label='导入原表')
    with closing(jobs):
        for source, outcome in jobs:
            path, i = source.path, source.index
            if outcome.error:
                error(i, path, str(outcome.error))
                continue
            value = outcome.value
            checkpoint(cancel)
            try:
                if base.adapter.digest(path) != source.digest:
                    raise ValueError('原件已变化，请重新导入')
                unknown = value['unknown']
                issues = []
                if unknown:
                    issues.append(dict(info=value['unidentified'], stage=stage,
                                       message='工作表未明确识别：'+'、'.join(unknown)))
                docs = [doc for scan in value['scans'] for doc in batch.group_scan(scan)]
                results[i] = (docs, issues,
                              dict(path=path, name=Path(path).name, status='需核对读取范围' if unknown else '已识别',
                                   sheets=[tuple(s) for s in value['sheets']], unidentified=unknown))
            except (OSError, ValueError) as exc:
                error(i, path, str(exc))
            progress(RowProgress(f'原表已核实 {i}/{total} · 正在重新匹配签发依据', i, total))
    documents, issues, files = [], [], []
    for i in range(1, total+1):
        docs, problems, info = results[i]
        documents.extend(docs)
        issues.extend(problems)
        files.append(info)
    checkpoint(cancel)
    return dict(documents=documents, issues=issues, files=files)
