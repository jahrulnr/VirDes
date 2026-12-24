import unittest

from desktop.control.release_input import pressed_buttons, pressed_keycodes, release_all


class FakeDisplay:
    """A display whose dead client can still press a key after the first read."""

    def __init__(self, reads):
        self.reads = list(reads)
        self.released = []

    def pressed(self):
        return self.reads.pop(0) if self.reads else ([], [])

    def release(self, keycodes, buttons):
        self.released.append((keycodes, buttons))


class ReleaseInputTests(unittest.TestCase):
    def test_reads_keycodes_and_buttons_from_x_state(self):
        keymap = bytearray(32)
        keymap[50 // 8] |= 1 << (50 % 8)
        keymap[57 // 8] |= 1 << (57 % 8)

        self.assertEqual(pressed_keycodes(bytes(keymap)), [50, 57])
        self.assertEqual(pressed_buttons((1 << 8) | (1 << 10) | 1), [1, 3])

    def test_releases_a_key_that_appears_after_a_clean_read(self):
        display = FakeDisplay([([], []), ([50, 57], []), ([], []), ([], [])])

        self.assertTrue(release_all(display))
        self.assertEqual(display.released, [([50, 57], [])])

    def test_reports_a_key_that_never_comes_up(self):
        display = FakeDisplay([([50], [])] * 100)

        self.assertFalse(release_all(display))


if __name__ == "__main__":
    unittest.main()
