"""Supply diagnostics for daily operations. Aggregate comparable SKU rows before division."""
from decimal import Decimal

ZERO = Decimal(0)
FIELDS = (
    ('demand', '全部有效运营需求'), ('known', '已核需求'), ('pending', '待核需求'),
    ('allocated', '已核实际分配'), ('met', '逐款满足'), ('gap', '供应缺口'),
    ('extra', '超需求分配'), ('coverage', '已核需求覆盖率'),
    ('ratio', '仓库分配数量比率'), ('rate', '仓库需求满足率（可比）'))
RATES = {'coverage', 'ratio', 'rate'}
MODES = ('quantity', 'skus', 'value')


def summary(rows):
    # One position per order, warehouse and SKU. A box increment in a different
    # store or SKU may never satisfy a shortage elsewhere.
    totals = {k:{field:ZERO for field,_ in FIELDS} for k in MODES}
    pending_lines = missing_prices = comparable = eligible = 0
    admission_pending = excluded = no_demand_basis = 0
    for row in rows:
        if row['scope'] != '纳入':
            if row['scope']=='待核':admission_pending += 1
            else:excluded += 1
            continue
        if not row['valid'].get('operations'):
            no_demand_basis += 1
            continue
        demand = row['quantities']['operations']
        if demand is None or demand < 0:
            no_demand_basis += 1
            continue
        eligible += 1
        raw = row['quantities'].get('allocation')
        trusted = row['valid'].get('allocation') and raw is not None and raw >= 0
        price = row.get('price')
        if not trusted:
            pending_lines += int(demand > 0)
            missing_prices += int(demand > 0 and price is None)
        else:
            comparable += 1
        for mode in MODES:
            d, a = demand, raw if trusted else ZERO
            if mode == 'skus':
                d, a = Decimal(int(d > 0)), Decimal(int(a > 0))
            values = dict(demand=d, pending=ZERO if trusted else d)
            if trusted:
                values.update(known=d, allocated=a, met=min(a,d), gap=max(d-a,ZERO), extra=max(a-d,ZERO))
            sums = totals[mode]
            for field, q in values.items():
                if mode=='value' and q:
                    if price is None:
                        sums[field] = None
                        continue
                    q *= price
                if sums[field] is not None:
                    sums[field] += q
    for sums in totals.values():
        for field in list(sums):
            if not eligible or not comparable and field not in ('demand','pending','known'):
                sums[field] = None
        for name, numerator, denominator in (('coverage','known','demand'), ('ratio','allocated','known'), ('rate','met','known')):
            x,y = sums[numerator], sums[denominator]
            sums[name] = x/y if y and x is not None else None
    return dict(totals,pending_lines=pending_lines,missing_prices=missing_prices,
                admission_pending=admission_pending,excluded=excluded,no_demand_basis=no_demand_basis)


def scope_caption(stats):
    return (f"未纳入有效运营需求　准入待核 {stats['admission_pending']} 款次 · "
            f"规则排除 {stats['excluded']} 款次 · 运营依据未齐 {stats['no_demand_basis']} 款次")


def caption(stats, mode, *, units=()):
    def fmt(value, rate=False):
        if value is None:
            return '待核' if not rate else '—'
        return f'{value:.2%}' if rate else f'{value:,.2f}'.rstrip('0').rstrip('.')
    v = stats[mode]
    unit = ' ' + units[0] if len(units)==1 and units[0]!='单位未留存' else '（多单位）' if len(units)>1 else ''
    label = {'quantity':'数量','skus':'店仓单商品款次','value':'签发价货值'}[mode]
    return (f"{label}　已核需求覆盖率 {fmt(v['coverage'],True)}　分配数量比率 {fmt(v['ratio'],True)}　"
            f"可比需求满足率 {fmt(v['rate'],True)}　缺口 {fmt(v['gap'])}　超需求 {fmt(v['extra'])}\n"
            f"分配待核 {stats['pending_lines']} 款次　对应需求 {fmt(stats['quantity']['pending'])}{unit}　"
            f"需求货值 {fmt(stats['value']['pending'])} 元　缺价 {stats['missing_prices']} 款次\n"
            +scope_caption(stats))
