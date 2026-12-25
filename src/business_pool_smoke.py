"""Synthetic two-store probe inside the isolated daily workbook replay."""
def review(run):
    from preissue_ui import FinalListDialog
    from final_list_bulk_ui import plan
    from PySide6.QtTest import QTest
    w=run.win
    dlg=FinalListDialog(w,list(w.results))
    dlg.show()
    try:
        QTest.qWait(200)
        model=dlg.model
        run.result['pools']={row['E']:row.get('_business_pool') for _,row in model.entries}
        for key,label,count in [('idle','未经营',10),('retired_must','淘汰与必采',2),
                                ('transit_only','在途防重',2),('reopen_ok','可重新铺货',6)]:
            dlg.show_special_group(key)
            QTest.qWait(250)
            run.shot(dlg,label)
            n=dlg.proxy.rowCount()
            run.mark(label,n==count,actual=n)
        indices=[i for i,(_,row) in enumerate(model.entries)
                 if row['E'][1:] in ('idle','retired','transit','none')]
        for mode,count in [('add',0),('reintroduce',4)]:
            batch=plan(model,indices,mode,1,'核验',allow_skips=True)
            run.mark(mode,batch['changed']==count,changed=batch['changed'],skips=len(batch['skipped']))
    finally:
        dlg.hide()
        dlg.deleteLater()
