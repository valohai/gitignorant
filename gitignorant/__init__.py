from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterable
from functools import lru_cache
from typing import TextIO

__version__ = "0.4.0"

__all__ = [
    "Rule",
    "check_match",
    "check_path_match",
    "parse_gitignore_file",
    "try_parse_rule",
]

# A complete bracket expression is one token: a leading "!" or "^" negates it,
# a "]" right after the opening "[" (or after the negation) is a literal member,
# and "[:name:]" is a character class.
specials_re = re.compile(r"(\[[!^]?]?(?:\[:[a-z]+:]|[^]])*]|\*+|\[|]|\?)")

_POSIX_CLASSES = {
    "alnum": "0-9A-Za-z",
    "alpha": "A-Za-z",
    "blank": " \\t",
    "cntrl": "\\x00-\\x1f\\x7f",
    "digit": "0-9",
    "graph": "!-~",
    "lower": "a-z",
    "print": " -~",
    "punct": "!-/:-@\\[-`{-~",
    "space": " \\t\\n\\r\\f\\v",
    "upper": "A-Z",
    "xdigit": "0-9A-Fa-f",
}


def _compile_bracket(expr: str) -> str:
    """
    Translate a complete bracket expression (including the outer brackets)
    to a regular expression character class that never matches "/".
    """
    body = expr[1:-1]
    negated = body[:1] in ("!", "^")
    if negated:
        body = body[1:]
    members: list[str] = []
    i = 0
    while i < len(body):
        class_match = re.match(r"\[:([a-z]+):]", body[i:])
        if class_match and class_match.group(1) in _POSIX_CLASSES:
            members.append(_POSIX_CLASSES[class_match.group(1)])
            i += class_match.end()
            continue
        start = body[i]
        i += 1
        if i + 1 < len(body) and body[i] == "-":
            end = body[i + 1]
            i += 2
            if start <= end:
                members.append(f"{re.escape(start)}-{re.escape(end)}")
            # A reversed range such as "z-a" matches nothing
            continue
        members.append(re.escape(start))
    if negated:
        return "[^/{}]".format("".join(members))
    return "[{}]".format("".join(members)) if members else "(?!)"


@lru_cache(maxsize=512)
def compile_pattern(pat: str) -> re.Pattern:  # type: ignore[type-arg]
    # Start the pattern with "either the start of the string or a directory separator".
    # Whether or not we were anchored to the start of the path is checked within
    # `matches`.
    re_bits = ["(?:^|/)"]

    bits = specials_re.split(pat)
    while bits:
        bit = bits.pop(0)
        if not bit:
            continue

        if bit == "?":
            re_bits.append(r"[^/]")
            continue

        if bit.startswith("*"):
            if len(bit) > 1:
                re_bits.append(".*")
            else:
                re_bits.append(r"[^/]*")
            continue

        if bit.startswith("[") and len(bit) > 1 and bit.endswith("]"):
            re_bits.append(_compile_bracket(bit))
            continue

        if bit.startswith("["):
            alternation_contents = []
            while True:
                try:
                    bit = bits.pop(0)
                except IndexError:
                    # Instead of failing to parse,
                    # we just assume an unterminated [] seq is to the end of string
                    break
                if bit == "]":
                    break
                # Unescape everything but the dash – this may not be 100% correct.
                esc_bit = re.escape(bit).replace("\\-", "-")
                alternation_contents.append(esc_bit)
            re_bits.append("[{}]".format("".join(alternation_contents)))
            continue

        if re_bits and re_bits[-1] == ".*":
            # If the last bit was a double star, we'll need to fix up any
            # leading slashes from this bit (since the double star would consume them).
            bit = bit.lstrip("/")

        re_bits.append(re.escape(bit))

    re_bits.append("$")
    re_content = "".join(re_bits)
    return re.compile(re_content)


class Rule:
    def __init__(self, *, negative: bool, content: str) -> None:
        self.negative = bool(negative)
        self.content = str(content)

    def __repr__(self) -> str:
        return f"<Rule {self.content!r}{' (negative)' if self.negative else ''}>"

    def matches(self, path: str, is_dir: bool = False) -> bool:
        pat = self.content
        if pat.endswith("/"):
            if not is_dir:
                #   * If there is a separator at the end of the pattern then the pattern
                #     will only match directories, otherwise the pattern can match both
                #     files and directories.
                return False
            pat = pat.rstrip("/")
        if pat.startswith("/"):
            anchor = True
            pat = pat[1:]
        elif is_dir and "/" in pat:
            anchor = True
        else:
            anchor = False
        re_pat = compile_pattern(pat)
        res = re_pat.search(path)
        # This commented-out print() is useful for debugging.
        # print(self.content, "->", re_pat, "?", path, is_dir, ":", res)
        if anchor:
            # If the match was supposed to be anchored, verify that.
            return bool(res and res.start() == 0)
        return bool(res)


def try_parse_rule(line: str) -> Rule | None:
    line = line.rstrip()  # Remove all trailing spaces
    if line.endswith("\\"):
        # "Trailing spaces are ignored unless they are quoted with backslash ("\")."

        # That is, now that we only have a slash left at the end of the path,
        # it must have been escaping a space.
        line = line[:-1] + " "
    if not line:
        # "A blank line matches no files, so it can serve as a separator
        #  for readability."
        return None
    if line.startswith("#"):
        # "A line starting with # serves as a comment."
        return None
    negative = False
    if line.startswith("!"):
        # "An optional prefix "!" which negates the pattern; any matching file
        #  excluded by a previous pattern will become included again. It is not
        #  possible to re-include a file if a parent directory of that file is
        #  excluded. Git doesn’t list excluded directories for performance
        #  reasons, so any patterns on contained files have no effect, no matter
        #  where they are defined."
        negative = True
        line = line[1:]
    elif line.startswith("\\!"):
        # "Put a backslash ("\") in front of the
        #  first "!" for patterns that begin with a literal "!", for
        #  example, "\!important!.txt"."
        line = line[1:]
    return Rule(negative=negative, content=line)


def _normalize_path(path: str) -> str:
    """
    Convert the platform's path separators (e.g. `\\` on Windows) to `/`,
    which is the only separator gitignore patterns use.

    On platforms where `/` is the only separator, the path is returned as-is
    (a backslash is a valid filename character there).
    """
    for sep in (os.sep, os.altsep):
        if sep and sep != "/":
            path = path.replace(sep, "/")
    return path


def _find_match(rules: list[Rule], path: str, is_dir: bool = False) -> bool | None:
    """
    Internal helper function for check_match() and check_path_match().

    Returns True or False if the path matches any of the rules
    (where True is returned for positive rules and False for negative rules).

    Returns None if the path matches no rules.
    """

    # Algorithm: Find the last matching rule in the list and
    #            figure out whether it was not negative.
    path = _normalize_path(path)
    for rule in reversed(rules):
        if rule.matches(path, is_dir):
            return not rule.negative
    return None


def check_match(rules: list[Rule], path: str, is_dir: bool = False) -> bool:
    """
    Check whether the given string (likely a path) matches any of the given rules,
    but without any splitting of the path into components.

    Platform path separators (e.g. `\\` on Windows) are converted to `/`
    before matching, since gitignore patterns always use `/`.

    See check_path_match() for a version that splits the path into components.
    """
    return bool(_find_match(rules, path, is_dir))


def check_path_match(
    rules: list[Rule],
    path: str,
    split_path: Callable[[str], tuple[str, str]] = os.path.split,
) -> bool:
    """
    Check whether the given path or its parent directories match any of the rules.

    In other words,

    * Normalize platform path separators (e.g. `\\` on Windows) to `/`
    * Split the path into directory and the filename (using `split_path`)
    * Split the directory into directory parts
    * For each directory part from left to right, merge it with all previous directory
      parts and check that against all rules with `is_dir=True`
        * If a positive match is found, return `True` immediately
        * If no match or a negative match, keep iterating for a possible positive match
          deeper in the path
    * If loop finishes, finally check exact path match with `is_dir=False`.
      If no match, return `False`.
    """

    path = _normalize_path(path)
    dirname, _ = split_path(path)
    dir_parts = [part for part in _normalize_path(dirname).split("/") if part]
    path_to_match = ""

    for part in dir_parts:
        path_to_match = f"{path_to_match}/{part}" if path_to_match else part
        match = _find_match(rules, path_to_match, is_dir=True)
        if match:
            # This directory is ignored, so everything inside it is also ignored
            return True

    return check_match(rules, path, is_dir=False)


def parse_gitignore_file(f: TextIO | Iterable[str]) -> Iterable[Rule]:
    for line in f:
        rule = try_parse_rule(line)
        if rule is not None:
            yield rule
