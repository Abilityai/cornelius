"""Mask credential-like strings in text copied from an external source.

The copy is for search and citation; a secret pasted into a wiki page must not
become searchable in the agent's brain. Masking is deliberately eager: a false
positive costs a little readability, a miss leaks a credential.

mask(text) -> (masked_text, count)
"""
from __future__ import annotations

import re
from typing import Callable, List, Tuple

MASK = "****"

# Names that, followed by an assignment, introduce a secret value.
_SECRET_NAME = (r"[A-Za-z0-9_.\-]*(?:password|passwd|passphrase|pwd|secret|token|api[_\- ]?key|apikey|"
                r"access[_\- ]?key|private[_\- ]?key|client[_\- ]?secret|credentials?|accountkey|"
                r"sharedaccesskey|sas[_\- ]?key|auth[_\- ]?key|signing[_\- ]?key|encryption[_\- ]?key)"
                r"[A-Za-z0-9_.\-]*")

# A value we treat as a placeholder, not a secret (left visible).
_PLACEHOLDER = re.compile(r"^(?:\$\{?[A-Za-z_][A-Za-z0-9_]*\}?|<[^>]*>|\{\{.*\}\}|\*+|x{3,}|X{3,}|\.{3,}|"
                          r"(?i:changeme|redacted|none|null|true|false|required|optional|example|placeholder))$")

_RULES: List[Tuple[str, re.Pattern, Callable[[re.Match], str]]] = []


def _rule(name: str, pattern: str, repl, flags=0):
    _RULES.append((name, re.compile(pattern, flags), repl))


# 1. PEM private key blocks (any type).
_rule("private-key-block",
      r"-----BEGIN ([A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?)-----.*?(?:-----END \1-----|\Z)",
      lambda m: f"-----BEGIN {m.group(1)}-----\n{MASK}\n-----END {m.group(1)}-----",
      re.S)

# 2. Credentials inside URLs and connection strings: scheme://user:pass@host
_rule("url-credentials",
      r"(\b[a-zA-Z][a-zA-Z0-9+.\-]*://)([^/\s:@'\"<>]+):([^/\s@'\"<>]+)@",
      lambda m: f"{m.group(1)}{m.group(2)}:{MASK}@")

# 3. Well-known token formats.
for _n, _p in [
    ("aws-access-key-id", r"\b(?:AKIA|ASIA|AGPA|AIDA|AROA|ANPA|ANVA|AIPA)[0-9A-Z]{16}\b"),
    ("github-token", r"\bgh[pousr]_[A-Za-z0-9]{30,}\b"),
    ("github-pat", r"\bgithub_pat_[A-Za-z0-9_]{40,}\b"),
    ("gitlab-token", r"\bgl(?:pat|dt|rt|ptt|cbt|oas)-[A-Za-z0-9_\-]{20,}"),
    ("slack-token", r"\bxox[abprsoe]-[A-Za-z0-9\-]{10,}"),
    ("slack-webhook", r"https://hooks\.slack\.com/services/[A-Za-z0-9/_\-]+"),
    ("google-api-key", r"\bAIza[0-9A-Za-z_\-]{35}\b"),
    ("google-chat-webhook", r"(https://chat\.googleapis\.com/v1/spaces/[^\s?]+/messages\?)[^\s)\]]+"),
    ("atlassian-token", r"\bATAT[A-Za-z0-9_\-=]{20,}"),
    ("jwt", r"\beyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"),
    ("openai-anthropic-key", r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_\-]{20,}"),
    ("stripe-key", r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}"),
    ("npm-token", r"\bnpm_[A-Za-z0-9]{30,}\b"),
    ("azure-sas-sig", r"(?<=[?&]sig=)[A-Za-z0-9%+/=]{16,}"),
]:
    if _n == "google-chat-webhook":
        _rule(_n, _p, lambda m: m.group(1) + MASK)
    else:
        _rule(_n, _p, lambda m: MASK)

# 4. Authorization headers.
_rule("bearer", r"(\b[Bb]earer\s+)[A-Za-z0-9._~+/\-]{16,}=*", lambda m: m.group(1) + MASK)
_rule("basic-auth", r"(\b[Bb]asic\s+)[A-Za-z0-9+/]{16,}={0,2}", lambda m: m.group(1) + MASK)


# 5. name = value / name: value (env files, YAML, JDBC/ODBC strings, CLI flags).
def _kv(m: re.Match) -> str:
    value = m.group(3)
    core = value.strip("\"'")
    if _PLACEHOLDER.match(core) or MASK in core:
        return m.group(0)
    return f"{m.group(1)}{m.group(2)}{MASK}"


_rule("key-value",
      r"(?i)(\b" + _SECRET_NAME + r"\b)(\s*[\"']?\s*(?::=|=>|[:=])\s*[\"']?)([^\s\"'<>;,&|)\]}]{4,})",
      _kv)
# CLI flags: --password foo, -p'foo' is too ambiguous; only long flags.
_rule("cli-flag",
      r"(?i)(--(?:password|passwd|token|secret|api-key|client-secret)\b)(\s+|=)([^\s\"'<>;|]{4,})",
      _kv)


# 6. Markdown table rows whose first cell names a secret: | Password | hunter2 |
_rule("table-cell",
      r"(?im)^(\|\s*(?:[^|\n]*\b(?:password|passwd|pwd|secret|token|api[ _\-]?key|access[ _\-]?key|"
      r"private[ _\-]?key|client[ _\-]?secret|connection[ _\-]?string|credentials?)\b[^|\n]*)\s*)(\|)([^|\n]*)\|",
      lambda m: _table_fix(m))


def _table_fix(m: re.Match) -> str:
    value = m.group(3).strip()
    if not value or _PLACEHOLDER.match(value) or MASK in value:
        return m.group(0)
    return f"{m.group(1)}{m.group(2)} {MASK} |"


def mask(text: str) -> Tuple[str, int]:
    """Return (text with secrets masked, number of values masked)."""
    if not text:
        return text, 0
    total = 0
    for _name, rx, repl in _RULES:
        def _r(m, _repl=repl):
            nonlocal total
            out = _repl(m)
            if out != m.group(0):
                total += 1
            return out
        text = rx.sub(_r, text)
    return text, total
