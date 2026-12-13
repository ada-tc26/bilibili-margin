"""Run with python3 -m unittest discover -s scripts/safari-updater."""
from pathlib import Path
from tempfile import TemporaryDirectory
import subprocess
import unittest

from update import ROOT, WEATHER_FILES, WEATHER_FIX, ensure_ime_guards, ensure_weather_fix, weather_patch


class SafariImeTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        ui = self.root / "src/content/ui"
        ui.mkdir(parents=True)
        self.palette = ui / "command-palette.ts"
        self.hero = ui / "hero-search.ts"
        self.palette.write_text("""  }
  const handleInputKey = (e: KeyboardEvent) => {
    if (e.isComposing) return;
    submit();
  };
  if (e.isComposing) return;
""")
        self.hero.write_text("""  input.addEventListener('keydown', (e) => {
    e.stopPropagation();
    if (e.isComposing) return;
  });
""")

    def test_changed_context_and_partial_upstream_fix(self):
        hero = self.hero.read_text().replace("e.isComposing", "e.isComposing || e.keyCode === 229")
        self.hero.write_text(hero)
        ensure_ime_guards(self.root)
        ensure_ime_guards(self.root)
        self.assertEqual(self.hero.read_text(), hero)
        self.assertEqual(self.palette.read_text().count("keyCode === 229"), 1)
        self.assertTrue(self.palette.read_text().endswith("  if (e.isComposing) return;\n"))

    def test_both_guards(self):
        ensure_ime_guards(self.root)
        for path in (self.hero, self.palette):
            self.assertIn("if (e.isComposing || e.keyCode === 229) return;", path.read_text())

    def test_reject_unknown_or_duplicate_handlers(self):
        source = self.palette.read_text()
        for changed in ("", source * 2, source.replace("isComposing", "defaultPrevented")):
            self.palette.write_text(changed)
            with self.assertRaisesRegex(ValueError, "command-palette.ts"):
                ensure_ime_guards(self.root)


class SafariWeatherTests(unittest.TestCase):
    def test_preserve_upstream_edits_and_partial_fix(self):
        with TemporaryDirectory() as temp:
            checkout = Path(temp)
            patch = weather_patch()
            expected = {}
            for name in WEATHER_FILES:
                path = checkout / name
                path.parent.mkdir(parents=True, exist_ok=True)
                def read(ref):
                    return subprocess.check_output(["git", "show", ref + ":" + name], cwd=ROOT)
                header = b"// upstream header\n"
                expected[path] = header + read(WEATHER_FIX)
                path.write_bytes(expected[path] if name.endswith("sw.ts") else header + read(WEATHER_FIX + "^"))
            for _ in range(2):
                ensure_weather_fix(checkout, patch)
                for path, content in expected.items():
                    self.assertEqual(path.read_bytes(), content, path.name)

    def test_missing_patch_stops_update(self):
        with self.assertRaisesRegex(ValueError, "Missing Safari weather patch"):
            ensure_weather_fix(ROOT, b"")
