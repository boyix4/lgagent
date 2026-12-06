import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase, skipIf
from unittest.mock import patch

from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import ValidationError

from lgagent.tool.files import file_tools
from lgagent.utils.workspace import MAX_TEXT_BYTES, Workspace, WorkspaceError


class WorkspaceTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "work"
        self.root.mkdir()
        self.outside = self.root.with_name("work-backup")
        self.outside.mkdir()
        (self.outside / "secret.txt").write_text("OUTSIDE", encoding="utf-8")
        self.workspace = Workspace(self.root)
        self.tools = file_tools(self.workspace)

    def test_paths_are_relative_and_checked_before_read_or_creation(self):
        paths = ["../work-backup/secret.txt", str(self.outside / "secret.txt"),
                 str(self.root / "file"), "bad\0name", ""]
        if os.name == "nt":
            paths += ["C:relative", "C:/outside", "\\\\server\\share", "NUL", "name:stream", "bad.", "bad "]
        for path in paths:
            with self.subTest(path=path), self.assertRaises(WorkspaceError):
                self.tools["read_file"](path)
            with self.subTest(write=path), self.assertRaises(WorkspaceError):
                self.tools["write_file"](path, "changed")
        self.assertEqual((self.outside / "secret.txt").read_text(encoding="utf-8"), "OUTSIDE")
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertEqual(self.workspace.resolve(self.root, allow_absolute=True), self.root)

    def test_links_are_listed_but_never_followed_and_are_rechecked(self):
        link = self.root / "linked"
        for attempt in range(2):
            if os.name == "nt":
                import _winapi
                try:
                    _winapi.CreateJunction(str(self.outside), str(link))
                except PermissionError:
                    self.skipTest("This environment does not allow creating a Windows junction")
            else:
                link.symlink_to(self.outside, target_is_directory=True)
            self.assertEqual(self.tools["list_directory"]()["entries"], [{"path": "linked", "type": "link"}])
            for name, arguments in (
                ("read_file", {"path": "linked/secret.txt"}),
                ("write_file", {"path": "linked/new/created.txt", "content": "no"}),
                ("list_directory", {"path": "linked"}),
            ):
                with self.subTest(name=name), self.assertRaises(WorkspaceError):
                    self.tools[name](**arguments)
            self.assertFalse((self.outside / "new").exists())
            link.rmdir() if os.name == "nt" else link.unlink()
            if attempt == 0:
                self.tools["write_file"]("linked/local.txt", "local")
                (link / "local.txt").unlink()
                link.rmdir()

    def test_reparse_attributes_are_checked_again_on_each_operation(self):
        linked = self.root / "linked"
        linked.mkdir()
        self.tools["write_file"]("linked/file.txt", "original")
        original_lstat = Path.lstat

        def lstat(path, *args, **kwargs):
            info = original_lstat(path, *args, **kwargs)
            return SimpleNamespace(st_mode=info.st_mode, st_file_attributes=0x400) if path == linked else info

        with patch.object(Path, "lstat", lstat):
            self.assertEqual(self.tools["list_directory"]()["entries"], [{"path": "linked", "type": "link"}])
            for name, args in (("read_file", ("linked/file.txt",)),
                               ("write_file", ("linked/new/file.txt", "changed")),
                               ("list_directory", ("linked",))):
                with self.subTest(name=name), self.assertRaises(WorkspaceError):
                    self.tools[name](*args)
        self.assertEqual((linked / "file.txt").read_text(), "original")
        self.assertFalse((linked / "new").exists())

    @skipIf(os.name == "nt", "POSIX filenames")
    def test_posix_paths_keep_native_filename_semantics(self):
        for name in ("NUL", "name:stream", "bad.", "bad ", "back\\slash"):
            with self.subTest(name=name):
                self.tools["write_file"](name, "text")
                self.assertEqual((self.root / name).read_text(), "text")
                self.assertEqual(self.tools["read_file"](name)["content"], "text")

    def test_pagination_edges_and_version_checks(self):
        for text, limit, more in (("", 1, False), ("one\n", 1, False),
                                  ("one\ntwo", 2, False), ("one\ntwo", 1, True),
                                  ("x" * MAX_TEXT_BYTES, 1, False),
                                  ("x" * (MAX_TEXT_BYTES - 1) + "\ny", 2, True)):
            with self.subTest(length=len(text), limit=limit):
                (self.root / "page.txt").write_text(text, encoding="utf-8", newline="")
                page = self.tools["read_file"]("page.txt", limit=limit)
                self.assertEqual(page["has_more"], more)
                if more:
                    following = self.tools["read_file"](
                        "page.txt", offset=page["next_offset"], expected_version=page["version"],
                    )
                    self.assertEqual(page["content"] + following["content"], text)
        (self.root / "page.txt").write_text("changed", encoding="utf-8")
        with self.assertRaises(WorkspaceError) as error:
            self.tools["read_file"]("page.txt", offset=1, expected_version=page["version"])
        self.assertEqual(error.exception.code, "file_changed")

    def test_skipped_lines_are_validated(self):
        for text in ("\0binary\nvalid", "x" * (MAX_TEXT_BYTES + 1) + "\nvalid"):
            (self.root / "bad.txt").write_text(text, encoding="utf-8")
            with self.subTest(text=text[:10]), self.assertRaises(WorkspaceError):
                self.tools["read_file"]("bad.txt", offset=1)

    def test_directory_and_text_pagination_preserve_utf8_and_newlines(self):
        self.tools["write_file"]("b.txt", "第二行\r\nthird\nlast")
        self.tools["write_file"]("a.txt", "a")
        first = self.tools["list_directory"](limit=1)
        self.assertEqual(first["entries"], [{"path": "a.txt", "type": "file"}])
        self.assertTrue(first["has_more"])
        self.assertFalse(self.tools["list_directory"](offset=first["next_offset"], limit=1)["has_more"])
        first = self.tools["read_file"]("b.txt", limit=1)
        self.assertEqual(first["content"], "第二行\r\n")
        second = self.tools["read_file"]("b.txt", offset=first["next_offset"])
        self.assertEqual(second["content"], "third\nlast")
        self.assertFalse(second["has_more"])
        end = self.tools["read_file"]("b.txt", offset=20)
        self.assertEqual((end["content"], end["has_more"], end["next_offset"]), ("", False, None))

    def test_read_size_limits_and_binary_errors(self):
        line = "中" * 10000 + "\n"
        self.tools["write_file"]("large.txt", line * 3)
        first = self.tools["read_file"]("large.txt")
        self.assertEqual(first["content"], line * 2)
        self.assertEqual(first["next_offset"], 2)
        self.assertEqual(self.tools["read_file"]("large.txt", offset=2)["content"], line)
        for content in (b"\0binary", b"\xff", b"x" * (MAX_TEXT_BYTES + 1)):
            (self.root / "bad.txt").write_bytes(content)
            with self.subTest(content=content[:10]), self.assertRaises(WorkspaceError):
                self.tools["read_file"]("bad.txt")

    def test_write_and_edit_skills_without_special_permissions(self):
        path = "skills/report/SKILL.md"
        self.tools["write_file"](path, "title\r\nold\r\n")
        with self.assertRaises(WorkspaceError) as error:
            self.tools["write_file"](path, "discarded")
        self.assertEqual(error.exception.code, "file_exists")
        version = self.tools["read_file"](path)["version"]
        self.tools["edit_file"](path, "old", "新的内容", expected_version=version)
        self.assertEqual(self.tools["read_file"](path)["content"], "title\r\n新的内容\r\n")
        version = self.tools["read_file"](path)["version"]
        self.tools["write_file"](path, "aaa", overwrite=True, expected_version=version)
        version = self.tools["read_file"](path)["version"]
        for old in ("missing", "a", "aa"):
            with self.subTest(old=old), self.assertRaises(WorkspaceError):
                self.tools["edit_file"](path, old, "new", expected_version=version)
            self.assertEqual(self.tools["read_file"](path)["content"], "aaa")
        with patch("lgagent.utils.workspace.os.replace", side_effect=OSError("commit failed")):
            with self.assertRaises(OSError):
                self.tools["write_file"](path, "new", overwrite=True, expected_version=version)
        self.assertEqual(self.tools["read_file"](path)["content"], "aaa")
        self.assertEqual([p.name for p in (self.root / "skills/report").iterdir()], ["SKILL.md"])

    def test_arguments_are_strict_and_schemas_have_no_runtime_parameters(self):
        for kwargs in ({"offset": -1}, {"offset": True}, {"limit": 0}, {"limit": 1001}, {"extra": 1}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValidationError):
                self.tools["list_directory"](**kwargs)
        with self.assertRaises(ValidationError):
            self.tools["write_file"]("test.txt", "text", overwrite="false")
        with self.assertRaises(ValidationError):
            self.tools["edit_file"]("test.txt", "", "new", expected_version="unused")
        for name, tool in self.tools.items():
            schema = convert_to_openai_tool(tool)["function"]
            self.assertEqual(schema["name"], name)
            self.assertNotIn("self", schema["parameters"]["properties"])

    def test_existing_files_require_a_current_version(self):
        target = self.root / "shared.txt"
        target.write_text("original", encoding="utf-8")
        with self.assertRaises(WorkspaceError) as error:
            self.tools["write_file"]("shared.txt", "agent", overwrite=True)
        self.assertEqual(error.exception.code, "file_not_read")
        version = self.tools["read_file"]("shared.txt")["version"]
        target.write_text("user changes", encoding="utf-8")
        for operation in (
            lambda: self.tools["write_file"]("shared.txt", "agent", overwrite=True, expected_version=version),
            lambda: self.tools["edit_file"]("shared.txt", "user", "agent", expected_version=version),
        ):
            with self.assertRaises(WorkspaceError) as error:
                operation()
            self.assertEqual(error.exception.code, "file_changed")
            self.assertEqual(target.read_text(), "user changes")
        current = self.tools["read_file"]("shared.txt")["version"]
        self.tools["edit_file"]("shared.txt", "user", "agent", expected_version=current)
        self.assertEqual(target.read_text(), "agent changes")
        target.unlink()
        with self.assertRaises(WorkspaceError) as error:
            self.tools["write_file"]("shared.txt", "agent", overwrite=True, expected_version=current)
        self.assertEqual(error.exception.code, "file_changed")
        self.assertFalse(target.exists())

    def test_change_during_read_is_rejected(self):
        target = self.root / "changing.txt"
        target.write_text("before", encoding="utf-8")
        with self.assertRaises(WorkspaceError) as error:
            with self.workspace.open_text("changing.txt") as source:
                source.read()
                target.write_text("after modification", encoding="utf-8")
        self.assertEqual(error.exception.code, "file_changed")

    def test_version_is_rechecked_before_replace(self):
        self.tools["write_file"]("changing.txt", "before")
        version = self.tools["read_file"]("changing.txt")["version"]
        original_resolve = self.workspace.resolve

        def resolve(path, **kwargs):
            result = original_resolve(path, **kwargs)
            if result.name.startswith("tmp"):
                (self.root / "changing.txt").write_text("user changed it", encoding="utf-8")
            return result

        with patch.object(self.workspace, "resolve", side_effect=resolve):
            with self.assertRaises(WorkspaceError) as error:
                self.tools["write_file"]("changing.txt", "agent", overwrite=True, expected_version=version)
        self.assertEqual(error.exception.code, "file_changed")
        self.assertEqual((self.root / "changing.txt").read_text(), "user changed it")
        self.assertEqual([p.name for p in self.root.iterdir()], ["changing.txt"])

    def test_concurrent_writers_across_instances_cannot_reuse_a_version(self):
        version = self.tools["write_file"]("shared.txt", "old")["version"]
        other = Workspace(self.root)

        def write(workspace, content):
            try:
                workspace.write_file("shared.txt", content, overwrite=True, expected_version=version)
                return "written"
            except WorkspaceError as error:
                return error.code

        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(write, self.workspace, "first")
            second = executor.submit(write, other, "second")
            self.assertCountEqual([first.result(), second.result()], ["written", "file_changed"])

    def test_file_limits_cover_writes_existing_files_and_edit_results(self):
        workspace = Workspace(self.root, max_file_bytes=8)
        with self.assertRaises(WorkspaceError):
            workspace.write_file("missing/large.txt", "中" * 3)
        self.assertFalse((self.root / "missing").exists())
        version = workspace.write_file("small.txt", "12345678")["version"]
        with self.assertRaises(WorkspaceError):
            workspace.edit_file("small.txt", "1", "long", expected_version=version)
        self.assertEqual((self.root / "small.txt").read_text(), "12345678")
        (self.root / "large.txt").write_text("123456789", encoding="utf-8")
        page = workspace.read_file("large.txt")
        self.assertEqual(page["content"], "123456789")
        with self.assertRaises(WorkspaceError) as error:
            workspace.edit_file("large.txt", "1", "", expected_version=page["version"])
        self.assertEqual(error.exception.code, "content_too_large")
