"""Small product-workbench controls shared across business stages."""
from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (QHeaderView, QHBoxLayout, QLineEdit, QSizePolicy,
                               QToolButton, QTreeWidget, QTreeWidgetItem)

from ui_controls import label


def title_row(name):
    row = QHBoxLayout()
    title = label('商品决策工作台 · ' + name, 'section')
    title.setWordWrap(False)
    row.addWidget(title)
    row.addStretch()
    return row


def product_search(prompt='搜索商品名称 / 编码 / 条码'):
    search = QLineEdit()
    search.setClearButtonEnabled(True)
    search.setPlaceholderText(prompt)
    return search


class Groups(QTreeWidget):
    """Retain the active condition and the entry points for mandatory review."""

    def __init__(self, sections, captions, preferences, parent=None, *, help_for=None, pinned=()):
        super().__init__(parent)
        self.setAccessibleName('商品快捷分组')
        self.setColumnCount(2)
        self.setHeaderHidden(True)
        self.setUniformRowHeights(True)
        self.setIndentation(14)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.captions = captions
        self.tips = help_for or {}
        self.preferences = preferences
        self.pinned = set(pinned)
        self.items = {}
        self.values = {}
        self.show_all = preferences.get('show_all_groups', False)
        header = self.header()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Fixed)
        self.setColumnWidth(1, self.fontMetrics().horizontalAdvance('999,999') + 14)
        collapsed = set(preferences.get('collapsed_groups', ()))
        for title, keys in sections:
            parent_item = QTreeWidgetItem([title])
            parent_item.setFlags(Qt.ItemFlag.ItemIsEnabled)
            self.addTopLevelItem(parent_item)
            parent_item.setExpanded(title not in collapsed)
            for key in keys:
                child = QTreeWidgetItem([captions[key], '0'])
                child.setData(0, Qt.ItemDataRole.UserRole, key)
                child.setTextAlignment(1, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                child.setToolTip(0, self.tips.get(key, captions[key]))
                parent_item.addChild(child)
                self.items[key] = child
        self.itemExpanded.connect(self.remember_expansion)
        self.itemCollapsed.connect(self.remember_expansion)
        self.currentItemChanged.connect(lambda *_: self.update_visibility())

    def remember_expansion(self, _):
        self.preferences['collapsed_groups'] = [
            self.topLevelItem(i).text(0) for i in range(self.topLevelItemCount())
            if not self.topLevelItem(i).isExpanded()
        ]

    def select(self, key):
        item = self.items[key]
        item.parent().setExpanded(True)
        item.parent().setHidden(False)
        item.setHidden(False)
        self.setCurrentItem(item)
        self.scrollToItem(item)

    def update_counts(self, values):
        self.values = values
        for key, item in self.items.items():
            value = values.get(key, 0)
            text = f'{value:,}' if isinstance(value, int) else str(value)
            if item.text(1) != text:
                item.setText(1, text)
                tip = self.tips.get(key, self.captions[key]) + ' · ' + text
                item.setToolTip(0, tip)
                item.setToolTip(1, tip)
        self.update_visibility()

    def update_visibility(self):
        current = self.currentItem()
        with QSignalBlocker(self):
            for key, item in self.items.items():
                item.setHidden(not (self.show_all or self.values.get(key) or key in self.pinned or item == current))
            for i in range(self.topLevelItemCount()):
                group = self.topLevelItem(i)
                group.setHidden(all(group.child(j).isHidden() for j in range(group.childCount())))

    def toggle_all(self, shown):
        self.show_all = shown
        self.preferences['show_all_groups'] = shown
        self.update_visibility()


def group_visibility_control(groups):
    control = QToolButton()
    control.setText('显示零命中')
    control.setCheckable(True)
    control.setChecked(groups.show_all)
    control.setToolTip('显示所有适用分组，包括当前零命中的分组。')
    control.toggled.connect(groups.toggle_all)
    return control


def scope_navigation(combo, parent=None):
    strip = QHBoxLayout()
    back, forward = QToolButton(parent), QToolButton(parent)
    back.setText('‹')
    forward.setText('›')
    back.setAccessibleName('上一家门店')
    forward.setAccessibleName('下一家门店')
    back.setToolTip('上一家门店')
    forward.setToolTip('下一家门店')
    combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
    strip.addWidget(combo, 1)
    strip.addWidget(back)
    strip.addWidget(forward)
    def update(index):
        back.setEnabled(combo.count() > 2 and index > 1)
        forward.setEnabled(combo.count() > 2 and index < combo.count() - 1)
    back.clicked.connect(lambda: combo.setCurrentIndex(combo.currentIndex() - 1))
    forward.clicked.connect(lambda: combo.setCurrentIndex(combo.currentIndex() + 1))
    combo.currentIndexChanged.connect(update)
    update(combo.currentIndex())
    return strip
