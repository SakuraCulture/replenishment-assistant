"""Local rollback fence. It is not a platform retry or an old-format conversion."""
from __future__ import annotations

from .audit import ReviewRequired,token
from .storage import now

TABLE="""CREATE TABLE IF NOT EXISTS fallback_log(
    seq INTEGER PRIMARY KEY, active INTEGER NOT NULL CHECK(active IN (0,1)),
    actor TEXT NOT NULL, reason TEXT NOT NULL, stamp TEXT NOT NULL, proof TEXT NOT NULL)"""


def read(db,owner):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='fallback_log' AND type='table'").fetchone():
        return False,None
    row=db.execute('SELECT * FROM fallback_log ORDER BY seq DESC LIMIT 1').fetchone()
    if not row or row[-1]!=token(owner,*list(row[:-1])):
        raise ReviewRequired('兼容模式记录不全，请先恢复经营资料索引')
    return bool(row[1]),row[0]


def status(center):
    with center.reader() as db:
        return read(db,center.owner)


def switch(center,expected,enable,actor,reason):
    if type(enable) is not bool or not actor.strip() or not reason.strip():
        raise ReviewRequired('请填写经办人和切换依据')
    with center.writer('compatibility') as db:
        active,n=read(db,center.owner)
        if (active,n)!=expected:
            raise ReviewRequired('兼容模式已由其他窗口更改，请刷新核对')
        if active==enable:
            return n
        db.execute(TABLE)
        values=[(n or 0)+1,int(enable),actor.strip(),reason.strip(),now()]
        db.execute('INSERT INTO fallback_log VALUES(?,?,?,?,?,?)',(*values,token(center.owner,*values)))
    return values[0]


def permits(center,access,use,ref):
    """Bypass an intake switch only for a previously adopted, unchanged input.

    New pickers, collectors and new stock previews always check features()
    directly. Reserved, failed or unacknowledged intents confer no access.
    """
    flags=center.features(access)
    if use in flags:
        return True
    if 'compatibility' not in flags or use not in ('daily','scheduled','update','allocation'):
        return False
    from .publication import verify_receipt
    with center.reader() as db:
        ids=[r[0] for r in db.execute("""SELECT b.id FROM ref r JOIN binding b ON r.binding_id=b.id
                   WHERE r.dataset_id=? AND b.purpose=? AND b.state='APPLIED' AND r.hold='业务冻结'
                     AND (b.job LIKE 'draft:%' OR b.job LIKE 'issue:%' OR b.job LIKE 'scheduled:%'
                          OR b.job LIKE 'allocation:%')
                   ORDER BY b.applied_at DESC""",(ref['dataset'],use))]
    for key in ids:
        item=verify_receipt(center.root/'workbench.sqlite3',key)
        if item.purpose==use and ref in item.refs:
            return True
    return False
