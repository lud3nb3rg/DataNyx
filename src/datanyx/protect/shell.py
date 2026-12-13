"""Reading a shell command the way a shell would: quotes, escapes, redirections, substitutions, heredocs and braces."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=")
# Words that come before the program. They run what follows, so they aren't the program themselves.
_WRAPPERS = frozenset({"sudo", "env", "time", "nohup", "command", "exec", "nice", "timeout", "xargs", "{", "!", "then", "do", "else", "elif", "if", "while", "until"})
_WRAPPER_VALUES = frozenset({"-u", "-g", "-n", "-C", "-p", "-I", "-L", "-P", "-s", "-k", "--user", "--group", "--adjustment"})
_KEY_VALUE = re.compile(r"[\w.-]+=(.+)")
_MAX_BRACE_RESULTS = 256


@dataclass
class _Segment:
    """One simple command: its words with the shell's quoting removed, and what it redirects."""

    text: str
    words: list[str] = field(default_factory=list)
    reads: list[str] = field(default_factory=list)
    writes: list[str] = field(default_factory=list)
    inputs: list[str] = field(default_factory=list)  # Here-documents and here-strings: text, not paths.
    inner: list[str] = field(default_factory=list)  # Code in substitutions and subshells: run from this command's folder.


def _closing(text: str, start: int) -> int:
    """Where the parenthesis opened just before `start` closes, or the end of the text."""
    depth, position = 1, start
    quote = None
    while position < len(text):
        char = text[position]
        if quote:
            if char == quote:
                quote = None
        elif char in "'\"":
            quote = char
        elif char == "\\":
            position += 1
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return position
        position += 1
    return len(text)


def _parse_shell(command: str, powershell: bool = False) -> list[_Segment]:
    """The simple commands in `command`. Each holds the code inside its `$(...)`, backticks, `<(...)` or `(...)`."""
    return _ShellParser(command, powershell).parse()


class _ShellParser:
    """One pass over a command. Each `_...` step reads one token from `position` and returns where the next starts."""

    def __init__(self, command: str, powershell: bool) -> None:
        self.command = command
        self.powershell = powershell
        self.segments: list[_Segment] = []
        self.current = _Segment("")
        self.buffer: list[str] = []
        self.in_word = False
        self.pending: str | None = None  # What the next word is: "read", "write", "input" or "heredoc" (its tag).
        self.heredocs: list[tuple[str, _Segment]] = []  # Tags whose text starts on the next line.
        self.start = 0

    def parse(self) -> list[_Segment]:
        position = 0
        while position < len(self.command):
            position = self._step(position)
        self._end_segment(len(self.command))
        return self.segments

    def _step(self, position: int) -> int:
        command, char = self.command, self.command[position]
        if char == "'":
            return self._single_quoted(position)
        if char == '"':
            position = _double_quoted(command, position, self.buffer, self.current.inner, self.powershell)
            self.in_word = True
            return position
        if char == "\\":
            return self._backslash(position)
        if char == "`":
            return self._backtick(position)
        if command.startswith("$(", position):
            closing = _closing(command, position + 2)
            self.current.inner.append(command[position + 2 : closing])
            self.buffer.append(command[position : closing + 1])
            self.in_word = True
            return closing + 1
        if command.startswith(("<(", ">("), position):
            self._end_word()
            return self._inner(position + 2)
        if char == "(" and not self.in_word:  # A subshell: its `cd` doesn't outlast it.
            return self._inner(position + 1)
        if char == "#" and not self.in_word:  # A comment, which nothing runs.
            newline = command.find("\n", position)
            return len(command) if newline == -1 else newline
        if char in " \t":
            self._end_word()
            return position + 1
        if command.startswith("&>", position):
            self._end_word()
            self.pending = "write"
            return position + (3 if command.startswith("&>>", position) else 2)
        if char in "\r\n;|&()":
            return self._separator(position, char)
        if char in "<>":
            return self._redirection(position, char)
        self.buffer.append(char)
        self.in_word = True
        return position + 1

    def _single_quoted(self, position: int) -> int:
        closing = self.command.find("'", position + 1)
        self.in_word = True
        if closing == -1:  # An apostrophe in plain text, not a quote.
            self.buffer.append("'")
            return position + 1
        self.buffer.append(self.command[position + 1 : closing])
        return closing + 1

    def _backslash(self, position: int) -> int:
        if self.command[position + 1 : position + 2] in ("\n", "\r"):
            return position + 2  # A line continuation.
        self.buffer.append(self.command[position : position + 2])  # Kept: on Windows it separates a path.
        self.in_word = True
        return position + 2

    def _backtick(self, position: int) -> int:
        command = self.command
        self.in_word = True
        if self.powershell:  # There it is the escape character.
            self.buffer.append(command[position + 1 : position + 2])
            return position + 2
        closing = command.find("`", position + 1)
        if closing == -1:
            self.buffer.append("`")
            return position + 1
        self.current.inner.append(command[position + 1 : closing])
        self.buffer.append(command[position : closing + 1])
        return closing + 1

    def _inner(self, opened: int) -> int:
        """Code in parentheses that open just before `opened`, kept for checking on its own."""
        closing = _closing(self.command, opened)
        self.current.inner.append(self.command[opened:closing])
        return closing + 1

    def _separator(self, position: int, char: str) -> int:
        self._end_segment(position)
        position += 1
        if char == "\n" and self.heredocs:
            position = _read_heredocs(self.command, position, self.heredocs)
            self.start = position
        return position

    def _redirection(self, position: int, char: str) -> int:
        command, length = self.command, len(self.command)
        word = "".join(self.buffer)
        if (self.in_word and word.isdigit()) or (self.powershell and char == ">" and word == "*"):  # The descriptor in 2>file or 0<file.
            self.buffer.clear()
            self.in_word = False
        self._end_word()
        stop = position
        while stop < length and command[stop] in "<>":
            stop += 1
        operator = command[position:stop]
        if command[stop : stop + 1] == "&":  # 2>&1, or a descriptor with no file.
            stop += 1
            while stop < length and (command[stop].isdigit() or command[stop] == "-"):
                stop += 1
            return stop
        if command[stop : stop + 1] == "|":
            stop += 1
        if operator == "<<<":
            self.pending = "input"
        elif operator.startswith("<<"):
            self.pending = "heredoc"
            if command[stop : stop + 1] == "-":
                stop += 1
        else:
            self.pending = "read" if operator == "<" else "write"
        return stop

    def _end_word(self) -> None:
        if self.in_word:
            word = "".join(self.buffer)
            if self.pending == "read":
                self.current.reads.append(word)
            elif self.pending == "write":
                self.current.writes.append(word)
            elif self.pending == "input":
                self.current.inputs.append(word)
            elif self.pending == "heredoc":
                self.heredocs.append((word, self.current))
            elif self.pending is None:
                self.current.words.append(word)
            self.pending = None
        self.buffer.clear()
        self.in_word = False

    def _end_segment(self, at: int) -> None:
        self._end_word()
        self.pending = None
        current = self.current
        if current.words or current.reads or current.writes or current.inputs or current.inner:
            current.text = self.command[self.start : at]
            self.segments.append(current)
        self.current = _Segment("")
        self.start = at + 1


def _read_heredocs(command: str, position: int, heredocs: list[tuple[str, _Segment]]) -> int:
    """Give each waiting here-document its text, which isn't commands. Returns the position after them."""
    for tag, segment in heredocs:
        closing = re.compile(rf"^\t*{re.escape(tag)}\r?$", re.MULTILINE).search(command, position)
        segment.inputs.append(command[position : closing.start()] if closing else command[position:])
        position = closing.end() + 1 if closing else len(command)
    heredocs.clear()
    return position


def _double_quoted(command: str, start: int, buffer: list[str], inner: list[str], powershell: bool = False) -> int:
    """Read a double-quoted stretch into `buffer`. Returns the position after it."""
    closing = _closing_quote(command, start + 1)
    if closing == -1:  # Not really a quote.
        buffer.append('"')
        return start + 1
    position = start + 1
    while position < closing:
        char = command[position]
        if char == "\\" and command[position + 1 : position + 2] in ('"', "\\", "$", "`"):
            buffer.append(command[position + 1])
            position += 2
        elif command.startswith("$(", position):
            end = _closing(command, position + 2)
            inner.append(command[position + 2 : end])
            buffer.append(command[position : end + 1])
            position = end + 1
        elif char == "`" and powershell:
            buffer.append(command[position + 1 : position + 2])
            position += 2
        elif char == "`":
            end = command.find("`", position + 1)
            end = closing if end == -1 else end
            inner.append(command[position + 1 : end])
            buffer.append(command[position : end + 1])
            position = end + 1
        else:
            buffer.append(char)
            position += 1
    return closing + 1


def _closing_quote(command: str, position: int) -> int:
    while position < len(command):
        char = command[position]
        if char == "\\":
            position += 2
            continue
        if char == '"':
            return position
        if command.startswith("$(", position):
            position = _closing(command, position + 2) + 1
            continue
        position += 1
    return -1


def _without_wrappers(words: list[str]) -> list[str]:
    tokens = list(words)
    while tokens:
        if _ASSIGNMENT.match(tokens[0]):
            tokens.pop(0)
        elif _prog(tokens[0]) in _WRAPPERS:
            tokens.pop(0)
            while tokens and tokens[0].startswith("-"):  # `sudo -u me rm`: the program is still to come.
                option = tokens.pop(0)
                if option in _WRAPPER_VALUES and tokens:
                    tokens.pop(0)
        else:
            break
    return tokens


def _expand_braces(word: str) -> list[str]:
    """`data/{a,b}.csv` as a shell would expand it. Words without a list are returned as they are."""
    results: list[str] = []
    pending = [word]
    while pending:
        current = pending.pop()
        found = _brace_list(current)
        if found is None:
            results.append(current)
            continue
        opening, closing, options = found
        pending.extend(current[:opening] + option + current[closing + 1 :] for option in reversed(options))
        if len(results) + len(pending) > _MAX_BRACE_RESULTS:  # Past this, keep what's left unexpanded.
            results.extend(pending)
            break
    return results


def _brace_list(word: str) -> tuple[int, int, list[str]] | None:
    """The first `{a,b}` in the word: where it starts and ends, and its options."""
    for opening, character in enumerate(word):
        if character != "{" or (opening and word[opening - 1] == "$"):
            continue
        depth, begin = 0, opening + 1
        options: list[str] = []
        for position in range(opening, len(word)):
            current = word[position]
            if current == "{":
                depth += 1
            elif current == "}":
                depth -= 1
                if depth == 0:
                    if options:
                        options.append(word[begin:position])
                        return opening, position, options
                    break
            elif current == "," and depth == 1:
                options.append(word[begin:position])
                begin = position + 1
    return None


def _prog(token: str) -> str:
    name = os.path.basename(token.replace("\\", "/")).lower()
    return name[:-4] if name.endswith((".exe", ".cmd", ".bat")) else name


def _plain(token: str) -> str:
    """A token without shell escapes, unless they are what separates a Windows path."""
    return token if os.name == "nt" else token.replace("\\", "")


def _candidates(token: str) -> list[str]:
    """The paths a token may mean: itself, its brace expansions, without shell escapes, and an option's value
    (--opt=x, -fx, if=x, @x)."""
    found: list[str] = []
    if token.startswith("-"):
        if "=" in token:
            found.append(token.split("=", 1)[1])
        elif not token.startswith("--") and len(token) > 2 and ("/" in token or "\\" in token or "." in token):
            found.append(token[2:])  # grep -fdata/x.csv
    else:
        found.append(token)
        assignment = _KEY_VALUE.fullmatch(token)
        if assignment:
            found.append(assignment[1])  # dd if=data/x.csv
    candidates: list[str] = []
    for value in found:
        for expanded in _expand_braces(value):
            candidates.append(expanded)
            if expanded.startswith("@"):
                candidates.append(expanded[1:])  # curl -d @data/x.csv
            if "\\" in expanded:
                candidates.append(expanded.replace("\\", ""))  # da\\ta/x.csv is data/x.csv to a POSIX shell.
    return [candidate for candidate in candidates if candidate]


def _abbreviates(option: str, name: str) -> bool:
    """Whether a command-line word is this option, or a shortened form of a long one."""
    given = option.split("=")[0]
    return given == name or (len(given) > 2 and given.startswith("--") and name.startswith(given))


def _has_encoded_command(tokens: list[str]) -> bool:
    return any(len(word) > 2 and "-encodedcommand".startswith(word.lower()) for word in tokens[1:])


def _split_command(rest: list[str]) -> tuple[str, list[str]]:
    """(command, every other argument) for `datanyx [--config FILE] [--no-config] COMMAND ...`.

    The options before the command are returned with the rest, so they are checked too."""
    index = 0
    while index < len(rest) and rest[index].startswith("--"):
        index += 2 if rest[index] == "--config" else 1
    if index >= len(rest):
        return "", rest
    return rest[index], [*rest[:index], *rest[index + 1 :]]
