from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from pydantic import ValidationError

from lgagent import Agent, BashConfig, DatabaseConfig, FileConfig, Runner, RunnerConfig, SandboxConfig


class WorkspaceConfigTests(TestCase):
    def test_file_limits_are_optional_and_validated(self):
        config = RunnerConfig(llm={"model": "test/model"})
        self.assertEqual(config.files, FileConfig(max_file_bytes=1048576))
        for value in (0, -1, True, "1024"):
            with self.subTest(value=value), self.assertRaises(ValidationError):
                FileConfig(max_file_bytes=value)
        with TemporaryDirectory() as directory:
            runner = Runner(Agent(name="assistant"), config.model_copy(update={"files": FileConfig(max_file_bytes=8)}),
                            workspace=directory)
            self.assertEqual(runner.workspace.max_file_bytes, 8)

    def test_bash_settings_are_optional_and_validated(self):
        config = RunnerConfig(llm={"model": "test/model"})
        self.assertEqual(config.bash, BashConfig(timeout_seconds=60, max_output_bytes=65536))
        self.assertFalse(config.sandbox.allow_host_execution)
        for options in ({"timeout_seconds": 0}, {"timeout_seconds": float("inf")},
                        {"max_output_bytes": 0}, {"max_output_bytes": True}, {"unexpected": 1}):
            with self.subTest(options=options), self.assertRaises(ValidationError):
                BashConfig(**options)

    def test_sandbox_configuration_rejects_unsafe_values_and_hides_key(self):
        with self.assertRaises(ValidationError):
            SandboxConfig(allow_host_execution="true")
        with self.assertRaises(ValidationError):
            SandboxConfig(bash_path="relative/bash")
        with self.assertRaises(ValidationError) as failure:
            SandboxConfig(remote={"url": "https://user:secret@example.com"})
        self.assertNotIn("secret", str(failure.exception))
        config = SandboxConfig(remote={"url": "https://example.com", "api_key": "private-key"})
        self.assertNotIn("private-key", config.model_dump_json())

    def test_skill_configuration_does_not_read_files_and_requires_workspace(self):
        config = RunnerConfig(llm={"model": "test/model"})
        agent = Agent(name="assistant", skills_dir="not-created-yet")
        self.assertEqual(agent.skills_dir, Path("not-created-yet"))
        with self.assertRaisesRegex(ValueError, "requires workspace"):
            Runner(agent, config)
        for path in ("", " \t", 1):
            with self.subTest(path=path), self.assertRaises(ValueError):
                Agent(name="assistant", skills_dir=path)


class DatabaseConfigTests(TestCase):
    def test_file_loads_database_without_requiring_model_config_or_exposing_passwords(self):
        url = "postgresql+asyncpg://user:runtime-secret@localhost/app"
        with TemporaryDirectory() as directory:
            path = Path(directory) / "config.local.toml"
            path.write_text(f'[database]\nurl = "{url}"\n', encoding="utf-8")
            config = DatabaseConfig.from_file(path)
        self.assertEqual(config.url.get_secret_value(), url)
        for output in (str(config), repr(config), config.model_dump_json()):
            self.assertNotIn("runtime-secret", output)

    def test_example_loads_model_and_database_from_one_file(self):
        path = Path(__file__).resolve().parents[1] / "config.example.toml"
        runner_config = RunnerConfig.from_file(path)
        config = DatabaseConfig.from_file(path)
        self.assertEqual(runner_config.database, config)
        self.assertEqual(config.url.get_secret_value(), "postgresql+asyncpg://postgres@127.0.0.1:5432/postgres")

    def test_model_config_can_omit_database_and_database_loading_reports_missing_url(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "config.local.toml"
            path.write_text('[llm]\nmodel = "test/model"\n', encoding="utf-8")
            self.assertIsNone(RunnerConfig.from_file(path).database)
            with self.assertRaises(ValidationError):
                DatabaseConfig.from_file(path)

    def test_invalid_urls_are_rejected_without_exposing_passwords(self):
        for url in ("postgresql://user:secret@localhost/app", "sqlite://", ""):
            with self.subTest(url=url):
                with self.assertRaises(ValidationError) as failure:
                    DatabaseConfig(url=url)
                self.assertNotIn("secret", str(failure.exception))

    def test_unknown_settings_are_rejected(self):
        with self.assertRaises(ValidationError):
            DatabaseConfig(url="postgresql+asyncpg://localhost/app", unexpected="unused")
