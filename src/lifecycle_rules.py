"""Ordered reconciliation of immutable document facts; no model calculation."""
import copy
from decimal import Decimal
from order_keys import document_version

DOCUMENT_SCHEMA = 2
JST_ORDER = 'jst_order'

RULE = 'sequential-zero-v1'
LABELS = {'value':'已提供', 'zero':'明确填0', 'blank':'空白按0', 'missing':'缺行按0', 'extra':'清单外商品'}

def positive(rows):
    return {r['sku']:{'sku':r['sku'],'name':r['name'],'quantity':r['base_quantity']} for r in rows if r.get('base_quantity') is not None and Decimal(str(r['base_quantity']))>0}

def reconcile(raw_rows, products, pending=False, *, confirmed_zeros=()):
    """Predecessor order first, source-only rows last. Missing source != invented row."""
    original={r['sku']:r for r in raw_rows}
    keys=list(original) if pending else [*products,*[s for s in original if s not in products]]
    rows=[]
    for sku in keys:
        source=original.get(sku); before=products.get(sku,{}).get('quantity')
        if sku in confirmed_zeros:
            before = '0'
        if source is None:
            row={'sku':sku,'name':products[sku].get('name'),'quantity':None,'unit':'库存单位','factor':None,'conversion_basis':None,'base_quantity':'0','amount':None,'currency':'','document_number':raw_rows[0]['document_number'] if raw_rows else '', 'document_date':None,'note':None,'sources':[],'raw_headers':[],'raw_values':[]}
            origin='missing'
        else:
            # Raw cells and ERP columns are retained once in payload.raw_rows.
            # Effective rows retain quantity/source references, not another full
            # copy of the entire source worksheet record.
            row={k:v for k,v in source.items() if k not in ('raw_headers','raw_values','source_order')}
            if row.get('base_quantity') is None:
                row['base_quantity']='0'; origin='blank'
            else:origin='zero' if Decimal(str(row['base_quantity']))==0 else 'value'
        # Direct adoption carries the confirmed numeric zero but also the
        # operator's original blank / omitted provenance for the review.
        if (sku in confirmed_zeros and origin == 'zero'
                and row.get('quantity_origin') in ('blank', 'missing')):
            origin = row['quantity_origin']
        row['quantity_origin']=origin
        row['upstream_quantity']=None if before is None else str(before)
        row['difference']=None if before is None else str(Decimal(str(row['base_quantity']))-Decimal(str(before)))
        row['outside_basis']=not pending and sku not in products and sku not in confirmed_zeros
        row['processing_note']=LABELS[origin]+('；清单外商品' if row['outside_basis'] else '')+('；上游未就绪，仅留存' if pending else '')
        rows.append(row)
    return rows

def basis_token(doc):
    if not doc:
        return None
    version, digest = document_version(doc)
    return {'version': version, 'digest': digest}

def same_basis(a,b):
    return a==b


def document_summary(doc):
    if not doc:return None
    p=doc['payload']
    basis=p.get('basis',{})
    from payment_facts import effective_pending
    extra={}
    if p.get('stage')=='payment':
        if proof:=doc.get('payment_projection'):
            extra['payment_projection']=proof
        if p.get('finance_document') or (doc.get('payment_projection') or {}).get('missing'):
            extra['financial_confirmation']=True
        extra['paid_difference']=(bool(p['finance_document']['differences']) if p.get('finance_document')
                                  else bool(p.get('missing') or p.get('extra') or any(
                                      r.get('difference') and Decimal(r['difference'])!=0 for r in p['rows'])))
    return {'version':doc['version'],'digest':doc['digest'],'schema':p.get('schema',1),'pending':effective_pending(doc),
            **extra,
            'dependencies':basis.get('dependencies',{}),'positive':len(positive(p['rows'])),
            **({'payment_only':True} if basis.get('payment_only') else {})}
