"""Page adapter helpers. Only pass existing, authorised columns to this module."""
from dataclasses import replace
import hashlib
import re

from joined_filter import Field, Outcome

UNKNOWN = {'—','－','--','待核','未知','缺失','资料待核','未填写','未设置','不详','尚未获取','未取数'}
NO_FILTER = {'','选','序','序号','选择','勾选','操作','详情','采用','√','全选','本页','选中','本次采用','勾','编辑'}
HIDDEN = re.compile(r'密码|密钥|令牌|收件人|身份证|手机号|收货地址|联系方式|联系人|收货人|买家账号|登录账号|电话|电子邮箱')
ALIASES = (
    ('商品编码','货号 货品编码 SKU 条码'),('SKU','商品编码 货号'),('门店','店铺 店名'),
    ('仓','供货仓 仓库 主供仓'),('可用','现货 库存'),('在途','运输中'),('深度','天数 周转 补后覆盖'),
    ('覆盖','天数 库存深度'),('增购','增量 资金 金额'),('单号','原单 订单编码 PO'),
    ('标签','分类 品类'),('售价','价格'),('商品名称','品名 名称'),('状态','进度 待办'),
)
def aliases(f):
    return ' '.join([f.title, f.aliases, *(a for tag,a in ALIASES if tag in f.title)])


def column_key(title):
    return 'col_'+hashlib.sha256(title.encode('utf-8')).hexdigest()[:14]


def auto_kind(title):
    """Column-based readers are for flat scalar values, never quantities in compound captions."""
    if re.search(r'编号|条码|单号|编码|^SKU$|货号|原单ID|^ID$',title):
        return 'code'
    if re.search(r'(^日期$|业务日$|日期$|^观测日$|^生效日$|^截止日$|^开始日$)',title):
        return 'date'
    if re.search(r'标签|多选',title):
        return 'tags'
    if re.search(r'详情|依据|原因|说明|记录|[／/]|状态|结论|方案|名称|差异|备注|异常|区间|标记',title):
        return 'text' if not title.endswith(('状态','结论')) else 'enum'
    if re.search(r'金额|货值|元[）)]?$|资金目标|增购额|销售额|采购价|售价|单价',title):
        return 'money'
    if re.search(r'数量|天数|深度|^在途(?:数|库存)?$|^可用(?:数|库存)?$|^库存$|销量|份数|款数|件数|门店数|上限$|下限$|差额$|^周销$|^月销$|^目标SKU$|^参考SKU$|^拟签发数$|^(?:实配|平台|确认需求|分配|减少|签发|本版|上次保存|回传|上游|实收|实际|采购|箱规增配)量|^上游需求$|数量差|与需求差|^版本$|^箱规$|^资料可用$|^分配[前后]余额$',title):
        return 'number'
    if re.search(r'类目|分类|仓$|仓库|类型|省份|区县|店型|城市|单位|业务阶段|^是否|模式|主供|^来源$|频次|供货关系|^进度$',title):
        return 'enum'
    return 'text'


def columns(titles, *, offset=0, mapping=None, skip=()):
    """A title-derived id is for legacy tables with static unique headers only.

    Stable custom ids take priority. Never expose checkbox/edit/action columns,
    credential fields, or values from an unrelated entity.
    """
    fields, used = [], set()
    for i, raw in enumerate(titles, offset):
        title = ' '.join(str(raw).split())
        if title in NO_FILTER or HIDDEN.search(title) or i in skip:
            continue
        f = (mapping or {}).get(i) or (mapping or {}).get(title)
        if f is None:
            f = Field(column_key(title), title, auto_kind(title),
                      private=bool(re.search('账号|地址|手机|收件|邮箱|配送资料|经办人|收货信息',title)))
        if f.key in used:
            continue
        used.add(f.key)
        fields.append(replace(f, column=i))
    return tuple(fields)


def cell_value(f, v):
    if v is None: return None
    if not isinstance(v, str): return v
    v = v.strip()
    if v in UNKNOWN or not v: return None
    if f.kind in ('number','money'):
        # Composite totals, percentages, partial strings and unknowns never become a known 0.
        v = v.replace('−','-')
        m = re.fullmatch(r'[￥¥]?\s*([+-]?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.\d+)?)\s*(?:元|件|款|天|家|行|单|组|%|％)?',v)
        return m[1].replace(',','') if m else None
    if f.kind == 'tags' and v in ('无标签','明确无标签'):
        return ()
    return v


def fact(fields, cells, *, offset=0, needed=None):
    return {f.key:cell_value(f,cells[f.column-offset]) for f in fields
            if f.column is not None and 0<=f.column-offset<len(cells) and (needed is None or f.key in needed)}


def warehouse_fields(*, purchase=False, offset=0):
    price = '采购价' if purchase else '基本售价'
    return tuple(Field(key,label,kind,unit,column=(pos+offset if pos is not None else None)) for
        key,label,kind,unit,pos in (
            ('tags','商品标签','tags','',5),('warehouse','供货仓','enum','',None),
            ('price',price,'money','元',11),('name','商品名称','text','',0),('sku','商品编码','code','',1),
            ('coverage','目录来源','enum','',2),('unit','库存单位','enum','',3),
            ('category','原始类目','text','',4),('barcode','商品条码','code','',6),
            ('model','模型分类','enum','',7),('issue','资料检查','enum','',8),
            ('hb_price','河北'+price,'money','元',9),('sd_price','山东'+price,'money','元',10),
            ('must','必卖','flag','',None),('dynamic','动态新品','flag','',None),
            ('static','静态新品','flag','',None),('box','标准装箱数量','number','',None),
            ('outbound','出库箱规','number','',None),('state','商品状态','enum','',None),
            ('packing','整箱或拆零','enum','',None), ('kind','商品属性','enum','',None),
        ))


WAREHOUSE_SCOPES = ('row','any','both','山东仓','河北仓','each')


def warehouse_facts(product, spec=None, group='', *, day_basis='sale', needed=None):
    """Re-apply pre-existing warehouse constraints on the SAME site.

    This prevents a legacy price restriction in SD and a new tag in HB from
    satisfying an intersection. The outer SKU allow-list is never widened.
    """
    from product_catalog import matches_warehouse, price_sites, has_price_filter
    sites = product.sites
    if not sites: return ()
    qualified = None
    if spec is not None and has_price_filter(spec):
        qualified = {w for w,_ in price_sites(product, spec)}
    def price(site):
        return (site.purchase if day_basis == 'purchase' else site.sale_price).amount
    common = dict(name=product.name,sku=product.sku,unit=product.unit or None,
                  barcode=product.barcodes or None,coverage='双仓' if len(sites)==2 else next(iter(sites)),
                  issue='身份待核' if product.identity_issue else '资料待核' if product.issues else '已核对')
    for wh,k in (('山东仓','sd_price'),('河北仓','hb_price')):
        common[k] = price(sites[wh]) if wh in sites else None
    result = []
    for wh,site in sites.items():
        if qualified is not None and wh not in qualified: continue
        if spec is not None:
            if spec.warehouse in ('山东仓','河北仓') and wh != spec.warehouse: continue
            if not matches_warehouse(site,spec): continue
        if group in ('必卖','动态新品','静态新品') and not {
                '必卖':site.must_sell, '动态新品':site.dynamic,'静态新品':site.static}[group]:
            continue
        result.append(dict(common, warehouse=wh, tags=site.tags, price=price(site),
                           category=' / '.join(site.category) or None,model=site.model or None,
                           must=site.must_sell,dynamic=site.dynamic,static=site.static,
                           box=site.box,outbound=site.outbound,state=site.raw.get('商品状态'),
                           packing=site.packing or None,kind=site.kind or None))
    return result


def catalog_result(catalog, keys, plan, spec, group, cancel=None):
    from runtime_support import checkpoint
    if not plan:
        return Outcome(tuple(keys),(),len(keys))
    def rows():
        for key in keys:
            yield key, warehouse_facts(catalog.products[key],spec,group,day_basis=spec.price_basis)
    return plan.select(rows(),related=True,checkpoint=lambda:checkpoint(cancel))
