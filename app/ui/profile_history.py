"""Review and explicitly correct one profile period, or split it at a new date."""

from dataclasses import replace
from datetime import date, time

from PySide6.QtCore import Qt, QTime, Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QHBoxLayout,
    QLabel, QMessageBox, QPushButton, QTableWidget, QTableWidgetItem, QTimeEdit, QVBoxLayout,
)

from app.profile_revisions import ProfilePeriod, RevisionChange, RevisionPreview
from .context import PostCommitRecalculationError, UIContext
from .date_field import DateField
from .numeric_input import PreciseDoubleSpinBox


def _impact_text(plan: RevisionPreview) -> str:
    change = plan.change
    day = change.effective_from
    action = (f"修正版本 #{change.source.revision_id}" if change.mode == "correct"
              else f"新增版本（基于 #{change.source.revision_id}）")
    first = max(day, plan.first_weight)
    direct = f"{first} 至 {plan.direct_through}" if first <= plan.direct_through else "无（早于首个实际称重）"
    earlier = (f"另有自 {plan.prior_dirty_from} 起的待重算结果，将一并处理。"
               if plan.prior_dirty_from is not None and plan.prior_dirty_from < day else "")
    return (
        f"{action}\n资料生效：{day} 至 {change.source.end or '无后续版本'}\n"
        f"直接影响的计算日期（含首尾）：{direct}\n"
        f"从 {day} 起标记派生结果待重算，处理至 {plan.rebuild_through}。后续版本的资料值不会被改写，"
        f"但体重推算和滚动校准可能受前序结果影响。{earlier}缺失缓存按原规则处理。\n\n"
        "原始称重、饮食、运动及营养快照不变。确认保存？"
    )


class RevisionEditor(QDialog):
    def __init__(self, context: UIContext, change: RevisionChange, parent=None):
        super().__init__(parent)
        self._context = context
        self._change = change
        self.recalculation_pending = False
        self.setWindowTitle("修正所选资料版本" if change.mode == "correct" else "新增生效日期")
        v = change.values
        form = QFormLayout()
        form.addRow("生效日期", QLabel(change.effective_from.isoformat()))
        form.addRow("资料来源", QLabel(f"版本 #{change.source.revision_id}（{change.source.start} 生效）"))
        self.gender = QComboBox()
        self.gender.addItem("男性", "male")
        self.gender.addItem("女性", "female")
        self.gender.setCurrentIndex(self.gender.findData(v.gender))
        form.addRow("性别", self.gender)
        self.birth = DateField("出生日期", v.birth_date)
        form.addRow("出生日期", self.birth)

        def number(label, value, low, high, step):
            editor = PreciseDoubleSpinBox()
            editor.setRange(low, high)
            editor.setSingleStep(step)
            editor.setValue(value)
            editor.setAccessibleName(label)
            form.addRow(label, editor)
            return editor

        def clock(label, value):
            stored = time.fromisoformat(value)
            editor = QTimeEdit(QTime(stored.hour, stored.minute))
            editor.setDisplayFormat("HH:mm")
            editor.setAccessibleName(label)
            form.addRow(label, editor)
            return editor

        self.height = number("身高 (cm)", v.height_cm, 80, 250, 1)
        self.wake = clock("起床时间", v.wake_time)
        self.sleep = clock("睡眠时间", v.sleep_time)
        self.awake_factor = number("清醒活动系数", v.awake_multiplier, 0.5, 3, 0.05)
        self.sleep_factor = number("睡眠消耗系数", v.sleep_multiplier, 0.5, 1.5, 0.05)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        buttons.addButton("预览并保存…", QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.accepted.connect(self._preview_and_save)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(buttons)

    @staticmethod
    def _clock_value(editor: QTimeEdit, original: str) -> str:
        old = time.fromisoformat(original)
        chosen = editor.time()
        if (chosen.hour(), chosen.minute()) == (old.hour, old.minute):
            return original
        return chosen.toString("HH:mm")

    def _preview_and_save(self):
        v = self._change.values
        try:
            values = replace(
                v, gender=self.gender.currentData(), birth_date=self.birth.day(), height_cm=self.height.value(),
                wake_time=self._clock_value(self.wake, v.wake_time),
                sleep_time=self._clock_value(self.sleep, v.sleep_time),
                awake_multiplier=self.awake_factor.value(), sleep_multiplier=self.sleep_factor.value(),
            )
            plan = self._context.preview_profile_revision(replace(self._change, values=values))
        except Exception as exc:
            QMessageBox.warning(self, "无法预览，未保存", str(exc))
            return
        answer = QMessageBox.question(
            self, "确认资料变更及计算范围", _impact_text(plan),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            self._context.save_profile_revision(plan)
        except PostCommitRecalculationError as exc:
            self.recalculation_pending = True
            QMessageBox.warning(self, "资料已保存，图表待重算", str(exc))
        except Exception as exc:
            QMessageBox.warning(self, "资料未保存", str(exc))
            return
        self.accept()


class ProfileHistoryDialog(QDialog):
    revision_saved = Signal(bool)  # True only when the committed revision still needs a rebuild.

    def __init__(self, context: UIContext, parent=None):
        super().__init__(parent)
        self._context = context
        self._periods: tuple[ProfilePeriod, ...] = ()
        self.setWindowTitle("历史资料版本")
        self.resize(880, 430)
        self.table = QTableWidget(0, 8)
        self.table.setAccessibleName("资料版本及有效区间")
        self.table.setHorizontalHeaderLabels(("生效日", "有效至（含）", "性别", "出生日期", "身高 (cm)",
                                              "起床 / 睡眠", "清醒 / 睡眠系数", "公式"))
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.verticalHeader().hide()
        self.correct = QPushButton("修正所选版本…")
        self.correct.clicked.connect(self._correct)
        self.table.itemSelectionChanged.connect(self._selection_changed)
        self.new_day = DateField("新增生效日", date.today())
        self.insert = QPushButton("新增生效日期…")
        self.insert.clicked.connect(self._insert)
        reload_button = QPushButton("重新载入")
        reload_button.clicked.connect(lambda: self.reload())
        commands = QHBoxLayout()
        commands.addWidget(self.correct)
        commands.addStretch()
        commands.addWidget(QLabel("新生效日"))
        commands.addWidget(self.new_day)
        commands.addWidget(self.insert)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        close = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        close.rejected.connect(self.reject)
        footer = QHBoxLayout()
        footer.addWidget(self.status, 1)
        footer.addWidget(reload_button)
        footer.addWidget(close)
        layout = QVBoxLayout(self)
        layout.addWidget(self.table)
        layout.addLayout(commands)
        layout.addLayout(footer)
        self.reload()

    def _selected(self):
        rows = self.table.selectionModel().selectedRows()
        if not rows:
            return None
        item = self.table.item(rows[0].row(), 0)
        key = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
        return next((period for period in self._periods if period.revision_id == key), None)

    def _selection_changed(self):
        period = self._selected()
        self.correct.setEnabled(period is not None and period.start <= date.today())

    def reload(self, focus: date | None = None):
        self.table.clearSelection()
        self.table.setRowCount(0)
        self._periods = ()
        try:
            self._periods = self._context.list_profile_periods()
        except Exception as exc:
            self.status.setText(f"无法读取资料版本：{exc}")
        else:
            self.status.setText("无资料版本。" if not self._periods else f"共 {len(self._periods)} 个版本")
        self.insert.setEnabled(bool(self._periods))
        self.table.setRowCount(len(self._periods))
        for row, p in enumerate(reversed(self._periods)):
            v = p.values
            cells = (p.start, p.end or "无后续版本", "男性" if v.gender == "male" else "女性",
                     v.birth_date, v.height_cm, f"{v.wake_time} / {v.sleep_time}",
                     f"{v.awake_multiplier} / {v.sleep_multiplier}", v.bmr_formula)
            for col, value in enumerate(cells):
                item = QTableWidgetItem(str(value))
                if col == 0:
                    item.setData(Qt.ItemDataRole.UserRole, p.revision_id)
                self.table.setItem(row, col, item)
            if focus == p.start:
                self.table.selectRow(row)
        self.table.resizeColumnsToContents()
        self._selection_changed()

    def _correct(self):
        period = self._selected()
        if period is not None:
            self._edit(RevisionChange("correct", period, period.start, period.values))

    def _insert(self):
        try:
            day = self.new_day.day()
            if day > date.today():
                raise ValueError("新增生效日不能在未来。")
            base = next((p for p in self._periods if p.covers(day)), None)
            if base is None:
                raise ValueError("不能早于首个资料生效日。")
            if day == base.start:
                raise ValueError("该日已有版本，请选择该行并使用“修正所选版本”。")
        except ValueError as exc:
            QMessageBox.warning(self, "无法新增版本", str(exc))
            return
        self._edit(RevisionChange("insert", base, day, base.values))

    def _edit(self, change):
        try:
            editor = RevisionEditor(self._context, change, self)
        except (TypeError, ValueError, OverflowError) as exc:
            QMessageBox.warning(self, "资料无法编辑", f"所选版本含有无法解析的值，未保存。\n\n{exc}")
            return
        if editor.exec() == QDialog.DialogCode.Accepted:
            self.reload(change.effective_from)
            self.revision_saved.emit(editor.recalculation_pending)
        editor.deleteLater()
