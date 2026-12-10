"""One adoption boundary into the existing check/import path; existing state stays until success."""
from pathlib import Path

from PySide6.QtCore import QSignalBlocker
from PySide6.QtWidgets import QMessageBox
import batch_service
from aoxiang_acquisition import verify_loaded


def adopt(host, value, *, guided=False, merge=False):
    if host.worker or host.readonly or host.closing:
        return False
    products = host.products.path if host.master_legacy.isChecked() else host.catalog_repository if host.catalogs else None
    if not products:
        QMessageBox.information(host, '先准备商品资料', '采集文件已保留。请先导入对应仓商品资料，再从翱象采集记录采用本次文件。')
        return False
    if not merge and (host.results or host.sales.paths or host.loaded and not guided):
        answer = QMessageBox.question(host, '采用本次采集文件',
            f'将用本次 {len(value["files"])} 份已验收文件替换当前补货建议批次。检查通过后原结果和人工调整需要重新计算。\n原草稿和签发历史保留。是否继续？',
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        if answer != QMessageBox.StandardButton.Yes:
            return False
    replacing = bool(host.results or host.sales.paths or not guided and host.loaded) and not merge
    if replacing and not host.leave_current('采用翱象采集文件'):
        return False
    if guided or merge:
        host.production.capture()
    host.auto_check.stop()
    incoming = [item['file'] for item in value['files']]
    existing = [p for p in host.sales.paths if p not in incoming] if merge else []
    paths = [*incoming, *existing]

    def success(loaded):
        try:
            verify_loaded(value, loaded, extra_paths=existing)
        except Exception as exc:
            host.failed(str(exc))
            return
        accepted = {str(Path(path).resolve()) for path in incoming}
        prior_source = {f['path']: f['source'] for f in (host.loaded or {}).get('intake', {}).get('files', ())
                        if f.get('source')}
        for report in loaded['intake']['files']:
            if report['path'] in accepted:
                report['source'] = '翱象采集'
            elif report['path'] in prior_source:
                report['source'] = prior_source[report['path']]
        with QSignalBlocker(host.sales):
            host.sales.paths = paths
            host.sales.refresh()
        flow = getattr(host, 'production', None)
        if flow is not None:
            flow.calculate_after_check = guided
            flow.record_acquisition(value)
        host.loaded_ok(loaded)
        omitted = len(value.get('omitted', ()))
        note = f'翱象 {len(incoming)} 份文件已检查并采用'
        if omitted:
            note += f' · {omitted} 家取数未通过，见原采集记录'
        host.status.setText(note + ' · 已解析门店参数。')
    # Keep exact function identity: Worker retains originals and applies its existing cancellation guard.
    host.job(batch_service.load, (paths, products), success)
    return True
