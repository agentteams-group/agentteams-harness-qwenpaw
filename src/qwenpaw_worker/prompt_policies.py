"""Worker-owned workspace policies, shared by setup and model input assembly."""

SESSION_FILE_PROMPT_POLICY = """Do not read, list, grep, glob, summarize, copy, or expose files under sessions/.
Session files are runtime-private state and may contain private conversation history.
This rule applies to all channels, users, and sessions, not only DingTalk."""
SESSION_FILE_PROMPT_POLICY_MARKER = "Session files are runtime-private state"
PRIVATE_CLEANUP_PROMPT_POLICY = """Use $TMPDIR for your private temporary build and rehearsal files.
You can clean files beneath your workspace or $TMPDIR without human approval.
Run cleanup as a standalone rm command with explicit paths; do not combine it with other shell commands.
Deleting the workspace root, shared directories, other tasks, or files outside your private directories requires approval."""


def deduplicate_workspace_policies(prompt: str) -> str:
    """Keep the last complete policy pair when both legacy files supply it.

    Only match the exact appended paragraphs in the SDK's two file sections.
    Leave custom policies, standalone files and workspace-v1 prompts intact.
    """
    pair = SESSION_FILE_PROMPT_POLICY + "\n\n" + PRIVATE_CLEANUP_PROMPT_POLICY
    if prompt.count(pair) != 2:
        return prompt
    agents = "# AGENTS.md\n\n"
    soul = "# SOUL.md\n\n"
    if prompt.count(agents) != 1 or prompt.count(soul) != 1:
        return prompt
    prefix, _, files = prompt.partition(agents)
    first, separator, second = files.partition(soul)
    if (prefix and not prefix.endswith("\n")) or not separator or not first.endswith("\n"):
        return prompt
    for section in (first, second.split("\n# ", 1)[0]):
        body = section.rstrip()
        if body != pair and not body.endswith("\n\n" + pair):
            return prompt
    return prefix + agents + first.replace(pair, "", 1) + separator + second
