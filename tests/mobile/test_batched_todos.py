"""W11: Abhaken/Ampel in der echten ``MobileApp`` – Zeile sofort, Schreiben gebündelt nach der Pause."""

import asyncio
from dataclasses import replace
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

ft = pytest.importorskip("flet")

from merkweiser.app.settings import Settings  # noqa: E402
from merkweiser.mobile.ui import app as app_module  # noqa: E402
from merkweiser.mobile.ui.app import MobileApp  # noqa: E402
from merkweiser.mobile.ui.style import URGENCY_STYLE  # noqa: E402
from tests.mobile.test_mobile_tabs import FakeAccess, _walk_all  # noqa: E402

TODAY = date.today().isoformat()  # MobileApp öffnet mit der Systemuhr immer „heute“


class Handle:
    """Task-Handle der Attrappen-Seite (``Ticker`` ruft ``cancel``)."""

    def __init__(self) -> None:
        self.cancelled = False

    def cancel(self) -> None:
        self.cancelled = True


def mobile_app(tmp_path: Path, monkeypatch, files: dict[str, str]) -> SimpleNamespace:
    """Echte ``MobileApp`` auf einer Attrappen-Seite; gestartete Tasks werden nur gesammelt.

    Returns:
        ``app``, ``tasks`` (Coroutine-Funktion, Handle), ``renders`` (Zähler), ``dialogs``, ``root``.
    """
    root = tmp_path / "vault"
    root.mkdir()
    for name, text in files.items():
        (root / name).write_text(text, encoding="utf-8")
    monkeypatch.setattr(ft.Container, "update", lambda self: None)  # ohne echte Seite kein Update
    tasks: list = []
    dialogs: list = []

    def run_task(tick):
        tasks.append((tick, Handle()))
        return tasks[-1][1]

    page = SimpleNamespace(update=lambda: None, run_task=run_task, show_dialog=dialogs.append)
    mobile = MobileApp(page, SimpleNamespace(data_dir=tmp_path / "app"), FakeAccess())
    mobile.settings = Settings(vault=str(root))
    asyncio.run(mobile.open_vault())
    renders: list = []
    draw = mobile.render
    mobile.render = lambda: (renders.append(1), draw())[1]
    return SimpleNamespace(app=mobile, tasks=tasks, renders=renders, dialogs=dialogs, root=root)


def checkboxes(mobile: MobileApp) -> list[ft.Checkbox]:
    return [c for c in _walk_all(mobile.body.controls) if isinstance(c, ft.Checkbox)]


def stars(mobile: MobileApp) -> list[ft.IconButton]:
    return [c for c in _walk_all(mobile.body.controls) if isinstance(c, ft.IconButton)
            and c.icon in (ft.Icons.STAR, ft.Icons.STAR_BORDER)]


def tick(box: ft.Checkbox, value: bool = True) -> None:
    box.value = value  # wie Flutter: die Checkbox schaltet auf dem Gerät schon selbst um
    asyncio.run(box.on_change(SimpleNamespace(control=box)))


def test_quick_ticks_are_all_kept_and_written_once_after_the_pause(tmp_path: Path, monkeypatch) -> None:
    """Drei schnelle Haken: keine Neuzeichnung, nichts geschrieben; nach der Pause ein Schreibvorgang, alle drei da."""
    env = mobile_app(tmp_path, monkeypatch, {f"{TODAY}.md": "Heute\n- [ ] a\n- [ ] b\n- [ ] c\n"})
    boxes = checkboxes(env.app)
    for box in boxes:
        tick(box)
    path = env.root / f"{TODAY}.md"
    assert path.read_text(encoding="utf-8") == "Heute\n- [ ] a\n- [ ] b\n- [ ] c\n" and env.renders == []
    assert all(box.value for box in boxes) and env.app.pending
    assert [handle.cancelled for _t, handle in env.tasks] == [True, True, False]  # Debounce: nur der letzte läuft
    slept = []

    async def sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr(app_module.asyncio, "sleep", sleep)
    asyncio.run(env.tasks[-1][0]())
    assert slept == [2.0] and env.renders == [1] and not env.app.pending
    assert path.read_text(encoding="utf-8") == "Heute\n- [x] a\n- [x] b\n- [x] c\n"
    assert len(env.app.service.store.all_ids()) == 1


def test_star_twice_shows_and_writes_red_and_untick_cancels(tmp_path: Path, monkeypatch) -> None:
    """Folge-Tipps rechnen mit dem angezeigten Zustand; Haken setzen und lösen schreibt nichts."""
    env = mobile_app(tmp_path, monkeypatch, {f"{TODAY}.md": "Heute\n- [ ] a\n"})
    [star] = stars(env.app)
    asyncio.run(star.on_click(None))
    asyncio.run(star.on_click(None))
    assert (star.icon, star.icon_color, star.tooltip) == URGENCY_STYLE[2]
    [box] = checkboxes(env.app)
    tick(box)
    tick(box, False)
    env.app.render()
    assert (env.root / f"{TODAY}.md").read_text(encoding="utf-8") == "Heute\n- [ ] ==🔴a==\n"


def test_tab_change_and_hiding_the_app_flush_and_poll_waits(tmp_path: Path, monkeypatch) -> None:
    """Tabwechsel schreibt sofort; solange etwas wartet, pollt die App nicht; Hintergrund schreibt auch."""
    env = mobile_app(tmp_path, monkeypatch, {f"{TODAY}.md": "Heute\n- [ ] a\n- [ ] b\n"})
    path = env.root / f"{TODAY}.md"
    first, second = checkboxes(env.app)
    tick(first)
    polled = []
    monkeypatch.setattr(env.app.service, "poll", lambda: polled.append(1))
    asyncio.run(env.app._poll_once())
    assert polled == [] and path.read_text(encoding="utf-8") == "Heute\n- [ ] a\n- [ ] b\n"
    asyncio.run(env.app._on_tab(SimpleNamespace(control=SimpleNamespace(selected_index=1))))
    assert path.read_text(encoding="utf-8") == "Heute\n- [x] a\n- [ ] b\n"
    asyncio.run(env.app._on_tab(SimpleNamespace(control=SimpleNamespace(selected_index=0))))
    _first, second = checkboxes(env.app)
    tick(second)
    asyncio.run(env.app._on_lifecycle(SimpleNamespace(state="AppLifecycleState.HIDE")))
    assert path.read_text(encoding="utf-8") == "Heute\n- [x] a\n- [x] b\n" and not env.app.pending


def test_poll_after_own_flush_does_not_redraw(tmp_path: Path, monkeypatch) -> None:
    """Der eigene Schreibvorgang ist quittiert: der nächste Poll zeichnet nicht noch einmal neu."""
    env = mobile_app(tmp_path, monkeypatch, {f"{TODAY}.md": "Heute\n- [ ] a\n"})
    tick(checkboxes(env.app)[0])
    env.app.render()
    env.renders.clear()
    asyncio.run(env.app._poll_once())
    assert env.renders == []


def test_edit_dialog_right_after_a_tick_shows_the_written_text(tmp_path: Path, monkeypatch) -> None:
    """Bearbeiten innerhalb der Pause: erst schreiben, dann öffnet der Editor mit „[x]“ (keine Konfliktdatei)."""
    env = mobile_app(tmp_path, monkeypatch, {f"{TODAY}.md": "Heute\n- [ ] a\n- [ ] b\n"})
    [_a, b] = checkboxes(env.app)
    tick(b)
    [edit] = [c for c in _walk_all(env.app.body.controls)
              if isinstance(c, ft.IconButton) and c.tooltip == "Notiz bearbeiten"]
    asyncio.run(edit.on_click(None))
    [dialog] = env.dialogs
    [field] = [c for c in _walk_all([dialog.content]) if isinstance(c, ft.TextField)]
    assert field.value == "Heute\n- [ ] a\n- [x] b" and not env.app.pending


def test_edit_dialog_refuses_a_note_changed_by_someone_else(tmp_path: Path, monkeypatch) -> None:
    """Hat sich die Notiz außer durch die eigenen Haken geändert, öffnet kein Dialog; Hinweis statt Konflikt."""
    env = mobile_app(tmp_path, monkeypatch, {f"{TODAY}.md": "Heute\n- [ ] a\n- [ ] b\n"})
    tick(checkboxes(env.app)[0])
    [edit] = [c for c in _walk_all(env.app.body.controls)
              if isinstance(c, ft.IconButton) and c.tooltip == "Notiz bearbeiten"]
    (env.root / f"{TODAY}.md").write_text("Heute\n- [ ] a\n- [ ] b fremd\n", encoding="utf-8")
    asyncio.run(edit.on_click(None))
    assert env.dialogs == [] and "geändert" in env.app.status.value


def test_settings_accept_the_pause_and_reject_zero(tmp_path: Path, monkeypatch) -> None:
    """Einstellungsfeld „Speichern nach Pause“: Komma erlaubt, 0 abgelehnt."""
    env = mobile_app(tmp_path, monkeypatch, {f"{TODAY}.md": "Heute\n"})
    env.app.settings = replace(env.app.settings)
    asyncio.run(env.app._on_tab(SimpleNamespace(control=SimpleNamespace(selected_index=4))))
    fields = {c.label: c for c in _walk_all(env.app.body.controls) if isinstance(c, ft.TextField)}
    [save] = [c for c in _walk_all(env.app.body.controls) if isinstance(c, ft.Button) and c.content == "Speichern"]
    fields["Speichern nach Pause (Sekunden)"].value = "0"
    asyncio.run(save.on_click(None))
    assert env.app.settings.flush_seconds == 2.0 and "0,5 bis 10" in env.app.status.value
    fields["Speichern nach Pause (Sekunden)"].value = "3,5"
    asyncio.run(save.on_click(None))
    assert env.app.settings.flush_seconds == 3.5
