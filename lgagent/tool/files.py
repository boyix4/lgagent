"""Bind validated file tools to a single workspace."""

from pydantic import validate_call

from ..utils.workspace import Workspace


def file_tools(workspace: Workspace) -> dict:
    return {
        name: validate_call(config={"strict": True})(getattr(workspace, name))
        for name in ("list_directory", "read_file", "write_file", "edit_file")
    }
