"""Known stage metrics for the order dashboard and the order workbook.

build_facts emits one fact per warehouse order and SKU. Across orders even the
same SKU represents separate decisions. No later stage fills an earlier one.
"""
from decimal import Decimal, InvalidOperation

from runtime_support import checkpoint

STAGES = ('model', 'signed', 'return', 'operations', 'payment', 'receipt')
STAGE_LABELS = ('模型建议量', '签发量', '门店回传量', '运营回传量', '实际下单量', '实际收货量')
PENDING = '待核'
NOT_APPLICABLE = '不适用'


def finite_number(value):
    if value is None or isinstance(value, bool) or value == '':
        return None
    try:
        value = value if isinstance(value, Decimal) else Decimal(str(value))
        return value if value.is_finite() else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def number(value):
    value = finite_number(value)
    return value if value is not None and value >= 0 else None


def quantity(row, stage):
    return number(row.get('quantities', {}).get(stage)) if row.get('valid', {}).get(stage) else None


def group_key(row):
    group = row.get('group')
    return group if group in ('必采', '非必采') else '属性待核'


class StageTotals:
    def __init__(self):
        self.quantity = [None] * len(STAGES)
        self.value = [None] * len(STAGES)
        self.skus = [None] * len(STAGES)
        self.missing = [0] * len(STAGES)
        self.missing_value = [0] * len(STAGES)

    def add(self, row):
        scope = row.get('scope')
        if scope == '排除':
            return
        price = number(row.get('price'))
        for i, stage in enumerate(STAGES):
            q = quantity(row, stage) if scope == '纳入' else None
            if q is None:
                if row.get('states', {}).get(stage) != '无需此环节':
                    self.missing[i] += 1
                    self.missing_value[i] += 1
                continue
            self.quantity[i] = (self.quantity[i] or 0) + q
            self.skus[i] = (self.skus[i] or 0) + int(q > 0)
            if q == 0:
                if self.value[i] is None:
                    self.value[i] = Decimal(0)
            elif price is None:
                self.missing_value[i] += 1
            else:
                self.value[i] = (self.value[i] or 0) + q * price

    def merge(self, other):
        for field in ('quantity', 'value', 'skus', 'missing', 'missing_value'):
            sums = getattr(self, field)
            for i, v in enumerate(getattr(other, field)):
                if v is not None:
                    sums[i] = (sums[i] or 0) + v

    def pending(self, kind):
        return self.missing_value if kind == 'value' else self.missing

    def get(self, kind):
        return [v if v is not None else PENDING if pending else NOT_APPLICABLE
                for v, pending in zip(getattr(self, kind), self.pending(kind))]


def combine(groups):
    totals = StageTotals()
    for group in groups:
        totals.merge(group)
    return totals


def display_index(rows, cancel=None):
    """Aggregate once off the UI thread. Switching metrics never rescans SKUs."""
    orders = {}
    for row in rows:
        checkpoint(cancel)
        key = (row['store'], row['warehouse'], row['order'])
        groups = orders.setdefault(key, {})
        group = group_key(row)
        if group not in groups:
            groups[group] = StageTotals()
        groups[group].add(row)
    index = {(): {}}
    for key, groups in orders.items():
        checkpoint(cancel)
        index[key] = groups
        for prefix in ((), key[:1], key[:2]):
            target = index.setdefault(prefix, {})
            for group, metrics in groups.items():
                if group not in target:
                    target[group] = StageTotals()
                target[group].merge(metrics)
    for groups in index.values():
        groups['ALL'] = combine(groups.values())
    return index
