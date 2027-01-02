import unittest
from types import SimpleNamespace
from unittest.mock import patch

from desktop.control import a11y_service, ui_snapshot
from desktop.control.ui_snapshot import RefError, observe, resolve, state_nicks


class _State:
    def __init__(self, nick):
        self.value_nick = nick


class _StateSet:
    def __init__(self, nicks):
        self._states = [_State(nick) for nick in nicks]

    def getStates(self):
        return self._states


class _Extents:
    def __init__(self, x, y, width, height):
        self.x = x
        self.y = y
        self.width = width
        self.height = height


class _Component:
    def __init__(self, bounds):
        self._bounds = bounds

    def getExtents(self, _coordinates):
        return _Extents(*self._bounds)


class _Action:
    def __init__(self, names):
        self._names = names
        self.nActions = len(names)

    def getName(self, index):
        return self._names[index]


class _Text:
    def __init__(self, text):
        self._text = text

    def getText(self, start, length):
        return self._text[start : start + length]


BASE_STATES = ("showing", "sensitive", "enabled", "focusable", "selectable")


class Node:
    """Minimal AT-SPI accessible double for ui_snapshot."""

    def __init__(
        self,
        role="panel",
        name="",
        states=BASE_STATES,
        bounds=(0, 0, 100, 50),
        children=(),
        pid=100,
        actions=None,
        text=None,
        component=True,
    ):
        self._role = role
        self.name = name
        self._states = list(states)
        self._bounds = bounds
        self._children = list(children)
        self.childCount = len(self._children)
        self._pid = pid
        self._actions = actions
        self._text = text
        self._component = component
        self.defunct = False

    def getRoleName(self):
        if self.defunct:
            raise RuntimeError("defunct")
        return self._role

    def getState(self):
        return _StateSet(self._states)

    def getChildAtIndex(self, index):
        if self.defunct:
            raise RuntimeError("defunct")
        return self._children[index]

    def queryComponent(self):
        if self.defunct or not self._component:
            raise RuntimeError("no component")
        return _Component(self._bounds)

    def queryAction(self):
        if self.defunct or self._actions is None:
            raise RuntimeError("no action interface")
        return _Action(self._actions)

    def queryText(self):
        if self.defunct or self._text is None:
            raise RuntimeError("no text interface")
        return _Text(self._text)

    def get_process_id(self):
        return self._pid


def desktop_of(*apps):
    return Node(
        role="desktop frame",
        name="",
        states=(),
        bounds=(0, 0, 1440, 900),
        children=apps,
        pid=None,
    )


def app_of(name, *windows, pid=100):
    return Node(role="application", name=name, states=("showing",), bounds=(0, 0, 10, 10), children=windows, pid=pid)


def window_of(title, *elements, app_pid=100, bounds=(0, 0, 800, 600), states=("showing",)):
    return Node(role="frame", name=title, states=states, bounds=bounds, children=elements, pid=app_pid)


def button(name="Save", bounds=(10, 10, 80, 30), **kwargs):
    kwargs.setdefault("role", "push button")
    return Node(name=name, bounds=bounds, **kwargs)


class UiSnapshotTests(unittest.TestCase):
    def setUp(self):
        ui_snapshot._refs = {}
        ui_snapshot._last_snapshot = 0
        ui_snapshot._snapshot_number = 500
        ui_snapshot._display = None
        # Never ask the X display of the machine that runs the tests.
        nothing = patch.object(ui_snapshot, "_window_owner", return_value=None)
        nothing.start()
        self.addCleanup(nothing.stop)

    def observe_desktop(self, desktop, window="", active=None):
        return observe(desktop, window, active, (1440, 900))

    # -- outline rules -----------------------------------------------------

    def test_interactive_control_gets_a_ref(self):
        save = button()
        doc = self.observe_desktop(desktop_of(app_of("Mousepad", window_of("Untitled - Mousepad", save))))

        self.assertEqual(doc["snapshot"], 501)
        self.assertFalse(doc["truncated"])
        window = doc["windows"][0]
        self.assertEqual(window["title"], "Untitled - Mousepad")
        self.assertEqual(window["app"], "Mousepad")
        self.assertFalse(window["active"])
        self.assertEqual(window["bounds"], {"x": 0, "y": 0, "width": 800, "height": 600})
        element = window["elements"][0]
        self.assertEqual(element["ref"], "s501e1")
        self.assertEqual(element["role"], "push button")
        self.assertEqual(element["name"], "Save")
        self.assertEqual(element["bounds"], {"x": 10, "y": 10, "width": 80, "height": 30})
        self.assertNotIn("value", element)

    def test_active_window_sorts_first(self):
        inactive = window_of("Second", button("B"), bounds=(0, 0, 100, 100))
        active = window_of("First", button("A"), bounds=(0, 0, 100, 100))
        desktop = desktop_of(app_of("app", inactive, active))
        doc = observe(desktop, "", {"pid": 100, "title": "First"})

        self.assertTrue(doc["windows"][0]["active"])
        self.assertEqual(doc["windows"][0]["title"], "First")
        self.assertFalse(doc["windows"][1]["active"])

    def test_insensitive_control_listed_without_ref_and_disabled(self):
        states = tuple(s for s in BASE_STATES if s != "sensitive")
        save = button(states=states)
        doc = self.observe_desktop(desktop_of(app_of("app", window_of("W", save))))

        element = doc["windows"][0]["elements"][0]
        self.assertNotIn("ref", element)
        self.assertIn("disabled", element["states"])

    def test_password_value_is_never_reported(self):
        secret = Node(
            role="password text",
            name="Password",
            states=BASE_STATES + ("editable",),
            bounds=(0, 0, 100, 30),
            text="s3cr3t",
        )
        doc = self.observe_desktop(desktop_of(app_of("app", window_of("W", secret))))

        element = doc["windows"][0]["elements"][0]
        self.assertIn("ref", element)
        self.assertNotIn("value", element)

    def test_editable_value_is_capped_at_120(self):
        entry = Node(
            role="entry",
            name="Notes",
            states=BASE_STATES + ("editable",),
            bounds=(0, 0, 100, 30),
            text="x" * 200,
        )
        doc = self.observe_desktop(desktop_of(app_of("app", window_of("W", entry))))

        element = doc["windows"][0]["elements"][0]
        self.assertEqual(element["value"], "x" * 120)
        self.assertIn("editable", element["states"])

    def test_non_interactive_named_roles_listed_unless_same_as_ancestor(self):
        repeat = Node(role="static", name="Title", states=("showing",), bounds=(0, 30, 100, 20))
        heading = Node(role="heading", name="Title", states=("showing",), bounds=(0, 0, 100, 20), children=[repeat])
        other = Node(role="static", name="Other", states=("showing",), bounds=(0, 60, 100, 20))
        doc = self.observe_desktop(desktop_of(app_of("app", window_of("W", heading, other))))

        elements = doc["windows"][0]["elements"]
        # The heading lists; its same-named static child does not; the sibling
        # static with a different name does, one depth deeper.
        self.assertEqual([e["role"] for e in elements], ["heading", "static"])
        self.assertEqual(elements[0]["name"], "Title")
        self.assertEqual(elements[1]["name"], "Other")
        self.assertEqual(elements[1]["depth"], 1)
        for element in elements:
            self.assertNotIn("ref", element)

    def test_unlisted_parents_still_walk_children(self):
        filler = Node(role="filler", name="", states=("showing",), bounds=(0, 0, 500, 400), children=[button("Deep")])
        doc = self.observe_desktop(desktop_of(app_of("app", window_of("W", filler))))

        elements = doc["windows"][0]["elements"]
        self.assertEqual(len(elements), 1)
        self.assertEqual(elements[0]["role"], "push button")
        self.assertEqual(elements[0]["depth"], 1)

    def test_unsized_or_offscreen_parents_still_walk_children(self):
        # GTK reports -1x-1 on containers (page tab, scroll pane) whose
        # content lives in children that do have real bounds.
        pane = Node(role="page tab", bounds=(-1, -1, -1, -1), children=[
            Node(role="scroll pane", bounds=(0, 0, 10, 10), children=[
                Node(role="text", name="", states=BASE_STATES + ("editable",), bounds=(2, 81, 638, 449), text="hi"),
            ]),
        ])
        doc = self.observe_desktop(desktop_of(app_of("app", window_of("W", pane))))

        elements = doc["windows"][0]["elements"]
        self.assertEqual([e["role"] for e in elements], ["text"])
        self.assertEqual(elements[0]["depth"], 1)
        self.assertIn("ref", elements[0])
        self.assertEqual(elements[0]["value"], "hi")

    def test_hidden_and_out_of_display_nodes_are_skipped(self):
        hidden = button("Hidden", states=("sensitive",))
        offscreen = button("Off", bounds=(5000, 5000, 80, 30))
        doc = self.observe_desktop(desktop_of(app_of("app", window_of("W", hidden, offscreen))))

        self.assertEqual(doc["windows"], [])

    def test_window_without_elements_is_skipped(self):
        empty = window_of("Empty", Node(role="filler", bounds=(0, 0, 10, 10)))
        full = window_of("Full", button("Go"))
        doc = self.observe_desktop(desktop_of(app_of("app", empty, full)))

        self.assertEqual([w["title"] for w in doc["windows"]], ["Full"])

    def test_xfdesktop_window_is_excluded(self):
        wall = window_of("Desktop", button("X"))
        doc = self.observe_desktop(desktop_of(app_of("xfdesktop", wall), app_of("app", window_of("W", button("Y")))))

        self.assertEqual([w["title"] for w in doc["windows"]], ["W"])

    def test_name_and_value_are_cleaned_and_capped(self):
        weird = button("A\x00B\n" + "n" * 200)
        doc = self.observe_desktop(desktop_of(app_of("app", window_of("W", weird))))

        name = doc["windows"][0]["elements"][0]["name"]
        self.assertEqual(len(name), 120)
        self.assertNotIn("\x00", name)
        self.assertNotIn("\n", name)

    # -- truncation ---------------------------------------------------------

    def test_truncation_by_element_count(self):
        elements = [button(f"B{i}", bounds=(i * 10, 0, 5, 5)) for i in range(6)]
        desktop = desktop_of(app_of("app", window_of("W", *elements)))
        with patch.object(ui_snapshot, "MAX_ELEMENTS", 3):
            doc = observe(desktop, "", None)

        self.assertTrue(doc["truncated"])
        self.assertEqual(sum(len(w["elements"]) for w in doc["windows"]), 3)

    def test_truncation_by_visited_nodes(self):
        filler = Node(
            role="filler",
            states=("showing",),
            bounds=(0, 0, 500, 400),
            children=[Node(role="filler", states=("showing",), bounds=(i, 0, 5, 5)) for i in range(20)],
        )
        desktop = desktop_of(app_of("app", window_of("W", filler)))
        with patch.object(ui_snapshot, "MAX_VISITED", 6):
            doc = observe(desktop, "", None)

        self.assertTrue(doc["truncated"])

    # -- window filter -------------------------------------------------------

    def test_window_filter_substring_and_active(self):
        mousepad = window_of("Untitled 1 - Mousepad", button("M"))
        files = window_of("Files", button("F"))
        desktop = desktop_of(app_of("app", mousepad, files))

        doc = observe(desktop, "mousepad", None)
        self.assertEqual([w["title"] for w in doc["windows"]], ["Untitled 1 - Mousepad"])

        doc = observe(desktop, "active", {"pid": 100, "title": "Files"})
        self.assertEqual([w["title"] for w in doc["windows"]], ["Files"])
        self.assertTrue(doc["windows"][0]["active"])

    def test_window_filter_no_match_lists_open_windows(self):
        desktop = desktop_of(app_of("app", window_of("Alpha", button("A")), window_of("Beta", button("B"))))
        with self.assertRaises(ValueError) as ctx:
            observe(desktop, "gamma", None)
        self.assertIn('no window matches "gamma"', str(ctx.exception))
        self.assertIn('"Alpha"', str(ctx.exception))
        self.assertIn('"Beta"', str(ctx.exception))

    # -- refs and resolve ----------------------------------------------------

    def test_only_last_snapshot_refs_survive(self):
        save = button()
        desktop = desktop_of(app_of("app", window_of("W", save)))
        first = observe(desktop, "", None)
        old_ref = first["windows"][0]["elements"][0]["ref"]
        second = observe(desktop, "", None)
        new_ref = second["windows"][0]["elements"][0]["ref"]
        self.assertNotEqual(old_ref, new_ref)

        with self.assertRaises(RefError) as ctx:
            resolve(old_ref)
        self.assertIn("older observation", str(ctx.exception))

        result = resolve(new_ref)
        self.assertEqual(result["ref"], new_ref)
        self.assertEqual((result["x"], result["y"]), (50, 25))
        self.assertFalse(result["moved"])

    def test_resolve_reports_moved_element(self):
        save = button(bounds=(10, 10, 80, 30))
        desktop = desktop_of(app_of("app", window_of("W", save)))
        doc = observe(desktop, "", None)
        ref = doc["windows"][0]["elements"][0]["ref"]

        save._bounds = (110, 210, 80, 30)
        result = resolve(ref)

        self.assertTrue(result["moved"])
        self.assertEqual((result["x"], result["y"]), (150, 225))

    def test_resolve_judges_the_ref_against_the_given_display(self):
        # The screen may have turned since the snapshot: a ref is checked
        # against the display it is resolved on, not the one observe() saw.
        save = button(bounds=(1000, 100, 80, 30))
        desktop = desktop_of(app_of("app", window_of("W", save)))
        doc = observe(desktop, "", None, (1440, 900))
        ref = doc["windows"][0]["elements"][0]["ref"]

        self.assertEqual(resolve(ref)["ref"], ref)
        with self.assertRaises(RefError) as ctx:
            resolve(ref, (720, 1280))
        self.assertIn("is not visible now", str(ctx.exception))

    def test_resolve_rejects_unknown_ref(self):
        observe(desktop_of(app_of("app", window_of("W", button()))), "", None)
        with self.assertRaises(RefError) as ctx:
            resolve("s501e99")
        self.assertIn("not in the last observation", str(ctx.exception))

    def test_resolve_rejects_gone_renamed_hidden_disabled(self):
        save = button()
        desktop = desktop_of(app_of("app", window_of("W", save)))
        doc = observe(desktop, "", None)
        ref = doc["windows"][0]["elements"][0]["ref"]

        save.defunct = True
        with self.assertRaises(RefError) as ctx:
            resolve(ref)
        self.assertIn('push button "Save" is no longer there', str(ctx.exception))
        save.defunct = False

        save.name = "Saved"
        with self.assertRaises(RefError) as ctx:
            resolve(ref)
        self.assertIn('now reads "Saved"', str(ctx.exception))
        save.name = "Save"

        save._states = [s for s in save._states if s != "showing"]
        with self.assertRaises(RefError) as ctx:
            resolve(ref)
        self.assertIn("is not visible now", str(ctx.exception))
        save._states = list(BASE_STATES)

        save._states = [s for s in save._states if s != "sensitive"]
        with self.assertRaises(RefError) as ctx:
            resolve(ref)
        self.assertIn("is disabled now", str(ctx.exception))

    def test_resolve_reports_covered_window(self):
        save = button(bounds=(10, 10, 80, 30))
        desktop = desktop_of(app_of("app", window_of("My Window", save)))
        doc = observe(desktop, "", None)
        ref = doc["windows"][0]["elements"][0]["ref"]

        with patch.object(ui_snapshot, "_window_owner", return_value={"pid": 999, "title": "Files"}):
            with self.assertRaises(RefError) as ctx:
                resolve(ref)
        self.assertIn('is covered by the window "Files"', str(ctx.exception))
        self.assertIn("Bring its own window to the front", str(ctx.exception))

    def test_resolve_same_pid_different_title_is_covered(self):
        save = button(bounds=(10, 10, 80, 30))
        desktop = desktop_of(app_of("app", window_of("My Window", save)))
        doc = observe(desktop, "", None)
        ref = doc["windows"][0]["elements"][0]["ref"]

        with patch.object(ui_snapshot, "_window_owner", return_value={"pid": 100, "title": "Other"}):
            with self.assertRaises(RefError):
                resolve(ref)

    def test_a_window_that_only_changed_its_title_does_not_cover_itself(self):
        window = window_of("Untitled", button())
        doc = self.observe_desktop(desktop_of(app_of("app", window)))
        ref = doc["windows"][0]["elements"][0]["ref"]

        window.name = "*Untitled"
        with patch.object(ui_snapshot, "_window_owner", return_value={"pid": 100, "title": "*Untitled"}):
            self.assertEqual(resolve(ref)["name"], "Save")

    def test_an_open_list_of_the_same_program_covers_what_is_below(self):
        popup = {
            "pid": 100, "title": "", "popup": True,
            "bounds": {"x": 5, "y": 5, "width": 200, "height": 90},
        }
        below = button("City")
        item = button("London", role="menu item")
        doc = self.observe_desktop(desktop_of(app_of(
            "app",
            window_of("Form", below),
            window_of("", item, bounds=(5, 5, 200, 90)),
        )))
        refs = [window["elements"][0]["ref"] for window in doc["windows"]]

        with patch.object(ui_snapshot, "_window_owner", return_value=popup):
            with self.assertRaises(RefError) as caught:
                resolve(refs[0])
            self.assertIn("Close that with Escape", str(caught.exception))
            self.assertEqual(resolve(refs[1])["name"], "London")

    def test_a_menu_item_under_the_main_window_is_not_covered_by_its_own_menu(self):
        item = button("Select All      ", role="menu item")
        doc = self.observe_desktop(desktop_of(app_of("app", window_of("Notes", item))))
        element = doc["windows"][0]["elements"][0]
        self.assertEqual(element["name"], "Select All")

        popup = {"pid": 100, "title": "Notes", "popup": True, "bounds": {"x": 0, "y": 0, "width": 90, "height": 60}}
        with patch.object(ui_snapshot, "_window_owner", return_value=popup):
            self.assertEqual(resolve(element["ref"])["name"], "Select All")

    def test_an_empty_desktop_is_not_an_error(self):
        self.assertEqual(self.observe_desktop(desktop_of())["windows"], [])

    def test_resolve_without_owner_pid_does_not_block(self):
        save = button(bounds=(10, 10, 80, 30))
        desktop = desktop_of(app_of("app", window_of("My Window", save)))
        doc = observe(desktop, "", None)
        ref = doc["windows"][0]["elements"][0]["ref"]

        with patch.object(ui_snapshot, "_window_owner", return_value={"pid": None, "title": None}):
            result = resolve(ref)
        self.assertEqual((result["x"], result["y"]), (50, 25))

    def test_resolve_center_uses_visible_part_of_bounds(self):
        # Element half off the right edge of the 1440-wide display.
        wide = button("Wide", bounds=(1400, 100, 200, 40))
        desktop = desktop_of(app_of("app", window_of("W", wide)))
        doc = self.observe_desktop(desktop)
        ref = doc["windows"][0]["elements"][0]["ref"]

        result = resolve(ref)
        # Visible part is x in [1400,1440), centre x = 1420.
        self.assertEqual(result["x"], 1420)
        self.assertEqual(result["y"], 120)

    # -- state names ---------------------------------------------------------

    def test_state_nicks_reads_value_nick_and_plain_strings(self):
        node = Node(states=["showing", "enabled"])
        self.assertEqual(state_nicks(node), ["showing", "enabled"])

        class RawStates:
            def getStates(self):
                return ["STATE_SHOWING", "enabled"]

        class RawNode:
            def getState(self):
                return RawStates()

        self.assertEqual(state_nicks(RawNode()), ["showing", "enabled"])

    # -- adapter ops ---------------------------------------------------------

    def test_ui_observe_op_validates_window_type(self):
        with self.assertRaises(ValueError):
            a11y_service.ui_observe_op({"window": 42})

    def test_ui_resolve_op_rejects_non_string_ref(self):
        with self.assertRaises(ValueError):
            a11y_service.ui_resolve_op({"ref": 42})

    def test_ui_resolve_op_unknown_ref_is_ref_error(self):
        ui_snapshot._refs = {}
        ui_snapshot._last_snapshot = 0
        with self.assertRaises(RefError):
            a11y_service.ui_resolve_op({"ref": "s1e1"})


if __name__ == "__main__":
    unittest.main()
