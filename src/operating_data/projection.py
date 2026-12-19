"""V1 coordinate map and lossless indices. No decisions about replenishment."""
from __future__ import annotations
from collections import Counter
from functools import lru_cache

import input_adapter
from .workbook import business_cell


@lru_cache(maxsize=2)
def definitions(platform):
    if platform=='ax':
        import engine
        fields=engine.config()['sales_fields']
        names=('store_code','sku','daily14','sales7','sales30','stock','inbound','stockout_days')
        return {v:k for k,v in fields.items()}, [set(fields[k] for k in names)]
    import warehouse_catalog as wc
    keys={'商品编码':'sku','可用数':'stock','采购在途数':'inbound','采购在途':'inbound',
          '基本售价':'price','主仓实际库存':'actual','出库箱规':'pack'}
    for name in wc.FIELDS+wc.ARCHIVE_REQUIRED+[wc.newness.FIRST_INBOUND]:
        keys.setdefault(name,name)
    return keys, [set(wc.ARCHIVE_REQUIRED),set(wc.REQUIRED)]


class Projection:
    """One sheet at a time. Raw repeated rows have distinct coordinates."""
    def __init__(self,access,sheet,formats,epoch):
        self.access=access
        self.n=sheet
        self.formats=formats
        self.epoch=epoch
        self.names={}
        self.positions={}
        self.active=False
        self.archive=False
        self.problems=[]
        self.counts=Counter()
        self.seen=set()
        self.nrows=0
        self.used={}

    def issue(self,no,reason):
        if len(self.problems)<12:
            self.problems.append(f'表 {self.n} 行 {no} {reason}')

    def map_header(self,cells):
        keys,required=definitions(self.access.platform)
        self.names={c[0]:c[2] for c in cells}
        labels={k:(v or '').strip() for k,v in self.names.items()}
        present=set(labels.values())
        self.active=any(fields<=present for fields in required)
        if not self.active:
            return
        self.archive=self.access.platform=='jst' and required[0]<=present
        for col,label in labels.items():
            if label in keys:
                key=keys[label]
                if key in self.positions:
                    self.issue(1,f'映射字段重复，第 {col} 列')
                self.positions[key]=col
                self.used[col]=key

    def field_rows(self,max_col):
        counts=Counter()
        for col in range(1,max_col+1):
            label=self.names.get(col)
            counts[label]+=1
            yield [col,label,counts[label],self.used.get(col)]

    def record(self,row):
        no,hidden,cells=row
        def result(kind,sku=None,stock=None,sales=None,inbound=None):
            self.counts[kind]+=1
            return [kind,sku,stock,sales,inbound]
        if no==1:
            self.map_header(cells)
            return result('表头' if self.active else '附页首行')
        if not cells or all(c[2] in (None,'') and c[4] is None for c in cells):
            return result('空白')
        if not self.active:
            return result('附页')
        self.nrows+=1
        data={self.used[c[0]]:c for c in cells if c[0] in self.used}
        def raw(key):
            return data[key][2] if key in data else None
        def identifier(key):
            c=data.get(key)
            if c is None or c[1] not in ('inlineStr','s','str','n'):
                return None
            if c[1]=='n' and (self.archive or self.formats[c[3]][0]!=0):
                return None
            try:
                v,error=input_adapter.identifier(business_cell(c,self.formats,self.epoch))
                return None if error else v
            except (OverflowError,ValueError,TypeError):
                return None
        sku=identifier('sku')
        if self.access.platform=='ax' and identifier('store_code')!=self.access.scope:
            self.issue(no,'门店不属于采集范围')
            return result('归属待核')
        if not sku:
            self.issue(no,'编码缺失、超过数值精度或格式不明')
            return result('编码待核')
        for key in ('stock','inbound','daily14','sales7','sales30','stockout_days','price','pack'):
            if key in data and data[key][1]=='e':
                self.issue(no,f'第 {data[key][0]} 列关键值为错误')
                return result('关键值待核',sku)
        if sku in self.seen:
            kind='同编码另行'
            if self.access.platform=='jst':
                self.issue(no,'本仓商品编码重复')
        else:
            kind='业务输入'
            self.seen.add(sku)
        return result(kind,sku,raw('stock'),raw('sales7'),raw('inbound'))

    def summary(self,sheet):
        return dict(sheet=self.n,active=self.active,archive=self.archive,
                    rows=self.nrows,counts=dict(self.counts),issues=self.problems,
                    fields=list(self.field_rows(sheet['max_col'])))


def validate(event,structure):
    issues=list(structure['issues'])
    projections=structure['maps']
    main=[p for p in projections if p['active']]
    if len(main)!=1:
        issues.append('缺少关键字段或无法确定唯一业务表')
    else:
        p=main[0]
        issues.extend(p['issues'])
        sheet=structure['sheets'][p['sheet']-1]
        if sheet['state']!='visible':
            issues.append('业务表隐藏，请核实')
        if not p['rows'] or event.expected_rows is not None and event.expected_rows!=p['rows']:
            issues.append('原表有效记录数与回执不符')
        if event.expected_cols is not None and event.expected_cols!=sheet['max_col']:
            issues.append('原表宽度与回执不符')
        if event.access.platform=='jst' and not p['archive'] and event.template!='legacy_catalog':
            issues.append('自动同步未取得全商品档案')
    return issues
