from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from pydantic import ValidationError

from lgagent import DatabaseConfig


class DatabaseConfigTests(TestCase):
    def test_file_loads_runtime_and_test_urls_without_exposing_passwords(self):
        url = "postgresql+asyncpg://user:runtime-secret@localhost/app"
        test_url = "postgresql+asyncpg://user:test-secret@localhost/tests"
        with TemporaryDirectory() as directory:
            path = Path(directory) / "database.local.toml"
            path.write_text(f'url = "{url}"\ntest_url = "{test_url}"\n', encoding="utf-8")
            config = DatabaseConfig.from_file(path)
        self.assertEqual(config.url.get_secret_value(), url)
        self.assertEqual(config.test_url.get_secret_value(), test_url)
        for output in (str(config), repr(config), config.model_dump_json()):
            self.assertNotIn("runtime-secret", output)
            self.assertNotIn("test-secret", output)

    def test_example_does_not_enable_database_tests_by_default(self):
        path = Path(__file__).resolve().parents[1] / "database.example.toml"
        config = DatabaseConfig.from_file(path)
        self.assertEqual(config.url.get_secret_value(), "postgresql+asyncpg://postgres@127.0.0.1:5432/postgres")
        self.assertIsNone(config.test_url)

    def test_invalid_urls_are_rejected_without_exposing_passwords(self):
        for field in ("url", "test_url"):
            with self.subTest(field=field):
                values = {"url": "postgresql+asyncpg://localhost/app", field: "postgresql://user:secret@localhost/app"}
                with self.assertRaises(ValidationError) as failure:
                    DatabaseConfig(**values)
                self.assertNotIn("secret", str(failure.exception))

    def test_unknown_settings_are_rejected(self):
        with self.assertRaises(ValidationError):
            DatabaseConfig(url="postgresql+asyncpg://localhost/app", test_urll="postgresql+asyncpg://localhost/tests")
