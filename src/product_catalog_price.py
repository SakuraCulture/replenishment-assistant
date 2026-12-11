"""Warehouse basic sale prices and original procurement evidence."""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext

BASIS_FIELDS = ('库存单位采购价','基础单位采购价','库存单位采购单价')
ITEM_FIELDS = ('采购单价','采购价','单品采购价','整箱采购价','组合商品采购价')
UNIT_FIELDS = ('采购单价单位','采购价单位','采购计价单位','采购单位')
FACTOR_FIELDS = ('每采购单位库存数','采购单位包含库存单位数','每采购单位折合库存单位数量')
CATALOG_FIELDS = (*BASIS_FIELDS, '单品采购价','整箱采购价','组合商品采购价', *UNIT_FIELDS,*FACTOR_FIELDS)
BASIC_SALE_FIELD = '基本售价'
ANY, BOTH, ACTUAL = 'any','both','actual'
RANGES = (('1元以下',0,1), ('1–3元',1,3), ('3–5元',3,5), ('5–10元',5,10),
          ('10–20元',10,20), ('20–50元',20,50), ('50–100元',50,100), ('100元及以上',100,None))
PACK_TYPES = frozenset(('组合商品','组合装','组合','整箱商品','整箱'))


@dataclass(frozen=True, slots=True)
class Price:
    field: str = ''
    raw: str = ''
    unit: str = ''
    price_unit: str = ''
    factor: Decimal | None = None
    amount: Decimal | None = None
    reason: str = ''
    label: str = '采购价'

    @property
    def status(self):
        return 'verified' if self.amount is not None else 'pending' if self.field else 'missing'

    @property
    def caption(self):
        if self.amount is not None:
            unit = f'/{self.unit}' if self.unit else ''
            return f'{format_quantity(self.amount)} 元{unit}'
        if self.field:
            return f'待核 · 原值 {self.raw}'
        return f'缺{self.label}'

    @property
    def source(self):
        if not self.field:
            return f'仓资料未提供{self.label}'
        if self.amount is None:
            return f'{self.field} {self.raw} · {self.reason}'
        basis = self.price_unit or self.unit
        conversion = f' · 1{basis}＝{format_quantity(self.factor)}{self.unit}' if self.factor != 1 else ''
        unit = f'/{basis}' if basis else ''
        return f'{self.field} {self.raw} 元{unit}'+conversion


def fields(record, keys):
    return [(k,str(record[k]).strip()) for k in keys if record.get(k) is not None and str(record[k]).strip()]


def number(value):
    try:
        result = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return result if result.is_finite() and 0 <= result <= 2**53-1 else None


def format_quantity(number):
    # Repeating package conversions are displayed to six decimal places.
    return f'{number:.6f}'.rstrip('0').rstrip('.')


def basic_sale_price(record, unit=''):
    """The selling price of this SKU is the warehouse's basic price as published."""
    value = record.get(BASIC_SALE_FIELD)
    raw = '' if value is None else str(value).strip()
    if not raw:
        return Price(unit=unit, label=BASIC_SALE_FIELD)
    amount = number(raw)
    if amount is None:
        return Price(BASIC_SALE_FIELD, raw, unit, reason='基本售价须为有效的非负数', label=BASIC_SALE_FIELD)
    return Price(BASIC_SALE_FIELD, raw, unit, unit, Decimal(1), amount, label=BASIC_SALE_FIELD)


def resolve_purchase(record, unit, site_unit, *, identity_issue=''):
    candidates = next((values for group in (BASIS_FIELDS,ITEM_FIELDS[:2],*( (f,) for f in ITEM_FIELDS[2:]))
                       if (values:=fields(record,group))),[])
    if not candidates:
        return Price(unit=unit)
    field, raw = candidates[0]
    def pending(reason, price_unit=''):
        return Price(field,raw,unit,price_unit,reason=reason)

    amounts = {number(value) for _,value in candidates}
    if None in amounts or len(amounts)!=1:
        return pending('采购价无效或同口径字段不一致')
    if identity_issue or not unit:
        return pending(identity_issue or '库存单位待核')
    if site_unit and site_unit != unit:
        return pending('本仓单位与商品库存单位不一致')
    amount, = amounts
    declared = {value for _,value in fields(record,UNIT_FIELDS)}
    if field in BASIS_FIELDS:
        return Price(field,raw,unit,unit,Decimal(1),amount)
    if field == '整箱采购价':
        declared.add('箱')
    if len(declared)>1:
        return pending('计价单位字段冲突')
    if declared:
        price_unit, = declared
    elif field in ('采购单价','采购价','单品采购价') and site_unit and str(record.get('商品属性') or '').strip() not in PACK_TYPES:
        # The report ties its unit price and unit to the same SKU row.
        price_unit = site_unit
    else:
        return pending('原采购价未留存计价单位')
    if price_unit == unit:
        return Price(field,raw,unit,price_unit,Decimal(1),amount)
    factors = {number(value) for _,value in fields(record,FACTOR_FIELDS)}
    if price_unit in ('箱','整箱') and site_unit==unit and (value:=record.get('标准装箱数量')) not in (None,''):
        factors.add(number(value))
    if len(factors)!=1 or None in factors or Decimal(0) in factors:
        return pending('缺少一致的采购包装到库存单位换算',price_unit)
    factor, = factors
    if factor != factor.to_integral_value():
        return pending('采购包装中的库存单位数量待核',price_unit)
    return Price(field,raw,unit,price_unit,factor,amount/factor)


def matches(price, bounds, state='', high_open=False):
    if state:
        return price.status == state
    low, high = (number(v) if v is not None else None for v in bounds)
    if low is None and high is None:
        return True
    amount = price.amount
    return (amount is not None and (low is None or amount>=low)
            and (high is None or (amount<high if high_open else amount<=high)))


def valuation(bounds, price):
    low, high = bounds
    return (
        '未设置' if low is None else '暂不可计算' if price.amount is None else money(Decimal(str(low))*price.amount),
        '未限制' if high is None else '暂不可计算' if price.amount is None else money(Decimal(str(high))*price.amount),
    )


def money(amount):
    with localcontext() as context:
        context.prec = max(28,amount.adjusted()+6)
        return f'¥{amount.quantize(Decimal(".01"),rounding=ROUND_HALF_UP):,.2f}'


def short_warehouse(warehouse):
    return warehouse.removesuffix('仓')
