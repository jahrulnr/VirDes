"""Plan the camera of a saved recording from what happened during the take.

Input: the agent's actions, the active window, and which parts of the screen
changed. Output: pauses to skip and calm camera moves. Everything here is a pure
function of that input, so a take can be planned again at any time.

Times are seconds. `take` time counts from the first captured frame; `film` time
is what remains after the skipped pauses.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

# The screen is compared on a coarse grid, a few times per second. One cell is
# large enough to ignore encoder noise and small enough to see a blinking caret.
CELL = 15
SAMPLE_RATE = 10
# A caret, a clock digit, or a hovering pointer. Not a spinner or a new line.
QUIET_CELLS = 3

# Pauses. Only a still screen that ends with the agent's next action is skipped:
# a still screen that changes by itself is the app working, and stays real time.
RESULT_HOLD = 1.2
PAGE_HOLD = 2.0
END_HOLD = 2.5
LEAD = 0.9
MIN_SKIP = 0.4
CLOCK_SLACK = 0.3
SAMPLE_SKEW = 0.15  # an instant result can carry a time just before its click

# Camera.
EASE = 0.9
CLOSE_WIDTH = 760  # typing, or several actions in one place
CLICK_WIDTH = 900  # a single click
WIDEST_SHOT = 0.76  # of the app view; wider than this is not worth a zoom
PADDING = 70
# Every view stays long enough to be read. A shot that cannot is left out.
MIN_HOLD = 1.2
MIN_OVERVIEW = 1.5
MIN_LAST_VIEW = 0.5
LINGER = 1.6
SHOT_GAP = 3.0
RESPONSE = 1.5
MIN_VIEW_WIDTH = 960
RESULT_CELLS = 40  # a change this large after a click is its result, wherever it is
REACT = 0.3  # from the click until the camera backs away to show such a result
PAGE_SHARE = 0.6  # a change this large, relative to the window, is a new page


@dataclass(frozen=True)
class Rect:
    x: float
    y: float
    width: float
    height: float

    @property
    def right(self) -> float:
        return self.x + self.width

    @property
    def bottom(self) -> float:
        return self.y + self.height

    def union(self, other: Rect) -> Rect:
        x, y = min(self.x, other.x), min(self.y, other.y)
        return Rect(x, y, max(self.right, other.right) - x, max(self.bottom, other.bottom) - y)

    def contains(self, other: Rect, slack: float = 0) -> bool:
        return (
            other.x >= self.x - slack
            and other.y >= self.y - slack
            and other.right <= self.right + slack
            and other.bottom <= self.bottom + slack
        )


@dataclass(frozen=True)
class Action:
    """One agent action.

    `kind` is move, click, drag, type, key, scroll, or other. A `note` marks a
    moment the agent acted without telling where, such as a browser tool call. A
    `takeover` is the time a person had control: the capture was paused, so the
    screen stands still in it.
    """

    kind: str
    start: float
    end: float
    x: int | None = None
    y: int | None = None


@dataclass(frozen=True)
class Window:
    """The active window from `at` until the next entry."""

    at: float
    rect: Rect


@dataclass(frozen=True)
class CameraMove:
    start: float
    end: float
    view: Rect


@dataclass(frozen=True)
class Plan:
    opening: Rect
    moves: list[CameraMove] = field(default_factory=list)
    skips: list[tuple[float, float]] = field(default_factory=list)


@dataclass
class _Beat:
    """An action with the area it touched."""

    start: float
    end: float
    typing: bool
    core: Rect | None  # must stay in view
    area: Rect | None  # nice to have in view
    new_page_at: float | None = None
    # A key press such as Ctrl+A or Down has no place of its own. It keeps the
    # current shot while its result is in that view, and never starts one.
    passive: bool = False
    result: Rect | None = None  # what a click changed on screen


def plan(
    actions: list[Action],
    windows: list[Window],
    changes: list[set[int]],
    *,
    duration: float,
    width: int,
    height: int,
    keep_pauses: bool = False,
) -> Plan:
    """`changes[i]` holds the grid cells that changed just before (i + 1) / SAMPLE_RATE.

    Cells count row by row, with `width // CELL` cells in a row.
    """
    frame = Rect(0, 0, width, height)
    columns = width // CELL
    actions = sorted(actions, key=lambda action: action.start)
    windows = sorted(windows, key=lambda window: window.at) or [Window(0, frame)]
    pages = _new_pages(changes, windows, columns)
    skips = [] if keep_pauses else _find_pauses(actions, changes, pages, duration)
    film = _FilmClock(skips)
    beats = _find_beats(actions, changes, pages, columns)
    apps = _find_apps(windows, film, frame)
    opening, moves = _direct(beats, apps, film, frame, film(duration))
    return Plan(opening, moves, skips)


# --- What changed -----------------------------------------------------------


def _sample_time(index: int) -> float:
    return (index + 1) / SAMPLE_RATE


def _bounds(cells: set[int], columns: int) -> Rect:
    xs = [cell % columns for cell in cells]
    ys = [cell // columns for cell in cells]
    return Rect(
        min(xs) * CELL,
        min(ys) * CELL,
        (max(xs) - min(xs) + 1) * CELL,
        (max(ys) - min(ys) + 1) * CELL,
    )


def _window_at(windows: list[Window], time: float) -> Rect:
    current = windows[0]
    for window in windows:
        if window.at > time:
            break
        current = window
    return current.rect


def _new_pages(changes: list[set[int]], windows: list[Window], columns: int) -> list[float]:
    """Times at which most of the active window was redrawn."""
    pages = []
    for index, cells in enumerate(changes):
        window = _window_at(windows, _sample_time(index))
        enough = PAGE_SHARE * window.width * window.height
        # A few scattered cells can span the whole window; demand real coverage.
        if len(cells) * CELL * CELL < enough / 3:
            continue
        bounds = _bounds(cells, columns)
        if bounds.width * bounds.height >= enough:
            pages.append(_sample_time(index))
    return pages


def _clusters(cells: set[int], columns: int, reach: int = 3) -> list[set[int]]:
    """Group cells that lie within `reach` cells of each other."""
    left = set(cells)
    groups = []
    while left:
        queue = [left.pop()]
        group = set(queue)
        while queue:
            row, column = divmod(queue.pop(), columns)
            for y in range(row - reach, row + reach + 1):
                for x in range(max(0, column - reach), min(columns, column + reach + 1)):
                    cell = y * columns + x
                    if cell in left:
                        left.remove(cell)
                        group.add(cell)
                        queue.append(cell)
        groups.append(group)
    return groups


# --- Pauses -----------------------------------------------------------------


def _find_pauses(
    actions: list[Action],
    changes: list[set[int]],
    pages: list[float],
    duration: float,
) -> list[tuple[float, float]]:
    takeovers = {(action.start, action.end) for action in actions if action.kind == "takeover"}
    silent = {(action.start, action.end) for action in actions if action.kind in {"note", "other"}}
    busy = [(action.start, action.end, True) for action in actions]
    busy += [
        (
            _sample_time(index) - 1 / SAMPLE_RATE,
            _sample_time(index),
            # The clocks of the capture and the action log differ slightly.
            any(-0.1 <= action.start - _sample_time(index) <= CLOCK_SLACK for action in actions),
        )
        for index, cells in enumerate(changes)
        if len(cells) > QUIET_CELLS
    ]
    busy.sort()
    # An action that leads to nothing on screen, such as reading the page, does
    # not split a pause.
    busy = [
        entry
        for entry, following in zip(busy, [*busy[1:], (duration, duration, True)])
        if (entry[0], entry[1]) not in silent or (not following[2])
    ]
    busy.append((duration, duration, True))
    skips = []
    still_since = 0.0
    for start, end, by_agent in busy:
        if by_agent and start > still_since:
            ending = start >= duration
            new_page = any(abs(page - still_since) < 0.5 for page in pages)
            hold = END_HOLD if ending else PAGE_HOLD if new_page else RESULT_HOLD
            lead = 0 if ending else LEAD
            skip = (still_since + hold, start - lead)
            if skip[1] - skip[0] >= MIN_SKIP:
                skips.append(skip)
        if (start, end) in takeovers and end - start >= MIN_SKIP:
            skips.append((start, end))
        still_since = max(still_since, end)
    return skips


class _FilmClock:
    def __init__(self, skips: list[tuple[float, float]]) -> None:
        self._skips = skips

    def __call__(self, take_time: float) -> float:
        return take_time - sum(
            min(take_time, end) - start for start, end in self._skips if start < take_time
        )


# --- Beats ------------------------------------------------------------------


def _find_beats(
    actions: list[Action],
    changes: list[set[int]],
    pages: list[float],
    columns: int,
) -> list[_Beat]:
    beats: list[_Beat] = []
    # A pointer path is many small moves, and typing arrives in small pieces.
    moves = _merge([action for action in actions if action.kind == "move"], "move", 0.2)
    acts = _merge(
        [action for action in actions if action.kind not in {"move", "note", "takeover"}], "type", 1.0
    )
    clicked: Rect | None = None
    for index, act in enumerate(acts):
        lead_in = [move for move in moves if move.end <= act.start + 0.1 and act.start - move.end < 0.6]
        start = min([act.start, *(move.start for move in lead_in[-1:])])
        until = act.end + RESPONSE
        if index + 1 < len(acts):
            until = min(until, acts[index + 1].start)
        until = max(until, act.end)
        page = next((page for page in pages if act.start - SAMPLE_SKEW < page <= until + 0.2), None)
        typing = act.kind in {"type", "key"}
        if act.kind in {"scroll", "other"}:
            beats.append(_Beat(start, act.end, False, None, None, page))
            continue
        touched, text = set(), set()
        for position, cells in enumerate(changes):
            time = _sample_time(position)
            # Nothing but a result is this large; a hover effect is not.
            large = act.kind == "click" and len(cells) >= RESULT_CELLS
            since = act.start - SAMPLE_SKEW if large else act.start
            if time <= since or time > (page - 0.05 if page else until):
                continue
            if not large and any(move.start < time <= move.end + 0.1 for move in moves):
                continue
            touched |= cells
            if act.kind == "type" and len(cells) <= 12:
                text |= cells
        groups = [(_bounds(group, columns), len(group)) for group in _clusters(touched, columns)]
        point = None
        if act.x is not None and act.y is not None:
            point = Rect(act.x - 20, act.y - 20, 40, 40)
        if typing:
            text_groups = [_bounds(group, columns) for group in _clusters(text, columns)]
            core = max(text_groups, key=lambda rect: rect.width * rect.height, default=None)
            if core and clicked and _same_line(core, clicked):
                # People click the middle of a field and text starts at its left
                # edge, so the field reaches about as far to the other side.
                middle = clicked.x + clicked.width / 2
                core = core.union(clicked)
                core = core.union(Rect(core.x, core.y, max(0, 2 * (middle - core.x)), core.height))
        else:
            core = point
            clicked = point
        near = [rect for rect, _ in groups if core and _distance(rect, core) <= 60]
        area = core
        for rect in near:
            area = area.union(rect) if area else rect
        if typing and core is None:
            # Keep what changed, so a shot can tell whether that is in view.
            for rect, size in groups:
                if size > QUIET_CELLS:
                    area = area.union(rect) if area else rect
            beats.append(_Beat(start, act.end, True, None, area, page, passive=page is None))
            continue
        result = None
        if act.kind == "click" and page is None:
            for rect, size in groups:
                if size >= RESULT_CELLS or (rect in near and size > QUIET_CELLS):
                    result = result.union(rect) if result else rect
        beats.append(_Beat(start, act.end, typing, core, area, page, result=result))
    return beats


def _merge(actions: list[Action], kind: str, gap: float) -> list[Action]:
    merged: list[Action] = []
    for action in actions:
        last = merged[-1] if merged else None
        if last and last.kind == action.kind == kind and action.start - last.end < gap:
            merged[-1] = Action(kind, last.start, action.end, action.x, action.y)
        else:
            merged.append(action)
    return merged


def _same_line(text: Rect, click: Rect) -> bool:
    middle = click.y + click.height / 2
    return text.y - 15 <= middle <= text.bottom + 15 and click.x + click.width / 2 > text.x


def _distance(one: Rect, other: Rect) -> float:
    across = max(one.x - other.right, other.x - one.right, 0)
    down = max(one.y - other.bottom, other.y - one.bottom, 0)
    return max(across, down)


# --- Camera -----------------------------------------------------------------


@dataclass(frozen=True)
class _App:
    """An app window and the view that shows it without the wallpaper around it."""

    at: float
    window: Rect
    view: Rect


def _find_apps(windows: list[Window], film: _FilmClock, frame: Rect) -> list[_App]:
    apps: list[_App] = []
    for window in windows:
        # A dialog inside the current view does not move the camera.
        if not apps or not apps[-1].view.contains(window.rect, slack=20):
            apps.append(_App(film(window.at), window.rect, _app_view(window.rect, frame)))
    return apps


def _app_view(window: Rect, frame: Rect) -> Rect:
    aspect = frame.width / frame.height
    width = max(window.width, window.height * aspect, MIN_VIEW_WIDTH)
    if width > 0.93 * frame.width:
        return frame
    return _place(width, window, window, frame, frame)


def _place(width: float, focus: Rect, keep: Rect, window: Rect, frame: Rect) -> Rect:
    """A view of this width centred on `focus` that does not cut `keep` when it fits.

    It avoids wallpaper where the window is large enough, and never leaves the frame.
    """
    height = width * frame.height / frame.width
    x = _along(width, focus.x, focus.right, keep.x, keep.right, window.x, window.right)
    y = _along(height, focus.y, focus.bottom, keep.y, keep.bottom, window.y, window.bottom)
    return Rect(
        min(max(x, frame.x), frame.right - width),
        min(max(y, frame.y), frame.bottom - height),
        width,
        height,
    )


def _along(
    size: float,
    focus_low: float,
    focus_high: float,
    keep_low: float,
    keep_high: float,
    low: float,
    high: float,
) -> float:
    start = (focus_low + focus_high - size) / 2
    room = (size - (keep_high - keep_low)) / 2
    if room >= 0:
        margin = min(PADDING, room)
        start = max(min(start, keep_low - margin), keep_high + margin - size)
    else:
        start = keep_low - PADDING / 2  # too large to fit: show where it begins
    if size >= high - low:
        return (low + high - size) / 2
    return max(low, min(start, high - size))


@dataclass
class _Shot:
    """Neighbouring beats that share one still view. Times are film time."""

    start: float
    end: float
    leave: float
    typing: bool
    count: int
    core: Rect
    area: Rect
    # What follows is outside this view: a new page, a scroll, another app.
    closed: bool = False
    result: Rect | None = None  # of the last action

    def joined(self, other: _Shot) -> _Shot:
        return _Shot(
            self.start,
            other.end,
            other.leave,
            self.typing or other.typing,
            self.count + other.count,
            self.core.union(other.core),
            self.area.union(other.area),
            other.closed,
            other.result,
        )

    def view(self, app: _App, frame: Rect) -> Rect | None:
        """None when the shot would show almost as much as the app view."""
        aspect = frame.width / frame.height

        def width_for(rect: Rect) -> float:
            return max(rect.width + 2 * PADDING, (rect.height + 2 * PADDING) * aspect)

        smallest = CLOSE_WIDTH if self.typing or self.count > 1 else CLICK_WIDTH
        widest = WIDEST_SHOT * app.view.width
        width = max(smallest, width_for(self.core), min(width_for(self.area), CLICK_WIDTH))
        if width > widest or not app.view.contains(self.core, slack=20):
            return None
        return _place(width, self.area, self.core, app.window, frame)


def _direct(
    beats: list[_Beat],
    apps: list[_App],
    film: _FilmClock,
    frame: Rect,
    length: float,
) -> tuple[Rect, list[CameraMove]]:
    def app_at(time: float) -> _App:
        return next((app for app in reversed(apps) if app.at <= time), apps[0])

    shots = _group(beats, app_at, film, frame)
    pages = [film(beat.new_page_at) for beat in beats if beat.new_page_at is not None]
    # Every change of app is also a camera move, unless a shot covers it.
    openings = apps[1:]
    moves: list[CameraMove] = []
    here = apps[0].view
    still_from = 0.0
    current: _Shot | None = None  # None while the camera shows the app view

    def go(start: float, view: Rect) -> None:
        nonlocal here, still_from
        start = max(start, still_from)
        # A move that ends with the film shows nothing.
        if view != here and start + EASE + MIN_LAST_VIEW <= length:
            moves.append(CameraMove(start, start + EASE, view))
            here, still_from = view, start + EASE

    for index, shot in enumerate(shots):
        while openings and openings[0].at <= shot.start:
            app = openings.pop(0)
            go(app.at, app.view)
            current = None
        view = shot.view(app_at(shot.start), frame)
        if current is not None:
            earliest = max(still_from + MIN_HOLD, current.end)
        else:
            news = [time for time in (*pages, *(app.at for app in apps[1:])) if time <= shot.start]
            if moves:
                news.append(still_from)
            # A still opening keeps RESULT_HOLD + LEAD, so this arrives in time.
            earliest = max(news) + MIN_OVERVIEW if news else RESULT_HOLD
        # Come in a little earlier when the shot would otherwise be too short.
        start = max(earliest, min(shot.start - LEAD, shot.leave - MIN_HOLD - EASE))
        if current is not None and here.contains(shot.core, slack=-PADDING / 4):
            current = shot  # already in view
        elif view is not None and shot.leave - (start + EASE) >= MIN_HOLD - 0.01:
            go(start, view)
            current = shot
        if current is None:
            continue
        if shot.result and not here.contains(shot.result, slack=20):
            shot.leave, shot.closed = min(shot.leave, shot.end + REACT), True
        following = shots[index + 1] if index + 1 < len(shots) else None
        if following and not shot.closed:
            # Too short a look at the app view would only make the camera bounce.
            if following.start - LEAD < shot.leave + EASE + MIN_OVERVIEW:
                continue
        go(shot.leave, app_at(shot.leave).view)
        current = None
    for app in openings:
        go(app.at, app.view)
    return apps[0].view, moves


def _group(
    beats: list[_Beat],
    app_at: Callable[[float], _App],
    film: _FilmClock,
    frame: Rect,
) -> list[_Shot]:
    shots: list[_Shot] = []
    open_shot = False
    for beat in beats:
        start, end = film(beat.start), film(beat.end)
        page = film(beat.new_page_at) + 0.1 if beat.new_page_at is not None else None
        app = app_at(start)
        if open_shot and app is not app_at(shots[-1].start):
            shots[-1].leave = min(shots[-1].leave, app.at)
            shots[-1].closed = True
            open_shot = False
        if beat.passive:
            if open_shot:
                last = shots[-1]
                view = last.view(app, frame)
                near = start - last.end <= SHOT_GAP
                if near and view and (beat.area is None or view.contains(beat.area, slack=20)):
                    last.end, last.leave = end, end + LINGER
                    continue
                last.leave = min(last.leave, start)
                last.closed = True
                open_shot = False
            continue
        shot = None
        if beat.core is not None:
            leave = page if page is not None else end + LINGER
            shot = _Shot(
                start, end, leave, beat.typing, 1, beat.core, beat.area or beat.core,
                closed=page is not None, result=beat.result,
            )
            if shot.view(app, frame) is None:
                shot = None
        if open_shot:
            last = shots[-1]
            if shot is not None and start - last.end <= SHOT_GAP:
                joined = last.joined(shot)
                if joined.view(app, frame) is not None:
                    shots[-1], shot = joined, None
                else:
                    last.leave = start  # move straight on to the next target
            elif shot is None:
                last.leave = min(last.leave, start)
                last.closed = True
                open_shot = False
        if shot is not None:
            shots.append(shot)
            open_shot = True
        if page is not None:
            open_shot = False
        if open_shot and beat.result is not None:
            last = shots[-1]
            view = last.view(app, frame)
            if view and not view.contains(beat.result, slack=20):
                last.leave = end + REACT
                last.closed = True
                open_shot = False
    return shots
