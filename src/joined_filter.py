"""Versioned, read-only predicates over a page's *already authorised* facts.

Unknown is represented by None. Empty text / an empty tag set are known values.
A field id is a contract of one entity. A compiled plan has no Qt references,
never owns a selection and never requests writes or changes business scope.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
import re
from uuid import uuid4

FORMAT = 2
OPS = {
    'words': '包含所有词', 'some': '包含任一词', 'phrase': '包含完整短语', 'is': '全等',
    'in': '属于任一', 'out': '均不属于', 'any': '包含任一', 'all': '包含全部',
    'exclude': '均不含', 'exact': '恰好只有', 'empty': '明确为空', 'missing': '资料待核',
    'known': '已知', 'eq': '等于', 'ne': '不等于', 'lt': '小于', 'le': '小于等于',
    'gt': '大于', 'ge': '大于等于', 'between': '区间（含首尾）', 'days': '近 N 天（含业务日）',
    'yes': '是', 'no': '否',
}
NUM = ('eq', 'gt', 'ge', 'lt', 'le', 'between', 'ne')
TYPES = {
    'text': ('words', 'some', 'phrase', 'is', 'empty'),
    'code': ('in', 'out', 'phrase', 'empty'),
    'enum': ('in', 'out', 'empty'),
    'tags': ('any', 'all', 'exclude', 'exact', 'empty'),
    'flag': ('yes', 'no'), 'date': (*NUM, 'days'), 'number': NUM, 'money': NUM,
}
NO_VALUES = frozenset(('empty', 'missing', 'known', 'yes', 'no'))
MULTI = frozenset(('in', 'out', 'any', 'all', 'exclude', 'exact'))
SCOPE = {'row':'同一行', 'any':'任一仓内', 'both':'两仓各自满足', '山东仓':'山东仓', '河北仓':'河北仓',
         'item':'同一款', 'each':'分别存在', 'object':'整个对象'}
MAX_DEPTH, MAX_NODES, MAX_VALUES = 8, 180, 50000


class FilterError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Field:
    key: str
    title: str
    kind: str = 'text'
    unit: str = ''
    aliases: str = ''
    choices: tuple = ()
    private: bool = False
    column: int | None = None
    hint: str = ''

    @property
    def ops(self):
        return (*TYPES[self.kind], 'missing', 'known')

    def label(self, op):
        if op == 'empty' and self.kind == 'tags':
            return '明确无标签'
        return OPS[op]


def ident():
    return uuid4().hex[:16]


@dataclass(frozen=True, slots=True)
class Rule:
    key: str
    op: str
    values: tuple[str, ...] = ()
    uid: str = field(default_factory=ident)


@dataclass(frozen=True, slots=True)
class Group:
    items: tuple[Rule | Group, ...] = ()
    mode: str = 'and'
    scope: str = 'row'
    exclude: bool = False
    uid: str = field(default_factory=ident)

    def __bool__(self):
        return bool(self.items)


def walk(node, path=()):
    yield path, node
    if isinstance(node, Group):
        for index, child in enumerate(node.items):
            yield from walk(child, (*path, index))


def child_at(tree, path):
    for i in path:
        tree = tree.items[i]
    return tree


def edit(tree, path, node):
    """Remove empty branches even under exclusion. None only means removal here."""
    if not path:
        return node if node is not None else Group()
    i = path[0]
    value = edit(tree.items[i], path[1:], node) if path[1:] else node
    items = (*tree.items[:i], *((value,) if value else ()), *tree.items[i+1:])
    return replace(tree, items=items) if items else Group()


def append(tree, node, *, narrow=True):
    if not tree:
        return replace(tree,items=(node,))
    if narrow and (tree.mode == 'or' or tree.exclude or tree.scope != 'row'):
        return Group((tree, node))
    return replace(tree, items=(*tree.items, node))


def clone(node):
    if isinstance(node, Rule):
        return replace(node, uid=ident())
    return replace(node, uid=ident(), items=tuple(clone(c) for c in node.items))


def pack(node):
    if isinstance(node, Rule):
        return dict(key=node.key, op=node.op, values=list(node.values), id=node.uid)
    return dict(mode=node.mode, scope=node.scope, exclude=node.exclude,
                items=[pack(child) for child in node.items], id=node.uid)


def unpack(data, depth=0):
    if type(data) is not dict or depth > MAX_DEPTH:
        raise FilterError('组合格式或嵌套层数不受支持')
    uid = data.get('id')
    if not isinstance(uid, str) or not re.fullmatch('[a-zA-Z0-9_-]{1,80}', uid):
        raise FilterError('条件标识失效')
    if data.keys() == {'key','op','values','id'}:
        if not isinstance(data['values'], list) or not all(isinstance(x, str) for x in
                (data['key'], data['op'], *data['values'])):
            raise FilterError('条件值已损坏')
        return Rule(data['key'], data['op'], tuple(data['values']), uid)
    if (data.keys() != {'mode','scope','exclude','items','id'} or type(data['items']) is not list
            or not isinstance(data['scope'], str) or type(data['exclude']) is not bool
            or len(data['items']) > MAX_NODES):
        raise FilterError('组合内容不完整，保留原结果')
    return Group(tuple(unpack(c, depth+1) for c in data['items']), data['mode'], data['scope'],
                 data['exclude'], uid)


def split_values(raw, *, codes=False):
    parts = [x.strip() for x in re.split(r'[,，、;；\r\n\t]+', raw) if x.strip()]
    if codes and any(re.fullmatch(r'[+-]?\d+(\.\d+)?[Ee][+-]?\d+', x) for x in parts):
        raise FilterError('编码含科学计数法，请按文本粘贴原始编码')
    if len(parts) > MAX_VALUES:
        raise FilterError(f'单次最多 {MAX_VALUES:,} 项，请分批核对')
    return tuple(dict.fromkeys(parts)), len(parts)-len(set(parts))


def numeric(value):
    try:
        if value is None or isinstance(value, bool):
            return None
        n = value if isinstance(value, Decimal) else Decimal(str(value).strip())
        return n if n.is_finite() else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def day(value):
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def values_for(spec, op, raw):
    if op in NO_VALUES:
        return ()
    if op in MULTI:
        return split_values(raw, codes=spec.kind == 'code')[0]
    if op == 'between':
        return tuple(v.strip() for v in re.split(r'[~至，,;\n]+', raw))
    return (raw.strip(),)


def standard(spec, value):
    if value is None:
        return None
    if spec.kind in ('money', 'number'):
        return numeric(value)
    if spec.kind == 'date':
        return day(value)
    if spec.kind == 'flag':
        if isinstance(value, bool):
            return value
        return {'是':True, '否':False, '1':True, '0':False, 'True':True, 'False':False}.get(str(value))
    if spec.kind == 'tags':
        if isinstance(value, str):
            return frozenset(split_values(value)[0])
        return frozenset(value)
    if spec.kind == 'code' and isinstance(value, (tuple,list,set,frozenset)):
        return tuple(map(str,value))
    return str(value)


def predicate(spec, rule, as_of):
    """Bind and validate once, not per displayed cell."""
    op, args, field_type = rule.op, rule.values, spec.kind
    if op not in spec.ops:
        raise FilterError(f'{spec.title}不支持该判断方式')
    n = len(args)
    if (n > MAX_VALUES or any(not isinstance(x, str) or not x.strip() for x in args)
            or (not n if op in MULTI else n != (0 if op in NO_VALUES else 2 if op == 'between' else 1))):
        raise FilterError(f'请完整填写{spec.title}的条件值')
    if spec.choices and op in MULTI and not set(args).issubset(spec.choices):
        raise FilterError(f'{spec.title}含已失效选项，请重新选择')
    if op == 'days':
        if not re.fullmatch(r'[1-9]\d{0,3}', args[0]) or not as_of:
            raise FilterError('请确认业务日并填写 1 至 9999 的整数天数')
        if as_of.toordinal()<int(args[0]):
            raise FilterError('所选天数超出有效日期范围')
        op, args = 'between', (as_of - timedelta(days=int(args[0])-1), as_of)
    elif op in NUM:
        if field_type == 'date' and any(not re.fullmatch(r'\d{4}-\d{2}-\d{2}', x) for x in args):
            raise FilterError('日期请按 2026-12-15 格式填写')
        args = tuple(standard(spec, x) for x in args)
        if None in args:
            raise FilterError(f'{spec.title}需有效日期或数字，不要填写单位')
        if op == 'between' and args[0] > args[1]:
            raise FilterError(f'{spec.title}区间上限小于下限')
    a = args[0] if args else None
    wanted = frozenset(args)
    words = a.casefold().split() if op in ('words', 'some') else ()
    def check(raw):
        v = standard(spec, raw)
        if op == 'missing': return v is None
        if op == 'known': return v is not None
        if v is None: return None
        if op == 'empty': return not v
        if op in ('yes','no'): return v == (op == 'yes')
        if op in ('in','out'):
            match = any(x in wanted for x in v) if isinstance(v, tuple) else v in wanted
            return match if op == 'in' else not match
        if op == 'any': return not wanted.isdisjoint(v)
        if op == 'all': return wanted <= v
        if op == 'exclude': return wanted.isdisjoint(v)
        if op == 'exact': return v == wanted
        if op == 'eq': return v == a
        if op == 'ne': return v != a
        if op == 'lt': return v < a
        if op == 'gt': return v > a
        if op == 'le': return v <= a
        if op == 'ge': return v >= a
        if op == 'between': return a <= v <= args[1]
        if op == 'is': return v.casefold() == a.casefold()
        if op == 'phrase':
            return any(a.casefold() in x.casefold() for x in (v if isinstance(v, tuple) else (v,)))
        folded = v.casefold()
        return (all if op == 'words' else any)(word in folded for word in words)
    return check


def join(values, mode):
    stop = mode == 'or'
    unknown = False
    for result in values:
        if result is stop:
            return stop
        unknown |= result is None
    return None if unknown else not stop


def invert(result, exclude):
    return not result if exclude and result is not None else result


@dataclass(frozen=True, slots=True)
class Outcome:
    hits: tuple
    pending: tuple
    total: int

    @property
    def misses(self):
        return self.total - len(self.hits) - len(self.pending)

    def partition(self, checked):
        selected = frozenset(checked)
        inside = selected.intersection(self.hits)
        return inside, selected - inside


class Plan:
    """Records are mappings. To correlate, pass one mapping per site or item.

    Unqualified sibling predicates must match a single record. Only a scoped
    group can open another record of the *same* object. Default exclusion is
    per record, whereas an excluded 'any' group negates existence as a whole.
    """
    def __init__(self, fields, tree=None, *, as_of=None, scopes=('row',)):
        self.fields = {f.key:f for f in fields}
        self.tree = tree if tree is not None else Group()
        self.as_of = day(as_of)
        self.scopes = tuple(scopes)
        self.tests = {}
        self.used = set()
        ids = set()
        if not isinstance(self.tree, Group):
            raise FilterError('缺少根条件组')
        for path, node in walk(self.tree):
            if len(path) > MAX_DEPTH or len(ids) >= MAX_NODES:
                raise FilterError('组合过长，请分组核对')
            if node.uid in ids:
                raise FilterError('条件位置重复，请重新选择')
            ids.add(node.uid)
            if isinstance(node, Group):
                if (node.mode not in ('and','or') or node.scope not in self.scopes or
                        (not node and (path or node.exclude or node.scope != 'row'))):
                    raise FilterError('请补齐空组或核对当前页面可用范围')
            elif node.key not in self.fields:
                raise FilterError(f'字段不可用或已变更，请重新核对（{node.key}）')
            else:
                self.tests[node.uid] = predicate(self.fields[node.key], node, self.as_of)
                self.used.add(node.key)
        self._run = self._bind(self.tree)
        self.advice = self._conflict()

    def _conflict(self):
        """Explain an impossible conjunction without deleting it or disabling OR siblings.

        Only scalar tests on the same record can conflict. A multi-tag/multi-code
        collection or an explicit 'separately exists' scope may match both.
        """
        for path, group in walk(self.tree):
            if not isinstance(group, Group) or group.mode != 'and' or group.scope == 'each':
                continue
            allowed, denied = {}, {}
            for child in group.items:
                if not isinstance(child, Rule):
                    continue
                f = self.fields[child.key]
                if f.kind == 'enum' and child.op == 'out':
                    denied.setdefault(f.key, set()).update(child.values)
                elif f.kind == 'enum' and child.op == 'in' or f.kind == 'flag' and child.op in ('yes','no'):
                    choices = set(child.values) if f.kind == 'enum' else {child.op}
                    allowed.setdefault(f.key, choices).intersection_update(choices)
            for key, options in allowed.items():
                if not options.difference(denied.get(key, ())):
                    place = ('第 ' + '.'.join(str(i+1) for i in path) + ' 组') if path else '本组'
                    caption = self.fields[key].title
                    return f'{place}内「{caption}」条件互斥，同一条记录无法同时满足。请核对取值或改为满足任一。'
        return ''

    def _bind(self, node):
        if isinstance(node, Rule):
            key, test = node.key, self.tests[node.uid]
            return lambda row, pool: test(row.get(key))
        parts = tuple(self._bind(c) for c in node.items)
        mode, scope, exclude = node.mode, node.scope, node.exclude
        def single(row, pool):
            return join((f(row, pool) for f in parts), mode)
        if scope == 'row':
            return (lambda r,p: invert(single(r,p), exclude)) if exclude else single

        def correlated(row, pool):
            if pool is None:
                return None
            if scope in ('item','any','object'):
                result = join((single(r, pool) for r in pool), 'or')
            elif scope == 'each':
                result = join((join((f(r, pool) for r in pool), 'or') for f in parts), mode)
            else:
                def at(site):
                    return join((single(r, pool) for r in pool if r.get('warehouse') == site), 'or')
                result = join((at(w) for w in ('山东仓','河北仓')), 'and') if scope == 'both' else at(scope)
            return invert(result, exclude)
        return correlated

    def __bool__(self):
        return bool(self.tree)

    def test(self, row):
        return self._run(row, (row,)) if self else True

    def related(self, rows):
        if not self:
            return True
        if rows is None:
            return None
        rows = tuple(rows)
        if self.tree.scope != 'row':
            return self._run({}, rows)
        return join((self._run(r, rows) for r in rows), 'or')

    def select(self, rows, *, related=False, checkpoint=None):
        """rows yields unique stable (key, fact) pairs, before sorting and paging."""
        hits, pending, seen = [], [], set()
        check = self.related if related else self.test
        for i, (key, row) in enumerate(rows):
            if checkpoint and i % 256 == 0:
                checkpoint()
            if key in seen:
                raise FilterError('查询键不唯一，请按业务对象合并明细再查询')
            seen.add(key)
            result = check(row)
            if result is True: hits.append(key)
            elif result is None: pending.append(key)
        return Outcome(tuple(hits), tuple(pending), len(seen))

    def sql(self, connection, columns):
        """Compile for SQLite without interpolating values or accepting SQL as a field.

        Leaves share normalisation with local Decimal, Unicode, tags and calendar
        filters. Boolean SQL composition preserves NULL and short-circuit truth.
        The caller owns FROM, fixed WHERE, pagination and the connection lifetime.
        """
        token = 'jf_' + ident()
        tests = []
        values = []
        def render(node):
            if isinstance(node, Group):
                if node.scope != 'row':
                    raise FilterError('关联条件须按同一业务键取明细后匹配')
                sql = (' AND ' if node.mode == 'and' else ' OR ').join(render(c) for c in node.items)
                return ('NOT ' if node.exclude else '') + '('+(sql or '1')+')'
            col = columns.get(node.key)
            if not isinstance(col, str) or not re.fullmatch(r'[\w]+(?:\.[\w]+)?',col):
                raise FilterError('查询字段未登记')
            values.append(len(tests))
            tests.append(self.tests[node.uid])
            return token+'(?, "'+col.replace('.','"."')+'")'
        sql = render(self.tree)
        connection.create_function(token, 2, lambda i,v: tests[i](v), deterministic=True)
        return sql, tuple(values)

    def describe(self, node=None):
        node = self.tree if node is None else node
        if isinstance(node, Rule):
            f = self.fields[node.key]
            values = ' 至 '.join(node.values) if node.op == 'between' else '、'.join(node.values)
            if node.op == 'days':
                values += f'（{self.as_of-timedelta(days=int(values)-1)} 至 {self.as_of}）'
            if node.op in MULTI and len(node.values)>1:
                values = '〔'+ values +'〕'
            return f'{f.title} {f.label(node.op)} {values}{f.unit if values and node.op!="days" else ""}'.strip()
        if not node: return '未加组合条件'
        title = '' if node.scope == 'row' else SCOPE[node.scope]
        body = (' 且 ' if node.mode == 'and' else ' 或 ').join(self.describe(c) for c in node.items)
        if node is self.tree and not title and not node.exclude:
            return body
        return ('排除' if node.exclude else '') + title + '（'+ body +'）'

    def save(self, page, version):
        if any(self.fields[k].private for k in self.used):
            raise FilterError('本条件包含隐私字段，只能在本次查看')
        return dict(format=FORMAT, scene=page, version=version, tree=pack(self.tree),
                    kinds={k:self.fields[k].kind for k in sorted(self.used)})

    @classmethod
    def load(cls, data, fields, page, version, **options):
        if (not isinstance(data, dict) or data.get('format') != FORMAT or data.get('scene') != page
                or data.get('version') != version):
            raise FilterError('视图或业务规则版本不一致。原定义已保留，请重新核对')
        result = cls(fields, unpack(data.get('tree')), **options)
        if result.save(page,version)['kinds'] != data.get('kinds'):
            raise FilterError('字段口径已变更，原视图未应用')
        return result


class Session:
    """An issued query cannot replace last good results when stale or failed."""
    def __init__(self):
        self.applied = Group()
        self.previous = None
        self.draft = None
        self.pending = None
        self.result = None
        self.serial = 0
        self.error = ''
        self.failed = None

    def issue(self, tree, revision=None):
        self.serial += 1
        self.pending = (self.serial, revision, tree)
        self.failed = None
        self.error = ''
        return self.pending

    def resolve(self, ticket, outcome=None, error=''):
        if ticket is None or ticket != self.pending:
            return False
        self.pending = None
        self.error = error
        if error:
            self.failed = ticket[2]
            return False
        if self.applied != ticket[2]:
            self.previous = self.applied
        self.applied = ticket[2]
        self.result = outcome
        return True

    def cancel(self):
        self.serial += 1
        self.pending = None
        self.failed = None
        self.error = ''

    @property
    def current(self):
        return self.pending[2] if self.pending else self.applied
