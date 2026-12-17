"""One history tree for the inline sidebar and the full-width request chooser."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from rich.text import Text

from .history_stage import StepKey
from .i18n import t as tr
from .theme import C


@dataclass(frozen=True)
class TreeRow:
    request: str
    label: str
    step: StepKey | None = None
    status: str = ""
    expanded: bool | None = None
    active: bool = False
    when: datetime | None = None

    def text(self, selected: bool, width: int) -> Text:
        marker = "›" if selected else " "
        edge = "▏" if self.active else " "
        time = self.when.strftime("%H:%M") if self.when is not None and self.step is None else " " * 5
        if self.step is not None:
            icon, color = {
                "completed": ("✓", C.green),
                "in_progress": ("●", C.blue),
                "pending": ("○", C.dim),
                "out_of_order": ("✓", C.yellow),
            }[self.status]
        else:
            icon = {True: "▾", False: "▸", None: "·"}[self.expanded]
            icon, color = ("×", C.red) if self.status == "failed" and self.expanded is None else (icon, C.dim)
        body = C.tree_active_text if self.active else C.text
        weight = "bold" if self.active or selected or self.step is None else ""
        text = Text.assemble(
            (edge, C.tree_active_edge),
            (marker, f"bold {C.tree_cursor}"),
            " ",
            (time, body if self.active else C.dim),
            " ",
            (icon, body if self.active else color),
            " ",
            (self.label, f"{weight} {body}".strip()),
            overflow="ellipsis",
            no_wrap=True,
        )
        text.truncate(width, overflow="ellipsis", pad=self.active)
        if self.active:
            text.stylize(f"on {C.tree_active_background}")
        return text


class HistoryTree:
    def __init__(self, rows: list[TreeRow], selected: int):
        self.rows, self.selected = rows, selected

    def __rich_console__(self, console, options):
        yield self.view(options.max_width, options.height or 24)[0]

    def view(self, width: int, height: int) -> tuple[Text, int | None]:
        title = Text(tr("history.requests"), style=C.text or "bold", no_wrap=True, overflow="ellipsis")
        if not self.rows:
            return Text("\n", no_wrap=True).join([title, Text(tr("history.empty"), style=C.dim)]), None
        if height <= 1:
            return title, None

        entries: list[tuple[int | None, Text]] = []
        day = None
        expanded = False
        for index, row in enumerate(self.rows):
            if row.step is None:
                current_day = row.when.date() if row.when is not None else None
                if current_day is not None and current_day != day:
                    entries.append((None, Text(row.when.strftime("%d.%m"), style=C.dim)))
                elif expanded:
                    entries.append((None, Text()))
                day, expanded = current_day, bool(row.expanded)
            entries.append((index, row.text(index == self.selected, width)))

        room = height - 1
        size = room - 2 if room >= 3 and len(entries) > room else room
        selected = next(i for i, (row, _) in enumerate(entries) if row == self.selected)
        lo = min(max(0, selected - (size - 1) // 2), max(0, len(entries) - size))
        hi = min(len(entries), lo + size)
        shown = [text for _, text in entries[lo:hi]]
        selected_line = 1 + selected - lo
        if lo and len(shown) < room:
            hidden = sum(row is not None for row, _ in entries[:lo])
            if hidden:
                shown.insert(0, Text(tr("more.up", n=hidden, key="↑"), style=C.dim))
                selected_line += 1
        if hi < len(entries) and len(shown) < room:
            hidden = sum(row is not None for row, _ in entries[hi:])
            if hidden:
                shown.append(Text(tr("more.down", n=hidden, key="↓"), style=C.dim))
        return Text("\n", no_wrap=True, overflow="ellipsis").join([title, *shown]), selected_line
