"""Preferences dialog for NCS.

Provides a plugin-driven dialog for viewing and editing user preferences.
Settings plugins are discovered from the PluginRegistry and rendered
dynamically. Form pages (``plugin.is_form_page()``) are generated from their
schema when first shown and edited at the scope chosen in the header; custom pages
(``scope_aware = False`` plus ``create_widget``) build their own widget and apply
changes immediately. A plugin that is neither (still on the removed hand-built
API) gets a placeholder page.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from lightfall.scopes.keys import client_registry, is_secret_key
from lightfall.ui.preferences.form.editors import muted_color
from lightfall.ui.preferences.form.header import ScopeHeader
from lightfall.ui.preferences.form.model import FormModel
from lightfall.ui.preferences.form.schema import (
    SettingField,
    field_label,
    fields_at,
    section_fields,
)
from lightfall.ui.preferences.form.view import SettingsForm
from lightfall.utils.logging import logger

if TYPE_CHECKING:
    from lightfall.plugins.settings_plugin import SettingsPlugin


def _is_form_page(plugin: Any) -> bool:
    check = getattr(plugin, "is_form_page", None)
    return bool(check()) if callable(check) else False


def _is_custom_page(plugin: Any) -> bool:
    """A declared custom page: not scope aware, builds its own widget, applies changes immediately."""
    if _is_form_page(plugin) or getattr(plugin, "scope_aware", True) is not False:
        return False
    from lightfall.plugins.settings_plugin import SettingsPlugin

    build = getattr(type(plugin), "create_widget", None)
    return build is not None and build is not SettingsPlugin.create_widget


class _FormPage(QWidget):
    """A form page's stack content: its form, or a note when nothing applies at the scope.

    The dialog has one of these per form page from the start, so the sidebar, the stack
    and the scope header know every page. The form itself (the expensive part: a few
    hundred styled widgets per page) is built on the page's first visit.
    """

    def __init__(
        self,
        plugin: SettingsPlugin,
        prefs: Any,
        build: Callable[[], SettingsForm],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._plugin = plugin
        self._prefs = prefs
        self._build = build
        self.form: SettingsForm | None = None
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._empty = QWidget(self)
        empty_layout = QVBoxLayout(self._empty)
        empty_layout.addStretch(1)
        self._message = QLabel(self._empty)
        self._message.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._message.setWordWrap(True)
        empty_layout.addWidget(self._message)
        self._buttons = QHBoxLayout()
        self._buttons.addStretch(1)
        self._buttons.addStretch(1)
        empty_layout.addLayout(self._buttons)
        empty_layout.addStretch(1)
        self._layout.addWidget(self._empty)
        self._empty.hide()

    def ensure_built(self) -> SettingsForm:
        """Build the form on the first visit; later visits reuse it."""
        if self.form is None:
            self.form = self._build()
            self._layout.insertWidget(0, self.form)
        return self.form

    def has_fields(self, scope: str) -> bool:
        """Whether any field may be set at ``scope``; answered from the schema, form or not."""
        return bool(fields_at(self._plugin.sections(), scope, self._prefs.allowed_at))

    def show_form(self) -> None:
        self._empty.hide()
        if self.form is not None:
            self.form.show()

    def show_empty(self, label: str, offers: list[tuple[str, Callable[[], None]]]) -> None:
        """Show the 'nothing here' note with one button per scope where the page has fields."""
        if self.form is not None:
            self.form.hide()
        self._message.setText(f"Nothing on this page can be set at {label}.")
        while self._buttons.count() > 2:  # keep the two centring stretches
            button = self._buttons.takeAt(1).widget()
            if button is not None:
                button.hide()
                button.setParent(None)  # gone from the page now; deletion is deferred
                button.deleteLater()
        for text, slot in offers:
            button = QPushButton(text, self._empty)
            button.clicked.connect(slot)
            self._buttons.insertWidget(self._buttons.count() - 1, button)
        self._empty.show()


def _outdated_page(plugin: Any) -> QWidget:
    """Placeholder for a plugin on the removed hand-built settings API."""
    page = QWidget()
    layout = QVBoxLayout(page)
    layout.addStretch(1)
    message = QLabel(
        f"{plugin.display_name} uses an older settings API and can't be shown. Update the plugin.", page
    )
    message.setAlignment(Qt.AlignmentFlag.AlignCenter)
    message.setWordWrap(True)
    layout.addWidget(message)
    layout.addStretch(1)
    return page


class PreferencesDialog(QDialog):
    """Plugin-driven dialog for editing user preferences.

    Discovers all registered SettingsPlugin instances and renders them
    as pages in a sidebar-navigated dialog. A scope header above the pages
    selects where form pages read and write; one ``FormModel`` holds the
    pending edits of every form page at every scope.

    Example:
        >>> dialog = PreferencesDialog(parent)
        >>> if dialog.exec() == QDialog.DialogCode.Accepted:
        ...     # Preferences were applied

    The dialog supports:
    - Live preview via preview(values) (form pages)
    - Validation before save via field validators / validate_values()
    - Revert on cancel via revert_preview()
    """

    def __init__(
        self, parent: QWidget | None = None, initial_page: str | None = None
    ) -> None:
        """Initialize the preferences dialog.

        Args:
            parent: Parent widget.
            initial_page: Optional plugin name to navigate to initially.
        """
        super().__init__(parent)
        from lightfall.ui.preferences.manager import PreferencesManager

        self._prefs = PreferencesManager.get_instance()
        self._model = FormModel(
            read_layer=lambda key, scope: self._prefs.layer_value(key, scope),
            resolve=self._prefs.get,
        )
        self._scope: str = self._prefs.default_scope()
        self._plugins: dict[str, SettingsPlugin] = {}
        self._plugin_widgets: dict[str, QWidget] = {}
        self._page_names: list[str] = []  # sidebar / stack order
        self._form_pages: dict[str, _FormPage] = {}
        self._outdated: set[str] = set()  # plugins on the removed hand-built API
        self._key_owner: dict[str, str] = {}  # form key -> plugin name
        self._fields: dict[str, SettingField] = {}  # form key or companion key -> owning field
        self._restart_reasons: list[str] = []  # from plugins' restart_reason() in the last _apply
        self._subscriptions: list[tuple[str, Callable[[Any], None]]] = []
        self._initial_page = initial_page

        self._setup_ui()
        self._load_plugins()
        self._subscribe()
        scopes_changed = getattr(self._prefs, "scopes_changed", None)
        if scopes_changed is not None:
            scopes_changed.connect(self._on_scopes_changed)
        awaiting_changed = getattr(self._prefs, "awaiting_approval_changed", None)
        if awaiting_changed is not None:
            awaiting_changed.connect(self._on_awaiting_changed)

    def _setup_ui(self) -> None:
        """Setup the dialog UI with sidebar navigation."""
        self.setWindowTitle("Preferences")
        self.setMinimumSize(600, 400)

        layout = QHBoxLayout(self)
        layout.setSpacing(16)

        # Left sidebar for navigation
        self._sidebar = QListWidget()
        self._sidebar.setSelectionBehavior(QListWidget.SelectionBehavior.SelectRows)
        self._sidebar.setMaximumWidth(150)
        self._sidebar.setMinimumWidth(120)
        self._sidebar.currentRowChanged.connect(self._on_page_changed)
        layout.addWidget(self._sidebar)

        # Right content area
        right_layout = QVBoxLayout()
        right_layout.setContentsMargins(0, 0, 0, 0)

        # Scope header above the pages
        self._header = ScopeHeader(self)
        self._header.set_choices(self._prefs.scope_choices(), self._scope)
        self._header.scope_selected.connect(self.select_scope)
        right_layout.addWidget(self._header)

        # Stack for plugin widgets
        self._stack = QStackedWidget()
        right_layout.addWidget(self._stack, 1)

        # Buttons
        button_box = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
            | QDialogButtonBox.StandardButton.Apply
        )
        button_box.accepted.connect(self.accept)
        button_box.rejected.connect(self.reject)

        apply_button = button_box.button(QDialogButtonBox.StandardButton.Apply)
        if apply_button:
            apply_button.clicked.connect(self._apply)

        right_layout.addWidget(button_box)
        layout.addLayout(right_layout, 1)

    def _load_plugins(self) -> None:
        """Load all settings plugins and create their pages."""
        from lightfall.core.services import ServiceRegistry
        from lightfall.plugins.registry import PluginRegistry

        try:
            services = ServiceRegistry.get_instance()
            registry = services.get(PluginRegistry)
        except Exception:
            # PluginRegistry may not be initialized yet
            logger.warning("PluginRegistry not available, preferences dialog will be empty")
            return

        if registry is None:
            logger.warning("PluginRegistry not registered, preferences dialog will be empty")
            return

        plugin_infos = registry.get_ready_by_type("settings")

        if not plugin_infos:
            logger.debug("No settings plugins found")
            return

        # Sort by category, then priority
        plugin_infos.sort(key=lambda p: (p.instance.category, p.instance.priority))

        for info in plugin_infos:
            plugin = info.instance
            try:
                if _is_form_page(plugin):
                    widget = self._build_form_page(plugin)
                elif _is_custom_page(plugin):
                    widget = plugin.create_widget(self)
                else:
                    # Never call the old API: the page is neither a form nor a custom page.
                    logger.error(
                        "Settings page '{}' uses an older settings API and can't be shown; "
                        "the plugin needs sections() or scope_aware = False with create_widget()",
                        plugin.name,
                    )
                    widget = _outdated_page(plugin)
                    self._outdated.add(plugin.name)
                self._plugins[plugin.name] = plugin
                self._plugin_widgets[plugin.name] = widget

                # Add to UI. Wrap each plugin widget in its own vertical
                # scroll area (one per stack page). Putting the QStackedWidget
                # itself inside a single scroll area would size its contents to
                # the tallest page; per-page scroll areas scroll independently.
                scroll = QScrollArea()
                scroll.setWidgetResizable(True)
                scroll.setFrameShape(QScrollArea.Shape.NoFrame)
                scroll.setHorizontalScrollBarPolicy(
                    Qt.ScrollBarPolicy.ScrollBarAlwaysOff
                )
                scroll.setVerticalScrollBarPolicy(
                    Qt.ScrollBarPolicy.ScrollBarAsNeeded
                )
                scroll.setWidget(widget)

                item = QListWidgetItem(plugin.display_name)
                if plugin.icon:
                    item.setIcon(plugin.icon)
                self._page_names.append(plugin.name)
                self._sidebar.addItem(item)
                self._stack.addWidget(scroll)

                logger.debug("Loaded settings plugin: {}", plugin.name)
            except Exception as e:
                logger.error("Failed to load settings plugin '{}': {}", plugin.name, e)

        self._refresh_pages()

        # Show the requested page, else the first one; selecting it builds its form.
        if self._sidebar.count() > 0:
            row = 0
            if self._initial_page in self._page_names:
                row = self._page_names.index(self._initial_page)
            self._sidebar.setCurrentRow(row)

    def _build_form_page(self, plugin: SettingsPlugin) -> _FormPage:
        """Register the page's keys now; its form is built when the page is first shown."""
        page = _FormPage(plugin, self._prefs, lambda: self._make_form(plugin))
        self._form_pages[plugin.name] = page
        for section in plugin.sections():
            for field in section_fields(section):
                for key in (field.key, *field.companions):
                    self._key_owner[key] = plugin.name
                    self._fields[key] = field
        return page

    def _make_form(self, plugin: SettingsPlugin) -> SettingsForm:
        """Build a page's form at the current scope (on the page's first visit)."""
        form = SettingsForm(plugin, self._model, self._prefs)
        form.edited.connect(self._on_form_edited)
        form.edited.connect(lambda: self._preview(plugin, form))
        form.show_scope(self._scope)
        return form

    def _built_forms(self) -> list[SettingsForm]:
        """Forms of the pages visited so far; unvisited pages have nothing to update."""
        return [page.form for page in self._form_pages.values() if page.form is not None]

    # Live updates -----------------------------------------------------------
    def _subscribe(self) -> None:
        subscribe = getattr(self._prefs, "subscribe", None)
        if subscribe is None:
            return
        for key, name in self._key_owner.items():

            def slot(_value: Any, name: str = name) -> None:
                form = self._form_pages[name].form
                if form is not None:  # an unvisited page reads the store when built
                    form.refresh_from_store()

            subscribe(key, slot)
            self._subscriptions.append((key, slot))

    def _unsubscribe(self) -> None:
        unsubscribe = getattr(self._prefs, "unsubscribe", None)
        for key, slot in self._subscriptions:
            if unsubscribe is not None:
                unsubscribe(key, slot)
        self._subscriptions.clear()

    def _on_awaiting_changed(self, key: str) -> None:
        """A save waiting for key approval was queued, sent or dropped: update its row."""
        name = self._key_owner.get(key)
        form = self._form_pages[name].form if name is not None else None
        if form is not None:
            form.refresh_from_store()

    def _on_scopes_changed(self, _info: Any = None) -> None:
        choices = self._prefs.scope_choices()
        scopes = {c.scope for c in choices}
        selected = self._scope if self._scope in scopes else self._prefs.default_scope()
        self._header.set_choices(choices, selected)
        self._header.set_dirty_scopes(self._model.dirty_scopes())
        self._scope = selected
        # Rebuild even at the same scope: which fields show and which are editable
        # may have changed. Dirty edits live in the model and survive.
        for form in self._built_forms():
            form.show_scope(selected)
        self._refresh_pages()
        self._refresh_header_approval()

    # Scope selection --------------------------------------------------------
    def current_scope(self) -> str:
        return self._scope

    def select_scope(self, scope: str) -> None:
        """Show every form page at ``scope``; refused while the current scope has invalid input."""
        if scope == self._scope:
            self._header.set_selected(scope)
            return
        invalid = self._invalid_labels()
        if invalid:
            QMessageBox.warning(
                self,
                "Invalid values",
                "Fix these values before switching scope:\n\n" + "\n".join(invalid),
            )
            self._header.set_selected(self._scope)
            return
        self._scope = scope
        self._header.set_selected(scope)
        for form in self._built_forms():
            form.show_scope(scope)
        self._refresh_pages()
        self._refresh_header_approval()

    def _scope_label(self, scope: str) -> str:
        choice = next((c for c in self._prefs.scope_choices() if c.scope == scope), None)
        return choice.label if choice is not None else scope

    def _refresh_pages(self) -> None:
        """Dim form pages with nothing at the scope and show their 'nothing here' note."""
        choices = self._prefs.scope_choices()
        for row, name in enumerate(self._page_names):
            if name in self._form_pages:
                self._refresh_page(row, choices)

    def _refresh_page(self, row: int, choices: list[Any] | None = None) -> None:
        """Show the form or the 'nothing here' note of the form page at ``row``."""
        page = self._form_pages[self._page_names[row]]
        item = self._sidebar.item(row)
        if page.has_fields(self._scope):
            item.setData(Qt.ItemDataRole.ForegroundRole, None)
            page.show_form()
            return
        if choices is None:
            choices = self._prefs.scope_choices()
        item.setForeground(muted_color(self))
        offers = [
            (c.label, lambda _checked=False, s=c.scope: self.select_scope(s))
            for c in choices
            if c.scope != self._scope and page.has_fields(c.scope)
        ]
        page.show_empty(self._scope_label(self._scope), offers)

    def _on_form_edited(self) -> None:
        self._header.set_dirty_scopes(self._model.dirty_scopes())

    def _preview(self, plugin: SettingsPlugin, form: SettingsForm) -> None:
        scope = form.scope
        if scope is None:
            return
        preview = getattr(plugin, "preview", None)
        if preview is None:
            return
        try:
            preview(self._model.values(scope))
        except Exception as e:
            logger.error("Preview failed for '{}': {}", plugin.name, e)

    def _invalid_labels(self) -> list[str]:
        labels: list[str] = []
        for name, page in self._form_pages.items():
            if page.form is None:
                continue  # never shown, so nothing was typed into it
            for key in page.form.invalid_fields(self._scope):
                labels.append(f"{self._plugins[name].display_name}: {self._label(key)}")
        return labels

    def _label(self, key: str) -> str:
        return field_label(self._fields[key], client_registry().get(key))

    # Pages --------------------------------------------------------------------
    def _on_page_changed(self, row: int) -> None:
        """Handle sidebar selection change.

        Args:
            row: The selected row index.
        """
        self._stack.setCurrentIndex(row)
        if 0 <= row < len(self._page_names):
            name = self._page_names[row]
            page = self._form_pages.get(name)
            if page is not None and page.form is None:
                page.ensure_built()  # first visit: build the rows at the current scope
                self._refresh_page(row)
            plugin = self._plugins[name]
            aware = _is_form_page(plugin) and getattr(plugin, "scope_aware", True)
            self._header.set_page_scope_aware(bool(aware), custom=_is_custom_page(plugin))
        self._refresh_header_approval()

    def _refresh_header_approval(self) -> None:
        """The header notes approval when every field of the current page needs it at the scope."""
        row = self._stack.currentIndex()
        name = self._page_names[row] if 0 <= row < len(self._page_names) else None
        form = self._form_pages[name].form if name in self._form_pages else None
        self._header.set_approval_for_all(form is not None and form.approval_for_all())

    def select_page(self, plugin_name: str) -> bool:
        """Select a settings page by plugin name.

        Args:
            plugin_name: The name of the plugin to navigate to.

        Returns:
            True if the page was found and selected.
        """
        if plugin_name in self._page_names:
            self._sidebar.setCurrentRow(self._page_names.index(plugin_name))
            return True
        return False

    # Saving -----------------------------------------------------------------
    def _validation_errors(self) -> list[str]:
        errors = [f"Invalid value: {label}" for label in self._invalid_labels()]
        if errors:
            return errors
        for name in self._form_pages:
            errors.extend(self._form_errors(self._plugins[name]))
        return errors

    def _form_errors(self, plugin: SettingsPlugin) -> list[str]:
        """Per-field and cross-field errors of a form page at every scope it has edits."""
        errors: list[str] = []
        keys = [k for k, owner in self._key_owner.items() if owner == plugin.name]
        for scope in sorted(self._model.dirty_scopes()):
            dirty = [k for k in keys if self._model.is_dirty(scope, k)]
            if not dirty:
                continue
            values = self._model.values(scope)
            label = self._scope_label(scope)
            try:
                for key in dirty:
                    field = self._fields[key]
                    value = self._model.pending(scope, key)
                    if field.validate is None or value is None:
                        continue  # clearing a value is always allowed
                    message = field.validate(value, values)
                    if message:
                        errors.append(f"{plugin.display_name} ({label}): {self._label(key)}: {message}")
                for err in plugin.validate_values(values) or []:
                    errors.append(f"{plugin.display_name} ({label}): {err}")
            except Exception as e:
                errors.append(f"{plugin.display_name} ({label}): Validation error - {e}")
        return errors

    def _unwritable_edits(self) -> list[tuple[str, str]]:
        """(scope, key) of unsaved edits that can no longer be written."""
        return [(scope, key) for scope, key in self._model.dirty_cells() if not self._prefs.writable_at(key, scope)]

    def _discard_unwritable(self, blocked: list[tuple[str, str]]) -> bool:
        """Ask whether to drop the ``blocked`` edits; True if they were dropped."""
        lines = [f"{self._label(key)} ({self._scope_label(scope)})" for scope, key in blocked]
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("Can't save")
        box.setText(
            "You can no longer change these where you edited them:\n\n"
            + "\n".join(lines)
            + "\n\nDiscard these edits and save the rest, or cancel to go back."
        )
        discard = box.addButton("Discard these edits", QMessageBox.ButtonRole.DestructiveRole)
        cancel = box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(cancel)  # Enter never discards
        box.setEscapeButton(cancel)
        box.exec()
        if box.clickedButton() is not discard:
            return False
        for scope, key in blocked:
            self._model.discard_cell(scope, key)
        return True

    def _write_ops(self) -> tuple[list[tuple[str, str, Any]], bool]:
        """Write every dirty, writable edit; stop at the first failure.

        Returns the (scope, key, value) writes that landed and whether all did.
        """
        written: list[tuple[str, str, Any]] = []
        for op in self._model.ops(self._prefs.writable_at):
            try:
                if op.value is None:
                    self._prefs.remove(op.key, scope=op.scope)
                else:
                    self._prefs.set(op.key, op.value, scope=op.scope)
            except Exception as e:
                field = self._fields.get(op.key)
                if is_secret_key(op.key) or (field is not None and field.editor.kind == "secret"):
                    # An error can echo the submitted value: never log or show it for secrets.
                    detail = f"{type(e).__name__} (details withheld for a secret setting)"
                else:
                    detail = str(e)
                logger.error("Failed to save '{}' at {}: {}", op.key, op.scope, detail)
                QMessageBox.critical(
                    self,
                    "Error",
                    f"Failed to save {op.key} at {op.scope}: {detail}\n\nThe remaining changes were not saved.",
                )
                return written, False
            self._model.commit(op.scope, op.key)
            written.append((op.scope, op.key, op.value))
        return written, True

    def _after_save(self, written: list[tuple[str, str, Any]]) -> None:
        changed: dict[tuple[str, str], dict[str, Any]] = defaultdict(dict)
        for scope, key, value in written:
            changed[(self._key_owner[key], scope)][key] = value
        for (name, scope), values in changed.items():
            plugin = self._plugins[name]
            try:
                plugin.after_save(scope, values)
            except Exception as e:
                logger.error("after_save failed for '{}' at {}: {}", name, scope, e)
            restart_reason = getattr(plugin, "restart_reason", None)
            if restart_reason is None:
                continue
            try:
                reason = restart_reason(scope, values)
            except Exception as e:
                logger.error("restart_reason failed for '{}' at {}: {}", name, scope, e)
                continue
            if reason and reason not in self._restart_reasons:
                self._restart_reasons.append(reason)

    def _needs_restart(self, written: list[tuple[str, str, Any]]) -> bool:
        return any(
            self._fields[key].restart_required or client_registry().get(key).restart_required
            for _scope, key, _value in written
        )

    def _prompt_restart(self) -> None:
        box = QMessageBox(self)
        box.setWindowTitle("Restart required")
        text = "Some of the changed settings take effect after Lightfall restarts."
        if self._restart_reasons:
            text += "\n\n" + "\n".join(self._restart_reasons)
        box.setText(text)
        restart = box.addButton("Restart now", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("Later", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if box.clickedButton() is restart:
            from lightfall.utils.restart import request_restart

            request_restart()

    def _apply(self) -> bool:
        """Apply settings without closing.

        Returns:
            True if settings were applied successfully.
        """
        self._restart_reasons = []
        errors = self._validation_errors()
        if errors:
            QMessageBox.warning(
                self,
                "Validation Error",
                "Please fix the following errors:\n\n" + "\n".join(errors),
            )
            return False

        blocked = self._unwritable_edits()
        if blocked and not self._discard_unwritable(blocked):
            return False

        written, ok = self._write_ops()
        self._after_save(written)
        self._header.set_dirty_scopes(self._model.dirty_scopes())
        for form in self._built_forms():
            form.refresh_from_store()
        if not ok:
            return False

        if self._needs_restart(written) or self._restart_reasons:
            self._prompt_restart()
        return True

    def accept(self) -> None:
        """Validate, save preferences, and close dialog."""
        if self._apply():
            super().accept()

    def reject(self) -> None:
        """Discard pending edits, revert any preview changes and close dialog."""
        self._model.discard()
        for plugin in self._plugins.values():
            if plugin.name in self._outdated:
                continue
            try:
                revert = getattr(plugin, "revert_preview", None)
                if revert is not None:
                    revert()
            except Exception as e:
                logger.error("Error reverting preview for '{}': {}", plugin.name, e)
        super().reject()

    def done(self, result: int) -> None:
        """Drop live-update subscriptions and the dialog itself, whichever way it closes.

        OK, Cancel and the window's X all end here. Callers do
        ``PreferencesDialog(parent).exec()`` and drop their reference, but a QDialog with
        a parent is not freed by that: every open used to leave the whole dialog and its
        pages alive under the main window, and each later theme or font change
        re-polished all of them. ``deleteLater`` frees it on the next event-loop turn, so
        ``exec()`` still returns the result first. Pages that start worker threads must
        already cope with results arriving after their widgets are gone (they check
        ``shiboken6.isValid`` or a generation counter), as they did for scope rebuilds.
        """
        self._unsubscribe()
        scopes_changed = getattr(self._prefs, "scopes_changed", None)
        if scopes_changed is not None:
            try:
                scopes_changed.disconnect(self._on_scopes_changed)
            except (RuntimeError, TypeError):
                pass
        awaiting_changed = getattr(self._prefs, "awaiting_approval_changed", None)
        if awaiting_changed is not None:
            try:
                awaiting_changed.disconnect(self._on_awaiting_changed)
            except (RuntimeError, TypeError):
                pass
        super().done(result)
        self.deleteLater()
