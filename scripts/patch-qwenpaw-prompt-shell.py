"""Connect the pinned QwenPaw host shell to the AgentTeams turn principal."""

from importlib.metadata import distribution

MARKER = "from qwenpaw_worker.prompt_origin import protected_command"
ANCHOR = """            (
                returncode,
                stdout_str,
                stderr_str,
            ) = await _execute_posix_host(
                cmd,
                str(working_dir),
                timeout,
                env,
                shell_executable,
            )"""
REPLACEMENT = """            from qwenpaw_worker.prompt_origin import protected_command

            async with protected_command(cmd, shell_executable) as native_command:
                returncode, stdout_str, stderr_str = await _execute_posix_host(
                    native_command,
                    str(working_dir),
                    timeout,
                    env,
                    shell_executable if native_command == cmd else "/bin/sh",
                )"""


def main():
    package = distribution("qwenpaw")
    if package.version != "2.2.2.post1":
        raise RuntimeError("Review protected shell compatibility for QwenPaw " + package.version)
    path = package.locate_file("qwenpaw/agents/tools/shell.py")
    source = path.read_text(encoding="utf-8")
    if MARKER in source:
        return
    if source.count(ANCHOR) != 1:
        raise RuntimeError("Unexpected QwenPaw host shell implementation")
    path.write_text(source.replace(ANCHOR, REPLACEMENT), encoding="utf-8")


if __name__ == "__main__":
    main()
