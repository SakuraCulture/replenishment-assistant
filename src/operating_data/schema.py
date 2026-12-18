"""Version 1. All paths in the index are relative to the verified settings directory."""
META = (
    "CREATE TABLE odc_meta(owner TEXT NOT NULL,kind TEXT NOT NULL,version INTEGER NOT NULL,"
    "created_at TEXT NOT NULL,PRIMARY KEY(owner,kind))",
)

INDEX_DDL = META + (
    """CREATE TABLE partition(
        month TEXT PRIMARY KEY, partition_id TEXT UNIQUE NOT NULL, path TEXT UNIQUE NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('CREATING','OPEN','SEALED')), created_at TEXT NOT NULL)""",
    """CREATE TABLE intake_event(
        id TEXT PRIMARY KEY,platform TEXT NOT NULL, operation_id TEXT NOT NULL,item TEXT NOT NULL,
        purpose TEXT NOT NULL, account TEXT NOT NULL, scope TEXT NOT NULL,day TEXT NOT NULL,
        observed TEXT NOT NULL, collected TEXT NOT NULL, task TEXT NOT NULL, source_sha TEXT NOT NULL,
        size INTEGER NOT NULL, origin TEXT NOT NULL, identity_sha TEXT NOT NULL, detail TEXT NOT NULL,
        created_at TEXT NOT NULL, UNIQUE(platform,operation_id,item))""",
    "CREATE INDEX event_scope ON intake_event(platform,account,scope,purpose,day,observed)",
    """CREATE TABLE dataset(
        id TEXT PRIMARY KEY, event_id TEXT NOT NULL REFERENCES intake_event(id), month TEXT NOT NULL REFERENCES partition(month),
        content_id TEXT NOT NULL,codec TEXT NOT NULL,parser TEXT NOT NULL, supersedes TEXT REFERENCES dataset(id),
        state TEXT NOT NULL CHECK(state IN ('WAITING','WRITING','CHECKING','READY','REVIEW','DAMAGED')),
        business_sha TEXT,structure_sha TEXT, nrows INTEGER, ncells INTEGER, detail TEXT, proof_sha TEXT,
        created_at TEXT NOT NULL,verified_at TEXT,UNIQUE(event_id,codec,parser))""",
    "CREATE INDEX content_ref ON dataset(month,content_id)",
    """CREATE TABLE operation(
        id TEXT PRIMARY KEY, dataset_id TEXT REFERENCES dataset(id), step TEXT NOT NULL, last_block INTEGER NOT NULL,
        updated TEXT NOT NULL, reason TEXT, proof TEXT)""",
    """CREATE TABLE incident(
        id INTEGER PRIMARY KEY, event_id TEXT, code TEXT NOT NULL, fingerprint TEXT NOT NULL,
        created_at TEXT NOT NULL, UNIQUE(event_id,code,fingerprint))""",
    """CREATE TABLE binding(
        id TEXT PRIMARY KEY, job TEXT NOT NULL, revision TEXT NOT NULL, purpose TEXT NOT NULL,
        scope TEXT NOT NULL, params_sha TEXT NOT NULL, manifest TEXT NOT NULL, digest TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('RESERVED','APPLIED','REVIEW')),
        created_at TEXT NOT NULL, applied_at TEXT, main_op TEXT,
        UNIQUE(job,revision,purpose,scope))""",
    """CREATE TABLE ref(
        binding_id TEXT NOT NULL REFERENCES binding(id), dataset_id TEXT NOT NULL REFERENCES dataset(id),
        ordinal INTEGER NOT NULL, hold TEXT NOT NULL, PRIMARY KEY(binding_id,dataset_id),UNIQUE(binding_id,ordinal))""",
    "CREATE INDEX held ON ref(dataset_id,hold)",
    """CREATE TABLE policy(
        platform TEXT NOT NULL, account TEXT NOT NULL, scope TEXT NOT NULL, purpose TEXT NOT NULL,
        feature TEXT NOT NULL, enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
        PRIMARY KEY(platform,account,scope,purpose,feature)) WITHOUT ROWID""",
    """CREATE TABLE policy_log(
        id INTEGER PRIMARY KEY, platform TEXT NOT NULL, account TEXT NOT NULL, scope TEXT NOT NULL, purpose TEXT NOT NULL,
        feature TEXT NOT NULL, prior INTEGER NOT NULL, enabled INTEGER NOT NULL, actor TEXT NOT NULL,
        reason TEXT NOT NULL, changed_at TEXT NOT NULL)""",
    """CREATE TABLE backfill(
        key TEXT PRIMARY KEY, original_sha TEXT, state TEXT NOT NULL, dataset_id TEXT REFERENCES dataset(id),
        reason TEXT NOT NULL, updated TEXT NOT NULL)""",
    """CREATE TABLE retention(
        id TEXT PRIMARY KEY, dataset_id TEXT NOT NULL REFERENCES dataset(id), relpath TEXT NOT NULL,
        file_key TEXT NOT NULL, sha TEXT NOT NULL, size INTEGER NOT NULL, approvals TEXT,
        status TEXT NOT NULL, updated TEXT NOT NULL)""",
    """CREATE TABLE retention_log(
        seq INTEGER PRIMARY KEY, id TEXT NOT NULL, action TEXT NOT NULL, reason TEXT NOT NULL, at TEXT NOT NULL)""",
)

MONTH_DDL = META + (
    """CREATE TABLE content(
        seq INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL, source_sha TEXT NOT NULL, codec TEXT NOT NULL,
        access_sha TEXT NOT NULL, structure TEXT, structure_sha TEXT, business_sha TEXT, nrows INTEGER,
        ncells INTEGER, complete INTEGER NOT NULL CHECK(complete IN (0,1)), created_at TEXT NOT NULL)""",
    """CREATE TABLE sheet(
        content INTEGER NOT NULL REFERENCES content(seq), n INTEGER NOT NULL, name TEXT NOT NULL,
        visibility TEXT NOT NULL, max_row INTEGER NOT NULL, max_col INTEGER NOT NULL, header INTEGER,
        merges TEXT NOT NULL, columns_json TEXT NOT NULL,PRIMARY KEY(content,n)) WITHOUT ROWID""",
    """CREATE TABLE field(
        content INTEGER NOT NULL REFERENCES content(seq), sheet INTEGER NOT NULL, col INTEGER NOT NULL,
        name TEXT, occurrence INTEGER NOT NULL, mapping TEXT, PRIMARY KEY(content,sheet,col)) WITHOUT ROWID""",
    """CREATE TABLE source_block(
        content INTEGER NOT NULL REFERENCES content(seq), sheet INTEGER NOT NULL, block INTEGER NOT NULL,
        first_row INTEGER NOT NULL,last_row INTEGER NOT NULL, nrows INTEGER NOT NULL, ncells INTEGER NOT NULL,
        business_sha TEXT NOT NULL, bytes INTEGER NOT NULL, data BLOB NOT NULL,
        PRIMARY KEY(content,sheet,block)) WITHOUT ROWID""",
    """CREATE TABLE source_row(
        content INTEGER NOT NULL REFERENCES content(seq), sheet INTEGER NOT NULL, row_no INTEGER NOT NULL,
        block INTEGER NOT NULL,row_sha BLOB NOT NULL,disposition TEXT NOT NULL,
        sku TEXT, stock TEXT,sales TEXT, inbound TEXT, PRIMARY KEY(content,sheet,row_no)) WITHOUT ROWID""",
    "CREATE INDEX fact_lookup ON source_row(content,sku,sheet,row_no)",
    """CREATE VIEW fact AS SELECT content,sheet,row_no,sku,stock,sales,inbound,disposition
       FROM source_row WHERE sku IS NOT NULL""",
)

# Added to the business database only when the first job actually adopts a
# verified version. No change to legacy table layout or user_version.
RECEIPTS = """CREATE TABLE IF NOT EXISTS odc_receipts(
    binding_id TEXT PRIMARY KEY, digest TEXT NOT NULL, job TEXT NOT NULL, revision TEXT NOT NULL,
    purpose TEXT NOT NULL, scope TEXT NOT NULL, main_op TEXT NOT NULL, committed_at TEXT NOT NULL,
    UNIQUE(job,revision,purpose,scope))"""
