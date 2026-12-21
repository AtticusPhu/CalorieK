"""Food, recipe and CUSTOM intake entry workflow."""

from __future__ import annotations

from app.energy_units import EnergyUnit, format_energy
from .numeric_input import EnergySpinBox, PreciseDoubleSpinBox
from .nutrition import NUTRIENT_CAPTIONS, OptionalNutrientEditor
from app.nutrition import NUTRIENT_NAMES, NutrientValues, NutritionContribution, format_nutrient

from typing import cast

from PySide6.QtCore import QDateTime, QTimer, Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDateTimeEdit,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QGroupBox,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QScrollArea,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .context import (
    FoodServingDTO,
    DailyRecordDTO,
    IntakeEditDraft,
    IntakeSnapshotEdit,
    CustomIntakeEdit,
    CustomIntakeDraft,
    RecordRecalculationError,
    PostCommitRecalculationError,
    IntakeDraft,
    IntakeSection,
    IntakeSourceDTO,
    UIContext,
)


_UNIT_LABELS = {
    "g": "克 (g)",
    "ml": "毫升 (ml)",
    "serving": "份",
    "ratio_percent": "食谱比例 (%)",
}
_CUSTOM_REQUIRED = "请输入名称、单位与总能量。总能量为 0 时请勾选确认。"


def _nutrition_summary(energy: float | None, composition: NutritionContribution, unit: EnergyUnit) -> str:
    parts = [format_energy(energy, unit)] if energy is not None else []
    parts.extend(
        f"{caption} {format_nutrient(getattr(composition.values, name))}"
        for name, caption in zip(NUTRIENT_NAMES, NUTRIENT_CAPTIONS, strict=True)
    )
    if not composition.complete:
        parts.append("营养不完整")
    return "  ·  ".join(parts)


class FoodDialog(QDialog):
    """Prioritize recent/favorite/recipe sources and keep entry to one amount."""

    _SECTIONS: tuple[IntakeSection, ...] = ("recent", "favorites", "recipes", "search")

    def __init__(self, context: UIContext, parent: QWidget | None = None, *, record: DailyRecordDTO | None = None) -> None:
        super().__init__(parent)
        self._context = context
        self._energy_unit = context.get_energy_display_unit()
        self._selected: IntakeSourceDTO | None = None
        self._record = record
        self.changed = False
        self.recalculation_pending = False
        self.setWindowTitle("编辑饮食" if record else "记录饮食")
        self.setMinimumSize(620, 650)
        self.setAccessibleName("饮食编辑" if record else "饮食录入")

        title = QLabel(self.windowTitle())
        title.setObjectName("pageTitle")
        helper = QLabel("历史事件会保存营养快照；以后修改食品或食谱不会改变这次记录。")
        helper.setObjectName("muted")
        helper.setWordWrap(True)
        self.custom_entry = QCheckBox("自定义录入")
        self.custom_entry.setVisible(record is None)
        self.custom_entry.toggled.connect(self._toggle_custom_entry)
        self.replace_source = QCheckBox("更换食品 / 食谱或单位（按当前来源重新计算快照）")
        self.replace_source.setVisible(record is not None)
        self.replace_source.toggled.connect(self._toggle_replacement)
        self.manual_snapshot = QCheckBox("手动修正这条记录的热量 / 营养总量（不修改食品库）")
        self.manual_snapshot.setVisible(record is not None)
        self.manual_snapshot.toggled.connect(self._toggle_snapshot)

        self.tabs = QTabWidget()
        self.tabs.setAccessibleName("饮食来源")
        self.lists: list[QListWidget] = []
        for section_label in ("最近使用", "收藏", "我的食谱"):
            widget = self._new_source_list()
            self.lists.append(widget)
            self.tabs.addTab(widget, section_label)

        search_page = QWidget()
        search_layout = QVBoxLayout(search_page)
        search_layout.setContentsMargins(10, 10, 10, 10)
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("输入食品、品牌或食谱名称")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.setAccessibleName("搜索食品和食谱")
        search_list = self._new_source_list()
        self.lists.append(search_list)
        search_layout.addWidget(self.search_edit)
        search_layout.addWidget(search_list, 1)
        self.tabs.addTab(search_page, "搜索食品 / 食谱")
        self.tabs.currentChanged.connect(self._tab_changed)

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(220)
        self._search_timer.timeout.connect(self._refresh_search)
        self.search_edit.textChanged.connect(self._search_changed)
        self.finished.connect(self._search_timer.stop)

        form = self._entry_form = QFormLayout()
        form.setVerticalSpacing(11)
        self.selected_label = QLabel("请先选择食品或食谱")
        self.selected_label.setTextFormat(Qt.TextFormat.PlainText)
        self.selected_label.setObjectName("muted")
        self.selected_label.setWordWrap(True)
        form.addRow("项目 *", self.selected_label)

        self.nutrition_label = QLabel("营养信息会由所选项目提供")
        self.nutrition_label.setObjectName("muted")
        self.nutrition_label.setWordWrap(True)
        if record is not None:
            form.addRow("参考营养", self.nutrition_label)
        else:
            self.nutrition_label.setAccessibleName("本次份量预览")
            self.nutrition_label.setTextFormat(Qt.TextFormat.PlainText)

        self.at_edit = QDateTimeEdit(QDateTime.currentDateTime())
        self.at_edit.setCalendarPopup(True)
        self.at_edit.setDisplayFormat("yyyy-MM-dd HH:mm")
        self.at_edit.setAccessibleName("饮食发生时间")
        form.addRow("发生时间 *", self.at_edit)

        self.meal_combo = QComboBox()
        for text, value in (
            ("早餐", "早餐"),
            ("午餐", "午餐"),
            ("晚餐", "晚餐"),
            ("零食", "零食"),
            ("其它", "其它"),
        ):
            self.meal_combo.addItem(text, value)
        hour = QDateTime.currentDateTime().time().hour()
        self.meal_combo.setCurrentIndex(0 if hour < 10 else 1 if hour < 15 else 2 if hour < 21 else 3)
        self.meal_combo.setAccessibleName("餐次分类")
        form.addRow("餐次", self.meal_combo)

        self.amount_spin = PreciseDoubleSpinBox()
        self.amount_spin.setRange(0.1, 100000.0)
        self.amount_spin.setDecimals(2)
        self.amount_spin.setValue(100.0)
        self.amount_spin.setAccessibleName("摄入份量")
        form.addRow("份量 *", self.amount_spin)

        self.unit_combo = QComboBox()
        self.unit_combo.setAccessibleName("摄入单位")
        self.unit_combo.currentIndexChanged.connect(self._unit_changed)
        form.addRow("单位 *", self.unit_combo)

        self.note_edit = QPlainTextEdit()
        self.note_edit.setMaximumHeight(64)
        self.note_edit.setPlaceholderText("可选备注")
        self.note_edit.setAccessibleName("饮食备注")
        form.addRow("备注", self.note_edit)

        self.custom_fields = QGroupBox("CUSTOM 自定义记录（无食品库关联）")
        custom_form = QFormLayout(self.custom_fields)
        self.custom_name = QLineEdit()
        self.custom_name.setAccessibleName("自定义记录名称")
        self.custom_unit = QLineEdit()
        self.custom_unit.setAccessibleName("自定义记录单位")
        custom_form.addRow("名称 *", self.custom_name)
        custom_form.addRow("单位 *", self.custom_unit)
        if record is None:
            self.custom_amount = PreciseDoubleSpinBox()
            self.custom_amount.setRange(0.01, 100000.0)
            self.custom_amount.setValue(1.0)
            self.custom_amount.setAccessibleName("自定义录入份量")
            custom_form.addRow("份量 *", self.custom_amount)
        self.custom_fields.setVisible(record is not None and record.intake_source_type == "CUSTOM")

        self.snapshot_fields = QGroupBox(
            "这条记录的历史总量（不是每 100g 数值）" if record is not None else "本次摄入总量",
        )
        snapshot_form = QFormLayout(self.snapshot_fields)
        self.snapshot_hint = QLabel(
            "普通份量更正按原快照比例缩放；勾选手动修正后，下方数值是最终份量的总量，"
            "不再随份量自动缩放。修改营养将明确保存四项已知 / 未知状态；未知不按零计算。"
            if record is not None else "填写本次份量的总能量和营养克数。勾选每项营养的已知状态后填写数值。"
        )
        self.snapshot_hint.setWordWrap(True)
        snapshot_form.addRow(self.snapshot_hint)
        self.snapshot_unit = QComboBox()
        self.snapshot_unit.addItem("kJ", "kj")
        self.snapshot_unit.addItem("kcal", "kcal")
        self.snapshot_unit.setCurrentIndex(self.snapshot_unit.findData(self._energy_unit))
        self.snapshot_energy = EnergySpinBox(unit=self._energy_unit)
        self.snapshot_energy.set_kj_range(0, 1e9)
        self.snapshot_energy.setAccessibleName("这条记录的能量总量")
        self.snapshot_unit.currentIndexChanged.connect(self._snapshot_unit_changed)
        snapshot_form.addRow("能量显示单位", self.snapshot_unit)
        snapshot_form.addRow("能量总量 *", self.snapshot_energy)
        if record is None:
            self.zero_energy = QCheckBox("确认总能量为 0")
            snapshot_form.addRow(self.zero_energy)
        self.nutrient_editors = {}
        for name, caption in zip(NUTRIENT_NAMES, NUTRIENT_CAPTIONS, strict=True):
            editor = OptionalNutrientEditor(caption)
            editor.known.setAccessibleName(f"这条记录的{caption}总量已知")
            editor.spin.setAccessibleName(f"这条记录的{caption}总克数")
            self.nutrient_editors[name] = editor
            snapshot_form.addRow(caption, editor)
        self.snapshot_fields.setEnabled(False)
        self.snapshot_fields.setVisible(record is not None)

        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        save = self.buttons.button(QDialogButtonBox.StandardButton.Save)
        save.setText("保存饮食")
        save.setProperty("primary", True)
        save.setEnabled(False)
        self.buttons.accepted.connect(self._save)
        self.buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 20)
        layout.setSpacing(14)
        layout.addWidget(title)
        layout.addWidget(helper)
        layout.addWidget(self.custom_entry)
        layout.addWidget(self.replace_source)
        layout.addWidget(self.manual_snapshot)
        layout.addWidget(self.tabs, 1)
        body = QWidget()
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        if record is None:
            body_layout.addWidget(self.custom_fields)
        body_layout.addLayout(form)
        if record is not None:
            body_layout.addWidget(self.custom_fields)
        body_layout.addWidget(self.snapshot_fields)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(body)
        layout.addWidget(scroll, 2)
        if record is None:
            layout.addWidget(self.nutrition_label)
            self._preview_timer = QTimer(self)
            self._preview_timer.setSingleShot(True)
            self._preview_timer.timeout.connect(self._refresh_portion_preview)
            self.finished.connect(self._preview_timer.stop)
            self.amount_spin.valueChanged.connect(self._queue_preview)
            self.custom_name.textChanged.connect(self._queue_preview)
            self.custom_unit.textChanged.connect(self._queue_preview)
            self.custom_amount.valueChanged.connect(self._queue_preview)
            self.snapshot_energy.valueChanged.connect(self._queue_preview)
            self.zero_energy.toggled.connect(self._queue_preview)
            for editor in self.nutrient_editors.values():
                editor.known.toggled.connect(self._queue_preview)
                editor.spin.valueChanged.connect(self._queue_preview)
        layout.addWidget(self.buttons)
        self._load_initial_sections()
        if record is not None:
            self._restore_snapshot_fields(initial=True)
        else:
            self._refresh_portion_preview()

    def _toggle_custom_entry(self, checked: bool) -> None:
        self.tabs.setVisible(not checked)
        for widget in (self.selected_label, self.amount_spin, self.unit_combo):
            self._entry_form.setRowVisible(widget, not checked)
        self.custom_fields.setVisible(checked)
        self.snapshot_fields.setVisible(checked)
        self.snapshot_fields.setEnabled(checked)
        save = self.buttons.button(QDialogButtonBox.StandardButton.Save)
        save.setEnabled(not self.changed and (checked or self._selected is not None))
        if checked:
            self.custom_name.setFocus()
        self._queue_preview()

    def _snapshot_unit_changed(self) -> None:
        self.snapshot_energy.set_display_unit(self.snapshot_unit.currentData())
        self._queue_preview()

    def _queue_preview(self) -> None:
        if self._record is None and not self.changed:
            self.nutrition_label.setText("正在更新份量预览…")
            # Read after Qt settles the unit, quantity and precise widget values.
            self._preview_timer.start(0)

    def _refresh_portion_preview(self) -> None:
        self._preview_timer.stop()
        if self.changed:
            return
        custom = self.custom_entry.isChecked()
        if custom:
            self.zero_energy.setVisible(self.snapshot_energy.energy_kj() == 0)
        draft = self._entry_draft()
        if draft is None:
            self.nutrition_label.setText(_CUSTOM_REQUIRED if custom else "请选择食品、食谱或自定义录入。")
            return
        try:
            portion = self._context.preview_intake(draft)
        except Exception as exc:
            if not custom:
                self.buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(False)
            self.nutrition_label.setText(f"暂时无法预览本次份量。\n{exc}")
            return
        if not custom:
            self.buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(True)
        unit = self.snapshot_energy.display_unit if custom else self._energy_unit
        self.nutrition_label.setText(
            "本次份量合计  ·  " + _nutrition_summary(portion.energy_kj, portion.composition, unit),
        )

    def _restore_snapshot_fields(self, *, initial: bool = False) -> None:
        record = self._record
        if record is None:
            return
        self._selected = None
        self.tabs.setVisible(False)
        self.unit_combo.blockSignals(True)
        self.unit_combo.clear()
        self.unit_combo.addItem(_UNIT_LABELS.get(record.unit, "份食谱" if record.unit == "recipe" else record.unit), record.unit)
        self.unit_combo.blockSignals(False)
        self.unit_combo.setEnabled(False)
        self.selected_label.setText(record.name)
        self.nutrition_label.setText(f"已保存能量 {format_energy(record.energy_kj, self._energy_unit)}；按原快照比例调整")
        if record.unit == "recipe":
            self.nutrition_label.setText(self.nutrition_label.text() + "；1 份 = 整份食谱，0.5 份 = 50%（不是 0.5%）")
        self.amount_spin.setRange(min(0.001, record.amount), max(100000.0, record.amount))
        self.amount_spin.setSuffix(f" {self.unit_combo.currentText()}")
        self.amount_spin.setValue(record.amount)
        self.replace_source.setEnabled(record.intake_source_type != "CUSTOM")
        self.custom_fields.setVisible(record.intake_source_type == "CUSTOM")
        if initial:
            self.at_edit.setDateTime(QDateTime(record.occurred_at.replace(tzinfo=None)))
            self._original_ui_time = self.at_edit.dateTime()
            self.meal_combo.setCurrentIndex({"BREAKFAST": 0, "LUNCH": 1, "DINNER": 2, "SNACK": 3}.get(record.meal_type, 4))
            self.note_edit.setPlainText(record.note)
            self.custom_name.setText(record.name)
            self.custom_unit.setText(record.unit)
            self.snapshot_energy.set_energy_kj(record.energy_kj)
            for name, editor in self.nutrient_editors.items():
                value = getattr(record.intake_nutrition.values, name)
                editor.spin.setValue(value if value is not None else 0.0)
                editor.known.setChecked(value is not None)
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(True)

    def _toggle_replacement(self, checked: bool) -> None:
        if checked:
            self.manual_snapshot.setChecked(False)
        self.manual_snapshot.setEnabled(not checked)
        self.snapshot_fields.setVisible(not checked and self._record is not None)
        self.tabs.setVisible(checked)
        self.unit_combo.setEnabled(checked)
        if checked:
            # Require a deliberate selection; do not silently substitute the first food.
            for widget in self.lists:
                widget.setCurrentRow(-1)
            self._selection_changed(None)
        else:
            self._restore_snapshot_fields()

    def _toggle_snapshot(self, checked: bool) -> None:
        if checked and self.replace_source.isChecked():
            self.replace_source.setChecked(False)
        self.replace_source.setEnabled(not checked and self._record is not None
                                       and self._record.intake_source_type != "CUSTOM")
        self.snapshot_fields.setEnabled(checked)
        if self._record is not None:
            self.nutrition_label.setText(
                "手动模式：下方填写最终份量的能量与营养总量；不读取来源、不按份量缩放。"
                if checked else "份量更正：按已保存快照同比例缩放；更换来源请使用独立选项。"
            )

    def _new_source_list(self) -> QListWidget:
        widget = QListWidget()
        widget.setAlternatingRowColors(True)
        widget.itemSelectionChanged.connect(lambda: self._source_list_changed(widget))
        widget.itemDoubleClicked.connect(lambda _item: self.amount_spin.setFocus())
        return widget

    def _source_list_changed(self, widget: QListWidget) -> None:
        if widget is self.lists[self.tabs.currentIndex()]:
            selected = widget.selectedItems()
            self._selection_changed(selected[0] if selected else None)

    def _load_initial_sections(self) -> None:
        for index, section in enumerate(self._SECTIONS[:3]):
            self._fill_list(self.lists[index], section)
        if self.lists[0].count() and self.lists[0].item(0).data(Qt.ItemDataRole.UserRole):
            self.lists[0].setCurrentRow(0)

    def _fill_list(self, widget: QListWidget, section: IntakeSection, query: str = "") -> None:
        widget.clear()
        widget.setEnabled(True)
        try:
            sources = self._context.list_intake_sources(section, query)
        except Exception as exc:
            item = QListWidgetItem(f"无法加载：{exc}")
            item.setFlags(Qt.ItemFlag.NoItemFlags)
            widget.addItem(item)
            widget.setEnabled(False)
            return
        if not sources:
            item = QListWidgetItem("没有符合条件的项目")
            item.setFlags(Qt.ItemFlag.NoItemFlags)
            widget.addItem(item)
            return
        for source in sources:
            detail = f"  {source.detail}" if source.detail else ""
            kind = "食谱" if source.source_type == "recipe" else "食品"
            item = QListWidgetItem(f"【{kind}】{source.name}{detail}")
            item.setData(Qt.ItemDataRole.UserRole, source)
            item.setToolTip(f"【{kind}】{source.name}\n{source.detail}".strip())
            widget.addItem(item)

    def _search_changed(self) -> None:
        # Drop the old result immediately, including the interval before the debounced read.
        self.lists[3].clear()
        if self.tabs.currentIndex() == 3:
            self._selection_changed(None)
            self._search_timer.start()

    def _refresh_search(self) -> None:
        self._search_timer.stop()
        if self.tabs.currentIndex() != 3:
            return
        self._selection_changed(None)
        self._fill_list(self.lists[3], "search", self.search_edit.text().strip())

    def _tab_changed(self, index: int) -> None:
        self._search_timer.stop()
        if index == 3:
            self.search_edit.setFocus()
            self._refresh_search()
            return
        widget = self.lists[index]
        if (self._record is None and widget.currentItem() is None and widget.count()
                and widget.item(0).data(Qt.ItemDataRole.UserRole)):
            widget.setCurrentRow(0)
        else:
            self._source_list_changed(widget)

    def _selection_changed(self, item: QListWidgetItem | None, *_args: object) -> None:
        if self._record is not None and not self.replace_source.isChecked():
            return
        source = None if item is None else item.data(Qt.ItemDataRole.UserRole)
        self._selected = cast(IntakeSourceDTO | None, source)
        save = self.buttons.button(QDialogButtonBox.StandardButton.Save)
        save.setEnabled(not self.changed and (self._selected is not None or self.custom_entry.isChecked()))
        if self._selected is None:
            self.selected_label.setText("请先选择食品或食谱")
            if self._record is not None:
                self.nutrition_label.setText("营养信息会由所选项目提供")
            self.unit_combo.clear()
            self._queue_preview()
            return

        selected = self._selected
        kind = "食谱" if selected.source_type == "recipe" else "食品"
        self.selected_label.setText(f"{selected.name} · {kind}")
        if self._record is not None:
            self.nutrition_label.setText(
                _nutrition_summary(selected.kj_reference, selected.composition, self._energy_unit),
            )

        self.unit_combo.blockSignals(True)
        self.unit_combo.clear()
        units = selected.allowed_units or (("g", "ratio_percent") if selected.source_type == "recipe" else ("g",))
        for unit in units:
            self.unit_combo.addItem(_UNIT_LABELS.get(unit, unit), unit)
        if self._record is None and selected.source_type == "recipe":
            self.unit_combo.addItem("份食谱（1 份 = 100%）", "recipe")
        for serving in selected.servings:
            serving_unit_label = _UNIT_LABELS.get(
                serving.serving_unit, serving.serving_unit
            )
            self.unit_combo.addItem(
                (
                    f"{serving.name}（{serving.serving_amount:.2f} "
                    f"{serving_unit_label} ≈ {serving.base_amount:.2f} "
                    f"{serving.basis_unit}）"
                ),
                serving,
            )
        self.unit_combo.blockSignals(False)
        self.amount_spin.setValue(max(0.1, selected.default_amount))
        self._unit_changed(reset_amount=False)

    def _unit_changed(self, *_args: object, reset_amount: bool = True) -> None:
        choice = self.unit_combo.currentData()
        if isinstance(choice, FoodServingDTO):
            self.amount_spin.setRange(0.1, 10000.0)
            self.amount_spin.setDecimals(2)
            suffix = _UNIT_LABELS.get(choice.serving_unit, choice.serving_unit)
            self.amount_spin.setSuffix(f" {suffix}")
            if reset_amount:
                self.amount_spin.setValue(choice.serving_amount)
        elif choice == "recipe":
            self.amount_spin.setRange(0.01, 100.0)
            self.amount_spin.setSuffix(" 份")
            self.amount_spin.setValue(1.0)
        elif choice == "ratio_percent":
            self.amount_spin.setRange(0.1, 1000.0)
            self.amount_spin.setDecimals(2)
            self.amount_spin.setSuffix(" %")
            if self.amount_spin.value() > 1000 or (reset_amount and self._record is None):
                self.amount_spin.setValue(100.0)
        elif choice == "serving":
            self.amount_spin.setRange(0.1, 100.0)
            self.amount_spin.setDecimals(2)
            self.amount_spin.setSuffix(" 份")
        else:
            self.amount_spin.setRange(0.1, 100000.0)
            self.amount_spin.setDecimals(2)
            self.amount_spin.setSuffix(f" {choice or ''}")
        self._queue_preview()

    def _catalog_draft(self) -> IntakeDraft | None:
        choice = self.unit_combo.currentData()
        item = self.lists[self.tabs.currentIndex()].currentItem()
        if (self._selected is None or choice is None or item is None or not item.isSelected()
                or item.data(Qt.ItemDataRole.UserRole) != self._selected):
            return None
        serving = choice if isinstance(choice, FoodServingDTO) else None
        return IntakeDraft(
            occurred_at=self._occurred_at(),
            source_type=self._selected.source_type,
            source_id=self._selected.source_id,
            amount=self.amount_spin.value(),
            unit=serving.serving_unit if serving else str(choice),
            meal_category=str(self.meal_combo.currentData()),
            note=self.note_edit.toPlainText().strip(),
            serving_id=serving.serving_id if serving else None,
        )

    def _entry_draft(self) -> IntakeDraft | CustomIntakeDraft | None:
        if not self.custom_entry.isChecked():
            return self._catalog_draft()
        name, unit = self.custom_name.text().strip(), self.custom_unit.text().strip()
        energy = self.snapshot_energy.energy_kj()
        if not name or not unit or (energy == 0 and not self.zero_energy.isChecked()):
            return None
        return CustomIntakeDraft(
            occurred_at=self._occurred_at(), name=name, amount=self.custom_amount.value(), unit=unit,
            energy_kj=energy, meal_category=str(self.meal_combo.currentData()),
            nutrients=NutrientValues(*(self.nutrient_editors[name].value() for name in NUTRIENT_NAMES)),
            note=self.note_edit.toPlainText().strip(),
        )

    def _save(self) -> None:
        if self._record is not None:
            if not self.replace_source.isChecked():
                self._save_edit(None)
                return
            draft = self._catalog_draft()
            if draft is None:
                QMessageBox.warning(self, "请选择项目", "请先选择食品或食谱。")
                return
            self._save_edit(draft)
            return
        save = self.buttons.button(QDialogButtonBox.StandardButton.Save)
        if self.changed or not save.isEnabled():
            return
        entry = self._entry_draft()
        if entry is None:
            if self.custom_entry.isChecked():
                QMessageBox.warning(self, "请填写自定义记录", _CUSTOM_REQUIRED)
            else:
                QMessageBox.warning(self, "请选择项目", "请先选择食品或食谱。")
            return
        save.setEnabled(False)
        try:
            self._context.record_intake(entry)
        except PostCommitRecalculationError as exc:
            self.changed = True
            self.recalculation_pending = True
            QMessageBox.warning(self, "饮食已保存，图表待刷新", str(exc))
        except Exception as exc:
            QMessageBox.critical(self, "饮食未保存", f"无法保存这次饮食记录。\n\n{exc}")
            save.setEnabled(True)
            return
        else:
            self.changed = True
        self.accept()

    def _occurred_at(self):
        if self._record is not None and self.at_edit.dateTime() == self._original_ui_time:
            return self._record.occurred_at
        return self.at_edit.dateTime().toPython()

    def _save_edit(self, replacement: IntakeDraft | None) -> None:
        save = self.buttons.button(QDialogButtonBox.StandardButton.Save)
        save.setEnabled(False)
        try:
            snapshot = None
            if self.manual_snapshot.isChecked():
                snapshot = IntakeSnapshotEdit(
                    self.snapshot_energy.energy_kj(),
                    NutrientValues(*(self.nutrient_editors[name].value() for name in NUTRIENT_NAMES)),
                )
            custom = (CustomIntakeEdit(self.custom_name.text(), self.custom_unit.text())
                      if self._record.intake_source_type == "CUSTOM" else None)
            self.changed = self._context.update_intake(self._record.record_id, IntakeEditDraft(
                occurred_at=self._occurred_at(), amount=self.amount_spin.value(),
                meal_category=str(self.meal_combo.currentData()), note=self.note_edit.toPlainText(),
                replacement=replacement, snapshot=snapshot, custom=custom,
            ))
            if self.changed:
                self.recalculation_pending = False
        except Exception as exc:
            if isinstance(exc, RecordRecalculationError):
                self.recalculation_pending = True
                self._record = exc.record
                self.replace_source.setChecked(False)
                self.manual_snapshot.setChecked(False)
                self._restore_snapshot_fields(initial=True)
                QMessageBox.critical(self, "记录已保存，图表待刷新", str(exc))
            else:
                QMessageBox.critical(self, "饮食未保存", f"无法修改这次饮食记录。\n\n{exc}")
            save.setEnabled(True)
            return
        self.accept()


__all__ = ["FoodDialog"]
