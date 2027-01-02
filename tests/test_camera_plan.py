"""Fixed-timeline tests for the saved-recording camera planner."""

import random
import unittest

from desktop.control import camera_plan
from desktop.control.camera_plan import (
    CELL,
    Action,
    CameraMove,
    Plan,
    Rect,
    Window,
    plan,
)

WIDTH, HEIGHT = 1440, 900
FRAME = Rect(0.0, 0.0, WIDTH, HEIGHT)
APP_WINDOW = Rect(170.0, 60.0, 1100.0, 760.0)
COLUMNS = WIDTH // CELL
ROWS = HEIGHT // CELL
ASPECT = WIDTH / HEIGHT


def cells_in(x0, y0, x1, y1):
    """Grid cell indexes covered by a pixel rectangle."""
    x0, y0, x1, y1 = int(x0), int(y0), int(x1), int(y1)
    cells = set()
    for row in range(max(0, y0 // CELL), min(ROWS, -(-y1 // CELL))):
        for column in range(max(0, x0 // CELL), min(COLUMNS, -(-x1 // CELL))):
            cells.add(row * COLUMNS + column)
    return cells


def rect_of_cells(cells):
    """Pixel bounds of a set of cell indexes."""
    xs = [cell % COLUMNS for cell in cells]
    ys = [cell // COLUMNS for cell in cells]
    return Rect(
        min(xs) * CELL,
        min(ys) * CELL,
        (max(xs) - min(xs) + 1) * CELL,
        (max(ys) - min(ys) + 1) * CELL,
    )


def changes_for(duration, events):
    """One changed-cell set per 0.1 s sample.

    `events` is a list of (start, end, cells) in take seconds; a sample
    covers [i/10, (i+1)/10) and collects every event overlapping it.
    """
    count = int(duration * 10) + 3
    samples = [set() for _ in range(count)]
    for index in range(count):
        low, high = index / 10, (index + 1) / 10
        for start, end, cells in events:
            if start < high and end > low:
                samples[index] |= cells
    return samples


def app_window(at=0.0):
    return Window(at=at, rect=APP_WINDOW)


def film_time(planned: Plan, take_time: float) -> float:
    """Take seconds mapped into film seconds through the skip list."""
    return take_time - sum(
        min(take_time, end) - start for start, end in planned.skips if start < take_time
    )


def view_at(planned: Plan, film_t: float) -> Rect:
    """The camera view in force at a film-time instant."""
    view = planned.opening
    for move in planned.moves:
        if film_t < move.start:
            break
        view = move.view
    return view


def zoom_ins(planned: Plan) -> list[CameraMove]:
    return [move for move in planned.moves if move.view.width < planned.opening.width - 1]


class CameraPlanCaseTests(unittest.TestCase):
    def test_typing_zoom_stays_put_and_covers_the_text(self):
        click = Action("click", 3.0, 3.1, 400, 300)
        typing = Action("type", 3.2, 6.2, 400, 300)
        # Typing shows up as a few cells per sample, like real glyphs.
        text_cells = cells_in(390, 300, 450, 345)
        changes = changes_for(8.0, [(3.25, 6.2, text_cells)])
        planned = plan(
            [click, typing], [app_window()], changes,
            duration=8.0, width=WIDTH, height=HEIGHT,
        )

        zooms = zoom_ins(planned)
        self.assertEqual(len(zooms), 1)
        view = zooms[0].view
        # The view holds still for the whole typing run.
        for move in planned.moves:
            self.assertFalse(
                move.start < film_time(planned, 6.2) and move.end > film_time(planned, 3.2),
                f"camera moved during typing: {move}",
            )
        # It contains the click point and the changed text.
        self.assertTrue(view.contains(Rect(400, 300, 1, 1), slack=2))
        self.assertTrue(view.contains(rect_of_cells(text_cells), slack=2))

    def test_two_nearby_clicks_share_one_shot(self):
        first = Action("click", 2.0, 2.1, 400, 300)
        second = Action("click", 3.5, 3.6, 550, 330)
        mark = cells_in(390, 290, 570, 345)
        changes = changes_for(8.0, [(2.15, 2.6, mark), (3.65, 5.0, mark)])
        planned = plan(
            [first, second], [app_window()], changes,
            duration=8.0, width=WIDTH, height=HEIGHT,
        )

        self.assertEqual(len(zoom_ins(planned)), 1)
        # One zoom in and one zoom back out.
        self.assertEqual(len(planned.moves), 2)

    def test_two_far_clicks_do_not_return_to_the_app_view_between(self):
        first = Action("click", 2.0, 2.1, 300, 200)
        second = Action("click", 4.0, 4.1, 1100, 700)
        changes = changes_for(7.0, [
            (2.15, 2.5, cells_in(280, 180, 340, 230)),
            (4.15, 4.6, cells_in(1080, 680, 1140, 730)),
        ])
        planned = plan(
            [first, second], [app_window()], changes,
            duration=7.0, width=WIDTH, height=HEIGHT,
        )

        app_view = camera_plan._app_view(APP_WINDOW, FRAME)
        between = (film_time(planned, 2.1), film_time(planned, 4.0))
        for move in planned.moves:
            if move.view == app_view and between[0] < move.start < between[1]:
                self.fail(f"camera returned to the app view between clicks: {move}")

    def test_still_screen_pause_is_skipped_with_result_and_lead(self):
        first = Action("click", 1.0, 1.1, 400, 300)
        second = Action("click", 11.0, 11.1, 700, 500)
        changes = changes_for(13.0, [
            (1.15, 1.6, cells_in(390, 290, 450, 330)),
            (11.15, 11.6, cells_in(690, 490, 750, 530)),
        ])
        planned = plan(
            [first, second], [app_window()], changes,
            duration=13.0, width=WIDTH, height=HEIGHT,
        )

        self.assertEqual(len(planned.skips), 1)
        start, end = planned.skips[0]
        # 1.2 s of result hold after the last change (1.6), 0.9 s of lead
        # before the next action.
        self.assertAlmostEqual(start, 1.6 + 1.2, delta=0.15)
        self.assertAlmostEqual(end, 11.0 - 0.9, delta=0.15)

    def test_still_screen_ending_in_an_unactioned_change_is_not_skipped(self):
        click = Action("click", 1.0, 1.1, 400, 300)
        changes = changes_for(15.0, [
            (1.15, 1.6, cells_in(390, 290, 450, 330)),
            # A late screen change with no action after it.
            (12.4, 12.9, cells_in(500, 400, 700, 500)),
        ])
        planned = plan(
            [click], [app_window()], changes,
            duration=15.0, width=WIDTH, height=HEIGHT,
        )

        for start, end in planned.skips:
            self.assertFalse(start < 12.0 and end > 2.0,
                             f"still stretch was skipped: {(start, end)}")

    def test_a_takeover_is_left_out_also_when_the_screen_changed_in_it(self):
        page = cells_in(APP_WINDOW.x, APP_WINDOW.y, APP_WINDOW.right, APP_WINDOW.bottom)
        planned = plan(
            [
                Action("click", 1.0, 1.1, 700, 400),
                Action("takeover", 10.0, 30.0),
                Action("click", 34.0, 34.1, 700, 400),
            ],
            [app_window()],
            changes_for(40.0, [(30.0, 30.1, page)]),
            duration=40.0,
            width=WIDTH,
            height=HEIGHT,
        )
        self.assertIn((10.0, 30.0), planned.skips)
        # The wait before it goes too, and the new screen stays long enough to read.
        self.assertLess(film_time(planned, 10.0), 3.5)
        self.assertGreater(film_time(planned, 34.0) - film_time(planned, 30.0), 2.0)

    def test_blinking_caret_does_not_defeat_the_skip(self):
        first = Action("click", 1.0, 1.1, 400, 300)
        second = Action("click", 12.0, 12.1, 700, 500)
        caret = cells_in(420, 310, 435, 325)
        events = []
        t = 2.0
        while t < 11.0:
            events.append((t, t + 0.1, caret))
            t += 0.6
        events += [
            (1.15, 1.6, cells_in(390, 290, 450, 330)),
            (12.15, 12.6, cells_in(690, 490, 750, 530)),
        ]
        changes = changes_for(14.0, events)
        planned = plan(
            [first, second], [app_window()], changes,
            duration=14.0, width=WIDTH, height=HEIGHT,
        )

        self.assertTrue(planned.skips, "caret blinks prevented the pause skip")
        merged = planned.skips[0][0] <= 6.0 <= planned.skips[-1][1] or any(
            start <= 6.0 <= end for start, end in planned.skips
        )
        self.assertTrue(merged)

    def test_full_window_redraw_returns_to_the_app_view_quickly(self):
        click = Action("click", 5.0, 5.1, 900, 400)
        redraw = cells_in(APP_WINDOW.x, APP_WINDOW.y, APP_WINDOW.right, APP_WINDOW.bottom)
        changes = changes_for(10.0, [
            (5.2, 5.8, cells_in(890, 390, 950, 440)),
            # The redraw lands while the camera is still settling back.
            (7.0, 7.3, redraw),
        ])
        planned = plan(
            [click], [app_window()], changes,
            duration=10.0, width=WIDTH, height=HEIGHT,
        )

        app_view = camera_plan._app_view(APP_WINDOW, FRAME)
        self.assertTrue(zoom_ins(planned), "camera never zoomed in")
        redraw_end = film_time(planned, 7.3)
        self.assertEqual(view_at(planned, redraw_end), app_view)
        returns = [
            move for move in planned.moves
            if move.view == app_view and move.start >= film_time(planned, 5.0)
        ]
        self.assertTrue(returns, "camera never returned to the app view")
        self.assertLessEqual(returns[0].end - redraw_end, 1.2 + 0.2)

    def test_note_does_not_split_a_still_pause(self):
        first = Action("click", 1.0, 1.1, 400, 300)
        note = Action("note", 6.0, 6.0)
        second = Action("click", 12.0, 12.1, 700, 500)
        changes = changes_for(14.0, [
            (1.15, 1.6, cells_in(390, 290, 450, 330)),
            (12.15, 12.6, cells_in(690, 490, 750, 530)),
        ])
        planned = plan(
            [first, note, second], [app_window()], changes,
            duration=14.0, width=WIDTH, height=HEIGHT,
        )

        covering = [skip for skip in planned.skips if skip[0] <= 6.0 <= skip[1]]
        self.assertEqual(len(covering), 1, f"note split the pause: {planned.skips}")

    def test_click_that_opens_a_page_at_once_is_not_worth_a_zoom(self):
        # The page appears before the camera could show the button long enough.
        click = Action("click", 2.0, 2.1, 900, 400)
        page = cells_in(APP_WINDOW.x, APP_WINDOW.y, APP_WINDOW.right, APP_WINDOW.bottom)
        planned = plan(
            [click], [app_window()], changes_for(8.0, [(2.3, 2.6, page)]),
            duration=8.0, width=WIDTH, height=HEIGHT,
        )

        self.assertEqual(planned.moves, [])

    def test_click_result_outside_the_shot_brings_the_camera_back(self):
        fields = [
            action
            for index in range(3)
            for action in (
                Action("click", 3.0 + 3 * index, 3.1 + 3 * index, 400, 250 + 60 * index),
                Action("type", 3.3 + 3 * index, 5.0 + 3 * index),
            )
        ]
        submit = Action("click", 12.0, 12.1, 400, 480)
        for appears in (11.9, 12.2):  # the first is an instant result, logged slightly early
            with self.subTest(appears=appears):
                self._assert_camera_backs_away([*fields, submit], appears)

    def _assert_camera_backs_away(self, actions, appears):
        changes = changes_for(18.0, [
            *((3.3 + 3 * i, 5.0 + 3 * i, cells_in(390, 240 + 60 * i, 450, 270 + 60 * i))
              for i in range(3)),
            (appears, appears + 0.1, cells_in(300, 740, 900, 800)),
        ])
        planned = plan(
            actions, [app_window()], changes,
            duration=18.0, width=WIDTH, height=HEIGHT,
        )

        self.assertEqual(len(planned.moves), 2, planned.moves)
        back = planned.moves[1]
        self.assertEqual(back.view, planned.opening)
        clicked = film_time(planned, 12.1)
        self.assertAlmostEqual(back.start, clicked + camera_plan.REACT, delta=0.05)
        # The result can be seen before the film ends.
        self.assertGreaterEqual(film_time(planned, 18.0) - back.end, 1.0)

    def test_shortcut_between_two_typed_texts_keeps_the_shot(self):
        text = cells_in(390, 300, 450, 330)
        actions = [
            Action("click", 3.0, 3.1, 400, 310),
            Action("type", 3.3, 5.0),
            Action("key", 6.0, 6.1),
            Action("type", 7.0, 9.0),
        ]
        changes = changes_for(12.0, [(3.3, 5.0, text), (6.1, 6.2, text), (7.0, 9.0, text)])
        planned = plan(
            actions, [app_window()], changes, duration=12.0, width=WIDTH, height=HEIGHT,
        )

        # One zoom, held until the film ends with the second text.
        self.assertEqual(len(planned.moves), 1, planned.moves)

    def test_shortcut_alone_does_not_move_the_camera(self):
        changes = changes_for(8.0, [(3.1, 3.3, cells_in(400, 300, 440, 315))])
        planned = plan(
            [Action("key", 3.0, 3.1)], [app_window()], changes,
            duration=8.0, width=WIDTH, height=HEIGHT,
        )

        self.assertEqual(planned.moves, [])

    def test_every_view_stays_long_enough_to_be_read(self):
        rng = random.Random(7)
        for _ in range(100):
            actions = []
            time = 1.0
            while time < 38:
                time += rng.uniform(0.3, 4.0)
                actions.append(Action(
                    rng.choice(["click", "type", "key"]), time, time + 0.1,
                    rng.randint(200, 1200), rng.randint(100, 780),
                ))
            planned = plan(
                actions, [app_window()], changes_for(42.0, []),
                duration=42.0, width=WIDTH, height=HEIGHT,
            )
            for move, following in zip(planned.moves, planned.moves[1:]):
                self.assertGreaterEqual(following.start - move.end, camera_plan.MIN_HOLD - 0.02)

    def test_no_actions_keeps_the_app_view_with_no_moves(self):
        planned = plan([], [app_window()], [], duration=10.0, width=WIDTH, height=HEIGHT)

        self.assertEqual(planned.moves, [])
        self.assertEqual(planned.opening, camera_plan._app_view(APP_WINDOW, FRAME))

    def test_app_view_shows_the_whole_window_in_any_shape(self):
        for window in (
            Rect(181, 174, 1082, 455),  # wide and low
            Rect(20, 40, 1200, 300),
            Rect(600, 60, 400, 800),
            Rect(1000, 500, 430, 380),
        ):
            with self.subTest(window=window):
                planned = plan(
                    [], [Window(at=0.0, rect=window)], [],
                    duration=10.0, width=WIDTH, height=HEIGHT,
                )
                self.assertTrue(planned.opening.contains(window, slack=0.01), planned.opening)

    def test_one_click_inside_the_demo_window_moves_the_camera_at_1280x720(self):
        # At the default landscape size the demo browser window is the
        # profile's centered rect; a single click inside it must still zoom.
        width, height = 1280, 720
        columns, rows = width // CELL, height // CELL
        frame = Rect(0.0, 0.0, width, height)
        app = Rect(90.0, 60.0, 1100.0, 660.0)  # demo browser_rect at 1280x720
        click = Action("click", 3.0, 3.1, 400, 300)
        mark = {
            row * columns + column
            for row in range(max(0, 290 // CELL), min(rows, -(-350 // CELL)))
            for column in range(max(0, 380 // CELL), min(columns, -(-460 // CELL)))
        }
        count = int(8.0 * 10) + 3
        samples = [set() for _ in range(count)]
        for index in range(count):
            low, high = index / 10, (index + 1) / 10
            if 3.15 < high and 3.6 > low:
                samples[index] |= mark
        planned = plan(
            [click], [Window(at=0.0, rect=app)], samples,
            duration=8.0, width=width, height=height,
        )

        self.assertTrue(planned.moves, "a single click produced no camera move")
        self.assertTrue(any(move.view.width < frame.width for move in planned.moves))

    def test_full_frame_window_opens_on_the_full_frame(self):
        planned = plan(
            [], [Window(at=0.0, rect=FRAME)], [],
            duration=10.0, width=WIDTH, height=HEIGHT,
        )

        self.assertEqual(planned.opening, FRAME)
        self.assertEqual(planned.moves, [])

    def test_random_timelines_keep_views_and_skips_well_formed(self):
        rng = random.Random(20261224)
        kinds = ["move", "click", "type", "key", "scroll", "other", "note"]
        for _ in range(200):
            duration = rng.uniform(5.0, 40.0)
            actions = []
            for _ in range(rng.randint(0, 12)):
                start = rng.uniform(0.0, duration - 0.5)
                end = start + rng.uniform(0.0, 2.0)
                has_point = rng.random() < 0.7
                actions.append(Action(
                    rng.choice(kinds),
                    start,
                    min(end, duration),
                    rng.randint(0, WIDTH - 1) if has_point else None,
                    rng.randint(0, HEIGHT - 1) if has_point else None,
                ))
            windows = [Window(at=0.0, rect=APP_WINDOW)]
            for _ in range(rng.randint(0, 2)):
                windows.append(Window(
                    at=rng.uniform(0.0, duration),
                    rect=Rect(
                        rng.uniform(0, 300), rng.uniform(0, 200),
                        rng.uniform(400, 1200), rng.uniform(300, 800),
                    ),
                ))
            changes = []
            for index in range(int(duration * 10) + 2):
                cells = set()
                for _ in range(rng.randint(0, 30)):
                    cells.add(rng.randrange(COLUMNS * ROWS))
                changes.append(cells)
            planned = plan(
                actions, windows, changes,
                duration=duration, width=WIDTH, height=HEIGHT,
                keep_pauses=rng.random() < 0.3,
            )
            self._assert_well_formed(planned, duration)

    def _assert_well_formed(self, planned: Plan, duration: float) -> None:
        views = [planned.opening, *(move.view for move in planned.moves)]
        for view in views:
            self.assertGreaterEqual(view.x, -0.01)
            self.assertGreaterEqual(view.y, -0.01)
            self.assertLessEqual(view.right, WIDTH + 0.01)
            self.assertLessEqual(view.bottom, HEIGHT + 0.01)
            self.assertAlmostEqual(view.width / view.height, ASPECT, delta=0.01)
        previous_end = -1.0
        for move in planned.moves:
            self.assertGreaterEqual(move.start, previous_end - 1e-6)
            self.assertLess(move.start, move.end)
            previous_end = move.end
        previous_end = -1.0
        for start, end in planned.skips:
            self.assertGreaterEqual(start, previous_end - 1e-6)
            self.assertLess(start, end)
            self.assertGreaterEqual(start, 0.0)
            self.assertLessEqual(end, duration + 1e-6)
            previous_end = end


if __name__ == "__main__":
    unittest.main()
