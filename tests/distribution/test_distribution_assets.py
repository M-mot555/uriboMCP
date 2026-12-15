from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_claude_desktop_example_is_valid_and_has_no_credentials() -> None:
    example = json.loads(
        (ROOT / "packaging" / "claude-desktop" / "claude_desktop_config.example.json").read_text(
            encoding="utf-8"
        )
    )

    server = example["mcpServers"]["uribo-mcp"]
    assert server["command"] == "uv"
    assert server["args"] == ["--directory", server["args"][1], "run", "uribo-mcp", "serve"]
    assert set(server["env"]) == {"URIBO_MCP_CONFIG"}
    assert "password" not in json.dumps(example).lower()
    assert "token" not in json.dumps(example).lower()


def test_codex_example_uses_argument_array_and_config_environment() -> None:
    text = (ROOT / "packaging" / "codex" / "config.toml.example").read_text(encoding="utf-8")

    assert "[mcp_servers.uribo-mcp]" in text
    assert "args = [" in text
    assert "[mcp_servers.uribo-mcp.env]" in text
    assert "URIBO_MCP_CONFIG" in text
    assert "password" not in text.lower()
    assert "token" not in text.lower()


def test_mcpb_manifest_is_valid_and_does_not_embed_credentials() -> None:
    manifest = json.loads((ROOT / "packaging" / "mcpb" / "manifest.json").read_text(encoding="utf-8"))

    assert manifest["manifest_version"] == "0.4"
    assert manifest["server"]["type"] == "uv"
    assert manifest["server"]["entry_point"] == "src/uribo_mcp/__main__.py"
    assert manifest["server"]["mcp_config"]["args"] == [
        "--directory",
        "${__dirname}",
        "run",
        "uribo-mcp",
        "serve",
    ]
    assert manifest["server"]["mcp_config"]["env"] == {
        "URIBO_MCP_CONFIG": "${user_config.config_path}"
    }
    rendered = json.dumps(manifest).lower()
    assert "password" not in rendered
    assert "cookie" not in rendered
    assert "secret" not in rendered


def test_scripts_are_present_and_do_not_modify_user_client_configurations() -> None:
    generator = (ROOT / "scripts" / "New-ClientConfigs.ps1").read_text(encoding="utf-8")
    doctor = (ROOT / "scripts" / "Test-UriboMcpSetup.ps1").read_text(encoding="utf-8")
    bundle = (ROOT / "scripts" / "Build-Mcpb.ps1").read_text(encoding="utf-8")

    assert "ConvertTo-Json" in generator
    assert "GetFullPath" in generator
    assert "URIBO_MCP_CONFIG" in generator
    assert "claude_desktop_config.json" in generator
    assert "codex.toml.fragment" in generator
    assert "exit 1" in doctor
    assert "mcpb" in bundle
    for text in (generator, doctor, bundle):
        assert "%APPDATA%\\Claude" not in text
        assert "claude mcp add" not in text or "register-claude-code-user.ps1" in generator


def _ps_literal(token: str) -> str:
    """Decode one PowerShell string literal that has no variable expansion."""
    quote, body = token[0], token[1:-1]
    if quote == "'":
        return body.replace("''", "'")
    assert "$" not in body, f"expandable literal not supported: {token}"
    decoded: list[str] = []
    index = 0
    while index < len(body):
        char = body[index]
        if char == "`":  # PowerShell's escape character; backslash is NOT one
            decoded.append(body[index + 1])
            index += 2
        elif char == '"' and body[index + 1 : index + 2] == '"':
            decoded.append('"')
            index += 2
        else:
            decoded.append(char)
            index += 1
    return "".join(decoded)


_PS_LITERAL = r"""'(?:[^']|'')*'|"(?:[^"`]|`.|"")*\""""


def _render_codex_fragment(script: str, project: str, config: str, uv: str) -> str:
    """Re-run the codex.toml.fragment generation of New-ClientConfigs.ps1 in Python.

    Reads the real script text: each ``$tomlX = $source.Replace(a, b)...`` line
    is applied as plain (non-regex) .NET string replacement and the expandable
    here-string is filled in, so a wrong escape in the script shows up here
    even on a machine without PowerShell.
    """
    sources = {"projectRootFull": project, "configPathFull": config, "UvCommand": uv}
    variables: dict[str, str] = {}
    pattern = re.compile(r"^\$(toml\w+) = \$(\w+)((?:\.Replace\(.*?\))+)\s*$", re.MULTILINE)
    for match in pattern.finditer(script):
        value = sources[match.group(2)]
        for old, new in re.findall(
            rf"\.Replace\(\s*({_PS_LITERAL})\s*,\s*({_PS_LITERAL})\s*\)", match.group(3)
        ):
            value = value.replace(_ps_literal(old), _ps_literal(new))
        variables[match.group(1)] = value
    assert set(variables) == {"tomlProjectRoot", "tomlConfigPath", "tomlUvCommand"}

    here = re.search(r'\$codexFragment = @"\r?\n(.*?)\r?\n"@', script, re.DOTALL)
    assert here, "codex here-string not found"
    return re.sub(r"\$(toml\w+)", lambda m: variables[m.group(1)], here.group(1)) + "\n"


WINDOWS_PATHS = [
    ("C:\\Users\\example\\uriboMCP", "C:\\Users\\example\\uriboMCP\\config.local.toml", "uv"),
    (
        "C:\\Users\\神戸 太郎\\神戸大学 プロジェクト",
        "C:\\Users\\神戸 太郎\\神戸大学 プロジェクト\\config.local.toml",
        "C:\\Program Files\\uv\\uv.exe",
    ),
    # \U, \n, \t, \x look like TOML escapes; a UNC prefix is a double backslash.
    ("\\\\server\\share\\new\\table\\Users", "D:\\x00\\u1234\\config.local.toml", "C:\\bin\\uv.exe"),
    ('C:\\odd "quoted" dir', "C:\\odd \"quoted\" dir\\c.toml", 'uv"x'),
]


@pytest.mark.parametrize(("project", "config", "uv"), WINDOWS_PATHS)
def test_codex_fragment_is_valid_toml_for_windows_paths(project: str, config: str, uv: str) -> None:
    """Regression for #21. Not executed by PowerShell here: the generation logic is replayed."""
    script = (ROOT / "scripts" / "New-ClientConfigs.ps1").read_text(encoding="utf-8")
    fragment = _render_codex_fragment(script, project, config, uv)

    server = tomllib.loads(fragment)["mcp_servers"]["uribo-mcp"]
    assert server["command"] == uv
    assert server["args"] == ["--directory", project, "run", "uribo-mcp", "serve"]
    assert server["cwd"] == project
    assert server["env"]["URIBO_MCP_CONFIG"] == config


def test_codex_fragment_replay_detects_the_unescaped_backslash_bug() -> None:
    """The replay must fail on the pre-fix script, otherwise it proves nothing."""
    broken = (
        '$tomlProjectRoot = $projectRootFull.Replace("\\\\", "\\\\\\\\").Replace(\'"\', \'\\\\"\')\n'
        '$tomlConfigPath = $configPathFull.Replace("\\\\", "\\\\\\\\").Replace(\'"\', \'\\\\"\')\n'
        '$tomlUvCommand = $UvCommand.Replace("\\\\", "\\\\\\\\").Replace(\'"\', \'\\\\"\')\n'
        '$codexFragment = @"\n[mcp_servers.uribo-mcp]\ncommand = "$tomlUvCommand"\n'
        'args = ["--directory", "$tomlProjectRoot"]\ncwd = "$tomlProjectRoot"\n'
        '[mcp_servers.uribo-mcp.env]\nURIBO_MCP_CONFIG = "$tomlConfigPath"\n"@\n'
    )
    fragment = _render_codex_fragment(
        broken, "C:\\Users\\example\\uriboMCP", "C:\\Users\\example\\c.toml", "uv"
    )
    with pytest.raises(tomllib.TOMLDecodeError):
        tomllib.loads(fragment)


def _replay_quote_task_argument(script: str, value: str) -> str:
    """Replay ``Quote-TaskArgument`` from Install-ScheduledSync.ps1 in Python.

    Every ``.Replace`` / ``[regex]::Replace`` in the function body is applied
    to the value in the order it appears, then the result is wrapped in double
    quotes the way the function's ``return`` line does.  Any other operation
    fails the test, so the replay cannot silently drift from the script.  Not
    executed by PowerShell here.
    """
    body = re.search(r"function Quote-TaskArgument \{(.*?)\n\}", script, re.DOTALL)
    assert body, "Quote-TaskArgument not found in Install-ScheduledSync.ps1"
    text = body.group(1)
    assert re.search(r"return '\"' \+ .+ \+ '\"'", text), text
    operations = re.findall(
        r"\$Value\.Replace\(\s*'(?:[^']|'')*'\s*,\s*'(?:[^']|'')*'\s*\)"
        r"|\[regex\]::Replace\(\s*\$\w+\s*,\s*'(?:[^']|'')*'\s*,\s*'(?:[^']|'')*'\s*\)",
        text,
    )
    assert operations, "Quote-TaskArgument applies no escaping"
    escaped = value
    for operation in operations:
        literal = re.fullmatch(
            r"\$Value\.Replace\(\s*('(?:[^']|'')*')\s*,\s*('(?:[^']|'')*')\s*\)",
            operation,
        )
        regex = re.fullmatch(
            r"\[regex\]::Replace\(\s*\$\w+\s*,\s*('(?:[^']|'')*')\s*,\s*('(?:[^']|'')*')\s*\)",
            operation,
        )
        if literal:
            escaped = escaped.replace(
                _ps_literal(literal.group(1)), _ps_literal(literal.group(2))
            )
        elif regex:
            escaped = re.sub(
                _ps_literal(regex.group(1)),
                _ps_literal(regex.group(2)).replace("$1", r"\1"),
                escaped,
            )
        else:
            raise AssertionError(f"unsupported Quote-TaskArgument step: {operation}")
    return '"' + escaped + '"'


def _windows_argv(command_line: str) -> list[str]:
    """Split a command line the way CommandLineToArgvW does for quoting."""
    args: list[str] = []
    current: list[str] = []
    in_quotes = False
    index = 0
    while index < len(command_line):
        char = command_line[index]
        if char == "\\":
            run = 0
            while index < len(command_line) and command_line[index] == "\\":
                run += 1
                index += 1
            if index < len(command_line) and command_line[index] == '"':
                current.append("\\" * (run // 2))
                if run % 2:
                    current.append('"')
                else:
                    in_quotes = not in_quotes
                index += 1
            else:
                current.append("\\" * run)
            continue
        if char == '"':
            if in_quotes and command_line[index + 1 : index + 2] == '"':
                current.append('"')
                index += 2
                continue
            in_quotes = not in_quotes
            index += 1
            continue
        if char == " " and not in_quotes:
            args.append("".join(current))
            current = []
            index += 1
            continue
        current.append(char)
        index += 1
    args.append("".join(current))
    return args


def test_scheduled_task_arguments_survive_trailing_backslashes() -> None:
    """Issue #21 (補足): a path ending in ``\\`` must not escape its closing quote.

    Not executed by PowerShell here: Quote-TaskArgument is replayed in Python
    and the result is parsed with CommandLineToArgvW rules.
    """
    script = (ROOT / "scripts" / "Install-ScheduledSync.ps1").read_text(encoding="utf-8")
    projects = (
        "C:\\Users\\example\\uriboMCP",
        "C:\\Users\\example\\uriboMCP\\",
        "C:\\",
        "\\\\server\\share\\",
        'C:\\odd "quoted" dir\\',
    )
    for project in projects:
        config = project.rstrip("\\") + "\\config.local.toml"
        command_line = (
            f"--root {_replay_quote_task_argument(script, project)} "
            f"--config {_replay_quote_task_argument(script, config)}"
        )
        assert _windows_argv(command_line) == [
            "--root",
            project,
            "--config",
            config,
        ], command_line


@pytest.mark.skipif(
    sys.platform != "win32",
    reason="Windows client-material generation",
)
@pytest.mark.parametrize("shell", ["pwsh", "powershell"])
def test_generator_and_doctor_preserve_absolute_unicode_paths(tmp_path: Path, shell: str) -> None:
    # "powershell" is Windows PowerShell 5.1, the only one a stock Windows has.
    powershell = shutil.which(shell)
    if not powershell:
        pytest.skip(f"{shell} is not installed")

    project = tmp_path / "神戸大学 プロジェクト"
    project.mkdir()
    shutil.copy2(ROOT / "pyproject.toml", project / "pyproject.toml")
    config = project / "config.local.toml"
    shutil.copy2(ROOT / "config.example.toml", config)
    generated = tmp_path / "設定 出力"
    generator = ROOT / "scripts" / "New-ClientConfigs.ps1"
    doctor = ROOT / "scripts" / "Test-UriboMcpSetup.ps1"

    subprocess.run(
        [
            powershell,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(generator),
            "-ProjectRoot",
            str(project),
            "-ConfigPath",
            str(config),
            "-OutputDirectory",
            str(generated),
        ],
        check=True,
        capture_output=True,
    )

    desktop = json.loads((generated / "claude_desktop_config.json").read_text(encoding="utf-8"))
    server = desktop["mcpServers"]["uribo-mcp"]
    assert server["args"][1] == str(project)
    assert server["env"]["URIBO_MCP_CONFIG"] == str(config)
    assert "神戸大学" in server["args"][1]

    # #21: the generated Codex fragment must be readable TOML with the same paths.
    codex = tomllib.loads((generated / "codex.toml.fragment").read_text(encoding="utf-8"))
    codex_server = codex["mcp_servers"]["uribo-mcp"]
    assert codex_server["args"][1] == str(project)
    assert codex_server["cwd"] == str(project)
    assert codex_server["env"]["URIBO_MCP_CONFIG"] == str(config)
    assert (generated / "register-claude-code-user.ps1").is_file()
    assert (generated / "register-codex-user.ps1").is_file()

    doctor_result = subprocess.run(
        [
            powershell,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(doctor),
            "-ProjectRoot",
            str(project),
            "-ConfigPath",
            str(config),
            "-GeneratedDirectory",
            str(generated),
        ],
        capture_output=True,
    )
    # Windows PowerShell 5.1 writes its console output in the OEM code page.
    output = doctor_result.stdout.decode("utf-8", errors="replace")
    assert doctor_result.returncode == 0, output
    assert '"Passed":  true' in output or '"Passed": true' in output


def test_documentation_covers_all_three_clients_and_mcpb() -> None:
    documentation = (ROOT / "docs" / "client-setup.md").read_text(encoding="utf-8")

    for required in (
        "Claude Code",
        "Claude Desktop",
        "Codex",
        "MCPB",
        "URIBO_MCP_CONFIG",
        "--scope user",
        "mcpb pack",
    ):
        assert required in documentation


def test_agent_skill_is_loadable_and_names_only_real_tools() -> None:
    import re

    from uribo_mcp.config import load_settings  # noqa: F401 - import check only

    text = (ROOT / "skills" / "uribo-mcp" / "SKILL.md").read_text(encoding="utf-8")
    assert text.startswith("---\n")
    front, body = text.split("---\n", 2)[1:]
    meta = dict(line.split(": ", 1) for line in front.strip().splitlines())
    assert meta["name"] == "uribo-mcp"
    description = meta["description"].strip('"')
    assert description.startswith("Use when ") and len(description) <= 60

    server = (ROOT / "src" / "uribo_mcp" / "server.py").read_text(encoding="utf-8")
    real_tools = set(re.findall(r"^    def ([a-z_]+)\(", server, flags=re.MULTILINE))
    named = set(re.findall(r"`((?:get|list|search|read|build|mark|start|export|acknowledge)_[a-z_]+)", body))
    assert named and named <= real_tools, sorted(named - real_tools)
    assert "/Users/" not in text and "C:\\Users\\" not in text


def test_agent_skill_has_no_personal_terms_and_covers_the_new_uses() -> None:
    import re

    text = (ROOT / "skills" / "uribo-mcp" / "SKILL.md").read_text(encoding="utf-8")
    personal = re.compile(
        r"onedrive|hermes|brain|kanban|timetrack|notion|アルバイト|奨学金|/Users/|C:\\Users",
        re.IGNORECASE,
    )
    assert personal.findall(text) == []
    for topic in (
        "submission_status",
        "refresh_already_active",
        "get_syllabus",
        "class_changes",
        "term_estimated",
        "summary.stale",
        "refresh_active",
    ):
        assert topic in text, topic


def test_every_repository_link_names_the_owner_in_pyproject() -> None:
    """A link to another owner sends installs to whoever holds that name."""
    import re
    import tomllib

    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    home = project["urls"]["Repository"]
    pattern = re.compile(r"https://github\.com/[\w.-]+/uriboMCP\b", re.IGNORECASE)
    files = [
        ROOT / "README.md",
        ROOT / "SECURITY.md",
        ROOT / "pyproject.toml",
        ROOT / "skills" / "uribo-mcp" / "SKILL.md",
        *sorted((ROOT / "docs").glob("*.md")),
    ]
    found = {
        (path.name, link) for path in files for link in pattern.findall(path.read_text("utf-8"))
    }
    assert len(found) >= 5
    assert {link for _, link in found} == {home}
