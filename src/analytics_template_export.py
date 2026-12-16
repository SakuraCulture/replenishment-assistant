"""The two audited order-analysis layouts, using the native streaming writer.

Only frozen projection rows are read.  No catalog, source file, database, or
platform lookup is performed here.  Formula caches may be streamed to an OOXML
packager by setting ``book._analytics_formula_cache(name, coordinate, value)``.
Openpyxl alone does not persist cached formula results.
"""
from collections import OrderedDict
from dataclasses import dataclass
from decimal import Decimal
import warnings
import purchase_facts

from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.filters import AutoFilter
from openpyxl.worksheet.table import Table, TableColumn, TableStyleInfo

from analytics_identifiers import HEADERS as ID_HEADERS, cells as identifier_cells
from analytics_stage_totals import (
    STAGES, STAGE_LABELS, NOT_APPLICABLE, PENDING, StageTotals, combine, group_key,
    finite_number as _finite_number, number as _number, quantity as _quantity,
)
from export_progress import rows as row_progress
from runtime_support import checkpoint
import analytics_lifecycle_scope as lifecycle_scope

NOT_RETAINED = '未留存'
ZERO_BASE = '基数为0'
_NUMBER_TYPES = (Decimal, int, float)
_METRIC_LABELS = (NOT_RETAINED, PENDING, NOT_APPLICABLE, ZERO_BASE)
DISPLAY_NOTE = ('0或0.0%表示已知为零。未留存表示缺少原字段。待核表示依据未齐。'
                '不适用表示无需此环节。基数为0时无法计算比率。')
STAGE_COLUMNS = 'GIKMOQ'
PENDING_COLUMNS = 'HJLNPR'
COMPARABLE_COLUMNS = ('AA', 'AB')
PENDING_FORMAT = '#,##0" 款待核";[Red]-#,##0;"0 款待核"'
ALLOCATION_RATE = '仓库分配数量比率'
RATE_LABELS = ('签发率', '门店回传率', '运营修正率', '实际确认率',
               ALLOCATION_RATE, '实际收货率', '模型建议履行率', '补货建议履行率')
RATE_PAIRS = (('signed', 'model'), ('return', 'signed'), ('operations', 'return'), ('operations', 'signed'),
              ('allocation', 'operations'), ('receipt', 'payment'), ('receipt', 'model'), ('receipt', 'signed'))
ALLOCATION_HEADERS = ('分配时采用的仓可用库存', '本单分配前余额', '实际分配量', '缺口原因')
ALLOCATION_BASE_HEADERS = ('可比运营回传', '可比分配')
STAGE_TITLES = {**dict(zip(STAGES, STAGE_LABELS)), 'allocation': ALLOCATION_HEADERS[2]}
SUMMARY_HEADERS = ['订单日期', '订单编号', '门店', '供货仓', '必采状态', '订单状态',
                   *(field for label in STAGE_LABELS for field in (label, label[:-1] + '待核款数')),
                   *RATE_LABELS, *ALLOCATION_BASE_HEADERS, *ID_HEADERS[1:]]
RETIRED_HEADER = '是否淘汰品'
DETAIL_HEADERS = ['订单编号', '门店', 'SKU编码', '商品名称', '订单状态',
                  *STAGE_LABELS[:4], *ALLOCATION_HEADERS, *STAGE_LABELS[4:], *RATE_LABELS, '统一计价单价',
                  '模型建议货值', '签发货值', '门店回传货值', '运营回传货值', '实际下单货值', '实际收货货值',
                  '订单日期', '供货仓', '必采状态', '商品条码', '三级类目', '供货状态',
                  '门店现货', '近30天销量', '门店在途', '目标持有量', '箱规数', '最低持有量',
                  '门店补货建议更新时间', '签发参考仓库存', '供货商', RETIRED_HEADER, *ID_HEADERS[1:]]
INTEGER, MONEY, PERCENT = '#,##0', '#,##0.00', '0.0%'
_FONT = 'Microsoft YaHei'
_STYLES = {
    'body': (Font(name=_FONT, size=10, color='FF263648'), PatternFill('solid', fgColor='FFFFFFFF')),
    'even': (Font(name=_FONT, size=10, color='FF263648'), PatternFill('solid', fgColor='FFF3F6FA')),
    'all': (Font(name=_FONT, size=10, color='FF263648', bold=True), PatternFill('solid', fgColor='FFEAF1F8')),
    'title': (Font(name=_FONT, size=16, color='FF233B59', bold=True), PatternFill()),
    'note': (Font(name=_FONT, size=10, color='FF263648'), PatternFill()),
    'header': (Font(name=_FONT, size=10, color='FFFFFFFF', bold=True), PatternFill('solid', fgColor='FF233B59')),
    'card_header': (Font(name=_FONT, size=10, color='FFFFFFFF', bold=True), PatternFill('solid', fgColor='FF207D77')),
    'card': (Font(name=_FONT, size=16, color='FF233B59', bold=True), PatternFill('solid', fgColor='FFEAF1F8')),
    'total': (Font(name=_FONT, size=12, color='FF263648', bold=True), PatternFill('solid', fgColor='FFF3F6FA')),
}


def _store(row):
    name, code = row.get('store_name'), row.get('store')
    if name not in (None, '') and code not in (None, ''):
        return f'{name}（{code}）'
    return _text(name if name not in (None, '') else code)


def _quantity_cell(row, stage):
    quantity = _quantity(row, stage)
    if quantity is not None:
        return quantity
    state = row.get('states', {}).get(stage)
    if state == '无需此环节':
        return NOT_APPLICABLE
    raw = row.get('quantities', {}).get(stage)
    if raw in (None, '') and (stage in ('model', 'signed')
                             or state in ('未启用／未留存', '已确认', '聚水潭已客审')):
        return NOT_RETAINED
    return PENDING


def _text(value):
    return NOT_RETAINED if value is None or value == '' else str(value)


def _status(row, detail=False):
    status = row.get('order_status') or row.get('status')
    if not status:
        labels = ('签发', '门店回传', '运营回传', '实际下单', '实际收货')
        status = '；'.join(label + '：' + str(row.get('states', {}).get(stage) or '未留存')
                          for label, stage in zip(labels, STAGES[1:]))
    if detail:
        status += '；范围：' + str(row.get('scope') or '待核')
        if row.get('policy_note'):status+=' · '+row['policy_note']
        if row.get('reasons'):
            status += '（' + '；'.join(map(str, row['reasons'])) + '）'
    return status


@dataclass(frozen=True)
class _Formula:
    text: str
    cached: object


def _rate_formula(numerator, denominator, value, base):
    numeric_base = isinstance(base, _NUMBER_TYPES)
    if numeric_base and base == 0:
        cached = ZERO_BASE
    elif NOT_APPLICABLE in (value, base):
        cached = NOT_APPLICABLE
    elif numeric_base and isinstance(value, _NUMBER_TYPES):
        cached = value / base
    else:
        cached = PENDING
    return _Formula(
        f'=IF(AND(ISNUMBER({denominator}),{denominator}=0),"{ZERO_BASE}",'
        f'IF(OR({numerator}="{NOT_APPLICABLE}",{denominator}="{NOT_APPLICABLE}"),"{NOT_APPLICABLE}",'
        f'IF(COUNT({numerator},{denominator})<2,"{PENDING}",{numerator}/{denominator})))', cached)


def _value_formula(quantity_cell, price_cell, quantity, price):
    cached = quantity
    if isinstance(quantity, _NUMBER_TYPES):
        cached = 0 if quantity == 0 else quantity * price if price is not None else NOT_RETAINED
    return _Formula(
        f'=IF(COUNT({quantity_cell},{price_cell})=2,{quantity_cell}*{price_cell},'
        f'IF(ISNUMBER({quantity_cell}),IF({quantity_cell}=0,0,"{NOT_RETAINED}"),IF({quantity_cell}="","{PENDING}",{quantity_cell})))',
        cached)


class _Sheet:
    def __init__(self, book, name, widths, cancel, *, wrap_columns=()):
        self.ws = book.create_sheet(name)
        self.ws.sheet_view.showGridLines = False
        self.cancel, self.count, self.width = cancel, 0, len(widths)
        self.wrap_columns = (5, 6, *wrap_columns)
        self.cache = getattr(book, '_analytics_formula_cache', None)
        # Style IDs belong to this workbook. Cache complete, write-once style
        # combinations here; never share them with a later export/workbook.
        self._styles = {}
        for col, width in enumerate(widths, 1):
            self.ws.column_dimensions[get_column_letter(col)].width = width

    def merge(self, reference):
        self.ws.merged_cells.add(reference)

    def row(self, values=(), kind='body', formats=None, height=25, overrides=None):
        checkpoint(self.cancel)
        self.count += 1
        self.ws.row_dimensions[self.count].height = height
        formats=formats or {};overrides=overrides or {}
        center=kind in ('header','card','total');header=kind=='header'
        cells = []
        for col, value in enumerate([*values, *([None] * max(0, self.width - len(values)))], 1):
            formula = isinstance(value, _Formula)
            actual = value.text if formula else float(value) if isinstance(value, Decimal) else value
            cell = WriteOnlyCell(self.ws, actual)
            if isinstance(actual, str) and not formula:
                cell.data_type = 's'  # Identifiers, names and attributes cannot inject Excel formulas.
            style = overrides.get(col, kind)
            numeric = formula or isinstance(actual, (int, float)) or (col in formats and actual in _METRIC_LABELS)
            horizontal = 'center' if center or style in ('card', 'total') else 'right' if numeric else None
            wrap = header or col in self.wrap_columns or (isinstance(actual, str) and '\n' in actual)
            number_format = formats.get(col, 'General')
            key = (style, horizontal, wrap, number_format)
            cached = self._styles.get(key)
            if cached is None:
                cell.font, cell.fill = _STYLES[style]
                cell.alignment = Alignment(vertical='center', wrap_text=wrap, horizontal=horizontal,
                                           indent=1 if horizontal == 'right' else 0)
                cell.number_format = number_format
                self._styles[key] = cell._style
            else:
                cell._style = cached
            if formula and callable(self.cache):
                self.cache(self.ws.title, f'{get_column_letter(col)}{self.count}', value.cached)
            cells.append(cell)
        self.ws.append(cells)

    def table(self, headers, header_row, name):
        ref = f'A{header_row}:{get_column_letter(len(headers))}{max(header_row, self.count)}'
        self.ws.auto_filter.ref = ref
        table = Table(displayName=name, ref=ref,
                      tableColumns=[TableColumn(id=i, name=h) for i, h in enumerate(headers, 1)],
                      autoFilter=AutoFilter(ref=ref),
                      tableStyleInfo=TableStyleInfo(name='TableStyleMedium2', showFirstColumn=False,
                                                   showLastColumn=False, showRowStripes=True, showColumnStripes=False))
        with warnings.catch_warnings():
            warnings.filterwarnings('ignore', message='In write-only mode you must add table columns manually')
            self.ws.add_table(table)


class _ComparableAllocation:
    def __init__(self):
        self.quantity = None
        self.value = None
        self.demand_skus = set()
        self.allocated_skus = set()

    def add(self, row, price):
        demand = _quantity(row, 'operations')
        allocated = _number(row.get('matched_allocation_quantity'))
        if demand is None or allocated is None:
            return
        before, after = self.quantity or (Decimal(0), Decimal(0))
        self.quantity = (before + demand, after + allocated)
        if demand > 0:
            self.demand_skus.add(row['sku'])
        if allocated > 0:
            self.allocated_skus.add(row['sku'])
        if price is not None or demand == allocated == 0:
            before, after = self.value or (Decimal(0), Decimal(0))
            price = price or Decimal(0)
            self.value = (before + demand * price, after + allocated * price)

    def get(self, kind):
        if kind == 'skus' and self.quantity is not None:
            return len(self.demand_skus), len(self.allocated_skus)
        return (self.value if kind == 'value' else self.quantity) or (PENDING, PENDING)


class _Metrics(StageTotals):
    def __init__(self):
        super().__init__()
        self.comparable_allocation = _ComparableAllocation()

    def add(self, row):
        super().add(row)
        if row.get('scope') == '纳入':
            self.comparable_allocation.add(row, _number(row.get('price')))


def _orders(rows, cancel):
    orders = OrderedDict()
    for row in rows:
        checkpoint(cancel)
        key = tuple(row.get(k) for k in ('day', 'store', 'warehouse', 'order'))
        if key not in orders:
            orders[key] = {'first': row, 'groups': OrderedDict((g, _Metrics()) for g in ('必采', '非必采'))}
        order = orders[key]
        group = group_key(row)
        if group not in order['groups']:
            order['groups'][group] = _Metrics()
        order['groups'][group].add(row)
    for order in orders.values():
        order['total'] = combine(order['groups'].values())
    return list(orders.values())


def _comparable_totals(pairs):
    pairs = [pair for pair in pairs if pair[0] != PENDING]
    if not pairs:
        return PENDING, PENDING
    return tuple(sum(values, Decimal(0)) for values in zip(*pairs))


def _summary_rate(pair, values, refs, pending, pending_refs, comparable, comparable_refs):
    numerator, denominator = pair
    if numerator == 'allocation':
        return _rate_formula(comparable_refs[1], comparable_refs[0], comparable[1], comparable[0])
    ni, di = STAGES.index(numerator), STAGES.index(denominator)
    rate = _rate_formula(refs[ni], refs[di], values[ni], values[di])
    # Partial sums can describe different SKUs. Keep the original completeness
    # requirement for ratios, independently of the two visible known sums.
    return _Formula(f'=IF(SUM({pending_refs[ni]},{pending_refs[di]})>0,"{PENDING}",{rate.text[1:]})',
                    PENDING if pending[ni] or pending[di] else rate.cached)


def _stage_sum(numeric_count, summed, pending_ref, cached):
    # COUNT / ISNUMBER include real zero. Empty and excluded groups contain
    # text and must never supply a numeric zero to an otherwise unknown total.
    return _Formula(f'=IF({numeric_count}>0,{summed},'
                    f'IF({pending_ref}>0,"{PENDING}","{NOT_APPLICABLE}"))', cached)


def _stage_format(sheet, value):
    if sheet.stage_format == INTEGER and isinstance(value, Decimal) and value % 1:
        return '#,##0.############'
    return sheet.stage_format


def _dashboard(sheet, title, total, pending, comparable, last_row, note):
    """Rows 1-14 match the audited dashboard and eight-rate legend."""
    for reference in ('A2:L2', 'A3:L3', 'A13:L13', 'A14:L14', 'N5:T5'):
        sheet.merge(reference)
    for top, bottom in ((5, 6), (8, 9)):
        for left, right in (('A', 'C'), ('D', 'F'), ('G', 'I'), ('J', 'L')):
            sheet.merge(f'{left}{top}:{right}{top}')
            sheet.merge(f'{left}{bottom}:{right}{bottom}')
    for left, right in (('A', 'B'), ('C', 'D'), ('E', 'F'), ('G', 'H'), ('I', 'J'), ('K', 'L')):
        sheet.merge(f'{left}11:{right}11')
    for row in range(6, 14):
        sheet.merge(f'N{row}:O{row}'); sheet.merge(f'P{row}:T{row}')
    cards = {5: ('模型建议履行率', '补货建议履行率', ALLOCATION_RATE, '实际收货率'),
             8: RATE_LABELS[:4]}
    toprefs = ['A12', 'C12', 'E12', 'G12', 'I12', 'K12']
    top_pending = [c + '12' for c in 'BDFHJL']
    cardpairs = {6: RATE_PAIRS[6:8] + (RATE_PAIRS[4], RATE_PAIRS[5]), 9: RATE_PAIRS[:4]}
    for row in range(1, 15):
        values = [None] * sheet.width
        overrides = {}
        formats = {}
        kind = 'note'
        if row == 2:
            values[0] = title; kind = 'title'
        elif row == 3:
            values[0] = '大盘仅汇总 ALL。每阶段显示已知合计及待核款数，同款跨仓单分别计数。参与比率的阶段有缺值时，比率待核。'
        elif row in cards:
            for col, label in zip((1, 4, 7, 10), cards[row]):
                values[col - 1] = label
                for c in range(col, col + 3): overrides[c] = 'card_header' if row == 5 and col in (1, 4) else 'header'
        elif row in cardpairs:
            for col, pair in zip((1, 4, 7, 10), cardpairs[row]):
                values[col - 1] = _summary_rate(pair, total, toprefs, pending, top_pending, comparable, ('U12', 'V12'))
                for c in range(col, col + 3): overrides[c] = 'card'; formats[c] = PERCENT
        elif row == 11:
            for i, label in enumerate(STAGE_LABELS): values[i * 2] = label
            for c in range(1, 13): overrides[c] = 'header'
            values[20:22] = ALLOCATION_BASE_HEADERS
            for c in (21, 22): overrides[c] = 'header'
        elif row == 12:
            criteria = f'$E$17:$E${max(17, last_row)}'
            for i, (col, pc) in enumerate(zip(STAGE_COLUMNS, PENDING_COLUMNS)):
                span = f'{col}17:{col}{max(17, last_row)}'
                pspan = f'{pc}17:{pc}{max(17, last_row)}'
                values[2*i] = _stage_sum(f'SUMPRODUCT(--({criteria}="ALL"),--ISNUMBER({span}))',
                                         f'SUMIFS({span},{criteria},"ALL")', top_pending[i], total[i])
                values[2*i + 1] = _Formula(f'=SUMIFS({pspan},{criteria},"ALL")', pending[i])
                overrides[2*i + 1] = overrides[2*i + 2] = 'total'
                formats[2*i + 1] = _stage_format(sheet, total[i])
                formats[2*i + 2] = PENDING_FORMAT
            for i, col in enumerate(COMPARABLE_COLUMNS, 20):
                span = f'{col}17:{col}{max(17, last_row)}'
                values[i] = _Formula(f'=IF(SUMPRODUCT(--({criteria}="ALL"),--ISNUMBER({span}))=0,"{PENDING}",'
                                     f'SUMIFS({span},{criteria},"ALL"))', comparable[i - 20])
                overrides[i + 1] = 'total'
                formats[i + 1] = sheet.stage_format
        elif row == 13:
            values[0] = '仓库分配数量比率使用同一分配依据下的可比运营回传与分配，汇总取合计分子÷合计分母。'
        elif row == 14:
            values[0] = note + '\n' + DISPLAY_NOTE
        if row == 5:
            values[13] = '指标口径'
            for c in range(14, 21): overrides[c] = 'header'
        if 6 <= row <= 13:
            i = row - 6; numerator, denominator = RATE_PAIRS[i]
            values[13] = RATE_LABELS[i]
            values[15] = ('可比分配 ÷ 可比运营回传' if numerator == 'allocation'
                          else STAGE_TITLES[numerator] + ' ÷ ' + STAGE_TITLES[denominator])
        sheet.row(values, kind, formats, 52 if row == 14 else 32 if row in (6, 9) else 25, overrides)


def append_summary(book, report, rows, progress=lambda _: None, cancel=None):
    """Keep every selected order; exclude 排除, expose 待核 as unavailable."""
    progress = progress or (lambda _: None)
    orders = _orders(rows, cancel)
    row_count = sum(1 + len(order['groups']) for order in orders)
    totals = combine(o['total'] for o in orders)
    names = []
    for index, (name, kind) in enumerate((('SKU种类', 'skus'), ('商品货值', 'value'), ('商品数量', 'quantity'))):
        checkpoint(cancel)
        comparable = _comparable_totals(group.comparable_allocation.get(kind)
                                        for order in orders for group in order['groups'].values())
        sheet = _Sheet(book, name, [19, 25, 26, 17, 19, 18] + [19, 17] * 6 + [18] * 10 + [26, 30], cancel)
        sheet.stage_format = MONEY if kind == 'value' else INTEGER
        sheet.ws.freeze_panes = 'E17'; sheet.ws.print_title_rows = '15:16'
        _dashboard(sheet, '补货订单完成情况 · ' + name, totals.get(kind), totals.pending(kind), comparable, 16 + row_count,
                   '排除项不计。缺价只影响货值。SKU 统计有量的款数。数量按各库存单位相加。生命周期范围为'+lifecycle_scope.label(report.get('query',{})))
        for reference in ('A15:F15', 'G15:R15', 'S15:X15', 'Y15:Z15', 'AA15:AB15', 'AC15:AD15'):
            sheet.merge(reference)
        sheet.row(['订单与必采状态', *[None]*5, '六阶段已知合计与待核款数 · ' + name, *[None]*11,
                   '环节转化', *[None]*5, '最终履行', None, '分配比率依据', None, '外部订单号'], 'header',
                  overrides={25: 'card_header', 26: 'card_header'})
        sheet.row(SUMMARY_HEADERS, 'header', height=42)
        row_progress(progress, name, 0, row_count)
        for order in orders:
            checkpoint(cancel)
            first = order['first']; groups = order['groups']; start = sheet.count + 1
            group_comparables = [g.comparable_allocation.get(kind) for g in groups.values()]
            all_comparable = _comparable_totals(group_comparables)
            ids = identifier_cells([first])
            records = zip(['ALL', *groups], [order['total'], *groups.values()], [all_comparable, *group_comparables])
            for offset, (group, subtotal, pair_values) in enumerate(records):
                current = start + offset
                metrics, pending = subtotal.get(kind), subtotal.pending(kind)
                refs = [f'{c}{current}' for c in STAGE_COLUMNS]
                pending_refs = [f'{c}{current}' for c in PENDING_COLUMNS]
                pair_refs = [f'{c}{current}' for c in COMPARABLE_COLUMNS]
                stage_values = []
                formats = dict.fromkeys(range(19, 27), PERCENT)
                for i, (col, pc) in enumerate(zip(STAGE_COLUMNS, PENDING_COLUMNS)):
                    value, missing = metrics[i], pending[i]
                    formats[7 + 2*i] = _stage_format(sheet, value)
                    formats[8 + 2*i] = INTEGER
                    if not offset:
                        span = f'{col}{start + 1}:{col}{start + len(groups)}'
                        missing = _Formula(f'=SUM({pc}{start + 1}:{pc}{start + len(groups)})', missing)
                        value = _stage_sum(f'COUNT({span})', f'SUM({span})', pending_refs[i], value)
                    stage_values.extend((value, missing))
                rates = [_summary_rate(pair, metrics, refs, pending, pending_refs, pair_values, pair_refs)
                         for pair in RATE_PAIRS]
                pair_cells = list(pair_values)
                for i, col in enumerate(COMPARABLE_COLUMNS):
                    formats[27+i] = _stage_format(sheet, pair_values[i])
                    if not offset:
                        span = f'{col}{start + 1}:{col}{start + len(groups)}'
                        pair_cells[i] = _Formula(f'=IF(COUNT({span})=0,"{PENDING}",SUM({span}))', pair_values[i])
                identity = [first.get('day'), ids[0], _store(first), first.get('warehouse'), group, _status(first)]
                sheet.row([*identity, *stage_values, *rates, *pair_cells, *ids[1:]],
                          'all' if not offset else 'body' if offset % 2 else 'even', formats, height=48)
            row_progress(progress, name, sheet.count - 16, row_count)
        sheet.table(SUMMARY_HEADERS, 16, f'AnalyticsOrders_{index}')
        names.append(name)
    return names


def retain_detail_row(row, *, include_retired=False):
    if row.get('scope') != '排除' and (row.get('paid_quantity') or row.get('actual_purchase')):
        return True
    if include_retired and row.get('warehouse_retired') is True:
        return True
    return row.get('scope') != '排除' and (_quantity(row, 'model') != 0 or any(
        (_quantity(row, stage) or 0) > 0 for stage in STAGES[1:]))


def select_detail_rows(rows, cancel=None, *, include_retired=False):
    selected = []
    for row in rows:
        checkpoint(cancel)
        if retain_detail_row(row, include_retired=include_retired):
            selected.append(row)
    return selected


def append_detail(book, report, rows, progress=lambda _: None, cancel=None):
    """Write the selected rows, with retired items in their own worksheet."""
    progress = progress or (lambda _: None)
    detail, retired = [], []
    for row in rows:
        checkpoint(cancel)
        if row.get('warehouse_retired') is True:
            retired.append(row)
        elif row['scope'] != '排除':
            detail.append(row)
    widths = [18, 18, 16, 22] + [16] * 5 + [24, 20, 16, 56] + [16] * 20 + [20] + [16] * 8 + [24, 16, 27, 16, 26, 30]
    extra = any('paid_difference' in r or r.get('actual_purchase') for r in detail)
    headers = DETAIL_HEADERS
    if extra:
        headers = [*headers,*purchase_facts.HEADERS,'实付商品金额']
        widths.extend([18,21,18,26,18,18,20,18])
    sheet = _Sheet(book, 'SKU完整明细', widths, cancel, wrap_columns=(13,))
    sheet.ws.freeze_panes = 'E8'; sheet.ws.print_title_rows = '6:7'
    for reference in ('A2:R2', 'A3:R3', 'A4:R4', 'A5:R5', 'A6:E6', 'F6:I6', 'J6:M6', 'N6:O6',
                      'P6:U6', 'V6:W6', 'X6:AD6', 'AE6:AJ6', 'AK6:AQ6', 'AR6:AS6', 'AU6:AV6'):
        sheet.merge(reference)
    sheet.row(); sheet.row(['补货SKU生命周期明细'], 'title')
    sheet.row(['每行对应一张仓单的一个SKU。已确认淘汰的商品见「淘汰品剔除明细」。'
               '生命周期范围为'+lifecycle_scope.label(report.get('query',{}))+'。'], 'note')
    sheet.row(['种类按阶段数量>0计1；货值=数量×签发冻结V单价。新口径目标持有量为趋势后需求加安全库存。旧签发按当时口径展示；数量非同单位物量。'
               '库存分配读取当时的仓单记录。'], 'note')
    sheet.row(['仓库分配数量比率＝当前有效分配记录的实际分配量÷其采用的运营回传量。'
               '商品标记取签发时归属仓资料。' + DISPLAY_NOTE], 'note')
    groups = [None] * len(headers)
    if extra:
        groups[48]='已核实业务事实 · 金额为商品行金额，观察进度不计入实收'
        sheet.merge('AW6:BD6')
    for col, label in ((1, '订单与商品'), (6, '建议与回传数量'), (10, '库存分配'), (14, '下单与收货数量'),
                       (16, '环节转化'), (22, '最终履行'), (24, '统一单价与六阶段货值'), (31, '订单与商品属性'),
                       (37, '库存与订货约束'), (44, '签发参考与供货商'), (46, '仓商品标记'), (47, '外部订单号')):
        groups[col - 1] = label
    sheet.row(groups, 'header', overrides={22: 'card_header', 23: 'card_header'}); sheet.row(headers, 'header', height=42)
    total = len(detail)
    row_progress(progress, sheet.ws.title, 0, total)
    stage_cols = [DETAIL_HEADERS.index(label) + 1 for label in STAGE_LABELS]
    stage_letters = [get_column_letter(col) for col in stage_cols]
    allocation_col = DETAIL_HEADERS.index(ALLOCATION_HEADERS[2]) + 1
    allocation_letter = get_column_letter(allocation_col)
    price_letter = get_column_letter(DETAIL_HEADERS.index('统一计价单价') + 1)
    formats = {**dict.fromkeys([*stage_cols, allocation_col], INTEGER), **dict.fromkeys(range(16, 24), PERCENT),
               **dict.fromkeys(range(24, 31), MONEY), **dict.fromkeys((*range(37, 43), 44), 'General')}
    last_order=None;last_reference=None;ids=None
    for index, row in enumerate(detail, 1):
        checkpoint(cancel)
        current = sheet.count + 1
        displayed = [_quantity_cell(row, stage) for stage in STAGES]
        price = _number(row.get('price'))
        quantity_cells = [f'{column}{current}' for column in stage_letters]
        price_cell = f'{price_letter}{current}'
        amounts = [_value_formula(cell, price_cell, quantity, price)
                   for cell, quantity in zip(quantity_cells, displayed)]
        allocation = row.get('allocation_detail') or {}
        saved_numbers = [_finite_number(allocation.get(key)) for key in ('stock', 'before')]
        saved_numbers.append(_number(allocation.get('quantity')))
        reason = allocation.get('reason')
        if not allocation and row.get('states', {}).get('allocation') == '待重新分配':
            reason = '待重新分配'
        allocation_cells = [v if v is not None else NOT_RETAINED for v in saved_numbers]
        if allocation.get('issue'):
            allocation_cells[2] = PENDING
        allocation_cells.append(reason if isinstance(reason, str) and reason.strip() else NOT_RETAINED)
        stage_values = {**dict(zip(STAGES, displayed)), 'allocation': allocation_cells[2]}
        stage_refs = {**dict(zip(STAGES, quantity_cells)), 'allocation': f'{allocation_letter}{current}'}
        rates = []
        for numerator, denominator in RATE_PAIRS:
            if numerator == 'allocation' and row['scope'] != '纳入':
                rates.append(PENDING)
            else:
                rates.append(_rate_formula(stage_refs[numerator], stage_refs[denominator],
                                           stage_values[numerator], stage_values[denominator]))
        attrs = row.get('template_attributes') or {}
        retired_mark = '否' if row.get('warehouse_retired') is False else PENDING
        def number(key):
            # Source attributes are evidence, including genuine negative stock
            # or net sales.  Only stage quantities and prices reject negatives.
            value = _finite_number(attrs.get(key))
            return value if value is not None else NOT_RETAINED
        reference=row.get('references')
        if ids is None or row['order']!=last_order or reference is not last_reference:
            ids=identifier_cells([row]);last_order=row['order'];last_reference=reference
        values = [ids[0], _store(row), _text(row.get('sku')), _text(row.get('name')), _status(row, True),
                  *displayed[:4], *allocation_cells, *displayed[4:], *rates, price if price is not None else NOT_RETAINED, *amounts,
                  _text(row.get('day')), _text(row.get('warehouse')), _text(row.get('group')),
                  _text(attrs.get('barcode')), _text(row.get('product_category')), _text(attrs.get('supply_state')),
                  *[number(key) for key in ('stock', 'monthly_sales', 'in_transit', 'target_holding', 'pack_size', 'minimum_holding')],
                  _text(attrs.get('stock_snapshot_at')), number('warehouse_stock'), _text(row.get('upstream_supplier')),
                  retired_mark, *ids[1:]]
        if extra:
            values.extend([*purchase_facts.cells(row),row.get('payment_amount') if row.get('paid_quantity') is not None else None])
        sheet.row(values,'body' if index%2 else 'even',formats,height=48)
        if index % 500 == 0: row_progress(progress, sheet.ws.title, index, total)
    sheet.table(headers, 7, 'AnalyticsSkuLifecycle')
    row_progress(progress, sheet.ws.title, total, total)
    names = [sheet.ws.title]
    if retired:
        names.append(_append_retired_items(book, retired, progress, cancel))
    return names


def _append_retired_items(book, rows, progress, cancel):
    title = '淘汰品剔除明细'
    headers = ('订单日期', '订单编号', '门店', '供货仓', 'SKU编码', '商品名称', RETIRED_HEADER,
               '运营回传量', '实际分配量', '实际下单量')
    sheet = _Sheet(book, title, [16, 34, 24, 14, 20, 40, 16, 16, 16, 16], cancel, wrap_columns=(6,))
    sheet.ws.freeze_panes = 'F4'
    sheet.merge('A1:J1')
    sheet.merge('A2:J2')
    sheet.row([title], 'title')
    sheet.row(['按签发时归属仓虚拟分类识别。这些商品已从 SKU 主细则和分配满足率中剔除。'], 'note')
    sheet.row(headers, 'header')
    for index, row in enumerate(rows, 1):
        checkpoint(cancel)
        allocation = row.get('allocation_detail') or {}
        quantity = _number(allocation.get('quantity'))
        allocated = PENDING if allocation.get('issue') else NOT_RETAINED if quantity is None else quantity
        sheet.row([row['day'], row['order'], _store(row), row['warehouse'], _text(row['sku']),
                   _text(row.get('name')), '是', _quantity_cell(row, 'operations'), allocated,
                   _quantity_cell(row, 'payment')], 'body' if index % 2 else 'even',
                  {8:INTEGER, 9:INTEGER, 10:INTEGER})
        if index % 500 == 0: row_progress(progress, title, index, len(rows))
    sheet.table(headers, 3, 'AnalyticsRetiredItems')
    row_progress(progress, title, len(rows), len(rows))
    return title
