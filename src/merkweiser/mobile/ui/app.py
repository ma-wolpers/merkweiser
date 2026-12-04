"""Mobile-App: Kompositionswurzel, Einrichtung, Navigation und Polling (Flet 0.86.5).

Regel: Alle ``NotesService``-Aufrufe laufen in **async**-Handlern auf dem
Event-Loop von Flet. Damit sind sie untereinander und mit der Polling-Schleife
serialisiert; der Service braucht keine Thread-Sicherheit.

Ablauf: App-Datenverzeichnis auflösen → Einstellungen laden → ist ein
lesbarer Notizordner eingestellt, wird ``NotesService.start()`` ausgeführt
(Wiederherstellung, Scan, Auto-Merge) und die Hauptansicht gezeigt; sonst die
Einrichtung (Zugriff erteilen, Ordner wählen).

Navigation (PLAN-SPAETERE-SCHRITTE.md 1.6): ``self.pages`` (``app.nav.Nav``)
ist die einzige Wahrheit über Tab und Unterseite; jeder Tab hat seinen eigenen
Stapel. Es gibt nur **eine** Flet-View. Android-Zurück: Die Wurzel-View hat
``can_pop=False`` und ``on_confirm_pop``; Flet 0.86.5 fragt dann bei jedem
Zurück nach (``view.dart``: ``PopScope`` → ``confirm_pop``). Merkweiser geht in
``Nav`` zurück und antwortet ``confirm_pop(False)``; nur an der Wurzel des Tabs
„Tag“ antwortet es ``True`` (Flet ruft ``SystemNavigator.pop``). Offene Dialoge
schließt Flutter selbst, bevor die View gefragt wird.
BAUSTELLE(Zurück): Verhalten auf dem Gerät nach Phase 2 prüfen.

W11 – gebündeltes Speichern: Abhaken, verpasst und Ampel ändern die Zeile
sofort (``note_view.todo_line``) und landen in ``self.pending``
(``app.pending_todos``). Geschrieben wird nach ``Settings.flush_seconds`` ohne
weiteren Tipp (Flush-Timer, Debounce) oder früher: ``render`` (Tabwechsel,
Navigation, Unterseiten, Verschieben), ``act`` (jede andere Aktion, damit die
Reihenfolge stimmt), ``open_vault`` und wenn die App in den Hintergrund geht.
Regel: **Auf jeden Flush folgt ein Neuzeichnen**, sonst behielten Zeilen ihre
Adressen vom alten Dateistand. Solange etwas wartet, pollt die App nicht.
"""

from __future__ import annotations

import asyncio
import os
from collections import deque
from datetime import date, datetime
from dataclasses import replace
from pathlib import Path

import flet as ft

from ...app.interrupted import open_issue_count
from ...app.nav import Nav, PageRef
from ...app.pending_todos import CONFLICT_MESSAGE, FlushReport, PendingTodos, TodoState, rebase_note_ref
from ...app.views import NoteRef
from ...app.ticker import Ticker
from ...app.notes_service import NotesService, StartReport
from ...app.settings import Settings, load_settings, save_settings
from ...core.clock import SystemClock
from ...core.patch import Target
from ...ports.storage_access import AppStorage, FolderAccess
from ..platform.flet_access import FletFolderAccess, resolve_app_storage
from . import pages, tabs, time_view
from .diagnostics_action import save_diagnostics
from .notify_view import NotifyController

TAB_NAMES = ("Tag", "Todos", "Suche", "Zeit", "Einstellungen")
TAB_ICONS = (ft.Icons.TODAY, ft.Icons.CHECKLIST, ft.Icons.SEARCH, ft.Icons.TIMER, ft.Icons.SETTINGS)
TIME_TAB = TAB_NAMES.index("Zeit")
SETTINGS_TAB = TAB_NAMES.index("Einstellungen")


class MobileApp:
    """Zustand und Navigation der Mobile-App.

    Args:
        page: Flet-Seite.
        storage: Privates App-Datenverzeichnis.
        access: Ordnerwahl und Zugriffsrecht.
    """

    def __init__(self, page: ft.Page, storage: AppStorage, access: FolderAccess) -> None:
        self.page, self.storage, self.access = page, storage, access
        self.settings: Settings = load_settings(storage.data_dir)
        self.service: NotesService | None = None
        self.report: StartReport | None = None
        self.pages = Nav(len(TAB_NAMES))
        self.ticker = Ticker(lambda tick: self.page.run_task(tick))
        self.pending = PendingTodos()  # W11: wartende Todo-Änderungen
        self.flush_timer = Ticker(lambda tick: self.page.run_task(tick))
        self.time_tick = None  # von time_view gesetzt, solange eine Messung läuft
        self.notify = NotifyController(self)
        self.day: date = date.today()  # beim Öffnen des Vaults auf „heute“ laut Service-Uhr gesetzt
        self.messages: deque[tuple[datetime, str]] = deque(maxlen=30)
        self.page_visible = True
        self.status = ft.Text("", size=12, color=ft.Colors.ERROR)
        self.status_link = ft.TextButton("Konflikte ansehen", visible=False, on_click=self._open_conflicts)
        self.body = ft.Column(expand=True, scroll=ft.ScrollMode.AUTO)
        self.nav = ft.NavigationBar(
            destinations=[ft.NavigationBarDestination(icon=i, label=n) for i, n in zip(TAB_ICONS, TAB_NAMES)],
            selected_index=0, on_change=self._on_tab)

    async def start(self) -> None:
        """Baut die Seite auf und öffnet den Vault oder die Einrichtung."""
        self.page.title = "Merkweiser"
        self.page.on_app_lifecycle_state_change = self._on_lifecycle
        self.page.add(ft.SafeArea(content=ft.Column([self.status, self.status_link, self.body], expand=True),
                                  expand=True))
        self.page.navigation_bar = self.nav
        root_view = self.page.views[0]
        root_view.can_pop = False
        root_view.on_confirm_pop = self._on_confirm_pop
        self.notify.attach()
        await self.open_vault()
        await self.notify.refresh_permission()
        await self.notify.check_launch()
        await self.notify.reschedule()
        self.page.run_task(self._poll_loop)

    async def open_vault(self) -> None:
        """Öffnet den eingestellten Vault oder zeigt die Einrichtung (Wartendes wird vorher noch geschrieben)."""
        self._flush()
        root = Path(self.settings.vault) if self.settings.vault else None
        # Lesbar genügt: Ohne sichere Schreibweise öffnet NotesService schreibgeschützt.
        if root is None or not (root.is_dir() and os.access(root, os.R_OK)):
            self.service = None
            self.show_setup()
            return
        try:
            self.service = NotesService(root, self.storage.data_dir, self.settings, SystemClock())
            self.report = self.service.start()
        except Exception as exc:  # Start darf die App nicht beenden; Ursache anzeigen
            self.service = None
            self.say(f"Notizordner konnte nicht geöffnet werden: {type(exc).__name__}: {exc}")
            self.show_setup()
            return
        self.nav.visible = True
        self.day = self.service.clock.today()  # beim Öffnen der App ist immer „heute“ gewählt
        issues = open_issue_count(self.service)
        self.say(tabs.start_hint(self.report, self.service.write_guarantee, issues), link=issues > 0)
        self.render()

    @property
    def tab(self) -> int:
        """Index des aktuellen Tabs (aus ``self.pages``)."""
        return self.pages.current

    def show_day(self, day: date) -> None:
        """Wechselt in den Tab „Tag“ (Wurzel) mit genau diesem Datum (z. B. aus der Suche).

        Args:
            day: Anzuzeigender Tag.
        """
        self.day = day
        self.pages.show_root(0)
        self.render()

    def open_page(self, page: PageRef) -> None:
        """Öffnet eine Unterseite im aktuellen Tab.

        Args:
            page: Die Seite.
        """
        self.pages.push(page)
        self.render()

    def open_conflicts(self) -> None:
        """Zeigt Einstellungen → Konflikte (Start-Hinweis, Konflikt beim Schreiben)."""
        self.pages.show_root(SETTINGS_TAB)
        self.pages.push(PageRef("konflikte"))
        self.say("")
        self.render()

    async def _open_conflicts(self, _e) -> None:
        """Klick auf „Konflikte ansehen“."""
        self.open_conflicts()

    def open_tag(self, tag: str) -> None:
        """Öffnet die Tag-Seite im aktuellen Tab (W2).

        Args:
            tag: Tag-Schlüssel ohne ``#``.
        """
        self.pages.push(PageRef("tag", tag))
        self.render()

    def go_back(self) -> bool:
        """Eine Seite zurück im aktuellen Tab (Zurück-Knopf und Android-Zurück).

        Returns:
            ``False`` an der Wurzel des Tabs „Tag“ (nichts mehr zurück).
        """
        moved = self.pages.back()
        if moved:
            self.render()
        return moved

    def show_setup(self) -> None:
        """Einrichtung: Zugriff erteilen und Notizordner wählen."""
        self.nav.visible = False
        self.body.controls = tabs.setup_view(self)
        self.page.update()

    async def choose_folder(self, path: str | None = None) -> None:
        """Übernimmt einen Notizordner (gewählt oder eingetippt) und öffnet ihn.

        Args:
            path: Eingetippter Pfad oder ``None`` für die Systemauswahl.
        """
        path = path or await self.access.pick_folder()
        if not path:
            self.say("Kein Ordner gewählt (oder Android hat keinen echten Pfad geliefert – dann bitte eintippen).")
            self.show_setup()
            return
        self.settings = replace(self.settings, vault=path)
        save_settings(self.storage.data_dir, self.settings)
        await self.open_vault()

    async def save_settings(self, settings: Settings) -> None:
        """Speichert geänderte Einstellungen und öffnet den Vault neu."""
        try:
            save_settings(self.storage.data_dir, settings.validated())
        except ValueError as exc:
            self.say(str(exc))
            return
        self.settings = settings
        await self.open_vault()

    async def act(self, action):
        """Führt eine Service-Aktion aus, meldet Fehler und Konflikte und zeichnet neu.

        Endet ein Schreibvorgang als ``CONFLICTED`` (die Datei wurde
        zwischenzeitlich verändert), wird das sofort gemeldet, statt dass die
        Konfliktdatei erst später unter Einstellungen → Konflikte auffällt.
        W11: Wartende Todo-Änderungen werden **vorher** geschrieben; deren
        Meldungen bleiben stehen, wenn die Aktion selbst nichts meldet.

        Args:
            action: Funktion ``service → beliebig``.

        Returns:
            Rückgabe der Aktion oder ``None`` bei Fehler bzw. ohne geöffneten Vault.
        """
        if self.service is None:
            return None
        flushed = self._flush().problems()
        result, message, conflicted = None, "", False
        try:
            result = action(self.service)
            conflicted = getattr(result, "state", None) == "CONFLICTED"
            message = CONFLICT_MESSAGE if conflicted else ""
        except Exception as exc:  # Fehler sichtbar machen, nichts verschlucken
            message = f"{type(exc).__name__}: {exc}"
        if message or not flushed:
            self.say(message, link=conflicted)
        self.service.rescan()
        self.render()
        return result

    def say(self, message: str, link: bool = False) -> None:
        """Zeigt eine Statusmeldung (leer = ausblenden).

        Args:
            message: Text der Meldung.
            link: Darunter „Konflikte ansehen“ anbieten (führt zu Einstellungen → Konflikte).
        """
        self.status_link.visible = bool(message) and link
        if message:
            self.messages.append((datetime.now(), message))
        self.status.color = ft.Colors.ERROR
        self.status.value = message
        self.status.visible = bool(message)

    async def save_diagnostics(self, folder: str | None) -> None:
        """Schreibt einen Diagnosebericht (``diagnostics_action.save_diagnostics``)."""
        await save_diagnostics(self, folder)

    def queue_todo(self, target: Target, original: TodoState, wanted: TodoState, control: ft.Control) -> None:
        """Zeigt eine geänderte Todo-Zeile an und legt den Zielzustand in die Warteschlange (W11).

        Startet den Flush-Timer neu (Debounce): Geschrieben wird erst nach
        ``Settings.flush_seconds`` ohne weiteren Tipp. Ist nichts mehr offen
        (zurück zum Ursprung), läuft kein Timer.

        Args:
            target: Adresse vom Zeichenzeitpunkt.
            original: Zustand laut Datei beim Zeichnen.
            wanted: Angezeigter Zustand nach dem Tipp.
            control: Die schon neu gesetzte Zeile (wird an den Client geschickt).
        """
        control.update()
        self.pending.put(target, original, wanted)
        if self.pending:
            self.flush_timer.start(self._flush_later)
        else:
            self.flush_timer.stop()

    async def _flush_later(self) -> None:
        """Flush-Timer: nach der Pause schreiben und neu zeichnen (``render`` flusht)."""
        await asyncio.sleep(self.settings.flush_seconds)
        self.flush_timer.forget()  # sonst bräche ``_flush`` diesen Task selbst ab
        self.render()

    def _flush(self) -> FlushReport:
        """Schreibt wartende Todo-Änderungen (``PendingTodos.flush``) und meldet Probleme.

        Danach muss neu gezeichnet werden (Regel im Modul-Docstring); alle
        Aufrufer tun das (``render`` selbst, ``act``, ``open_vault``,
        ``fresh_note_ref``).

        Returns:
            Der Bericht (leer, wenn nichts gewartet hat).
        """
        self.flush_timer.stop()
        if not self.pending or self.service is None:
            return FlushReport()
        report = self.pending.flush(self.service)
        self.say(" ".join(report.problems()), link=report.conflicted)
        return report

    def fresh_note_ref(self, ref: NoteRef) -> NoteRef | None:
        """Adresse einer Notiz für einen Dialog (Bearbeiten, Löschen, Verschieben), mit Wartendem geschrieben (W11).

        Wartet nichts, bleibt ``ref``. Sonst wird geschrieben, neu gezeichnet und
        die Notiz über ``pending_todos.rebase_note_ref`` wiedergefunden, damit
        der Dialog den frischen Text zeigt und Speichern keine Konfliktdatei
        erzeugt.

        Args:
            ref: Adresse vom Zeichenzeitpunkt.

        Returns:
            Frische Adresse oder ``None`` (Notiz hat sich anders geändert;
            Hinweis ist gesetzt, die Seite neu gezeichnet).
        """
        if not self.pending or self.service is None:
            return ref
        applied = self._flush().applied
        try:
            fresh = rebase_note_ref(ref, applied, self.service.cache.get(ref.relpath))
        except FileNotFoundError:
            fresh = None
        if fresh is None:
            self.say("Die Notiz hat sich inzwischen geändert – bitte noch einmal öffnen.")
        self.render()
        return fresh

    def render(self) -> None:
        """Zeichnet die oberste Seite des aktuellen Tabs (Unterseite oder Tab-Wurzel) neu.

        Schreibt vorher wartende Todo-Änderungen (W11), damit keine Ansicht
        einen Stand ohne sie zeigt und alle Zeilen frische Adressen bekommen.
        """
        self._flush()
        builders = (tabs.day_view, tabs.todos_view, tabs.search_view, time_view.time_view, tabs.settings_view)
        top = self.pages.top()
        self.time_tick = None
        self.body.controls = pages.build_page(self, top) if top else builders[self.pages.current](self)
        self.nav.selected_index = self.pages.current
        self._update_badge()
        self.page.update()
        self._update_ticker()

    def _update_ticker(self) -> None:
        """Y12: genau ein Ticker, solange die Zeit-Ansicht mit laufender Messung sichtbar ist."""
        visible = self.pages.current == TIME_TAB and self.pages.top() is None and self.page_visible
        if visible and self.time_tick is not None:
            self.ticker.start(self.time_tick)
        else:
            self.ticker.stop()

    def _update_badge(self) -> None:
        """Badge am Einstellungen-Symbol: offene Konflikte und unterbrochene Vorgänge (W4)."""
        count = open_issue_count(self.service) if self.service else 0
        self.nav.destinations[SETTINGS_TAB].icon = ft.Icon(ft.Icons.SETTINGS, badge=str(count) if count else None)

    async def _on_tab(self, event) -> None:
        """Tab gewählt: Stapel der anderen Tabs bleiben, der aktive springt zur Wurzel."""
        self.pages.select(int(event.control.selected_index))
        self.render()

    async def _on_confirm_pop(self, event) -> None:
        """Android-Zurück an der Wurzel-View: erst in ``Nav`` zurück, sonst dem System überlassen."""
        await event.control.confirm_pop(not self.go_back())

    async def _on_lifecycle(self, event) -> None:
        """Vordergrund: sofort prüfen und neu zeichnen; Hintergrund: Ticker anhalten."""
        state = str(getattr(event, "state", "")).lower()
        if "hide" in state or "pause" in state or "detach" in state:
            self.page_visible = False
            self.ticker.stop()
            if self.pending:
                self.render()  # W11: Wartendes schreiben, bevor Android die App beendet
            await self.notify.reschedule()  # W5: Stand beim Verlassen vorplanen
        elif "resume" in state or "show" in state:
            self.page_visible = True
            await self.notify.refresh_permission()  # kann in den Android-Einstellungen geändert worden sein
            await self.notify.check_launch()
            await self._poll_once()
            if self.service is not None and self.pages.current == TIME_TAB:
                self.render()

    async def _poll_loop(self) -> None:
        """Prüft im Vordergrund regelmäßig auf Änderungen (Watcher ist nur Hinweisgeber)."""
        while True:
            await asyncio.sleep(self.settings.poll_seconds)
            await self._poll_once()

    async def _poll_once(self) -> None:
        """Ein Poll: Quarantänen abschließen, bei Änderungen neu zeichnen.

        W11: Solange Todo-Änderungen warten, wird nicht gepollt (ein Neuzeichnen
        würde schreiben, bevor die Pause um ist); der Flush zeichnet ohnehin neu.
        """
        if self.service is None or self.pending:
            return
        try:
            if self.service.poll().any:
                self.render()
        except Exception as exc:
            self.say(f"Prüfung fehlgeschlagen: {exc}")
            self.page.update()


async def main(page: ft.Page) -> None:
    """Einstiegspunkt für ``ft.run``."""
    storage = await resolve_app_storage()
    await MobileApp(page, storage, FletFolderAccess()).start()
