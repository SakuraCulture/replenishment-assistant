"""Preview a selected import range through either document preparation path."""
import lifecycle_batch
import payment_matching
from lifecycle_stages import TITLES


def prepare(path, documents, scope, payment_index, source_company, remember,
            progress=lambda _: None, cancel=None):
    """Build the existing plan. Confirmation and commit remain separate."""
    if payment_index:
        return payment_matching.prepare(
            path, documents, scope, payment_index, source_company, remember, progress, cancel,
        )
    from operations_rework import impact
    plan = lifecycle_batch.prepare(path, documents, scope, progress, cancel)
    return impact(path, plan, progress, cancel)


def review_scope(plan, documents, excluded):
    """Count the full saved batch and report opted-out sources in input order."""
    omitted = [str(item.get('path') or item['info']['name']) + '：' + item['message']
               for item in excluded]
    omitted.extend(
        doc['scan']['files'][0]['name'] + ' / ' + TITLES[doc['scan']['stage']]
        for doc in documents if not doc['selected']
    )
    omitted.extend(item['head']['number']+' · 需先核对原业务' for item in plan.get('operations_effects', ()) if item['held'])
    from aoxiang_payment_preflight import payment_row_status
    pending = sum(
        payment_row_status(p)[0] == 'PAYMENT_PENDING' if p['stage'] == 'payment' else p['payload']['pending']
        for p in plan['plans']
    )
    return len(plan['plans']), pending, omitted
