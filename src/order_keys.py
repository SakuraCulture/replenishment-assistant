"""Identity components shared by warehouse orders and lifecycle documents."""


def warehouse_revision(head):
    """One warehouse's source signing revision, not its allocation revision."""
    return (head['oid'], head['revision'], head['warehouse'])


def execution_reference(head):
    # Keep references flat for the JSON boundary of the archive worker.
    base = (head['oid'], head['warehouse'], head['revision'], head.get('digest'), head.get('execution_epoch'))
    return base + (head['demand_basis'],) if 'demand_basis' in head else base


def selected_reference(head, refs):
    # Historical handoffs contain only the signing identity. They remain
    # readable. A stamped selection must match in full, including known absence.
    if refs is None:
        return True
    ref = execution_reference(head)
    return ref in refs or (len(ref) == 6 and ref[:5] in refs)


def demand_basis(returned, operations):
    """Version + content of the two mutable decisions, including missing docs."""
    def stamp(doc):
        return f"{doc['version']}/{doc['digest']}" if doc else '-'
    return stamp(returned) + '|' + stamp(operations)


def current_demand_basis(db, head):
    from lifecycle_store import latest_version
    def effective(stage):
        row = latest_version(db, head, stage, effective=True)
        return dict(version=row[0], digest=row[1]) if row else None
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='lifecycle_versions'").fetchone():
        return demand_basis(None, None)
    return demand_basis(effective('return'), effective('operations'))


def validate_demand_basis(db, head):
    if 'demand_basis' in head and head['demand_basis'] != current_demand_basis(db, head):
        from work_repository import Conflict
        raise Conflict(f"{head.get('number', head['oid'])} · {head['warehouse']} 回传或运营签发已更新，请刷新并重新核对本仓单。")


def expected_current_revision(head):
    """Current revision captured at selection in the head's own scope."""
    return head.get('current_revision', head['revision'])


def document_version(document):
    """Version and digest of the same document, independent of signing."""
    return (document['version'], document['digest'])
