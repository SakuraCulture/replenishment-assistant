"""Small product-workbench controls shared across business stages."""
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QHBoxLayout, QLabel, QLineEdit, QPushButton, QScrollArea, QSizePolicy, QToolButton, QVBoxLayout, QWidget,
)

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


class Groups(QScrollArea):
    """Retain the active condition and the entry points for mandatory review."""

    selected = Signal(str)

    def __init__(self, sections, captions, preferences, parent=None, *, help_for=None, pinned=()):
        super().__init__(parent)
        self.setObjectName('quickGroups')
        self.setAccessibleName('商品快捷分组')
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setStyleSheet("""
            QScrollArea#quickGroups {background:white;border:1px solid #DFE7E9;border-radius:4px;}
            QWidget#groupContents {background:white;}
            QToolButton#groupHeading {text-align:left;border:0;padding:4px;color:#355A60;}
            QPushButton#groupChoice {text-align:left;border:1px solid transparent;padding:0;border-radius:4px;}
            QPushButton#groupChoice:checked {background:#DDEFEA;border-color:#BDD8D3;}
            QPushButton#groupChoice:hover {background:#EAF3F3;}
            QPushButton#groupChoice:focus, QToolButton#groupHeading:focus {border:1px solid #78AAA4;}
        """)
        self.captions = captions
        self.tips = help_for or {}
        self.preferences = preferences
        self.pinned = set(pinned)
        self.items, self.count_labels, self.sections, self.headings = {}, {}, {}, {}
        self.values = {}
        self.current_key = ''
        self.show_all = preferences.get('show_all_groups', False)
        content = QWidget()
        content.setObjectName('groupContents')
        outer = QVBoxLayout(content)
        outer.setContentsMargins(2, 2, 2, 2)
        outer.setSpacing(0)
        self.setWidget(content)
        collapsed = set(preferences.get('collapsed_groups', ()))
        for title, keys in sections:
            heading = QToolButton()
            heading.setObjectName('groupHeading')
            heading.setText(title)
            heading.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
            heading.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            heading.setCheckable(True)
            heading.setChecked(title not in collapsed)
            outer.addWidget(heading)
            section = QWidget()
            rows = QVBoxLayout(section)
            rows.setContentsMargins(9, 0, 2, 2)
            rows.setSpacing(0)
            outer.addWidget(section)
            self.sections[title] = (heading, section, tuple(keys))
            for key in keys:
                choice = QPushButton()
                choice.setObjectName('groupChoice')
                choice.setCheckable(True)
                choice.setAccessibleName(captions[key])
                choice.setToolTip(self.tips.get(key, captions[key]))
                line = QHBoxLayout(choice)
                line.setContentsMargins(6, 2, 5, 2)
                line.setSpacing(4)
                caption = QLabel(captions[key])
                caption.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
                count = QLabel('0')
                for display in (caption, count):
                    display.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
                line.addWidget(caption, 1)
                line.addWidget(count)
                rows.addWidget(choice)
                self.items[key], self.count_labels[key], self.headings[key] = choice, count, heading
                choice.clicked.connect(lambda _, value=key: self.on_click(value))
            heading.toggled.connect(self.remember_expansion)
        outer.addStretch()
        self.update_visibility()

    def on_click(self, key):
        handler = getattr(self, 'combine', None)
        if handler is not None:
            handler(key)
        else:
            self.select(key)

    def mark_combined(self, active):
        # Keep old programmatic navigation separate from the direct multi-choice gestures.
        for k,item in self.items.items():
            item.setChecked(k in active or (not active and k == self.current_key))
        self.update_visibility()

    def remember_expansion(self, _):
        self.preferences['collapsed_groups'] = [
            title for title, (heading, _, _) in self.sections.items() if not heading.isChecked()
        ]
        self.update_visibility()

    def select(self, key):
        previous, self.current_key = self.current_key, key
        if previous and previous != key:
            self.items[previous].setChecked(False)
        choice = self.items[key]
        choice.setChecked(True)
        self.headings[key].setChecked(True)
        self.update_visibility()
        self.ensureWidgetVisible(choice, 0, 4)
        if previous != key:
            self.selected.emit(key)

    def update_counts(self, values):
        self.values = values
        for key, item in self.items.items():
            value = values.get(key, 0)
            text = f'{value:,}' if isinstance(value, int) else str(value)
            count = self.count_labels[key]
            if count.text() != text:
                count.setText(text)
                tip = self.tips.get(key, self.captions[key]) + ' · ' + text
                item.setToolTip(tip)
                item.setAccessibleDescription(text)
        self.update_visibility()

    def update_visibility(self):
        for key, item in self.items.items():
            item.setVisible(bool(self.show_all or self.values.get(key) or key in self.pinned or key == self.current_key or item.isChecked()))
        for heading, content, keys in self.sections.values():
            available = any(not self.items[key].isHidden() for key in keys)
            heading.setVisible(available)
            content.setVisible(available and heading.isChecked())
            heading.setArrowType(Qt.ArrowType.DownArrow if heading.isChecked() else Qt.ArrowType.RightArrow)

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
