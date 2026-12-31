"""Separate an exact read permission from the local materialization choice.

No receipt, directory membership, clock or login is a new read permission.
An omitted switch may only optimize a use already authorized for this key.
"""
from .identity import READERS

OPERATIONS = frozenset({'daily','scheduled','update','strategy','stockout'})


def options(db, access):
    return dict(db.execute("""SELECT feature,enabled FROM policy WHERE
                platform=? AND account=? AND scope=? AND purpose=?""", access.key))


def effective(access, settings):
    flags = {k for k,v in settings.items() if v == 1}
    if 'capture' not in settings and flags & OPERATIONS & READERS[access.purpose]:
        flags.add('capture')
    return flags


def permitted(center, access, use, *, existing=False):
    """An on-demand read concerns this original only, not a historical scan."""
    from .compatibility import read
    with center.reader() as db:
        settings = options(db, access)
        flags = effective(access, settings)
        if read(db,center.owner)[0] or use not in flags or use not in READERS[access.purpose]:
            return False
        return 'capture' in flags and (not existing or settings.get('backfill', 1) == 1)


def inherited(center, access):
    with center.reader() as db:
        settings = options(db, access)
        return 'capture' not in settings and 'capture' in effective(access, settings)
