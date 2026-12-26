"""Content-addressed original files, independent of immutable calculation payloads."""
import hashlib,os,tempfile
from pathlib import Path
import work_repository as wr
from runtime_support import checkpoint
from workbench_writer import transaction

def capture(dbpath,path,expected,progress=lambda _:None,cancel=None):
    from portable_assets import resolve
    path=Path(path);checkpoint(cancel)
    progress('留存原始文件：'+path.name)
    # Wait on this exact write if a reader delays COMMIT. Never reopen or
    # re-import the source as a way of obtaining a fresh transaction.
    with resolve(path,root=Path(dbpath).parent).open('rb') as source, transaction(
            dbpath, cancel, create=True, operation='source_archive.capture', progress=progress) as db:
        db.execute('CREATE TABLE IF NOT EXISTS source_files(sha TEXT PRIMARY KEY,name TEXT NOT NULL,saved TEXT NOT NULL,content BLOB NOT NULL)')
        size=os.fstat(source.fileno()).st_size
        exists=db.execute('SELECT 1 FROM source_files WHERE sha=?',(expected,)).fetchone()
        digest=hashlib.sha256()
        def copy(target=None):
            for data in iter(lambda:source.read(1024**2),b''):
                checkpoint(cancel);digest.update(data)
                if target is not None:target.write(data)
        if exists:
            copy()
        else:
            row=db.execute('INSERT INTO source_files VALUES(?,?,?,zeroblob(?))',(expected,path.name,wr.now(),size)).lastrowid
            with db.blobopen('source_files','content',row) as blob:copy(blob)
        if digest.hexdigest()!=expected:raise ValueError('原文件在校验后变化，未更新资料：'+path.name)
        checkpoint(cancel)
    return expected

def read(db,digest):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='source_files'").fetchone():return None
    row=db.execute('SELECT name,content FROM source_files WHERE sha=?',(digest,)).fetchone()
    if row and hashlib.sha256(row[1]).hexdigest()!=digest:raise ValueError('原文件快照校验失败')
    return row

def export(db,digest,path,cancel=None):
    row=read(db,digest)
    if not row:raise ValueError('历史原文件未留存')
    target=Path(path);fd,tmp=tempfile.mkstemp(dir=target.parent,prefix='.source-')
    try:
        with os.fdopen(fd,'wb') as f:f.write(row[1])
        checkpoint(cancel);os.link(tmp,target)
    finally:Path(tmp).unlink(missing_ok=True)
    return str(target)

def retained_import(fn,args,result,dbpath,progress,cancel):
    """Called in the existing import worker after validation, before UI adoption."""
    import batch_service,warehouse_catalog,new_product_focus,priority_list
    files={}
    if fn is batch_service.load:
        files=(result.get('intake') or {}).get('hashes',{})
        from manual_reads import deferred
        if files and deferred(result):
            # Upgrade backup precedes both the first retained binary and the
            # first manual snapshot. Never copy a growing batch under a lock.
            from storage_chunks import backup_before_write
            backup_before_write(dbpath,progress,cancel=cancel)
    elif fn is warehouse_catalog.import_catalog:files={result['source_path']:result['source_sha256']}
    elif fn is new_product_focus.import_list:files={result['source_path']:result['source_sha256']}
    elif fn is priority_list.import_profile:
        # JSON backup carries the old Excel hash, so verify against its own bytes.
        p=Path(args[0]);files={str(p):hashlib.sha256(p.read_bytes()).hexdigest() if p.suffix.lower()=='.json' else result['source_sha256']}
    reports={f['path']:f for f in (result.get('intake') or {}).get('files',[])} if fn is batch_service.load else {}
    for path,digest in files.items():
        if reports.get(path,{}).get('operating'):
            from operating_data.readers import retain
            retain(dbpath,path,digest,reports[path],progress,cancel)
        else:
            capture(dbpath,path,digest,progress,cancel)
