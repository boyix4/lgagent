from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from pydantic import ValidationError

from lgagent import DatabaseConfig, RunnerConfig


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
