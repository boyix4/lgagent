from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from lgagent import Agent, Runner, RunnerConfig
from lgagent.skill import discover_skills
from lgagent.tool.files import file_tools
from lgagent.utils.workspace import MAX_TEXT_BYTES, Workspace, WorkspaceError
from lgagent.utils.prompt import assemble_prompt


class SkillTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workspace = Workspace(self.root)
        self.tools = file_tools(self.workspace)
        (self.root / "skills").mkdir()

    def test_relative_and_absolute_directories_produce_sorted_metadata_only(self):
        for name in ("zeta", "alpha"):
            self.tools["write_file"](f"skills/{name}/SKILL.md", f"---\nname: {name}\ndescription: |\n  First\n  Second\n---\nBODY_SENTINEL")
        skills = discover_skills(self.workspace, "skills")
        self.assertEqual(skills, discover_skills(self.workspace, self.root / "skills"))
        self.assertEqual([asdict(skill) for skill in skills], [
            {"name": name, "description": "First\nSecond", "path": f"skills/{name}/SKILL.md"}
            for name in ("alpha", "zeta")
        ])
        self.assertNotIn("BODY_SENTINEL", repr(skills))
        prompt = assemble_prompt(name="assistant", skills=skills, workspace_enabled=True)
        self.assertNotIn("BODY_SENTINEL", prompt)
        self.assertIn('"path": "skills/alpha/SKILL.md"', prompt)
        self.assertIn("Continue reading while has_more is true", prompt)

    def test_runner_catalogs_do_not_mutate_a_shared_agent(self):
        self.tools["write_file"]("skills/report/SKILL.md", "---\nname: report\ndescription: First\n---\n")
        self.tools["write_file"]("other/skills/report/SKILL.md", "---\nname: report\ndescription: Second\n---\n")
        agent = Agent(name="assistant", skills_dir="skills")
        config = RunnerConfig(llm={"model": "test/model"})
        first = Runner(agent, config, workspace=self.root)
        second = Runner(agent, config, workspace=self.root / "other")
        self.assertEqual(first.skills[0].description, "First")
        self.assertEqual(second.skills[0].description, "Second")
        self.assertEqual(agent.tool_schemas, [])
        self.assertFalse(hasattr(agent, "skills"))

    def test_outside_directory_fails_before_listing_or_opening(self):
        with patch.object(self.workspace, "list_directory") as listing, patch.object(self.workspace, "open_text") as opening:
            with self.assertRaises(WorkspaceError):
                discover_skills(self.workspace, self.root.parent)
            listing.assert_not_called()
            opening.assert_not_called()

    def test_only_direct_skill_directories_are_discovered(self):
        self.tools["write_file"]("skills/plain.txt", "not a skill")
        self.tools["write_file"]("skills/category/nested/SKILL.md", "---\nname: nested\ndescription: nested\n---\n")
        self.assertEqual(discover_skills(self.workspace, "skills"), ())

    def test_invalid_and_unsafe_metadata_reports_the_file(self):
        invalid = (
            "name: other\ndescription: description", "name: report", "name: report\ndescription: 1",
            "name: report\ndescription: ''", "name: report\nname: report\ndescription: text",
            "name: report\ndescription: text\nmetadata: {key: one, key: two}",
            "name: report\ndescription: !!python/object:bad {}", "[invalid", "[]",
            "name: report\ndescription: " + "x" * 1025,
        )
        for header in invalid:
            path = self.root / "skills/report/SKILL.md"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"---\n{header}\n---\nBody", encoding="utf-8")
            with self.subTest(header=header[:70]), self.assertRaisesRegex(ValueError, "skills/report/SKILL.md"):
                discover_skills(self.workspace, "skills")
        for text in ("no header", "---\nname: report", "---\n" + "x" * (MAX_TEXT_BYTES + 1)):
            path.write_text(text, encoding="utf-8")
            with self.subTest(text=text[:30]), self.assertRaises(ValueError):
                discover_skills(self.workspace, "skills")

    def test_instruction_and_reference_reads_use_ordinary_tools_and_current_files(self):
        text = "---\nname: report\ndescription: Reports\n---\nRead references/forms.md\n"
        self.tools["write_file"]("skills/report/SKILL.md", text)
        self.tools["write_file"]("skills/report/references/forms.md", "FORMS\n")
        self.tools["write_file"]("private.txt", "UNREQUESTED_SENTINEL")
        skill, = discover_skills(self.workspace, "skills")
        first = self.tools["read_file"](skill.path, limit=2)
        second = self.tools["read_file"](skill.path, offset=first["next_offset"])
        self.assertEqual(first["content"] + second["content"], text)
        self.assertNotIn("UNREQUESTED_SENTINEL", repr(first) + repr(second))
        reference = (Path(skill.path).parent / "references/forms.md").as_posix()
        self.assertEqual(self.tools["read_file"](reference)["content"], "FORMS\n")
        self.tools["write_file"]("skills/other/SKILL.md", "a new draft")
        self.assertEqual(self.tools["read_file"]("skills/other/SKILL.md")["content"], "a new draft")
        self.tools["edit_file"](skill.path, "Reports", "Updated reports", expected_version=second["version"])
        self.assertIn("Updated reports", self.tools["read_file"](skill.path)["content"])
        self.assertEqual(skill.description, "Reports")
