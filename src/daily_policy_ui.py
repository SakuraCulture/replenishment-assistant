"""Read-only breakdown for a calculation and for subsequent warehouse evidence."""
from daily_policy import contribution, dec
import result_semantics as sem
from interaction_ui import review_rows


def calculated(host):
    rows=[]
    for store,result in host.results.items():
        if not result.get('daily_policy'):continue
        warnings={}
        for r in result['daily_policy']['issues']:
            warnings.setdefault((r['warehouse'],r['sku']),[]).append(r['title']+' · '+r['reason'])
        for d in result['rows']:
            info=d.get('_daily_policy')
            if not info:continue
            q=sem.order_quantity(d)
            gain=contribution(d)
            main=info['targets'][0]['title'] if gain else '日常'
            targets=' / '.join(a['title']+' · '+a.get('goal_type',a['mode'])+' → '+format(a['goal'],'g') for a in info['targets'])
            issues=warnings.pop((d['AU'],d['E']),[])
            status=' / '.join(issues) if issues else '未足' if q<info['goal'] else '本轮可覆盖'
            rows.append([store,d['AU'],d['E'],info['daily'],info['base'],q,str(gain),main,targets,status])
        for (wh,sku),reasons in warnings.items():
            rows.append([store,wh,sku,'','','','','待核','',' / '.join(reasons)])
    review_rows(host,'本轮政策核对',('门店','仓','SKU','日常','预算后','合单量','净增','主因','各政策本轮目标','状态 / 原因'),
                rows,'同店同款只计一次。净增不含箱规尾差。回传后请在政策中查看原仓单进度。' if rows else
                '本次没有参与计算的政策。请核对政策开关、门店和有效期，再重新计算。','',
                widths=(65,66,86,55,70,70,58,105,216,252))


def progress(host,body):
    import policy_progress as pp
    rows=[]
    with pp.plans.connection(host.path) as db:
        for store in body['stores']:
            for h,sku,a,status,q,credit,info in pp.history(db,store):
                if a['plan']!=body['plan']:continue
                gain=min(max(0,dec(q)-dec(info['daily'])),dec(info['increment'])) if q is not None else None
                main=info['leader']==a['plan']
                rows.append([h['number'],sku,'V'+str(a['version']),status,info['daily'],info['signed'],
                             q if q is not None else '待核',str(credit) if credit is not None else '待核',
                             str(gain) if main and gain is not None else '—',
                             '待核' if gain is None else '日常' if not gain else '主因' if main else '共同覆盖',
                             a.get('goal_type',a['mode']),a['chosen'],a.get('store_name',store),a.get('name',sku)])
    review_rows(host,'日常政策进度',('补货单号','SKU','政策版本','最新阶段','日常','签发','当前量','本条覆盖','净增','归因',
                '目标类型','目标量','门店名称','商品名称'),
                rows,body['title']+' · 各政策覆盖不可相加。未实收的数量为在办量。签发前请在补货结果查看「本轮政策核对」。','',
                widths=(293,130,85,88,65,65,72,85,70,96,100,85,175,196))
