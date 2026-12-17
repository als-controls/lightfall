"""Context readings, the high-use warning, and the Compact button."""
from __future__ import annotations

from types import SimpleNamespace

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QLabel, QWidget

from lightfall.agents.backends.info import BackendCaps
from lightfall.claude.cockpit import ContextReading
from tests.claude import test_submit_user_prompt as base
from tests.claude.test_submit_user_prompt import w  # noqa: F401 - fixture


def _labels(w):  # noqa: F811
    return " | ".join(lbl.text() for lbl in w.findChildren(QLabel))


def _usage(total, limit=200_000, auto=True):
    return {"totalTokens": total, "maxTokens": limit, "isAutoCompactEnabled": auto}


def _can_compact(w, monkeypatch, done=True):  # noqa: F811
    caps = BackendCaps(cost=False, live_set_model=False, subagents=True, compact=True)
    monkeypatch.setattr(type(w.backend_info), "caps", caps)
    calls = []

    def compact():
        calls.append(1)
        w.agent.busy = True
        return done

    w.agent.compact = compact
    return calls


# --- the reading -------------------------------------------------------------------------

def test_reading_from_token_counts():
    r = ContextReading.from_usage(_usage(124_000))
    assert round(r.pct) == 62 and r.level == "ok"
    assert (r.total, r.limit) == (124_000, 200_000)


def test_reading_levels_and_big_windows():
    assert ContextReading.from_usage(_usage(150_000)).level == "warn"
    assert ContextReading.from_usage(_usage(180_000)).level == "high"
    assert round(ContextReading.from_usage(_usage(44_000, 1_000_000)).pct) == 4


def test_reading_falls_back_to_percentage_and_rejects_junk():
    assert ContextReading.from_usage({"percentage": 0.5}).pct == 50
    assert ContextReading.from_usage({"percentage": 42}).pct == 42
    assert ContextReading.from_usage({}) is None
    assert ContextReading.from_usage({"totalTokens": "x", "maxTokens": 5}) is None


def test_warning_says_what_happens_when_full():
    assert "summarized partway" in ContextReading.from_usage(_usage(180_000)).warning()
    assert "run out partway" in ContextReading.from_usage(_usage(180_000, auto=False)).warning()


# --- the widget --------------------------------------------------------------------------

def test_no_context_bar_in_the_widget(w):  # noqa: F811
    """The title-bar cockpit shows context use; the widget has no bar of its own."""
    from PySide6.QtWidgets import QProgressBar
    w._on_context_usage(_usage(124_000))
    assert not w.findChildren(QProgressBar)


def test_compact_button_is_an_icon_beside_reset(w, monkeypatch):  # noqa: F811
    _can_compact(w, monkeypatch)
    w._on_context_usage(_usage(10_000))
    b = w.compact_button
    assert b.text() == "" and not b.icon().isNull() and b.toolTip()
    assert b.width() == w.reset_button.width() and type(b) is type(w.reset_button)
    assert b.autoRaise()
    lay = w._input_layout
    assert lay.indexOf(b) + 1 == lay.indexOf(w.reset_button)


def test_compact_button_only_where_the_backend_can_compact(w, monkeypatch):  # noqa: F811
    w._on_context_usage(_usage(10_000))
    assert w.compact_button.isHidden()
    _can_compact(w, monkeypatch)
    w._on_context_usage(_usage(10_000))
    assert not w.compact_button.isHidden()


def test_warns_once_when_context_runs_high_and_again_after_it_drops(w, monkeypatch):  # noqa: F811
    _can_compact(w, monkeypatch)
    w._on_context_usage(_usage(150_000))
    assert "Compact it before" not in _labels(w)
    w._on_context_usage(_usage(175_000))
    w._on_context_usage(_usage(180_000))
    assert _labels(w).count("Compact it before") == 1
    w._on_context_usage(_usage(20_000))
    w._on_context_usage(_usage(175_000))
    assert _labels(w).count("Compact it before") == 2


def test_no_compact_advice_where_compacting_is_not_possible(w):  # noqa: F811
    w._on_context_usage(_usage(180_000))
    assert "Compact it before" not in _labels(w)


def test_compact_runs_a_turn_and_reports_the_saving(w, monkeypatch):  # noqa: F811
    calls = _can_compact(w, monkeypatch)
    w._on_context_usage(_usage(180_000))
    w.compact_button.click()
    assert calls == [1] and w._is_busy and not w.compact_button.isEnabled()
    assert "Compacting the conversation" in _labels(w)
    w._on_compacted({"trigger": "manual", "pre_tokens": 180_000, "post_tokens": 21_000})
    w.agent.complete()
    w._on_context_usage(_usage(52_000))  # the reading that follows the turn
    assert "Conversation compacted. Context went from 180k to 52k tokens." in _labels(w)
    assert "Compacting the conversation…" not in _labels(w)
    assert not w._is_busy and w.compact_button.isEnabled()


def test_compact_with_nothing_to_summarize(w, monkeypatch):  # noqa: F811
    _can_compact(w, monkeypatch)
    w._on_context_usage(_usage(30_000))
    w.compact_button.click()
    w.agent.complete()
    assert "Nothing was compacted" in _labels(w)


def test_compact_is_refused_while_a_turn_runs(w, monkeypatch):  # noqa: F811
    calls = _can_compact(w, monkeypatch)
    w.submit_user_prompt("scan")
    w._compact()
    assert calls == [] and "Compact when this turn" in w.input_field.placeholderText()


def test_automatic_compaction_is_announced(w):  # noqa: F811
    w._on_context_usage(_usage(960_000, 1_000_000))
    w._on_compacted({"trigger": "auto", "pre_tokens": 960_000, "post_tokens": 40_000})
    assert "summarized automatically" in _labels(w)
    w._on_context_usage(_usage(80_000, 1_000_000))
    assert "Context went from 960k to 80k tokens." in _labels(w)


def test_signals_are_wired_and_reset_hides_compact(qtbot, monkeypatch):
    class Agent(base.FakeAgent):
        context_usage = Signal(dict)
        compacted = Signal(dict)
        cockpit_reset = Signal()

    monkeypatch.setattr(base.widget_mod, "QtClaudeAgent", Agent)
    monkeypatch.setattr(base.info_mod, "backend_info", lambda *a, **k: base._Info())
    target = QWidget()
    qtbot.addWidget(target)
    spec = SimpleNamespace(name="lightfall", description="d", on_message="queue")
    widget = base.widget_mod.ClaudeAssistantWidget(target_window=target, spec=spec)
    qtbot.addWidget(widget)
    monkeypatch.setattr(widget, "_can_compact", lambda: True)
    widget.agent.context_usage.emit(_usage(124_000))
    assert not widget.compact_button.isHidden()
    widget.agent.compacted.emit({"trigger": "auto"})
    assert "summarized automatically" in _labels(widget)
    widget.agent.cockpit_reset.emit()
    assert widget.compact_button.isHidden()
