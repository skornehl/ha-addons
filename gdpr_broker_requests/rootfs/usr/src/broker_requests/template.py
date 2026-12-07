"""The template syntax of Datenanfragen.de, rendered to plain text.

- ``[flag>text]``: ``text`` only when ``flag`` is true. Flags the caller does not
  set count as false (upstream leaves them in the text). ``[has:var>text]`` is
  true when the variable ``var`` is set and not empty.
- ``{var}``: replaced by the variable's value.
- ``{Free text, z. B. ...}``: a hint for the person writing the letter. It is
  replaced by the first ``free_text`` value whose key starts the hint, and kept
  otherwise so a missing value stays visible.
- ``<italic>``/``<bold>`` markup is dropped for e-mail.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

_FLAG_RE = re.compile(r"\[(!?)((?:has:)?[a-z_]+)>(.*?)\]", re.DOTALL)
_VAR_RE = re.compile(r"\{([a-z_]+)\}")
_HINT_RE = re.compile(r"\{([^{}]*[A-Z ][^{}]*)\}")
_OPTIONAL_RE = re.compile(r"\s?\[optional:[^\]]*\]")
_MARKUP_RE = re.compile(r"</?(?:italic|bold)>")
_BLANK_LINES_RE = re.compile(r"\n{3,}")
_TRAILING_RE = re.compile(r"[ \t]+\n")


def render(
    template: str,
    flags: Mapping[str, bool] | None = None,
    variables: Mapping[str, str] | None = None,
    free_text: Mapping[str, str] | None = None,
) -> str:
    flags = flags or {}
    variables = variables or {}
    free_text = free_text or {}

    def flag(match: re.Match[str]) -> str:
        negate, name, text = match.group(1), match.group(2), match.group(3)
        if name.startswith("has:"):
            value = bool(variables.get(name[4:]))
        else:
            value = bool(flags.get(name, False))
        return text if value != bool(negate) else ""

    def variable(match: re.Match[str]) -> str:
        name = match.group(1)
        return variables[name] if name in variables else match.group(0)

    def hint(match: re.Match[str]) -> str:
        text = match.group(1)
        for key, value in free_text.items():
            if text.startswith(key):
                return value
        return match.group(0)

    result = _FLAG_RE.sub(flag, template)
    result = _VAR_RE.sub(variable, result)
    result = _HINT_RE.sub(hint, result)
    result = _OPTIONAL_RE.sub("", result)
    result = _MARKUP_RE.sub("", result)
    result = _TRAILING_RE.sub("\n", result)
    result = _BLANK_LINES_RE.sub("\n\n", result)
    return result.strip() + "\n"
