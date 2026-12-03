"""One default location for export/save dialogs. Temporary choices never persist."""
import os
from pathlib import Path
from PySide6.QtCore import QStandardPaths, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDialog, QFileDialog,
                               QFormLayout, QHBoxLayout, QLineEdit, QMessageBox, QVBoxLayout)
from ui_controls import button, label
import export_settings as settings

def config_path(parent):
    obj = parent
    while obj is not None:
        repo = getattr(obj, 'repository', None)
        if repo is not None and hasattr(repo, 'folder'): return Path(repo.folder)/settings.FILENAME
        obj = obj.parentWidget() if hasattr(obj, 'parentWidget') else None
    from data_location import root
    folder = root()
    return Path(folder)/settings.FILENAME

def initial_directory(parent, fallback=''):
    try:
        configured = settings.load(config_path(parent))
        if configured: return settings.validate(configured)
    except (OSError, ValueError) as exc:
        QMessageBox.warning(parent, '默认导出位置暂不可用', str(exc)+'\n请在本次窗口重新选择保存位置，或打开“导出设置”修改。原配置保留。')
    if fallback and Path(fallback).is_dir(): return str(fallback)
    return QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DocumentsLocation)

def save_file(parent, caption, filename='', file_filter='', **kwargs):
    p = Path(filename) if filename else None
    fallback = str(p.parent) if p and p.is_absolute() else ''
    folder = initial_directory(parent, fallback)
    proposed = str(Path(folder)/p.name) if p else folder
    return QFileDialog.getSaveFileName(parent, caption, proposed, file_filter, **kwargs)

def directory(parent, caption, initial='', **kwargs):
    return QFileDialog.getExistingDirectory(parent, caption, initial_directory(parent, initial), **kwargs)

class ExportSettingsDialog(QDialog):
    def __init__(self, host):
        super().__init__(host); self.path=config_path(host); self.setWindowTitle('导出设置'); self.resize(790,440)
        v=QVBoxLayout(self); v.addWidget(label('默认导出位置','section')); row=QHBoxLayout(); self.directory=QLineEdit(); self.directory.setPlaceholderText('未设置时使用系统文档目录'); row.addWidget(self.directory,1); row.addWidget(button('选择文件夹',self.browse)); v.addLayout(row)
        row=QHBoxLayout(); row.addWidget(button('使用系统文档目录',lambda:self.directory.setText(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DocumentsLocation)))); row.addStretch(); v.addLayout(row)
        v.addWidget(label('适用于确认单、内部明细、归档、生命周期、原件和模板。每次仍可临时改选；临时选择不会修改默认值。','muted'))
        v.addWidget(label('正式签发单保护','section'))
        permissions = QFormLayout()
        self.issued_modes = {}
        for sheet in settings.ISSUED_SHEETS:
            combo = QComboBox()
            combo.setAccessibleName(sheet + '编辑权限')
            combo.addItem('A–U 只读', settings.READ_ONLY)
            combo.addItem('仅商品行 Q 列可改', settings.QUANTITY_ONLY)
            combo.addItem('整页可编辑', settings.UNPROTECTED)
            self.issued_modes[sheet] = combo
            permissions.addRow(sheet, combo)
        v.addLayout(permissions)
        self.lock_structure = QCheckBox('保护工作簿结构，限制新增、删除、改名和移动工作表')
        v.addWidget(self.lock_structure)
        hint = label('三页可用预设筛选。V 列可填标记，W 列起可自算。重新导出采用已保存设置，同批重试沿用原配置。','muted')
        hint.setWordWrap(True)
        v.addWidget(hint)
        v.addWidget(label('配置文件存储位置（随本机资料保留，升级程序后继续使用）'))
        self.location=QLineEdit(str(self.path)); self.location.setReadOnly(True); v.addWidget(self.location)
        row=QHBoxLayout(); row.addWidget(button('复制配置文件位置',lambda:QApplication.clipboard().setText(str(self.path)))); row.addWidget(button('打开配置文件夹',self.open_config_folder)); row.addStretch(); v.addLayout(row)
        self.note=label('只保存导出偏好，不移动已有文件或修改计算参数。','muted'); v.addWidget(self.note)
        protection = settings.DEFAULT_ISSUED_PROTECTION
        try:
            preferences = settings.load_preferences(self.path)
            self.directory.setText(preferences.directory)
            protection = preferences.issued_protection or protection
        except (OSError, ValueError) as exc:
            self.note.setText(str(exc) + '，请核对设置后保存。')
        for sheet, combo in self.issued_modes.items():
            combo.setCurrentIndex(combo.findData(protection[sheet]))
        self.lock_structure.setChecked(protection['lock_structure'])
        row=QHBoxLayout(); cancel=button('取消',self.reject); cancel.setDefault(True); row.addWidget(cancel); self.save_btn=button('保存设置',self.save,True); self.save_btn.setAutoDefault(False); row.addWidget(self.save_btn); v.addLayout(row)
    def browse(self):
        initial=self.directory.text().strip()
        if not initial or not Path(initial).is_dir():initial=QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DocumentsLocation)
        selected=QFileDialog.getExistingDirectory(self,'选择默认导出文件夹',initial)
        if selected:self.directory.setText(selected)
    def open_config_folder(self):
        if self.path.parent.is_dir():QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.path.parent)))
        else:QMessageBox.information(self,'配置文件夹尚未创建','保存设置后会创建：'+str(self.path.parent))
    def save(self):
        try:
            protection = {sheet: combo.currentData() for sheet, combo in self.issued_modes.items()}
            protection['lock_structure'] = self.lock_structure.isChecked()
            settings.save(self.path, self.directory.text(), issued_protection=protection)
            self.accept()
        except (OSError,ValueError) as exc:QMessageBox.warning(self,'设置未保存',str(exc))
