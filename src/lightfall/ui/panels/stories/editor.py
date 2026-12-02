"""The Story tab: edit a story as prose fields and pickers (or as YAML), validate as you
type, save. Saving from the form rebuilds the YAML (comments are lost); saving from the
YAML tab writes the text exactly as typed."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from lightfall.ui.panels.stories import models
from lightfall.utils.logging import logger

_ERROR_STYLE = "color: #dc2626;"
_HINT_STYLE = "color: #6b7280;"
_SUGGESTED = Qt.ItemDataRole.UserRole + 7
YAML_NOTE = ("Saving from this tab writes the text exactly as typed (comments kept). Saving "
             "from the Fields tab rewrites the file from the fields.")


def _box(label: str, lines: int = 3) -> QPlainTextEdit:
    w = QPlainTextEdit()
    w.setAccessibleName(label)
    w.setTabChangesFocus(True)
    w.setFixedHeight(22 * lines + 12)
    return w


def _checklist(label: str) -> QListWidget:
    w = QListWidget()
    w.setAccessibleName(label)
    w.setMaximumHeight(120)
    return w


class StoryEditor(QWidget):
    """``dirty_changed(bool)``, ``saved(Path)``."""

    dirty_changed = Signal(bool)
    saved = Signal(object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.path: Path | None = None
        self.writable = True
        self._base: dict = {}
        self._dirty = False
        self._loading = False
        self._yaml_edited = False
        self._form_edited = False
        self._suggest: Any = None
        self._build()
        self.setEnabled(False)

    # --- layout ------------------------------------------------------------------------
    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.tabs = QTabWidget()
        self.tabs.setAccessibleName("Story editor")
        outer.addWidget(self.tabs)

        form_page = QWidget()
        page = QVBoxLayout(form_page)
        about = QGroupBox("Story")
        f = QFormLayout(about)
        self.title = QLineEdit()
        self.title.setAccessibleName("Title")
        f.addRow("Title:", self.title)
        self.tags = QLineEdit()
        self.tags.setAccessibleName("Tags")
        self.tags.setPlaceholderText("comma separated, e.g. smoke, devices")
        f.addRow("Tags:", self.tags)
        self.driver = QComboBox()
        self.driver.setAccessibleName("Driver")
        self.driver.addItem("A person uses the window (ui)", "ui")
        self.driver.addItem("It is about the assistant (assistant)", "assistant")
        f.addRow("Driver:", self.driver)
        self.given = _box("Given", 2)
        f.addRow("Given (preconditions):", self.given)
        self.story = _box("Story text", 4)
        f.addRow("What the person does:", self.story)
        self.operator = _box("Operator", 2)
        f.addRow("How they answer the assistant:", self.operator)
        page.addWidget(about)

        expected = QGroupBox("Expected")
        ev = QVBoxLayout(expected)
        self.expect = QListWidget()
        self.expect.setAccessibleName("Expectations")
        self.expect.setMaximumHeight(150)
        ev.addWidget(self.expect)
        row = QHBoxLayout()
        self.add_expect = QPushButton("Add")
        self.add_expect.setAccessibleName("Add expectation")
        self.remove_expect = QPushButton("Remove")
        self.remove_expect.setAccessibleName("Remove expectation")
        self.suggest_button = QPushButton("Suggest expectations")
        self.suggest_button.setAccessibleName("Suggest expectations")
        self.suggest_status = QLabel()
        self.suggest_status.setStyleSheet(_HINT_STYLE)
        for w in (self.add_expect, self.remove_expect, self.suggest_button):
            row.addWidget(w)
        row.addWidget(self.suggest_status, 1)
        ev.addLayout(row)
        page.addWidget(expected)

        adv = QGroupBox("Advanced")
        adv.setCheckable(True)
        adv.setChecked(False)
        adv.setAccessibleName("Advanced")
        self.advanced = adv
        a = QFormLayout(adv)
        self.devices = _checklist("Devices it uses")
        self.plans = _checklist("Plans it uses")
        a.addRow("Devices it uses:", self.devices)
        a.addRow("Plans it uses:", self.plans)
        self.actor = QComboBox()
        self.verifier = QComboBox()
        self.assistant = QComboBox()
        for name, w in (("Actor agent", self.actor), ("Verifier agent", self.verifier),
                        ("Assistant agent", self.assistant)):
            w.setAccessibleName(name)
            w.setEditable(True)
            a.addRow(f"{name}:", w)
        self.repeat = QSpinBox()
        self.repeat.setAccessibleName("Repeat")
        self.repeat.setRange(1, 50)
        a.addRow("Runs:", self.repeat)
        self.timeout = QSpinBox()
        self.timeout.setAccessibleName("Time limit")
        self.timeout.setRange(30, 36000)
        self.timeout.setSuffix(" s")
        a.addRow("Time limit:", self.timeout)
        self.max_turns = QSpinBox()
        self.max_turns.setAccessibleName("Assistant turn limit")
        self.max_turns.setRange(0, 500)
        self.max_turns.setSpecialValueText("from the agent / Settings")
        a.addRow("Assistant turn limit:", self.max_turns)
        self.replies = _box("Scripted operator replies", 3)
        a.addRow("Scripted replies (one per line):", self.replies)
        self.checks_label = QLabel()
        self.checks_label.setWordWrap(True)
        self.checks_label.setStyleSheet(_HINT_STYLE)
        a.addRow("Checks:", self.checks_label)
        page.addWidget(adv)
        page.addStretch(1)
        self.tabs.addTab(form_page, "Fields")

        yaml_page = QWidget()
        yv = QVBoxLayout(yaml_page)
        note = QLabel(YAML_NOTE)
        note.setWordWrap(True)
        note.setStyleSheet(_HINT_STYLE)
        yv.addWidget(note)
        self.yaml = QPlainTextEdit()
        self.yaml.setAccessibleName("YAML")
        yv.addWidget(self.yaml)
        self.tabs.addTab(yaml_page, "YAML")

        bottom = QHBoxLayout()
        self.error = QLabel()
        self.error.setWordWrap(True)
        self.error.setStyleSheet(_ERROR_STYLE)
        bottom.addWidget(self.error, 1)
        self.save_copy_button = QPushButton("Save a copy to my stories")
        self.save_copy_button.setAccessibleName("Save a copy to my stories")
        self.save_button = QPushButton("Save")
        self.save_button.setAccessibleName("Save story")
        bottom.addWidget(self.save_copy_button)
        bottom.addWidget(self.save_button)
        outer.addLayout(bottom)

        for w in (self.title, self.tags):
            w.textChanged.connect(self._on_edit)
        for w in (self.given, self.story, self.operator, self.replies):
            w.textChanged.connect(self._on_edit)
        for w in (self.driver, self.actor, self.verifier, self.assistant):
            w.currentTextChanged.connect(self._on_edit)
        for w in (self.repeat, self.timeout, self.max_turns):
            w.valueChanged.connect(self._on_edit)
        for w in (self.devices, self.plans, self.expect):
            w.itemChanged.connect(self._on_edit)
        self.yaml.textChanged.connect(self._on_yaml_edit)
        self.add_expect.clicked.connect(self._add_expectation)
        self.remove_expect.clicked.connect(self._remove_expectation)
        self.suggest_button.clicked.connect(self.suggest)
        self.save_button.clicked.connect(self.save)
        self.save_copy_button.clicked.connect(self.save_copy)
        self.tabs.currentChanged.connect(self._on_tab)

    # --- loading -----------------------------------------------------------------------
    def load(self, path: Path, writable: bool) -> bool:
        """Show the story at *path*. False (and nothing changes) if it does not parse."""
        text = path.read_text(encoding="utf-8")
        story, err = models.parse_text(text)
        self.path, self.writable = path, writable
        self.setEnabled(True)
        self._loading = True
        try:
            self.yaml.setPlainText(text)
            self._yaml_edited = False
            self._form_edited = False
            if story is None:
                self.tabs.setCurrentIndex(1)
                self.error.setText(err or "")
                self._base = {}
            else:
                self._fill(story)
                self.tabs.setCurrentIndex(0)
        finally:
            self._loading = False
        self._set_dirty(False)
        self._update_buttons()
        return story is not None

    def _fill(self, story) -> None:
        self._base = models.to_data(story)
        self.title.setText(story.title)
        self.tags.setText(", ".join(story.tags))
        self.driver.setCurrentIndex(max(0, self.driver.findData(story.driver)))
        self.given.setPlainText(story.given)
        self.story.setPlainText(story.story)
        self.operator.setPlainText(story.operator)
        self.expect.clear()
        for e in story.expect:
            self._expect_item(e)
        devices, plans = _known_names()
        _fill_checklist(self.devices, devices, story.touches.devices)
        _fill_checklist(self.plans, plans, story.touches.plans)
        names = _agent_names()
        for combo, value in ((self.actor, story.agents.actor),
                             (self.verifier, story.agents.verifier),
                             (self.assistant, story.agents.assistant)):
            combo.clear()
            combo.addItems(sorted(set(names) | {value}))
            combo.setCurrentText(value)
        self.repeat.setValue(story.repeat)
        self.timeout.setValue(int(story.timeout_s))
        self.max_turns.setValue(story.max_turns or 0)
        self.replies.setPlainText("\n".join(story.operator_replies))
        self.checks_label.setText(
            "; ".join(c.label() for c in story.checks) + "  (edit in the YAML tab)"
            if story.checks else "none (add structured checks in the YAML tab)")
        self.error.clear()

    def _expect_item(self, text: str, suggested: bool = False) -> QListWidgetItem:
        item = QListWidgetItem(text)
        flags = item.flags() | Qt.ItemFlag.ItemIsEditable
        if suggested:
            flags |= Qt.ItemFlag.ItemIsUserCheckable
            item.setCheckState(Qt.CheckState.Unchecked)
            item.setData(_SUGGESTED, True)
            item.setToolTip("Suggested: tick it to keep it")
        item.setFlags(flags)
        self.expect.addItem(item)
        return item

    # --- form -> story -----------------------------------------------------------------
    def form_data(self) -> dict:
        data = dict(self._base)
        data["title"] = self.title.text().strip()
        data["tags"] = [t.strip() for t in self.tags.text().split(",") if t.strip()]
        data["driver"] = self.driver.currentData() or "ui"
        for key, w in (("given", self.given), ("story", self.story),
                       ("operator", self.operator)):
            data[key] = w.toPlainText().strip()
        data["expect"] = [self.expect.item(i).text().strip() for i in range(self.expect.count())
                          if self.expect.item(i).text().strip()
                          and (not self.expect.item(i).data(_SUGGESTED)
                               or self.expect.item(i).checkState() == Qt.CheckState.Checked)]
        data["touches"] = {"devices": _checked(self.devices), "plans": _checked(self.plans)}
        data["agents"] = {"actor": self.actor.currentText().strip() or "story-actor",
                          "verifier": self.verifier.currentText().strip() or "story-verifier",
                          "assistant": self.assistant.currentText().strip() or "lightfall"}
        data["repeat"] = self.repeat.value()
        data["timeout_s"] = float(self.timeout.value())
        data["max_turns"] = self.max_turns.value() or None
        data["operator_replies"] = [ln.strip() for ln in self.replies.toPlainText().splitlines()
                                    if ln.strip()]
        return data

    def current_story(self) -> tuple[Any, str | None]:
        if self.tabs.currentIndex() == 1:
            return models.parse_text(self.yaml.toPlainText())
        return models.validate(self.form_data())

    # --- editing -------------------------------------------------------------------------
    def _on_edit(self, *_a) -> None:
        if self._loading:
            return
        self._form_edited = True
        self._set_dirty(True)
        _story, err = models.validate(self.form_data())
        self.error.setText(err or "")
        self._update_buttons()

    def _on_yaml_edit(self) -> None:
        if self._loading:
            return
        self._yaml_edited = True
        self._set_dirty(True)
        _story, err = models.parse_text(self.yaml.toPlainText())
        self.error.setText(err or "")
        self._update_buttons()

    def _on_tab(self, index: int) -> None:
        if self._loading:
            return
        if index == 1 and self._form_edited and not self._yaml_edited:
            story, err = models.validate(self.form_data())
            if story is not None:
                self._loading = True
                self.yaml.setPlainText(models.serialize(story))
                self._loading = False
                self._form_edited = False
        elif index == 0 and self._yaml_edited:
            story, err = models.parse_text(self.yaml.toPlainText())
            if story is None:
                self.error.setText(err or "")
                self.tabs.blockSignals(True)
                self.tabs.setCurrentIndex(1)
                self.tabs.blockSignals(False)
                return
            self._loading = True
            self._fill(story)
            self._loading = False
            self._yaml_edited = False
            self._form_edited = True  # the YAML text is now the source; re-serialize on return
        self._update_buttons()

    def _add_expectation(self) -> None:
        item = self._expect_item("")
        self.expect.setCurrentItem(item)
        self.expect.editItem(item)

    def _remove_expectation(self) -> None:
        row = self.expect.currentRow()
        if row >= 0:
            self.expect.takeItem(row)
            self._on_edit()

    def _set_dirty(self, dirty: bool) -> None:
        if dirty != self._dirty:
            self._dirty = dirty
            self.dirty_changed.emit(dirty)

    @property
    def dirty(self) -> bool:
        return self._dirty

    def _update_buttons(self) -> None:
        story, _ = self.current_story()
        valid = story is not None
        self.save_button.setEnabled(valid and self.writable and self.path is not None)
        self.save_button.setToolTip("" if self.writable else
                                    "This folder is read-only; save a copy instead.")
        self.save_copy_button.setVisible(not self.writable)
        self.save_copy_button.setEnabled(valid)

    # --- saving --------------------------------------------------------------------------
    def _text_to_save(self) -> str | None:
        if self.tabs.currentIndex() == 1:
            text = self.yaml.toPlainText()
            story, err = models.parse_text(text)
        else:
            story, err = models.validate(self.form_data())
            text = models.serialize(story) if story is not None else ""
        if story is None:
            self.error.setText(err or "")
            return None
        return text

    def save(self) -> bool:
        if self.path is None or not self.writable:
            return False
        text = self._text_to_save()
        if text is None:
            return False
        models.save_text(self.path, text)
        logger.info("stories: saved {}", self.path)
        self.load(self.path, self.writable)
        self.saved.emit(self.path)
        return True

    def save_copy(self) -> Path | None:
        text = self._text_to_save()
        if text is None:
            return None
        story, _ = models.parse_text(text)
        path = models.free_path(models.user_stories_dir(), story.title)
        models.save_text(path, text)
        self.load(path, True)
        self.saved.emit(path)
        return path

    def new_story(self, folder: Path) -> Path:
        path = models.free_path(folder, "New story")
        models.save_text(path, models.TEMPLATE)
        self.load(path, True)
        self.saved.emit(path)
        return path

    # --- suggestions ---------------------------------------------------------------------
    def suggest(self) -> None:
        from lightfall.stories.suggest import start_suggestion

        if not self.story.toPlainText().strip():
            self.suggest_status.setText("Write what the person does first.")
            return
        self.suggest_button.setEnabled(False)
        self.suggest_status.setText("Asking the assistant…")
        try:
            conv, finalize = start_suggestion(self.title.text(), self.given.toPlainText(),
                                              self.story.toPlainText(), self.window())
        except Exception as e:  # noqa: BLE001
            self._suggestion_failed(str(e))
            return
        self._suggest = (conv, finalize)
        conv.finished.connect(lambda _r: self._on_suggested())

    def _on_suggested(self) -> None:
        conv, finalize = self._suggest
        self._suggest = None
        s = finalize()
        self.suggest_button.setEnabled(True)
        if s.error:
            self._suggestion_failed(s.error, s.cost_usd)
            return
        self.add_suggestions(s.expect)
        self.suggest_status.setText(f"{len(s.expect)} suggested (${s.cost_usd:.3f}); tick the "
                                    "ones to keep.")

    def _suggestion_failed(self, error: str, cost: float = 0.0) -> None:
        self.suggest_button.setEnabled(True)
        self.suggest_status.setText(f"No suggestions: {error}" + (f" (${cost:.3f})" if cost else ""))

    def add_suggestions(self, items: list[str]) -> None:
        existing = {self.expect.item(i).text().strip().casefold()
                    for i in range(self.expect.count())}
        for text in items:
            if text.strip().casefold() not in existing:
                self._expect_item(text, suggested=True)


# --- helpers ---------------------------------------------------------------------------------

def _known_names() -> tuple[list[str], list[str]]:
    from lightfall.stories.suggest import known_names

    return known_names()


def _agent_names() -> list[str]:
    try:
        from lightfall.agents.registry import AgentSpecRegistry

        return sorted(s.name for s in AgentSpecRegistry.get_instance().specs())
    except Exception:  # noqa: BLE001
        return ["lightfall", "story-actor", "story-verifier"]


def _fill_checklist(widget: QListWidget, names: list[str], selected: list[str]) -> None:
    widget.clear()
    for name in sorted(set(names) | set(selected)):
        item = QListWidgetItem(name)
        item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
        item.setCheckState(Qt.CheckState.Checked if name in selected else Qt.CheckState.Unchecked)
        widget.addItem(item)


def _checked(widget: QListWidget) -> list[str]:
    return [widget.item(i).text() for i in range(widget.count())
            if widget.item(i).checkState() == Qt.CheckState.Checked]
