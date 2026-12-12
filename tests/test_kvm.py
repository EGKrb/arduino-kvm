"""Tests de kvm.py sans matériel : python -m unittest discover -s tests"""
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import kvm  # noqa: E402

S, AG = kvm.SHIFT, kvm.ALTGR


class Layouts(unittest.TestCase):
    def taps(self, text, layout):
        return kvm.text_to_taps(text, layout)

    def test_fr_letters_and_digits(self):
        self.assertEqual(self.taps("a", "fr"), [(0, 0x14)])
        self.assertEqual(self.taps("Q", "fr"), [(S, 0x04)])
        self.assertEqual(self.taps("m", "fr"), [(0, 0x33)])
        self.assertEqual(self.taps("w", "fr"), [(0, 0x1D)])
        self.assertEqual(self.taps("1", "fr"), [(S, 0x1E)])
        self.assertEqual(self.taps("0", "fr"), [(S, 0x27)])

    def test_fr_symbols(self):
        self.assertEqual(self.taps("\\", "fr"), [(AG, 0x25)])
        self.assertEqual(self.taps("{", "fr"), [(AG, 0x21)])
        self.assertEqual(self.taps("/", "fr"), [(S, 0x37)])
        self.assertEqual(self.taps(".", "fr"), [(S, 0x36)])
        self.assertEqual(self.taps(":", "fr"), [(0, 0x37)])
        self.assertEqual(self.taps("@", "fr"), [(AG, 0x27)])
        self.assertEqual(self.taps("^", "fr"), [(AG, 0x26)])

    def test_fr_dead_keys(self):
        self.assertEqual(self.taps("~", "fr"), [(AG, 0x1F), (0, 0x2C)])
        self.assertEqual(self.taps("ê", "fr"), [(0, 0x2F), (0, 0x08)])
        self.assertEqual(self.taps("Ï", "fr"), [(S, 0x2F), (S, 0x0C)])

    def test_us(self):
        self.assertEqual(self.taps("a{|", "us"), [(0, 0x04), (S, 0x2F), (S, 0x31)])
        self.assertEqual(self.taps("\n", "us"), [(0, 0x28)])

    def test_every_printable_ascii_typable(self):
        for layout in ("fr", "us"):
            for c in map(chr, range(32, 127)):
                self.assertTrue(self.taps(c, layout), f"{layout} {c!r}")

    def test_unmappable(self):
        with self.assertRaises(kvm.KvmError):
            self.taps("é", "us")


class Combos(unittest.TestCase):
    def test_combos(self):
        cases = {
            ("ctrl+alt+del", "fr"): (0x05, 0x4C),
            ("win+r", "fr"): (0x08, 0x15),
            ("ctrl+a", "fr"): (0x01, 0x14),
            ("ctrl+a", "us"): (0x01, 0x04),
            ("F8", "us"): (0, 0x41),
            ("shift+F10", "fr"): (0x02, 0x43),
            ("shift", "fr"): (0, 0xE1),
            ("win", "fr"): (0, 0xE3),
            ("ctrl+shift", "fr"): (0x03, 0),
            ("kp+", "us"): (0, 0x57),
            ("ctrl++", "us"): (0x03, 0x2E),
            ("altgr+e", "fr"): (0x40, 0x08),
            ("0x4c", "us"): (0, 0x4C),
        }
        for (combo, layout), want in cases.items():
            self.assertEqual(kvm.parse_combo(combo, layout), want, combo)

    def test_bad(self):
        for bad in ("", "foo", "r+ctrl", "ctrl+foo"):
            with self.assertRaises(kvm.KvmError, msg=bad):
                kvm.parse_combo(bad, "fr")


class Coordinates(unittest.TestCase):
    def test_pixels_and_percent(self):
        self.assertEqual(kvm.to_proto("0", "0", "1920x1080"), (0, 0))
        self.assertEqual(kvm.to_proto("1919", "1079", "1920x1080"), (32767, 32767))
        self.assertEqual(kvm.to_proto("50%", "100%", "1920x1080"), (16384, 32767))
        self.assertEqual(kvm.to_proto("5000", "-3", "1920x1080"), (32767, 0))


class MockDevice(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.environ["KVM_SNAPDIR"] = self.tmp
        self.k = kvm.Kvm("mock", "fr")

    def tearDown(self):
        os.environ.pop("KVM_SNAPDIR", None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_cmd(self, *argv):
        return kvm.run(self.k, kvm.build_parser().parse_args(["--port", "mock", *argv]))

    def test_key_type_click(self):
        self.run_cmd("key", "ctrl+alt+del")
        self.run_cmd("type", "dir C:\\", "--enter")
        self.run_cmd("click", "50%", "50%", "--double")
        sent = self.k.link.sent
        self.assertEqual(sent[0], "K 5 76 20")
        self.assertIn("K 64 37 20", sent)       # AltGr+8 = \ en AZERTY
        self.assertEqual(sent[-3], "K 0 40 20")  # Entrée
        self.assertEqual(sent[-2:], ["M 16384 16384", "C 1 2"])

    def test_key_repeat(self):
        self.run_cmd("key", "F8", "--repeat", "3", "--interval", "0")
        self.assertEqual(self.k.link.sent, ["K 0 65 20"] * 3)

    def test_power_and_alive(self):
        self.assertEqual(self.run_cmd("power", "on"), "déjà allumée")
        self.assertIn("VIVANT", self.run_cmd("alive"))
        self.assertEqual(self.run_cmd("down", "shift"), "OK")
        self.assertEqual(self.k.link.sent[-1], "D 225")

    def test_usb_sense_and_cycle_reset(self):
        k = kvm.Kvm("mock", "fr", power_sense="usb", reset_mode="cycle")
        self.assertEqual(k.state()["power"], "on")
        orig_sleep = kvm.time.sleep
        kvm.time.sleep = lambda s: None
        try:
            out = kvm.run(k, kvm.build_parser().parse_args(["--port", "mock", "reset"]))
        finally:
            kvm.time.sleep = orig_sleep
        self.assertIn("cycle", out)
        self.assertEqual([c for c in k.link.sent if c.startswith("PWR")], ["PWR 6000", "PWR 400"])
        self.assertEqual(k.state()["power"], "on")

    def test_power_off_then_on_usb_sense(self):
        k = kvm.Kvm("mock", "fr", power_sense="usb")
        args = lambda *a: kvm.build_parser().parse_args(["--port", "mock", *a])
        self.assertIn("power=off", kvm.run(k, args("power", "off")))
        self.assertEqual(kvm.run(k, args("power", "off")), "déjà éteinte")
        self.assertIn("power=on", kvm.run(k, args("power", "on")))

    def test_then_snap_either_position(self):
        p = kvm.build_parser()
        self.assertEqual(p.parse_args(["click", "1", "2", "--then-snap", "1.5"]).then_snap, 1.5)
        self.assertEqual(p.parse_args(["--then-snap", "2", "key", "enter"]).then_snap, 2)
        self.assertIsNone(p.parse_args(["key", "enter"]).then_snap)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg absent")
    def test_snap_mock(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            kvm.main(["--port", "mock", "snap"])
        path = Path(buf.getvalue().strip())
        self.assertTrue(path.exists())
        meta = json.loads((Path(self.tmp) / "last.json").read_text(encoding="utf-8"))
        self.assertEqual((meta["width"], meta["height"]), (1280, 720))


if __name__ == "__main__":
    unittest.main()
