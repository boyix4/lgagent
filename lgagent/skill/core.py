"""Discover skill metadata once; detailed instructions use the ordinary file tools."""

from dataclasses import dataclass
from pathlib import Path
import re

import yaml

from ..utils.workspace import MAX_TEXT_BYTES, Workspace


@dataclass(frozen=True, slots=True)
class Skill:
    name: str
    description: str
    path: str


class _SkillLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        self.flatten_mapping(node)
        result = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            if key in result:
                raise ValueError(f"Duplicate YAML key: {key!r}")
            result[key] = self.construct_object(value_node, deep=deep)
        return result


def discover_skills(workspace: Workspace, directory: str | Path) -> tuple[Skill, ...]:
    """Validate the configured directory before enumerating it, then read only YAML headers."""
    root = workspace.resolve(directory, allow_absolute=True)
    relative = root.relative_to(workspace.root).as_posix()
    skills = {}
    offset = 0
    while True:
        page = workspace.list_directory(relative, offset=offset, limit=1000)
        for entry in page["entries"]:
            if entry["type"] == "link":
                workspace.resolve(entry["path"])
            if entry["type"] != "directory":
                continue
            path = f"{entry['path']}/SKILL.md"
            target = workspace.resolve(path)
            if not target.exists():
                continue
            try:
                with workspace.open_text(path) as source:
                    if source.readline(MAX_TEXT_BYTES + 1).strip() != "---":
                        raise ValueError("SKILL.md must start with YAML frontmatter")
                    lines = []
                    size = 0
                    while True:
                        line = source.readline(MAX_TEXT_BYTES + 1)
                        size += len(line.encode("utf-8"))
                        if not line or size > MAX_TEXT_BYTES:
                            raise ValueError("Missing or oversized YAML frontmatter")
                        if line.strip() == "---":
                            break
                        lines.append(line)
                metadata = yaml.load("".join(lines), Loader=_SkillLoader)
                if not isinstance(metadata, dict):
                    raise ValueError("YAML frontmatter must be a mapping")
                name = metadata.get("name")
                description = metadata.get("description")
                if (
                    not isinstance(name, str) or not 1 <= len(name) <= 64
                    or re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name) is None
                    or name != target.parent.name
                ):
                    raise ValueError("Skill name must match its directory and use lowercase letters, digits and hyphens")
                if not isinstance(description, str) or not description.strip() or len(description) > 1024:
                    raise ValueError("Skill description must contain 1-1024 characters")
                if name in skills:
                    raise ValueError(f"Duplicate skill name: {name}")
                skills[name] = Skill(name, description.strip(), path)
            except (ValueError, TypeError, yaml.YAMLError) as error:
                raise ValueError(f"Invalid skill {path}: {error}") from error
        if not page["has_more"]:
            break
        offset = page["next_offset"]
    return tuple(skills[name] for name in sorted(skills))
