"""Edit all final-list filters together, with a fixed confirmation area."""
import copy

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QComboBox, QDialog, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QListWidget,
                               QListWidgetItem, QScrollArea, QVBoxLayout, QWidget)
import final_list_filters as rules
from final_list_insights import COMBINATION_GROUPS, GROUPS
from ui_controls import button


class FilterDialog(QDialog):
    def __init__(self, rows, spec, parent=None, *, fields=None, scope=None, numeric_fields=None, category_values=None):
        super().__init__(parent)
        self.setWindowTitle(rules.FILTER_TITLE)
        self.spec = copy.deepcopy(spec)
        self.numeric_fields = rules.FIELDS if numeric_fields is None else numeric_fields
        layout = QVBoxLayout(self)
        contents = QWidget()
        body = QVBoxLayout(contents)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(contents)
        layout.addWidget(scroll, 1)

        self.legacy = {}
        if fields is not None:
            grid = QGridLayout()
            for i, (key, title) in enumerate((('scope', '查看范围'), ('group', '原商品分组'), ('quantity', '数量'),
                                                ('adjustment', '调整来源'), ('budget', '预算'), ('must_legacy', '优先级'))):
                source = scope if key == 'scope' else fields['must' if key == 'must_legacy' else key]
                combo = QComboBox()
                for j in range(source.count()):
                    combo.addItem(source.itemText(j), source.itemData(j))
                combo.setCurrentIndex(source.currentIndex())
                self.legacy[key] = combo
                row, column = divmod(i, 2)
                grid.addWidget(QLabel(title), row, column * 2)
                grid.addWidget(combo, row, column * 2 + 1)
            body.addLayout(grid)

        self.lists = {}
        if numeric_fields is None:
            choices = QHBoxLayout()
            for key, title, model in (('categories', '商品原始类目', False), ('profiles', '模型分类', True)):
                values = set(category_values[key]) if category_values is not None else {rules.category(row, model) for row in rows}
                values.update(spec.get(key, []))
                self.choice_list(choices, key, title, [(v, v or '资料缺失') for v in sorted(values, key=str)])
                if key == 'categories':
                    tags = (set(category_values.get('tags', ())) if category_values is not None else
                            {tag for row in rows for tag in rules.exclusions.tag_choices(row)})
                    tags.update(spec.get('tags', ()))
                    self.choice_list(choices, 'tags', '商品标签', [
                        (v, '标签资料缺失' if v is None else v or '无标签') for v in sorted(tags, key=str)])
            self.choice_list(choices, 'groups', '叠加业务条件', [(k, GROUPS[k]) for k in COMBINATION_GROUPS])
            body.addLayout(choices)

        info = QLabel('数值与勾选的业务条件须同时满足。类目、标签各组内任选其一，组间同时满足。' if numeric_fields is None
                      else '各项数值条件须同时满足。')
        info.setWordWrap(True)
        body.addWidget(info)
        grid = QGridLayout()
        self.numbers = {}
        for i, (key, title) in enumerate(self.numeric_fields.items()):
            op, low, high = QComboBox(), QLineEdit(), QLineEdit()
            for code, name in rules.OPS.items():
                op.addItem(name, code)
            low.setPlaceholderText('数值 / 区间下限')
            high.setPlaceholderText('区间上限')
            condition = spec.get('numbers', {}).get(key, {})
            op.setCurrentIndex(max(0, op.findData(condition.get('op', 'any'))))
            low.setText(str(condition.get('low', '')))
            high.setText(str(condition.get('high', '')))
            def enable(_, combo=op, first=low, last=high):
                first.setEnabled(combo.currentData() not in ('any', 'missing'))
                last.setEnabled(combo.currentData() == 'between')
            op.currentIndexChanged.connect(enable)
            enable(0)
            for j, widget in enumerate((QLabel(title), op, low, high)):
                grid.addWidget(widget, i, j)
            self.numbers[key] = (op, low, high)
        body.addLayout(grid)
        bottom = QGridLayout()
        self.states = {}
        self.threshold = None
        if numeric_fields is None:
            for i, (key, labels) in enumerate(rules.STATES.items()):
                combo = QComboBox()
                for value, text in labels.items():
                    combo.addItem(text, value)
                combo.setCurrentIndex(max(0, combo.findData(spec.get(key, ''))))
                bottom.addWidget(QLabel('必采状态' if key == 'must' else '风险状态'), i, 0)
                bottom.addWidget(combo, i, 1)
                self.states[key] = combo
            self.threshold = QLineEdit(str(spec.get('high_value_threshold') or ''))
            self.threshold.setPlaceholderText('未设置 · 用于「高货值补货商品」快捷分组')
            bottom.addWidget(QLabel('高货值门槛（元）'), 2, 0)
            bottom.addWidget(self.threshold, 2, 1)
        body.addLayout(bottom)
        body.addStretch()
        self.error = QLabel()
        self.error.setStyleSheet('color:#A04432;')
        self.error.setWordWrap(True)
        layout.addWidget(self.error)
        actions = QHBoxLayout()
        actions.addWidget(button('重置条件', self.reset))
        actions.addStretch()
        actions.addWidget(button('取消', self.reject))
        actions.addWidget(button('应用筛选', self.accept, True))
        layout.addLayout(actions)
        from table_readability import fit_window
        fit_window(self, 830, 690)

    def choice_list(self, choices, key, title, values):
        col = QVBoxLayout()
        col.addWidget(QLabel(title))
        search = QLineEdit()
        search.setPlaceholderText('搜索选项')
        col.addWidget(search)
        listing = QListWidget()
        listing.setMinimumHeight(82)
        listing.setMaximumHeight(128)
        col.addWidget(listing)
        self.lists[key] = listing
        selected = set(self.spec.get(key, ()))
        for value, caption in values:
            item = QListWidgetItem(caption)
            item.setData(Qt.ItemDataRole.UserRole, value)
            item.setCheckState(Qt.CheckState.Checked if value in selected else Qt.CheckState.Unchecked)
            listing.addItem(item)
        search.textChanged.connect(lambda text: self.find_category(listing, text))
        col.addWidget(button('清空本组', lambda: self.clear_category(listing)))
        choices.addLayout(col)

    def find_category(self, view, text):
        for i in range(view.count()):
            item = view.item(i)
            item.setHidden(text.casefold() not in item.text().casefold())

    def clear_category(self, view):
        for i in range(view.count()):
            view.item(i).setCheckState(Qt.CheckState.Unchecked)

    def reset(self):
        for view in self.lists.values():
            self.clear_category(view)
        for op, low, high in self.numbers.values():
            op.setCurrentIndex(0)
            low.clear()
            high.clear()
        for combo in (*self.legacy.values(), *self.states.values()):
            combo.setCurrentIndex(0)
        if self.threshold is not None:
            self.threshold.clear()

    def accept(self):
        spec = {}
        for key, view in self.lists.items():
            spec[key] = [item.data(Qt.ItemDataRole.UserRole) for i in range(view.count())
                         if (item := view.item(i)).checkState() == Qt.CheckState.Checked]
        spec['numbers'] = {key: {'op': op.currentData(), 'low': low.text().strip(), 'high': high.text().strip()}
                           for key, (op, low, high) in self.numbers.items() if op.currentData() != 'any'}
        spec.update({key: combo.currentData() for key, combo in self.states.items() if combo.currentData()})
        if self.threshold is not None and self.threshold.text().strip():
            spec['high_value_threshold'] = self.threshold.text().strip()
        try:
            if self.threshold is None:
                rules.validate_numbers(spec['numbers'], self.numeric_fields)
            else:
                rules.validate(spec)
        except ValueError as exc:
            self.error.setText(str(exc))
            return
        self.spec = spec
        super().accept()
