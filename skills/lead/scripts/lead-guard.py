#!/usr/bin/env python3
# PreToolUse guard for lead mode. The lead's Edit/Write/NotebookEdit calls may
# only touch <project>/.claude/coord/, <project>/.scratch/,
# <project>/.git/info/exclude, and Claude Code's project memory files under
# ~/.claude/projects/*/memory/ (or CLAUDE_CONFIG_DIR/projects/*/memory/), plus
# Claude Code session scratchpads under
# <system-temp>/claude-<uid>/<project>/<session>/scratchpad/; its Bash calls
# may not write files elsewhere
# through in-place edits, tee, file commands (cp, mv, rm, touch, rsync,
# install), patches, git commands that change the index or working tree, or
# redirections. Sub-agents are held to the same rule. Its Bash calls may not rerun
# CI by hand either (`gh run rerun`, or the rerun endpoints of `gh api`): that goes
# through scripts/rerun.py, which checks the commit's rerun budget (#1517).
# Fails open (allows) on any error or command it cannot parse, so a broken guard never
# locks a session; the rerun rule keeps a fallback for commands it cannot parse.
import json
import os
import re
import shlex
import sys
import tempfile

ALLOWED_DIRS = (os.path.join(".claude", "coord"), ".scratch")
ALLOWED_FILES = (os.path.join(".git", "info", "exclude"),)
DEVICES = ("/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty")
WRAPPERS = {"sudo", "env", "command", "exec", "nohup", "time", "builtin", "xargs"}
GIT_WRITES = {"add", "commit", "apply", "checkout", "switch", "restore", "reset", "stash",
              "rm", "mv", "cherry-pick", "revert"}
GIT_STASH_READS = {"list", "show"}
# File commands: which operands they write, and their options that take a value.
REMOVES_EVERY_OPERAND = {"rm", "touch", "mv"}
WRITES_LAST_OPERAND = {"cp", "rsync", "install"}
OPTION_ARGS = {"touch": {"-d", "-r", "-t", "-A"}, "mv": {"-S"}, "cp": {"-S"},
               "install": {"-m", "-o", "-g", "-S", "-f", "-B"}, "rsync": {"-e", "-f"}}
TARGET_DIR = {"-t", "--target-directory"}
GIT_GLOBAL_WITH_ARG = {"-C", "-c", "--git-dir", "--work-tree", "--namespace"}
IN_PLACE = {"sed": re.compile(r"^-[nErsuz]*i"), "perl": re.compile(r"^-[anpslwWXcTtuUE0-9]*i")}
REASON = ("lead mode: the lead changes no code, tests or docs itself. "
          "Dispatch a worker for this change. The lead may write only under "
          ".claude/coord/, .scratch/, .git/info/exclude, and Claude Code's "
          "project memory and session scratchpad directories.")
_RERUN_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "rerun.py")
RERUN_REASON = ("lead mode: CI runs are rerun by hand only through rerun.py, which "
                "checks the commit's rerun limit and records the rerun in ci-reruns.json. "
                f"Use `python3 {_RERUN_SCRIPT} <run-id>` instead "
                "of `gh run rerun` or the rerun endpoints of `gh api`.")
RERUN_API = re.compile(r"/actions/(?:runs/[^/?\s]+/(?:rerun|rerun-failed-jobs)|jobs/[^/?\s]+/rerun)(?:\?|$)")
# Fallback for a command that cannot be tokenized: the same calls, found in the raw text.
RERUN_RAW = re.compile(
    r"\bgh\b[^\n;&|]*\brun\s+rerun\b"
    r"|/actions/(?:runs/[^/?\s'\"]+/(?:rerun|rerun-failed-jobs)|jobs/[^/?\s'\"]+/rerun)\b"
)
ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
SHELLS = {"bash", "sh", "zsh"}
GH_GLOBAL_WITH_ARG = {"-R", "--repo"}


class Unknown(Exception):
    """A command the guard cannot judge; the guard allows it."""


def deny(reason=REASON):
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": reason,
    }}))


def is_claude_project_memory(resolved):
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    if config_dir and not os.path.isabs(os.path.expanduser(config_dir)):
        return False
    config_dir = config_dir or "~/.claude"
    projects = os.path.realpath(
        os.path.join(os.path.expanduser(config_dir), "projects")
    )
    parts = os.path.relpath(resolved, projects).split(os.sep)
    return len(parts) >= 2 and parts[0] not in ("", ".", "..") and parts[1] == "memory"


def is_claude_session_scratchpad(resolved):
    temp_roots = {os.path.realpath("/tmp"), os.path.realpath(tempfile.gettempdir())}
    for temp_root in temp_roots:
        claude_root = os.path.join(temp_root, f"claude-{os.getuid()}")
        parts = os.path.relpath(resolved, claude_root).split(os.sep)
        if (
            len(parts) >= 4
            and all(part not in ("", ".", "..") for part in parts[:3])
            and parts[2] == "scratchpad"
        ):
            return True
    return False


def allowed_path(root, base, target):
    expanded = os.path.expanduser(target)
    if not os.path.isabs(expanded):
        if base is None:
            return False
        resolved = os.path.realpath(os.path.join(base, expanded))
    else:
        resolved = os.path.realpath(expanded)
    if is_claude_project_memory(resolved) or is_claude_session_scratchpad(resolved):
        return True
    for sub in ALLOWED_DIRS:
        top = os.path.realpath(os.path.join(root, sub))
        if resolved == top or resolved.startswith(top + os.sep):
            return True
    return any(resolved == os.path.realpath(os.path.join(root, f)) for f in ALLOWED_FILES)


def unquote(token):
    if len(token) >= 2 and token[0] == token[-1] and token[0] in "'\"":
        return token[1:-1]
    return token


def writable_target(root, base, token):
    """True when writing to this redirection or tee target is allowed."""
    target = unquote(token)
    if any(ch in target for ch in "$`"):
        raise Unknown(target)
    glob = re.search(r"[*?\[]", target)
    if glob:  # judge a glob by the directory it expands in
        target = os.path.join(target[:target.rfind("/", 0, glob.start()) + 1], "_")
    return target in DEVICES or allowed_path(root, base, target)


def strip_heredocs(command):
    """Drop here-document bodies, whose text is data, not shell."""
    kept, ends = [], []
    for line in command.replace("\r\n", "\n").split("\n"):
        if ends:
            if line.strip() == ends[0]:
                ends.pop(0)
            continue
        kept.append(line)
        ends.extend(
            re.findall(
                r"<<-?\s*['\"\\]?([A-Za-z_][A-Za-z0-9_]*)['\"]?",
                line.replace("<<<", ""),
            )
        )
    return "\n".join(kept)


def tokens(command):
    lexer = shlex.shlex(strip_heredocs(command).replace("\n", " ; "),
                        posix=False, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        toks = list(lexer)
    except ValueError as exc:
        raise Unknown(str(exc))
    for tok in toks:
        # Non-POSIX shlex keeps a quote only around a whole token; a quote
        # inside one (--body="a > b") splits it, so its pieces cannot be trusted.
        whole = len(tok) >= 2 and tok[0] == tok[-1] and tok[0] not in tok[1:-1]
        if set(tok) & set("'\"") and not (whole and tok[0] in "'\""):
            raise Unknown(tok)
    return toks


def operands(name, args):
    """Split a file command's arguments into (target directory, operands)."""
    target, found, i, ended = None, [], 0, False
    while i < len(args):
        arg = args[i]
        if ended or not arg.startswith("-") or arg == "-":
            found.append(arg)
        elif arg == "--":
            ended = True
        elif arg in TARGET_DIR:
            target = args[i + 1] if i + 1 < len(args) else None
            i += 1
        elif arg.startswith("--target-directory="):
            target = arg.split("=", 1)[1]
        elif arg in OPTION_ARGS.get(name, ()):
            i += 1
        i += 1
    return target, found


def file_command_denied(root, base, name, args):
    target, found = operands(name, args)
    if name in REMOVES_EVERY_OPERAND:
        written = found + ([target] if target else [])
    elif target:
        written = [target]
    else:
        written = found[-1:] if len(found) >= 2 else []
    return not all(writable_target(root, base, path) for path in written)


def get_in_place_files(name, args):
    if name not in IN_PLACE:
        return None
    if not any(
        IN_PLACE[name].match(a) or a == "--in-place" or a.startswith("--in-place=")
        for a in args
    ):
        return None
    has_script = False
    positional = []
    i = 0
    ended = False
    while i < len(args):
        val = args[i]
        if ended:
            positional.append(val)
            i += 1
            continue
        if val == "--":
            ended = True
            i += 1
            continue
        if val in {"-e", "--expression", "-E"}:
            has_script = True
            i += 2
            continue
        if val.startswith("-e") and len(val) > 2:
            has_script = True
            i += 1
            continue
        if val.startswith("--expression="):
            has_script = True
            i += 1
            continue
        if val in {"-f", "--file"}:
            has_script = True
            i += 2
            continue
        if val.startswith("-f") and len(val) > 2:
            has_script = True
            i += 1
            continue
        if val.startswith("--file="):
            has_script = True
            i += 1
            continue
        if val in {"-i", "--in-place"}:
            if i + 1 < len(args) and (args[i + 1] == "" or args[i + 1].startswith(".")):
                i += 2
                continue
            i += 1
            continue
        if val.startswith("--in-place="):
            i += 1
            continue
        if IN_PLACE[name].match(val):
            if val.endswith("i") and i + 1 < len(args) and (args[i + 1] == "" or args[i + 1].startswith(".")):
                i += 2
                continue
            i += 1
            continue
        if val.startswith("-") and val != "-":
            i += 1
            continue
        positional.append(val)
        i += 1
    if has_script:
        return positional
    return positional[1:] if len(positional) >= 1 else []


def update_cd_base(current_base, argv):
    while argv and argv[0] in WRAPPERS:
        argv = argv[1:]
    if not argv or argv[0] != "cd":
        return current_base
    args = [a for a in argv[1:] if a not in {"-L", "-P", "--"}]
    if not args:
        return os.path.realpath(os.path.expanduser("~"))
    if len(args) != 1 or any(ch in args[0] for ch in "$`") or args[0] == "-":
        return None
    dest = os.path.expanduser(args[0])
    if os.path.isabs(dest):
        return os.path.realpath(dest)
    if current_base is None:
        return None
    return os.path.realpath(os.path.join(current_base, dest))


def segment_denied(root, base, argv):
    while argv and (argv[0] in WRAPPERS or argv[0].startswith("-")
                    or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", argv[0])):
        argv = argv[1:]
    if not argv:
        return False
    name = os.path.basename(argv[0])
    args = argv[1:]
    if name in IN_PLACE:
        files = get_in_place_files(name, args)
        if files is not None:
            if not files:
                return True
            return not all(writable_target(root, base, f) for f in files)
    if name == "tee":
        return not all(writable_target(root, base, a) for a in args if not a.startswith("-"))
    if name in REMOVES_EVERY_OPERAND or name in WRITES_LAST_OPERAND:
        return file_command_denied(root, base, name, args)
    if name == "patch":
        return True
    if name == "git":
        i = 0
        while i < len(args) and args[i].startswith("-"):
            i += 2 if args[i] in GIT_GLOBAL_WITH_ARG else 1
        if i >= len(args) or args[i] not in GIT_WRITES:
            return False
        rest = [a for a in args[i + 1:] if not a.startswith("-")]
        return not (args[i] == "stash" and rest[:1] and rest[0] in GIT_STASH_READS)
    return False


def gh_rerun_argv(argv):
    """True when this one command is a manual CI rerun: gh run rerun, or gh api on a rerun endpoint."""
    while argv and (argv[0] in WRAPPERS or argv[0].startswith("-") or ASSIGNMENT.match(argv[0])):
        argv = argv[1:]
    if not argv:
        return False
    name = os.path.basename(argv[0])
    args = argv[1:]
    if name in SHELLS and "-c" in args:
        index = args.index("-c")
        return index + 1 < len(args) and rerun_command_denied(args[index + 1])
    if name != "gh":
        return False
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in GH_GLOBAL_WITH_ARG else 1
    if args[i:i + 2] == ["run", "rerun"]:
        return True
    if args[i:i + 1] == ["api"]:
        return any(RERUN_API.search(arg) for arg in args[i + 1:])
    return False


def rerun_command_denied(command):
    """True when the command reruns CI by hand, in any segment of a chain or a subshell.

    A command that cannot be tokenized is judged by its raw text instead, so a
    parse failure never lets a rerun through.
    """
    try:
        toks = tokens(command) + [";"]
    except Unknown:
        return bool(RERUN_RAW.search(command))
    argv = []
    skip = 0
    for index, tok in enumerate(toks):
        if skip:
            skip -= 1
            continue
        if set(tok) <= set(";&|()"):
            if argv and gh_rerun_argv(argv):
                return True
            argv = []
        elif set(tok) & set("<>"):
            skip = 1  # a redirection and its target
        elif tok.isdigit() and index + 1 < len(toks) and set(toks[index + 1]) & set("<>"):
            skip = 2  # a file descriptor in front of a redirection, then its target
        else:
            argv.append(unquote(tok))
    return False


def bash_denied(root, base, command):
    toks = tokens(command) + [";"]
    argv = []
    current_base = base
    i = 0
    while i < len(toks):
        tok = toks[i]
        operator = set(tok) <= set(";&|()<>")
        if tok == "$" or (operator and ("(" in tok or ")" in tok or not set(tok) & set("<>"))):
            unquoted_argv = [unquote(a) for a in argv]
            if segment_denied(root, current_base, unquoted_argv):
                return True
            if tok in {";", "&&"}:
                current_base = update_cd_base(current_base, unquoted_argv)
            argv = []
        elif operator and ">" in tok:
            following = toks[i + 1] if i + 1 < len(toks) - 1 else None
            if following is None:
                raise Unknown(tok)
            i += 1
            if not (tok == ">&" and re.fullmatch(r"\d+-?|-", following)):
                if not writable_target(root, current_base, following):
                    return True
        elif operator:
            i += 1  # input redirection or here-document: skip its operand
        else:
            argv.append(tok)
        i += 1
    return False


def main():
    data = json.loads(sys.stdin.read())
    tool = data.get("tool_name")
    tool_input = data.get("tool_input") or {}
    root = os.environ.get("CLAUDE_PROJECT_DIR") or data.get("cwd") or os.getcwd()
    if tool == "Bash":
        command = tool_input.get("command")
        if isinstance(command, str):
            if rerun_command_denied(command):
                deny(RERUN_REASON)
                return
            if bash_denied(root, data.get("cwd") or root, command):
                deny()
        return
    if tool not in ("Edit", "Write", "NotebookEdit"):
        return
    target = tool_input.get("notebook_path" if tool == "NotebookEdit" else "file_path")
    if target and not allowed_path(root, root, target):
        deny()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
