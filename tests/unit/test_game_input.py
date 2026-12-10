import threading
import unittest
from unittest.mock import Mock, patch

from aw.game_input import execute_step, parse_step


class GameInputTest(unittest.TestCase):
    def test_validation(self):
        for p in ({"dx": float("nan")}, {"dy": float("inf")}, {"dx": 4097},
                  {"duration_ms": 1001}, {"duration_ms": True}, {"keys": ["unknown"]},
                  {"keys": ["w"], "duration_ms": 0}, {"buttons": ["bad"]},
                  {"keys": "w"}, {"dx": "1"}):
            with self.subTest(p=p), self.assertRaises(ValueError):
                parse_step(p)
        self.assertEqual(parse_step({"keys": ["w", "W", "shift", "shift"]}).keys, (17, 42))

    def fake_session(self):
        s = Mock()
        s.lock = threading.RLock()
        s.outputs = [{"proxy": Mock()}]
        s.keymap.text = b"keymap"
        s.keymap.mod_mask.return_value = 1
        s._t.return_value = 123
        return s

    def test_relative_motion(self):
        s = self.fake_session()
        self.assertTrue(execute_step(s, parse_step({"dx": 25, "dy": -12, "duration_ms": 0}), lambda: False))
        p = s.vptr_mgr.create_virtual_pointer_with_output.return_value
        p.motion.assert_called_once_with(123, 25.0, -12.0)
        p.motion_absolute.assert_not_called()
        p.destroy.assert_called_once()

    def test_buttons_release_on_takeover(self):
        s = self.fake_session()
        p = s.vptr_mgr.create_virtual_pointer_with_output.return_value
        checks = iter([False, False, False, True])
        self.assertFalse(execute_step(s, parse_step({"buttons": ["left"], "duration_ms": 1000}), lambda: next(checks)))
        self.assertEqual([c.args for c in p.button.call_args_list], [(123, 272, 1), (123, 272, 0)])
        p.destroy.assert_called_once()

    def test_simultaneous_keys_and_cleanup(self):
        s = self.fake_session()
        k = s.vkb_mgr.create_virtual_keyboard.return_value
        class Buffer(bytearray):
            def close(self):
                pass
        with patch("aw.game_input.wl.make_shm_file", return_value=(42, Buffer(6))), patch("aw.game_input.os.close"):
            self.assertTrue(execute_step(s, parse_step({"keys": ["w", "d", "shift"], "duration_ms": 1}), lambda: False))
        self.assertEqual([c.args for c in k.key.call_args_list],
                         [(123, 17, 1), (123, 32, 1), (123, 42, 1),
                          (123, 42, 0), (123, 32, 0), (123, 17, 0)])
        k.destroy.assert_called_once()

    def test_no_input_if_already_cancelled(self):
        s = self.fake_session()
        self.assertFalse(execute_step(s, parse_step({"dx": 1}), lambda: True))
        s.vptr_mgr.create_virtual_pointer_with_output.assert_not_called()
