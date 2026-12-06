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
    from business_ui import run
    from policy_round import FIELDS,records
    rows=run(host,records,(host.path,body,False),'读取日常政策进度')
    keys=('day','version','store_name','name','goal_type','need','credit','gap','status','round_state','po',
          'platform','warehouse','number','sku','store','target','observed','daily','signed','quantity','gain','cause','reason')
    headers=dict(FIELDS)
    review_rows(host,'日常政策进度',[headers[k] for k in keys],[[r[k] for k in keys] for r in rows],
                body['title']+' · 每张原仓单只计最新阶段。有效 PO 已关联即分配完毕，实收不改变本轮差额。'
                '不同政策的覆盖不可相加。','',
                widths=(105,68,142,160,84,92,69,77,95,108,190,85,80,250,156,138,65,104,75,66,76,79,85,200))
