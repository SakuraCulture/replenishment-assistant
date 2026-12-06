"""Use real dialogs on the isolated synthetic store fixture. Never publish."""
from unittest.mock import patch

from openpyxl import load_workbook
from PySide6.QtWidgets import QComboBox, QFileDialog, QInputDialog

import special_plans as sp
from policy_editor_ui import PolicyEditor, ImportReview
from policy_targets import Catalog, quantity_label
from special_ui import Desk, Editor


def exercise(win,modal,evidence,click,shot,check,button):
    folder=evidence/'空白模板'
    folder.mkdir()
    desk=Desk(win,'policy')
    desk.show()
    catalog=Catalog(desk.path)
    mode='固定新增'
    def handle(dialog):
        if isinstance(dialog,QInputDialog) and dialog.windowTitle()=='下载政策导入模板':
            cb=dialog.findChild(QComboBox)
            check(cb.count()==2,'首页可选逐店明细和每款默认数量')
            cb.setCurrentIndex(0)
            shot(dialog,'模板类型');dialog.accept()
        elif isinstance(dialog,ImportReview):
            shot(dialog,mode+'导入预览')
            check(dialog.table.horizontalHeaderItem(4).text()=='供货仓','导入核对显示供货仓 '+mode)
            check(not any(r.get('error') for r in dialog.rows),mode+'全部识别')
            click(button(dialog,'加入所选行'))
        else:return False
        return True
    modal['handler']=handle
    def save(dialog,caption,dest):
        def choose(parent,title,suggested,types):
            check(suggested==dest.name,'默认文件名 '+suggested)
            return str(dest),types.split(';;')[0]
        with patch.object(QFileDialog,'getSaveFileName',side_effect=choose):
            click(button(dialog,caption))
        check(dest.is_file(),'已下载 '+dest.name)
    def import_file(dialog,caption,source):
        with patch.object(QFileDialog,'getOpenFileName',return_value=(str(source),'')):
            click(button(dialog,caption))
        if modal['error']:raise RuntimeError(modal['error'])
    shot(desk,'首页下载')
    save(desk,'下载政策导入模板',evidence/'政策单_逐店逐款_门店执行明细.xlsx')
    for mode in sp.MODES:
        edit=PolicyEditor(desk,catalog)
        edit.show();edit.name.setText('隔离模板核对')
        edit.mode.setCurrentText(mode)
        target=folder/('政策单_'+mode+'_门店执行明细.xlsx')
        shot(edit,mode+'下载入口')
        save(edit,'下载门店明细模板',target)
        with patch.object(QFileDialog,'getSaveFileName',return_value=('','')):
            click(button(edit,'下载门店明细模板'))
        check(not edit.details and not edit.store_picker.checked,'保存或取消均不采用目标 '+mode)
        book=load_workbook(target)
        s=book.active
        check(edit.default_unit is None and list(s.values)==[('门店编码','商品编码',quantity_label(mode),'供货仓')],
              mode+'四列表头，无单位输入框')
        check(s.column_dimensions['A'].number_format==s.column_dimensions['B'].number_format=='@'
              and {v.type:str(v.sqref) for v in s.data_validations.dataValidation}==
                  {'decimal':'C2:C1048576','list':'D2:D1048576'},mode+'编码为文本，C 列数量、D 列选仓')
        s.append(['NS03','SAME',24,None])
        s.append(['NS03','DAY45',18,'河北仓'])
        filled=evidence/(mode+'填表.xlsx')
        book.save(filled);book.close()
        if mode=='持有下限':
            import_file(edit,'导入门店执行明细',evidence/'固定新增填表.xlsx')
            check(not edit.details and '目标持有量' in edit.error.text(),'错误目标类型拒绝导入')
            shot(edit,'错用类型')
        import_file(edit,'导入门店执行明细',filled)
        check(len(edit.details)==2 and edit.pages.currentIndex()==1,mode+'加入两行原表明细')
        for _ in range(3):click(edit.forward)
        shot(edit,mode+'发布前核对')
        items={r['sku']:r for _,r,reason in edit.review_rows if not reason}
        check(edit.grid.horizontalHeaderItem(4).text()=='商品名称' and
              all(not x.get('unit') for x in items.values()),mode+'按 SKU 读取，发布前展示商品名称')
        check(len(items)==2 and items['SAME']['auto_warehouse'] and items['SAME']['target']=='24'
              and not items['DAY45']['auto_warehouse'] and items['DAY45']['warehouse']=='河北仓'
              and items['DAY45']['target']=='18',mode+'数量保持24和18，自动仓和指定仓正确')
        edit.reject()
    mode='兼容旧表'
    edit=PolicyEditor(desk,catalog);edit.show();edit.name.setText(mode)
    book=load_workbook(evidence/'固定新增填表.xlsx')
    s=book.active;s.insert_cols(3);s['C1']='库存单位';s['C2']='箱'
    book.save(evidence/'旧表含单位.xlsx');book.close()
    import_file(edit,'导入门店执行明细',evidence/'旧表含单位.xlsx')
    check(edit.details['NS03','SAME']['target']=='24' and edit.details['NS03','DAY45']['target']=='18'
          and not any(x.get('unit') for x in edit.details.values()),'旧表单位写箱或留空均按 SKU 数量导入')
    edit.reject()
    mode='纯商品'
    edit=PolicyEditor(desk,catalog)
    edit.show();edit.name.setText('纯商品验证');click(edit.forward)
    edit.store_picker.select(['NS03']);click(edit.forward)
    shot(edit,'纯商品入口')
    target=folder/'政策单_纯商品.xlsx'
    save(edit,'下载纯商品模板',target)
    book=load_workbook(target)
    book.active.append(['SAME',None])
    book.save(evidence/'纯商品填表.xlsx');book.close()
    import_file(edit,'导入纯商品',evidence/'纯商品填表.xlsx')
    check(list(edit.product_picker.checked)==['SAME'],'纯商品只填编码，采用一款')
    edit.reject()
    old=Editor(desk);old.show()
    save(old,'下载货盘 CSV 模板',folder/'政策单_旧货盘.csv')
    original=(folder/'政策单_旧货盘.csv').read_text('utf-8-sig')
    check(original.strip()=='store,sku,target','政策货盘 CSV 只需门店、SKU、目标量')
    filled=evidence/'旧货盘填表.csv'
    filled.write_text(original+'NS03,SAME,12\n','utf-8-sig')
    import_file(old,'导入货盘 CSV',filled)
    check('NS03,SAME,12' in old.lines.toPlainText(),'三列货盘 CSV 已读回')
    shot(old,'旧货盘导入');old.reject()
    with sp.connection(desk.path) as db:
        check(not sp.exists(db) or db.execute('SELECT count(*) FROM special_plans').fetchone()[0]==0,
              '仅导入和核对，未发布政策')
    from policy_plan_smoke import exercise as plan
    plan(desk,catalog,modal,evidence,click,shot,check,button)
    desk.reject()
