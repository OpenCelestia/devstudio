import tempfile
import unittest
from pathlib import Path

from types import SimpleNamespace

from devstudio.orchestration.render import (
    SKILLS,
    _reference_rows,
    minimize_hint,
    skill_hint,
    skill_ref,
    skill_supported,
    skills_for_scan,
)

ROOT = Path(__file__).resolve().parents[1]


def _skill_files() -> dict[str, Path]:
    found: dict[str, Path] = {}
    for top in ("celestia", "sdk"):
        for item in sorted((ROOT / top).rglob("SKILL.md")):
            found.setdefault(item.parent.name, item)
    return found


class SkillHintTests(unittest.TestCase):
    def test_every_listed_skill_has_a_short_hint(self):
        files = _skill_files()
        names = {name for group in SKILLS.values() for name in group}
        for name in sorted(names):
            with self.subTest(skill=name):
                self.assertIn(name, files)
                hint = skill_hint(files[name])
                self.assertTrue(hint)
                self.assertLessEqual(len(hint), 72)
                self.assertNotIn(" | ", hint)

    def test_skills_declare_when_to_use(self):
        for path in sorted(_skill_files().values()):
            with self.subTest(skill=path.parent.name):
                text = path.read_text(encoding="utf-8")
                self.assertIn("何时用：", text)
                self.assertIn("When:", text)

    def test_hint_prefers_when_marker_and_joins_folded_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "SKILL.md"
            path.write_text(
                "---\nname: demo\ndescription: >-\n  做一件事。\n  何时用：用户说\n  加应用时。\n---\n\n# demo\n",
                encoding="utf-8",
            )
            self.assertEqual(skill_hint(path), "用户说加应用时。")

    def test_hint_falls_back_to_first_paragraph_without_frontmatter(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "SKILL.md"
            path.write_text("# demo\n\n比较两次读数。没有读数不写结论。\n", encoding="utf-8")
            self.assertEqual(skill_hint(path), "比较两次读数。")
            self.assertEqual(skill_hint(Path(tmp) / "missing.md"), "")

    def test_hint_emits_bilingual_when_both_markers(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "SKILL.md"
            path.write_text(
                "---\nname: demo\ndescription: >-\n  Does a thing.\n"
                "  何时用：中文触发。\n  When: English trigger keywords.\n---\n\n# demo\n",
                encoding="utf-8",
            )
            self.assertEqual(skill_hint(path), "English trigger keywords.")

    def test_mira_hint_drops_other_product_and_disabled_libs(self):
        raw = "push to a running Nova board, missing lvgl/cJSON/nimble symbols"
        mira = minimize_hint(raw, product="anypi_mira_dev", enabled={"CONFIG_THIRD_PARTY_CJSON"})
        self.assertNotIn("Nova", mira)
        self.assertNotIn("lvgl", mira.lower())
        self.assertNotIn("nimble", mira.lower())
        self.assertIn("cJSON", mira)
        self.assertIn("running board", mira)
        kept = minimize_hint(
            "missing /dev nodes, lvgl/cJSON symbols, create .c/.h",
            product="anypi_mira_dev",
            enabled={"CONFIG_THIRD_PARTY_CJSON"},
        )
        self.assertIn("missing /dev nodes", kept)
        self.assertIn("create .c/.h", kept)
        self.assertNotIn("lvgl", kept.lower())
        nova = minimize_hint(
            raw,
            product="anypi_nova",
            enabled={"CONFIG_THIRD_PARTY_LVGL", "CONFIG_FW_GUI_LVGL", "CONFIG_THIRD_PARTY_NIMBLE"},
        )
        self.assertIn("Nova", nova)
        self.assertIn("lvgl", nova)
        self.assertIn("nimble", nova)

    def test_linux_hint_drops_aos_clauses(self):
        raw = (
            "user pastes logs/errors, signal=11, no frames, OOM, boot fail, "
            "or AOS hang/CPU/crash (taskbt/kdumpsys)"
        )
        linux = minimize_hint(raw, product="anypi_nova", os_name="linux")
        self.assertNotIn("AOS", linux)
        self.assertNotIn("taskbt", linux)
        self.assertIn("signal=11", linux)
        aos = minimize_hint(raw, product="anypi_mira_dev", os_name="aos")
        self.assertIn("AOS", aos)
        self.assertIn("taskbt", aos)

    def test_aos_port_skill_only_for_aos_products(self):
        aos = SimpleNamespace(os_name="aos")
        linux = SimpleNamespace(os_name="linux")
        self.assertTrue(skill_supported("celestia-aos-port", aos))
        self.assertFalse(skill_supported("celestia-aos-port", linux))
        self.assertTrue(skill_supported("celestia-debug", linux))
        listed = skills_for_scan("sdk_celestia", linux)
        self.assertNotIn("celestia-aos-port", listed)
        self.assertIn("celestia-debug", listed)

    def test_listed_hints_for_mira_omit_nova_and_lvgl(self):
        enabled = {"CONFIG_THIRD_PARTY_CJSON", "CONFIG_APP_PACKAGES_IPCAMERA"}
        for path in _skill_files().values():
            hint = skill_hint(path, product="anypi_mira_dev", enabled=enabled)
            with self.subTest(skill=path.parent.name):
                self.assertNotIn("Nova", hint)
                self.assertNotIn("lvgl", hint.lower())

    def test_skill_ref_strips_prefix_and_suffix(self):
        self.assertEqual(
            skill_ref("devstudio/celestia/project/project-bootstrap/SKILL.md"),
            "celestia/project/project-bootstrap",
        )
        self.assertEqual(skill_ref("sdk/build/build-triage/SKILL.md"), "sdk/build/build-triage")
        self.assertEqual(
            skill_ref("/home/x/devstudio/celestia/overview/celestia/SKILL.md"),
            "celestia/overview/celestia",
        )

    def test_reference_rows_render_hint(self):
        rows = _reference_rows(
            [("devstudio/a/SKILL.md", "加应用时"), "devstudio/b/SKILL.md"],
            ["devstudio/ide/cursor.mcp.json"],
        )
        self.assertIn("  - a | 加应用时", rows)
        self.assertIn("  - b", rows)
        self.assertIn("- MCP (IDE loads from `devstudio/ide/`; else run `devstudio` CLI):", rows)
        self.assertIn("  - devstudio/ide/cursor.mcp.json", rows)


if __name__ == "__main__":
    unittest.main()
