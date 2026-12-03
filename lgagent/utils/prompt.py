"""Built-in prompt blocks and their assembly order."""


TOOL_INSTRUCTION = "Use the registered functions when needed through the API's tool calls."
RECOVERY_INSTRUCTION = (
    "A tool result marked execution_outcome_unknown means the tool may already have executed, "
    "but its result was not saved. Preserve known results. Explain which outcomes are unknown "
    "and ask the user whether to execute those tools again; do not repeat them on your own. "
    "Use the user's ordinary messages to decide whether to make a new tool call or continue "
    "with another topic."
)
JSON_INSTRUCTION = "Respond to the user with a JSON object."


def assemble_prompt(
    instruction: str = "",
    *,
    name: str,
    description: str = "",
    json_mode: bool = False,
) -> str:
    """Join enabled built-in blocks, then append the agent's custom instruction."""
    identity = [f"Your name is {name}."]
    if description.strip():
        identity.append(f"Your role is: {description.strip()}")

    blocks = (
        ("identity", "\n".join(identity)),
        ("tool_usage", TOOL_INSTRUCTION),
        ("recovery", RECOVERY_INSTRUCTION),
        ("json_output", JSON_INSTRUCTION if json_mode else ""),
    )
    keys = [key for key, _ in blocks]
    if len(keys) != len(set(keys)):
        raise ValueError("Built-in prompt block keys must be unique")

    parts = [content.strip() for _, content in blocks if content.strip()]
    if instruction.strip():
        parts.append(instruction.strip())
    return "\n\n".join(parts)
