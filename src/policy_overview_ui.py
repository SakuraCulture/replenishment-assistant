"""Compact progress columns for the policy workbench landing page."""
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QStyledItemDelegate

import policy_overview as overview

ROLE=Qt.ItemDataRole.UserRole
TIPS=('双击查看目标与差额','当前版本最近签发日的分配状态',
      '已核对并关联有效 PO 的仓单数 / 本轮参与的仓单数。待提交也算。',
      '无差额的目标行数 / 本版有效目标行数。每店每款单独计数。关联前按最新阶段暂计。',
      '仍有差额的目标行数，双击查看每款差多少。','依据不明或需核对原单的目标行数。',
      '本版有效目标中，本轮没有签发记录的行数。')


class OrderBar(QStyledItemDelegate):
    def paint(self,painter,option,index):
        super().paint(painter,option,index)
        value=index.data(ROLE)
        if value is None:return
        rect=option.rect
        width=max(0,rect.width()-16)
        x,y=rect.left()+8,rect.bottom()-5
        painter.fillRect(x,y,width,3,QColor('#b7c7cf'))
        painter.fillRect(x,y,round(width*value),3,QColor('#087363'))


def decorate(desk,stores):
    t=desk.policy_list
    desk.policy_filter.setVisible(not stores)
    desk.policy_totals.setVisible(not stores)
    if not desk.policy_entries:
        desk.policy_note.setText('还没有政策单。可新建政策，或导入旧方案与货盘。')
    elif stores:
        desk.policy_note.setText('双击门店查看相关政策。')
    else:
        desk.policy_note.setText('每项显示当前版本最近签发日。已关联 PO 按仓单计，待提交也算。无差额、有差额、待核和未签发按门店 × 商品计。关联前暂计，双击看每款差多少。')
    if getattr(desk,'_store_layout',None)!=stores:
        desk._store_layout=stores
        fm=t.fontMetrics()
        samples=(('门店名称名称名称名称','ABCDEFGHIJKLM','相关政策','有效期内','未到时段','已到期','目标行') if stores else
                 ('门店商品补货计划 · V12','独立 · 未分配','已关联 PO','实配暂计 999/999','有差额','待核','未签发',
                  '2026-12-06','时段状态','门店数','目标方式','2026-12-06 09:00 至 2026-12-13 09:00'))
        for j,s in enumerate(samples):
            if not stores and j<len(TIPS):t.horizontalHeaderItem(j).setToolTip(TIPS[j])
            t.setColumnWidth(j,max(fm.horizontalAdvance(s),fm.horizontalAdvance(t.horizontalHeaderItem(j).text()))+24)
        t.verticalHeader().setDefaultSectionSize(max(34,fm.height()+18))
    if stores:return
    visible=[]
    for i,((key,),row) in enumerate(desk.pending_rows):
        stats=desk.policy_stats[key]
        visible.append(stats)
        for j,val in enumerate(row):
            item=t.item(i,j)
            tip=stats.get('issue') or (TIPS[j] if j<len(TIPS) else '')
            item.setToolTip(str(val)+(' · '+tip if tip else ''))
            if 1<=j<=9:item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            if j==2 and stats.get('orders'):item.setData(ROLE,stats['linked']/stats['orders'])
            if (j==1 and stats.get('done')) or (j==4 and stats.get('gaps')) or (j==5 and stats.get('review')):
                font=item.font()
                font.setBold(True)
                item.setFont(font)
                item.setForeground(QColor('#076256' if j==1 else '#9c4511'))
    def count(choice):
        return sum(bool(overview.includes(s,choice)) for s in visible)
    desk.policy_totals.setText(f"显示 {len(visible)}/{len(desk.policy_entries)} 项政策　·　分配完毕 {count('分配完毕')} 项"
                              f"　·　有差额 {count('有差额')} 项　·　待核 {count('待核')} 项")
