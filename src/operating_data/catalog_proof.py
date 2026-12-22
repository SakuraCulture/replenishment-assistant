"""Proof of a prior equality check against the original catalog.v1 result.

The stored value is a projection checksum and its format. It cannot supply
any product rows. Those must always come from the verified monthly dataset.
"""
from __future__ import annotations

import json
from pathlib import Path
from .audit import ReviewRequired,token
from .storage import json_text,now

TABLE="""CREATE TABLE IF NOT EXISTS catalog_check(
    dataset_id TEXT PRIMARY KEY REFERENCES dataset(id), receipt_sha TEXT NOT NULL, layout TEXT NOT NULL,
    imported_at TEXT NOT NULL, projection_sha TEXT NOT NULL, checked_at TEXT NOT NULL)"""


def checksum(ref,receipt,layout,data):
    return token('catalog.v1',ref,receipt,layout,
                 {k:v for k,v in data.items() if k not in ('source_path','operating')})


def validated(center,ref,receipt,current):
    from .warehouses import projection
    from catalog_sync_validation import candidate
    from portable_assets import resolve
    expected=token({k:v for k,v in receipt.items() if k not in ('source','candidate')},
                   Path(receipt['source']).name,Path(receipt['candidate']).name)
    data=ref['dataset']
    path=resolve(receipt['candidate'],root=center.root)
    source=resolve(receipt['source'],root=center.root)
    if path.is_file():
        original=candidate(receipt,recovered=current)
        current=projection(original,current)
        current['imported_at']=original['imported_at']
        layout=json_text({k:True for k in ('catalog_details','purchase_price_fields') if k in original})
        digest=checksum(ref,expected,layout,current)
        parameters=(expected,layout,current['imported_at'],digest)
        with center.writer('catalog.accept') as db:
            db.execute(TABLE)
            row=db.execute('SELECT receipt_sha,layout,imported_at,projection_sha FROM catalog_check WHERE dataset_id=?',
                           (data,)).fetchone()
            if row and tuple(row)!=parameters:
                raise ReviewRequired('原仓校验版本或回执有变化，未覆盖')
            if not row:
                db.execute('INSERT INTO catalog_check VALUES(?,?,?,?,?,?)',(data,*parameters,now()))
        return current

    if path.exists() or source.exists() or path.is_symlink() or source.is_symlink():
        raise ReviewRequired('校验候选缺失或路径有变，请先核对原任务')
    with center.reader() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='catalog_check'").fetchone():
            raise ReviewRequired('缺少仓资料原校验证据，请先恢复')
        row=db.execute('SELECT receipt_sha,layout,imported_at,projection_sha FROM catalog_check WHERE dataset_id=?',
                       (data,)).fetchone()
    if not row or row[0]!=expected:
        raise ReviewRequired('本次验收回执与当时采用的凭据不符，请先恢复')
    current=projection(json.loads(row[1]),current)
    current['imported_at']=row[2]
    if (checksum(ref,expected,row[1],current)!=row[3]
            or current['revision']!=receipt['revision'] or len(current['items'])!=receipt['rows']):
        raise ReviewRequired('复核仓资料版本、投影与原始验收不一致')
    return current


def check_projection(center,ref,data):
    """Validate the published projection without consulting any source file."""
    with center.reader() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='catalog_check'").fetchone():
            raise ReviewRequired('缺少原仓资料校验记录，请核对版本')
        row=db.execute('SELECT receipt_sha,layout,imported_at,projection_sha FROM catalog_check WHERE dataset_id=?',
                       (ref['dataset'],)).fetchone()
    if (not row or row[2]!=data.get('imported_at')
            or checksum(ref,row[0],row[1],data)!=row[3]):
        raise ReviewRequired('仓资料的已发布版本或观察凭据已变化，未采用')
