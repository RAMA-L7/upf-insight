"""UPF preprocessing - Tcl lexical preprocessing for IEEE 1801 (UPF) files.

UPF is a Tcl dialect. This module strips comments, joins line continuations,
preserves command boundaries, expands a small bounded subset of plain Tcl, and
emits clean command records suitable for the power-intent model builder.

The design mirrors the sdc-tools ``sdc_preprocess.py`` module: deterministic,
no execution of arbitrary code, and every emitted record carries its
provenance (file, line).

Tcl handling is deliberately split in two layers:

* :func:`split_tcl_list` / :func:`tcl_list_elements` parse Tcl *list* syntax
  (nested braces, quoted elements, backslash escapes). They replace the
  ``value.strip("{}").split()`` idiom that mangled ``{a {b c} d}`` and
  ``{a "b c" d}`` before a semantic rule ever saw them.
* :func:`preprocess` additionally interprets a bounded Tcl subset -
  ``set``, ``unset``, ``incr``, ``$name`` / ``${name}`` / ``$name(idx)``
  substitution, ``foreach``, ``if`` and ``[...]`` command substitution for a
  pure Tcl command subset (``set``/``incr``/``expr``/list/string commands) -
  with hard caps. Anything outside that subset is left verbatim and recorded
  on the :class:`CommandRecord` (``unresolved``), so the support boundary can
  report ``TCL_EXECUTION_REQUIRED`` instead of inventing a finding from a
  half-executed script. No ``exec``/``source``/``proc``, file or network
  access, or unbounded loop is ever evaluated.

Scope model
-----------
``set_scope`` is the one UPF command the bounded expander models, because real
UPF composes hierarchy through it:

    set CURRENT_SCOPE [set_scope btb]
    load_upf BTB.upf
    set_scope ${CURRENT_SCOPE}

The expander tracks the current scope (starting at the file's
``initial_scope``, i.e. the scope the file is loaded into). A top-level
``set_scope`` updates it. ``[set_scope X]`` inside a command substitution
changes it to ``X`` and *returns the previous scope*, which is what makes the
save/restore idiom above work. To keep the model and the expander in lockstep,
the expander emits an injected ``set_scope X`` command record immediately
before the record containing the substitution; the model builder then applies
exactly the same scope change when it consumes the stream. ``X`` is taken from
the substituted argument (literal, variable or list command), and no other UPF
command is executed inside ``[...]`` - the treatment is bounded (one injected
record per substitution, no loops) and deterministic.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

#: Command names that can legitimately start a new logical command while the
#: lexer is inside an unbalanced brace. Used for recovery only - a line that
#: begins with one of these is treated as a fresh command, which stops a single
#: stray ``{`` from swallowing the remainder of the file.
#:
#: This is what lets the lexer honour multi-line ``-elements { ... }`` lists
#: *and* still survive malformed input. The unbalanced construct is preserved
#: in the record text, so UPF-006 still reports it.
_COMMAND_START = re.compile(
    r"^(?:upf_version|set_design_top|set_scope|create_\w+|connect_\w+|"
    r"add_\w+|set_\w+|update_\w+|map_\w+|load_upf|upf_\w+)\b"
)

# ---------------------------------------------------------------------------
# Bounded Tcl subset
# ---------------------------------------------------------------------------

#: A ``foreach`` body is expanded at most this many times.
MAX_FOREACH_ITERATIONS = 64

#: Total command records the expander may emit for one input file.
MAX_EXPANDED_RECORDS = 4096

#: Total characters of command text the expander may emit for one file.
MAX_EXPANDED_CHARS = 1_000_000

#: Longest value a single Tcl variable may hold. Without this a chain of
#: ``set x $x$x`` doubles the value per command and exhausts memory.
MAX_VARIABLE_LENGTH = 65_536

#: Nested bodies (``foreach``, ``if``) or command substitutions deeper than
#: this are not expanded.
MAX_EXPANSION_DEPTH = 8

#: Longest Tcl expression (``expr`` / ``if`` condition) the evaluator parses.
MAX_EXPR_LENGTH = 512

#: Maximum expression nodes (operands + operators) evaluated per expression.
MAX_EXPR_NODES = 128

#: Maximum bit length of an intermediate integer. Tcl integers are at least
#: 64-bit; the cap stops repeated multiplication from growing without bound.
MAX_EXPR_INT_BITS = 128

#: Tcl commands the bounded evaluator may run inside ``[...]`` command
#: substitution. Everything with an effect outside the interpreter
#: (``exec``/``source``/``open``/...) is excluded, as is every UPF command:
#: IEEE 1801 does not define a return value for them. ``set_scope`` is the one
#: exception, handled as a special form (see the module docstring): real UPF
#: relies on it returning the previous scope.
_SUBST_COMMANDS = frozenset({
    "set", "incr", "expr", "lindex", "llength", "lrange", "lreverse",
    "lsort", "join", "split", "concat", "list", "string",
})

#: ``string`` subcommands the bounded evaluator implements.
_STRING_SUBCOMMANDS = frozenset({
    "length", "range", "tolower", "toupper", "trim", "trimleft", "trimright",
    "equal", "compare",
})

#: Tcl commands the expander does not execute when they appear as top-level
#: records (``if``/``incr`` are handled explicitly before this check, and
#: ``expr`` is evaluated only inside substitutions or ``if`` conditions).
#: They are kept verbatim and marked, so dependent semantic rules know the
#: command stream is incomplete rather than silently judging a half script.
_UNSUPPORTED_TCL = frozenset({
    "expr", "else", "elseif", "for", "while", "proc", "return",
    "break", "continue", "source", "exec", "eval", "subst", "uplevel",
    "namespace", "variable", "array", "dict", "info", "catch", "switch",
    "trace", "global", "exit", "open", "close", "gets", "read", "glob",
    "file", "package", "apply", "append", "lappend", "lset",
})

#: Bracket content that is a *command substitution* rather than a Verilog
#: bit-select (``INST_LOOP[0]``) or a glob character class (``[abc]_reg``).
#: Only constructs naming a real Tcl/UPF command count; anything else is left
#: as a literal, because treating every ``[`` as Tcl would corrupt ordinary
#: hierarchical names.
_BRACKET_COMMAND = re.compile(
    r"^\s*(?:set|unset|expr|if|foreach|for|while|proc|return|break|continue|"
    r"source|puts|list|lindex|llength|lappend|lset|lrange|lsearch|lreverse|"
    r"lsort|lunique|join|split|concat|string|regexp|regsub|format|incr|append|"
    r"subst|eval|uplevel|namespace|variable|array|dict|info|catch|file|glob|"
    r"open|close|gets|read|exec|error|switch|get_\w+|set_\w+|create_\w+|"
    r"connect_\w+|add_\w+|update_\w+|map_\w+|upf_\w+)\b"
)

#: Tcl variable name (``$name``), allowing namespace separators.
_VAR_NAME = re.compile(r"[A-Za-z0-9_]+(?:::[A-Za-z0-9_]+)*")


#: Control-flow commands whose braced argument is a multi-line *body*. A
#: newline inside such a body must not trigger the unbalanced-brace recovery,
#: or every real ``foreach ... {`` loop would be torn apart at its first body
#: command.
_BODY_COMMANDS = frozenset({
    "foreach", "if", "elseif", "else", "while", "for", "proc", "switch",
    "catch", "eval", "uplevel",
})


def _first_word(buf: List[str]) -> str:
    text = "".join(buf).lstrip()
    return text.split(None, 1)[0].lower() if text else ""


@dataclass(frozen=True)
class CommandRecord:
    """One preprocessed UPF command with source provenance."""

    text: str
    file: str
    line: int
    #: Tcl constructs that could not be resolved without executing Tcl
    #: (empty when the command is fully resolved). The support boundary
    #: reports these as ``TCL_EXECUTION_REQUIRED``.
    unresolved: Tuple[str, ...] = ()
    #: Indices (into the command's Tcl words) whose value stayed unresolved.
    #: The builder uses them to drop unreadable options, or to refuse to model
    #: a command whose *identity* (name or first positional argument) is
    #: unknown - judging ``create_power_domain $PD`` as a domain named ``$PD``
    #: manufactures UPF-020/010 cascades on a script that was never run.
    unresolved_words: Tuple[int, ...] = ()
    #: Scope this file occurrence is loaded into (first record of the
    #: occurrence only). The builder enters it before applying the record, so
    #: a child loaded at ``btb`` is processed at ``btb`` even when the same
    #: file is also loaded elsewhere.
    initial_scope: Optional[str] = None

    @property
    def command_name(self) -> str:
        """The leading Tcl command name (lowercased)."""
        first = self.text.lstrip().split(None, 1)
        return first[0].lower() if first else ""


# ---------------------------------------------------------------------------
# Scope composition (shared by the Tcl expander, the model builder and the
# project manifest loader - one definition so they can never disagree)
# ---------------------------------------------------------------------------

def normalize_scope(path: str) -> str:
    """Resolve ``.`` and ``..`` components of a UPF scope path.

    ``set_scope ..`` is how real UPF returns to the enclosing scope after
    loading a child (AnyCore RamConfigurable.upf). Treating ``..`` as an
    ordinary name composed ``PARTITIONED.ram_partitioned/..`` and keyed every
    later declaration under it, so references to the child never matched.
    A leading ``/`` marks an absolute path and is preserved.
    """
    if not path:
        return "."
    absolute = path.startswith("/")
    parts: List[str] = []
    for part in path.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if parts:
                parts.pop()
            continue
        parts.append(part)
    joined = "/".join(parts)
    if absolute:
        return "/" + joined if joined else "/"
    return joined or "."


def scope_transition(current: str, target: str) -> str:
    """Scope after ``set_scope target`` issued in scope ``current``.

    IEEE 1801 scope names compose like hierarchical paths:

    * ``.`` (or no argument) resets to the top scope;
    * a leading ``/`` is absolute and replaces the current scope;
    * from the top scope a relative name is the scope itself;
    * otherwise the name descends, ``..`` ascends, and restating the scope a
      file was loaded into (``set_scope core_a`` inside core_a.upf) is
      idempotent instead of composing ``core_a/core_a``.
    """
    cur = normalize_scope(current or ".")
    tgt = (target or "").strip()
    if tgt in (".", ""):
        return "."
    if tgt.startswith("/"):
        return normalize_scope(tgt)
    if cur in (".", ""):
        return normalize_scope(tgt)
    if tgt == cur or cur.endswith("/" + tgt):
        return cur
    return normalize_scope(f"{cur}/{tgt}")


def _scope_word(scope: str) -> str:
    """One Tcl word carrying ``scope`` (groups a value containing spaces)."""
    return "{" + scope + "}" if any(ch.isspace() for ch in scope) else scope


# ---------------------------------------------------------------------------
# Tcl list / word parsing
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _Word:
    """One Tcl word with its source spelling and grouping-removed value."""

    raw: str
    value: str
    kind: str  # "bare" | "brace" | "quote"
    start: int
    end: int


def _lex_words(text: str, script: bool = True) -> List[_Word]:
    """Lex Tcl words, keeping brace/quote groups together.

    ``script=True`` is Tcl *script* word parsing (``[`` starts a nested
    command, so whitespace inside it does not separate words).
    ``script=False`` is Tcl *list* parsing, where ``[`` is an ordinary
    character.

    Never raises: an unterminated group consumes the rest of the text.
    """
    words: List[_Word] = []
    i, n = 0, len(text)
    while i < n:
        while i < n and text[i].isspace():
            i += 1
        if i >= n:
            break
        start = i
        ch = text[i]
        if ch == "{":
            i += 1
            depth = 0
            buf: List[str] = []
            while i < n:
                c = text[i]
                if c == "\\" and i + 1 < n:
                    buf.append(c)
                    buf.append(text[i + 1])
                    i += 2
                    continue
                if c == "{":
                    depth += 1
                elif c == "}":
                    if depth == 0:
                        i += 1
                        break
                    depth -= 1
                buf.append(c)
                i += 1
            words.append(_Word(raw=text[start:i], value="".join(buf),
                              kind="brace", start=start, end=i))
        elif ch == '"':
            i += 1
            buf = []
            while i < n:
                c = text[i]
                if c == "\\" and i + 1 < n:
                    buf.append(c)
                    buf.append(text[i + 1])
                    i += 2
                    continue
                if c == '"':
                    i += 1
                    break
                buf.append(c)
                i += 1
            words.append(_Word(raw=text[start:i], value="".join(buf),
                              kind="quote", start=start, end=i))
        else:
            bracket = 0
            buf = []
            while i < n:
                c = text[i]
                if c == "\\" and i + 1 < n:
                    buf.append(c)
                    buf.append(text[i + 1])
                    i += 2
                    continue
                if script and c == "[":
                    bracket += 1
                elif script and c == "]":
                    if bracket > 0:
                        bracket -= 1
                elif c.isspace() and bracket == 0:
                    break
                buf.append(c)
                i += 1
            words.append(_Word(raw=text[start:i], value="".join(buf),
                              kind="bare", start=start, end=i))
    return words


def split_tcl_list(value: str) -> List[str]:
    """Split a Tcl list into words (Tcl list syntax).

    Handles nested braces (``{a {b c} d}`` -> ``["a {b c} d"]`` as Tcl
    defines it: the outer braces are one word), quoted elements, and
    backslash escapes. Deterministic and never raises.
    """
    return [w.value for w in _lex_words(value, script=False)]


def tcl_words(text: str) -> List[str]:
    """Split a Tcl script line into words, with grouping removed.

    Braces and quotes group but are not part of the value; ``[...]`` is kept
    together (command substitution is detected later, never executed).
    """
    return [w.value for w in _lex_words(text, script=True)]


def tcl_raw_words(text: str) -> List[str]:
    """Split a Tcl script line into words, keeping the source spelling.

    Grouping characters stay on the word (``{a b}`` is returned verbatim).
    Callers that keep a raw value for provenance use this; callers that
    interpret a word as a list use :func:`tcl_list_elements` on it.
    """
    return [w.raw for w in _lex_words(text, script=True)]


def tcl_list_elements(value: str) -> List[str]:
    """Elements of an option argument that is a Tcl list.

    A command argument such as ``-ports {a b c}`` arrives as one Tcl word
    whose *string value* is ``a b c``; the command then reads it as a list.
    This unwraps one grouping level and splits, so ``{a {b c} d}`` yields
    ``["a", "b c", "d"]`` - a nested group is one element whose braces are
    grouping syntax - and ``{a "b c" d}`` yields ``["a", "b c", "d"]``.
    """
    words = split_tcl_list(value)
    if len(words) == 1:
        return split_tcl_list(words[0])
    return words


# ---------------------------------------------------------------------------
# Command lexer
# ---------------------------------------------------------------------------

def _lex_commands(text: str, file: str) -> List[CommandRecord]:
    """Split UPF/Tcl text into raw command records.

    A single character-by-character lexer handles, in one pass:
      * brace ``{}``, bracket ``[]``, and double-quote ``"..."`` state;
      * ``#`` comments -- only stripped when outside ``{}``, ``[]`` and ``""``,
        and only when the ``#`` begins a logical line or follows whitespace
        (so ``foo#bar`` and a ``#`` inside a construct are preserved);
      * line continuations (``\\`` at end of line, outside quotes/braces/brackets)
        joined with a single space, for both ``\\n`` and ``\\r\\n``;
      * per-physical-line command splitting when no continuation is present, so an
        unbalanced brace on one line cannot swallow subsequent commands.

    Command text is kept verbatim (no tokenization here); tokenization is the
    model builder's job. Each emitted record carries the *first* physical line
    number of its logical command.
    """
    records: List[CommandRecord] = []
    buf: List[str] = []            # characters of the current logical command
    start_line: int | None = None  # first physical line of the current command
    brace = 0
    bracket = 0
    dq = False
    line = 1
    n = len(text)
    i = 0

    def flush() -> None:
        nonlocal buf, start_line, brace, bracket, dq
        s = "".join(buf).strip()
        ln = start_line
        buf = []
        start_line = None
        brace = bracket = 0
        dq = False
        if s:
            records.append(CommandRecord(text=s, file=file, line=ln))

    def mark() -> None:
        nonlocal start_line
        if start_line is None:
            start_line = line

    while i < n:
        c = text[i]
        nxt = text[i + 1] if i + 1 < n else ""

        # --- carriage returns are inert whitespace ---
        if c == "\r":
            i += 1
            continue

        # --- physical end of line ---
        #
        # A newline terminates a command only at depth zero. Inside braces,
        # brackets, or a double-quoted string it is ordinary whitespace, so a
        # multi-line `-elements { ... }` list stays one logical command.
        #
        # Recovery: if we are inside a construct that never closes and the next
        # line begins with a real UPF command, the brace was unbalanced. Emit
        # what we have (UPF-006 reports the imbalance) and resume at depth 0,
        # rather than swallowing the rest of the file.
        if c == "\n":
            if brace == 0 and bracket == 0 and not dq:
                flush()
            elif _COMMAND_START.match(text[i + 1:].lstrip()) and not dq \
                    and _first_word(buf) not in _BODY_COMMANDS:
                flush()
                brace = bracket = 0
            else:
                buf.append(" ")
                mark()
            line += 1
            i += 1
            continue

        # --- line continuation: backslash before (optional spaces and) EOL ---
        #
        # A backslash standing for whitespace before a newline is a line
        # continuation *everywhere*, including inside braces. Real UPF relies
        # on this in multi-line lists, e.g.
        #
        #     connect_supply_net VSS -ports { VSS  \
        #                                      dom0/VSS  \
        #                                      dom1/VSS }
        #
        # Preserving the backslash put a literal '\' into the port list, which
        # then surfaced as a bogus "unknown target '\'" (UPF-024) once per
        # continuation. Some files emit "…  \ " with a trailing space *after*
        # the backslash, so the run of spaces/tabs between the backslash and
        # the newline is consumed too — the backslash means "this is
        # whitespace", and the spaces it introduces are the same whitespace.
        if c == "\\":
            j = i + 1
            while j < n and text[j] in (" ", "\t"):
                j += 1
            if j < n and (text[j] == "\n" or
                          (text[j] == "\r" and j + 1 < n and text[j + 1] == "\n")):
                buf.append(" ")
                i = j + 2 if text[j] == "\r" else j + 1
                line += 1
                continue

        # --- comment: '#' outside braces/brackets/quotes, at command start or
        #     preceded by whitespace (so 'foo#bar' and '#' inside {} [] "" survive) ---
        prev_ws = (not buf) or buf[-1] in (" ", "\t")
        if c == "#" and brace == 0 and bracket == 0 and not dq and prev_ws:
            while i < n and text[i] not in ("\n", "\r"):
                i += 1
            flush()
            continue

        # --- inside a double-quoted string ---
        if dq:
            if c == "\\" and nxt != "":
                mark()
                buf.append(c)
                buf.append(nxt)
                i += 2
                continue
            if c == '"':
                dq = False
            mark()
            buf.append(c)
            i += 1
            continue

        # --- double-quote opener ---
        if c == '"':
            dq = True
            mark()
            buf.append(c)
            i += 1
            continue

        # --- brace / bracket depth ---
        if c == "{":
            brace += 1
            mark()
            buf.append(c)
            i += 1
            continue
        if c == "}":
            if brace > 0:
                brace -= 1
            mark()
            buf.append(c)
            i += 1
            continue
        if c == "[":
            bracket += 1
            mark()
            buf.append(c)
            i += 1
            continue
        if c == "]":
            if bracket > 0:
                bracket -= 1
            mark()
            buf.append(c)
            i += 1
            continue

        # --- ordinary character ---
        mark()
        buf.append(c)
        i += 1

    flush()
    return records


# ---------------------------------------------------------------------------
# Bounded Tcl expansion
# ---------------------------------------------------------------------------

def _matching_bracket(s: str, start: int) -> Optional[int]:
    """Index of the ``]`` matching ``s[start] == '['``, or None."""
    depth = 0
    brace = 0
    i = start
    n = len(s)
    while i < n:
        c = s[i]
        if c == "\\":
            i += 2
            continue
        if c == "{":
            brace += 1
        elif c == "}" and brace:
            brace -= 1
        elif brace == 0:
            if c == "[":
                depth += 1
            elif c == "]":
                depth -= 1
                if depth == 0:
                    return i
        i += 1
    return None


def _parse_var_ref(s: str, i: int,
                   env: Dict[str, Optional[str]]) -> Tuple[Optional[str], int]:
    """Parse ``$name`` / ``${name}`` at ``s[i]``; returns (name, end index)."""
    n = len(s)
    j = i + 1
    if j < n and s[j] == "{":
        k = s.find("}", j + 1)
        if k < 0:
            return None, i
        return s[j + 1:k], k + 1
    m = _VAR_NAME.match(s, j)
    if not m:
        return None, i
    name = m.group(0)
    end = m.end()
    # Array element $name(idx): consumed only when the element is known,
    # otherwise ``(idx)`` stays literal - never invent a lookup key.
    if end < n and s[end] == "(":
        k = s.find(")", end + 1)
        if k > end:
            candidate = f"{name}({s[end + 1:k]})"
            if candidate in env:
                return candidate, k + 1
    return name, end


class _TclEvalError(Exception):
    """A bounded-Tcl evaluation that cannot complete safely.

    ``reason`` is the precise marker recorded on the command record (for
    example ``expr-division-by-zero`` or
    ``command-substitution-not-executed:set_scope``), so the support boundary
    stays actionable instead of saying only "unresolved".
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


_INT_LITERAL = re.compile(r"[+-]?(?:0[xX][0-9a-fA-F]+|[0-9]+)\Z")

_END_INDEX = re.compile(r"end\s*([+-])\s*([0-9]+)\Z")


def _parse_tcl_int(value: Optional[str]) -> Optional[int]:
    """Parse a Tcl integer literal (decimal or ``0x`` hex), or None."""
    if value is None:
        return None
    text = value.strip()
    if not _INT_LITERAL.match(text):
        return None
    try:
        if text.lstrip("+-")[:2].lower() == "0x":
            return int(text, 16)
        return int(text, 10)
    except ValueError:
        return None


def _cap_int(value: int) -> int:
    """Enforce the integer bit cap on an expression intermediate."""
    if value.bit_length() > MAX_EXPR_INT_BITS:
        raise _TclEvalError("expr-value-cap")
    return value


def _list_index(token: str, length: int) -> Optional[int]:
    """Resolve a Tcl list index (``N``, ``end``, ``end-N``, ``end+N``)."""
    text = token.strip()
    if text == "end":
        return length - 1
    m = _END_INDEX.match(text)
    if m:
        offset = int(m.group(2))
        return length - 1 + (offset if m.group(1) == "+" else -offset)
    if re.fullmatch(r"[+-]?[0-9]+", text):
        return int(text)
    return None


def _tcl_list_string(elements: Iterable[str]) -> str:
    """Canonical Tcl list spelling of ``elements`` (round-trips exactly).

    This lexer preserves backslash pairs verbatim, so the serializer only
    ever uses *grouping* (braces), never backslash escapes: an element that
    cannot be braced or written bare raises instead of being silently
    corrupted. A later :func:`split_tcl_list` reads back the same elements.
    """
    out: List[str] = []
    for element in elements:
        if element == "":
            out.append("{}")
        elif not any(ch.isspace() for ch in element) and \
                not any(ch in element for ch in "{}" + '"' + "\\"):
            out.append(element)
        elif "{" not in element and "}" not in element and "\\" not in element:
            out.append("{" + element + "}")
        else:
            raise _TclEvalError(
                f"list-element-not-representable:{element[:32]}")
    return " ".join(out)


# --- bounded integer expressions (expr / if conditions) --------------------

_EXPR_TOKEN = re.compile(
    r"\s*(?:"
    r"(?P<int>0[xX][0-9a-fA-F]+|[0-9]+)"
    r"|(?P<var>\$\{[A-Za-z0-9_:]+\}|\$[A-Za-z0-9_]+(?:::[A-Za-z0-9_]+)*)"
    r"|(?P<bool>(?i:true|false|yes|no|on|off))\b"
    r"|(?P<op><<|>>|<=|>=|==|!=|&&|\|\||[-+*/%()!~<>])"
    r")"
)


def _tokenize_expr(text: str) -> List[Tuple[str, str]]:
    tokens: List[Tuple[str, str]] = []
    i, n = 0, len(text)
    while i < n:
        if text[i].isspace():
            i += 1
            continue
        m = _EXPR_TOKEN.match(text, i)
        if m is None or m.end() <= i:
            raise _TclEvalError(f"expr-unsupported-token:{text[i:i + 8]}")
        for kind in ("int", "var", "bool", "op"):
            if m.group(kind) is not None:
                tokens.append((kind, m.group(kind)))
                break
        i = m.end()
    return tokens


class _ExprParser:
    """Recursive-descent parser for the bounded integer expression subset.

    Grammar (Tcl precedence, integers and booleans only)::

        expr           := or
        or             := and ( '||' and )*
        and            := equality ( '&&' equality )*
        equality       := comparison ( ('=='|'!=') comparison )*
        comparison     := additive ( ('<'|'<='|'>'|'>=') additive )*
        additive       := multiplicative ( ('+'|'-') multiplicative )*
        multiplicative := unary ( ('*'|'/'|'%') unary )*
        unary          := ('-'|'+'|'!'|'~') unary | primary
        primary        := INT | BOOL | '$' NAME | '(' expr ')'

    Produces an AST; :func:`_eval_expr_node` evaluates it. Parsing is bounded
    by :data:`MAX_EXPR_NODES`, evaluation by :data:`MAX_EXPR_INT_BITS`.
    Anything outside the grammar raises :class:`_TclEvalError`.
    """

    def __init__(self, tokens: List[Tuple[str, str]]) -> None:
        self.tokens = tokens
        self.pos = 0
        self.nodes = 0

    def _peek(self) -> Tuple[str, str]:
        return self.tokens[self.pos] if self.pos < len(self.tokens) else ("", "")

    def _take(self) -> Tuple[str, str]:
        tok = self._peek()
        self.pos += 1
        self.nodes += 1
        if self.nodes > MAX_EXPR_NODES:
            raise _TclEvalError("expr-node-cap")
        return tok

    def _match(self, *ops: str) -> bool:
        kind, val = self._peek()
        if kind == "op" and val in ops:
            self._take()
            return True
        return False

    def parse(self):
        node = self._or()
        if self.pos != len(self.tokens):
            raise _TclEvalError(f"expr-unexpected-token:{self._peek()[1]}")
        return node

    def _or(self):
        node = self._and()
        while self._match("||"):
            node = ("bin", "||", node, self._and())
        return node

    def _and(self):
        node = self._equality()
        while self._match("&&"):
            node = ("bin", "&&", node, self._equality())
        return node

    def _equality(self):
        node = self._comparison()
        while True:
            kind, val = self._peek()
            if kind == "op" and val in ("==", "!="):
                self._take()
                node = ("bin", val, node, self._comparison())
            else:
                return node

    def _comparison(self):
        node = self._additive()
        while True:
            kind, val = self._peek()
            if kind == "op" and val in ("<", "<=", ">", ">="):
                self._take()
                node = ("bin", val, node, self._additive())
            else:
                return node

    def _additive(self):
        node = self._multiplicative()
        while True:
            kind, val = self._peek()
            if kind == "op" and val in ("+", "-"):
                self._take()
                node = ("bin", val, node, self._multiplicative())
            else:
                return node

    def _multiplicative(self):
        node = self._unary()
        while True:
            kind, val = self._peek()
            if kind == "op" and val in ("*", "/", "%"):
                self._take()
                node = ("bin", val, node, self._unary())
            else:
                return node

    def _unary(self):
        kind, val = self._peek()
        if kind == "op" and val in ("-", "+", "!", "~"):
            self._take()
            return ("un", val, self._unary())
        return self._primary()

    def _primary(self):
        kind, val = self._take()
        if kind == "int":
            base = 16 if val[:2].lower() == "0x" else 10
            return ("int", int(val, base))
        if kind == "bool":
            return ("int", 0 if val.lower() in ("false", "no", "off") else 1)
        if kind == "var":
            return ("var", val[2:-1] if val.startswith("${") else val[1:])
        if kind == "op" and val == "(":
            node = self._or()
            if not self._match(")"):
                raise _TclEvalError("expr-unbalanced-parenthesis")
            return node
        raise _TclEvalError(
            f"expr-unexpected-token:{val or 'end-of-expression'}")


def _eval_expr_node(node, env: Dict[str, Optional[str]]) -> int:
    tag = node[0]
    if tag == "int":
        return node[1]
    if tag == "var":
        name = node[1]
        if name not in env:
            raise _TclEvalError(f"expr-undefined-variable:${name}")
        value = env[name]
        if value is None:
            raise _TclEvalError(f"expr-unresolved-variable:${name}")
        parsed = _parse_tcl_int(value)
        if parsed is None:
            raise _TclEvalError(f"expr-not-integer:${name}")
        return parsed
    if tag == "un":
        op = node[1]
        operand = _eval_expr_node(node[2], env)
        if op == "-":
            return _cap_int(-operand)
        if op == "+":
            return operand
        if op == "!":
            return 0 if operand else 1
        return _cap_int(~operand)
    op = node[1]
    left = _eval_expr_node(node[2], env)
    if op == "&&":
        return 1 if left and _eval_expr_node(node[3], env) else 0
    if op == "||":
        return 1 if left or _eval_expr_node(node[3], env) else 0
    right = _eval_expr_node(node[3], env)
    if op == "+":
        return _cap_int(left + right)
    if op == "-":
        return _cap_int(left - right)
    if op == "*":
        return _cap_int(left * right)
    if op in ("/", "%"):
        if right == 0:
            raise _TclEvalError("expr-division-by-zero")
        # Tcl integer division floors toward negative infinity, like Python.
        return left // right if op == "/" else left % right
    if op == "==":
        return 1 if left == right else 0
    if op == "!=":
        return 1 if left != right else 0
    if op == "<":
        return 1 if left < right else 0
    if op == "<=":
        return 1 if left <= right else 0
    if op == ">":
        return 1 if left > right else 0
    if op == ">=":
        return 1 if left >= right else 0
    raise _TclEvalError(f"expr-unsupported-operator:{op}")


def _eval_expr(text: str, env: Dict[str, Optional[str]]) -> int:
    """Evaluate one bounded integer expression, or raise the reason."""
    if len(text) > MAX_EXPR_LENGTH:
        raise _TclEvalError("expr-length-cap")
    return _eval_expr_node(_ExprParser(_tokenize_expr(text)).parse(), env)



def _mark(rec: CommandRecord, markers: Iterable[str],
          unresolved_words: Iterable[int] = ()) -> CommandRecord:
    return CommandRecord(
        text=rec.text, file=rec.file, line=rec.line,
        unresolved=tuple(markers), unresolved_words=tuple(unresolved_words),
    )


class _TclExpander:
    """Deterministic interpreter for the bounded Tcl subset.

    Supports ``set``/``unset``/``incr``, variable substitution
    (``$NAME`` / ``${NAME}`` / ``$NAME(idx)``), ``foreach VAR LIST {body}``,
    ``if {cond} {body} ?elseif ...? ?else {body}?`` and ``[...]`` command
    substitution for a pure Tcl command subset (:data:`_SUBST_COMMANDS`).
    ``set_scope`` - both as a record and inside ``[...]`` - is tracked as the
    current scope (see the module docstring). Everything else is preserved
    verbatim and marked. No ``exec``, ``source``, ``proc``, file/network access
    or unbounded loop is ever evaluated.
    """

    def __init__(self, initial_scope: str = ".") -> None:
        self.env: Dict[str, Optional[str]] = {}
        self.budget = MAX_EXPANDED_RECORDS
        self.char_budget = MAX_EXPANDED_CHARS
        #: The scope the file starts in (the scope it is loaded into).
        self.scope: str = normalize_scope(initial_scope)
        #: Scope changes requested by ``[set_scope ...]`` substitutions, in
        #: evaluation order. ``_expand_one`` drains them into injected
        #: ``set_scope`` records before the record that contains them.
        self.pending_scopes: List[str] = []

    def expand(self, records: List[CommandRecord], depth: int = 0) -> List[CommandRecord]:
        out: List[CommandRecord] = []
        for rec in records:
            if self.budget <= 0 or self.char_budget <= 0:
                out.append(_mark(rec, ("expansion-budget-exhausted",)))
                break
            self.budget -= 1
            self.char_budget -= len(rec.text)
            out.extend(self._expand_one(rec, depth))
        return out

    def _expand_one(self, rec: CommandRecord, depth: int) -> List[CommandRecord]:
        """Expand one record, materializing any scope changes it requested.

        ``[set_scope X]`` inside the record updated the tracked scope while
        the record was being substituted; the model builder must see that
        change *before* the record that contains it, so it is emitted as an
        injected ``set_scope X`` record with the same provenance.
        """
        mark = len(self.pending_scopes)
        out = self._expand_inner(rec, depth)
        injected = self.pending_scopes[mark:]
        del self.pending_scopes[mark:]
        if not injected:
            return out
        # Injected records are real output: charge them to the expansion
        # budget so a pathological file cannot double it for free.
        self.budget -= len(injected)
        prefix = [
            CommandRecord(text=f"set_scope {_scope_word(scope)}",
                          file=rec.file, line=rec.line)
            for scope in injected
        ]
        return prefix + out

    def _expand_inner(self, rec: CommandRecord,
                      depth: int) -> List[CommandRecord]:
        words = _lex_words(rec.text)
        if not words:
            return [rec]
        cmd = words[0].value
        if cmd == "set":
            return [self._do_set(rec, words, depth)]
        if cmd == "unset":
            for w in words[1:]:
                self.env.pop(w.value, None)
            return [rec]
        if cmd == "incr":
            return [self._do_incr(rec, words, depth)]
        if cmd == "foreach":
            return self._do_foreach(rec, words, depth)
        if cmd == "if":
            return self._do_if(rec, words, depth)
        if cmd == "set_scope":
            return [self._do_set_scope(rec, words, depth)]

        markers: List[str] = []
        unresolved_words: List[int] = []
        if cmd in _UNSUPPORTED_TCL:
            markers.append(f"tcl-construct-not-executed:{cmd}")
        rendered: List[str] = []
        for idx, w in enumerate(words):
            if w.kind == "brace":
                # Braces suppress substitution in Tcl.
                rendered.append(w.raw)
                continue
            val, ok = self._subst_text(w.value, markers, depth)
            if not ok:
                unresolved_words.append(idx)
            if w.kind == "quote":
                rendered.append('"' + val + '"')
            elif any(ch.isspace() for ch in val) and \
                    not (val.startswith("{") and val.endswith("}")):
                # A Tcl word is one argument even when a variable expands to
                # a value containing spaces. Re-group it so the downstream
                # tokenizer keeps the same word boundary (`-ports $L` where
                # L="{a b}" must stay one argument, then be read as a list).
                if "{" in val or "}" in val:
                    rendered.append('"' + val.replace('"', '\\"') + '"')
                else:
                    rendered.append("{" + val + "}")
            else:
                rendered.append(val)
        text = " ".join(rendered)
        if not markers and not unresolved_words:
            return [CommandRecord(text=text, file=rec.file, line=rec.line)]
        return [CommandRecord(text=text, file=rec.file, line=rec.line,
                              unresolved=tuple(markers),
                              unresolved_words=tuple(unresolved_words))]

    # -- substitution -------------------------------------------------------

    def _subst_text(self, s: str, markers: List[str],
                    depth: int = 0) -> Tuple[str, bool]:
        """Substitute variables and ``[...]`` commands in one Tcl word value.

        Returns ``(text, ok)``. ``ok`` is False when a variable or a command
        substitution could not be resolved statically; the original spelling
        is kept and a precise marker appended, never guessed.
        """
        out: List[str] = []
        i, n = 0, len(s)
        ok = True
        while i < n:
            c = s[i]
            if c == "\\" and i + 1 < n:
                out.append(s[i:i + 2])
                i += 2
                continue
            if c == "$":
                name, end = _parse_var_ref(s, i, self.env)
                if name is None:
                    out.append(c)
                    i += 1
                    continue
                if name in self.env:
                    val = self.env[name]
                    if val is None:
                        markers.append(f"unresolved-variable:${name}")
                        ok = False
                        out.append(s[i:end])
                    else:
                        out.append(val)
                else:
                    markers.append(f"undefined-variable:${name}")
                    ok = False
                    out.append(s[i:end])
                i = end
                continue
            if c == "[":
                end = _matching_bracket(s, i)
                if end is not None and _BRACKET_COMMAND.match(s[i + 1:end]):
                    before = len(markers)
                    value = self._eval_substitution(s[i + 1:end], markers,
                                                    depth + 1)
                    if value is None:
                        ok = False
                        if len(markers) == before:
                            first = s[i + 1:end].strip().split(None, 1)
                            markers.append(
                                "command-substitution-not-executed:"
                                + (first[0] if first else "empty"))
                        out.append(s[i:end + 1])
                    else:
                        out.append(value)
                    i = end + 1
                    continue
            out.append(c)
            i += 1
        return "".join(out), ok

    def _eval_substitution(self, inner: str, markers: List[str],
                           depth: int) -> Optional[str]:
        """Evaluate one ``[...]`` command; None (with a marker) when unsafe.

        Only the pure Tcl command subset in :data:`_SUBST_COMMANDS` runs.
        ``set_scope`` is the one UPF command modelled: it changes the tracked
        scope and yields the previous one (the AnyCore save/restore idiom).
        Every other UPF command is never executed: IEEE 1801 does not define
        its return value, so resolving it would be guessing.
        """
        if depth > MAX_EXPANSION_DEPTH:
            markers.append("command-substitution-depth-cap")
            return None
        words = _lex_words(inner)
        if not words:
            markers.append("command-substitution-empty")
            return None
        cmd = words[0].value
        if cmd == "set_scope":
            return self._eval_set_scope(words[1:], markers, depth)
        if cmd not in _SUBST_COMMANDS:
            markers.append(f"command-substitution-not-executed:{cmd}")
            return None
        argv: List[str] = []
        for w in words[1:]:
            if w.kind == "brace":
                argv.append(w.value)
                continue
            val, ok = self._subst_text(w.value, markers, depth)
            if not ok:
                return None
            argv.append(val)
        try:
            result = self._run_command(cmd, argv)
        except _TclEvalError as exc:
            markers.append(exc.reason)
            return None
        if len(result) > MAX_VARIABLE_LENGTH:
            markers.append("command-substitution-value-cap")
            return None
        return result

    def _eval_set_scope(self, words: List[_Word], markers: List[str],
                        depth: int) -> Optional[str]:
        """``[set_scope X]``: enter ``X``, yield the previous scope.

        The argument is substituted first (so ``[set_scope $s]`` and
        ``[set_scope [lindex $list 0]]`` work); an argument that cannot be
        resolved leaves the substitution unresolved instead of guessing a
        scope. The scope change is queued as an injected record.
        """
        argv: List[str] = []
        for w in words:
            if w.kind == "brace":
                argv.append(w.value)
                continue
            val, ok = self._subst_text(w.value, markers, depth)
            if not ok:
                markers.append("set-scope-argument-unresolved")
                return None
            argv.append(val)
        if len(argv) > 1:
            markers.append("set-scope-extra-arguments")
            return None
        previous = self.scope
        target = argv[0] if argv else "."
        self.scope = scope_transition(previous, target)
        self.pending_scopes.append(self.scope)
        return previous

    def _run_command(self, cmd: str, argv: List[str]) -> str:
        handler = getattr(self, "_cmd_" + cmd, None)
        if handler is None:
            raise _TclEvalError(f"command-substitution-not-executed:{cmd}")
        return handler(argv)

    def _assign(self, name: str, value: str) -> str:
        if len(value) > MAX_VARIABLE_LENGTH:
            self.env[name] = None
            raise _TclEvalError("variable-value-cap")
        self.env[name] = value
        return value

    # -- pure Tcl commands usable inside [ ... ] ----------------------------

    def _cmd_set(self, argv: List[str]) -> str:
        if len(argv) == 1:
            name = argv[0]
            if name not in self.env:
                raise _TclEvalError(f"undefined-variable:${name}")
            value = self.env[name]
            if value is None:
                raise _TclEvalError(f"unresolved-variable:${name}")
            return value
        if len(argv) == 2:
            return self._assign(argv[0], argv[1])
        raise _TclEvalError("set-wrong-args")

    def _cmd_incr(self, argv: List[str]) -> str:
        if len(argv) not in (1, 2):
            raise _TclEvalError("incr-wrong-args")
        name = argv[0]
        if name in self.env and self.env[name] is None:
            raise _TclEvalError(f"unresolved-variable:${name}")
        # Tcl: an undefined variable starts at 0.
        current = _parse_tcl_int(self.env.get(name, "0"))
        if current is None:
            raise _TclEvalError(f"incr-not-integer:${name}")
        amount = 1
        if len(argv) == 2:
            amount = _parse_tcl_int(argv[1])
            if amount is None:
                raise _TclEvalError(f"incr-not-integer:{argv[1]}")
        return self._assign(name, str(_cap_int(current + amount)))

    def _cmd_expr(self, argv: List[str]) -> str:
        return str(_eval_expr(" ".join(argv), self.env))

    def _cmd_llength(self, argv: List[str]) -> str:
        if len(argv) != 1:
            raise _TclEvalError("llength-wrong-args")
        return str(len(split_tcl_list(argv[0])))

    def _cmd_lindex(self, argv: List[str]) -> str:
        if not argv:
            raise _TclEvalError("lindex-wrong-args")
        current = argv[0]
        for token in argv[1:]:
            elements = split_tcl_list(current)
            pos = _list_index(token, len(elements))
            if pos is None:
                raise _TclEvalError(f"lindex-index-not-integer:{token}")
            current = elements[pos] if 0 <= pos < len(elements) else ""
        return current

    def _cmd_lrange(self, argv: List[str]) -> str:
        if len(argv) != 3:
            raise _TclEvalError("lrange-wrong-args")
        elements = split_tcl_list(argv[0])
        first = _list_index(argv[1], len(elements))
        last = _list_index(argv[2], len(elements))
        if first is None:
            raise _TclEvalError(f"lrange-index-not-integer:{argv[1]}")
        if last is None:
            raise _TclEvalError(f"lrange-index-not-integer:{argv[2]}")
        first = max(first, 0)
        last = min(last, len(elements) - 1)
        if first > last:
            return ""
        return _tcl_list_string(elements[first:last + 1])

    def _cmd_lreverse(self, argv: List[str]) -> str:
        if len(argv) != 1:
            raise _TclEvalError("lreverse-wrong-args")
        return _tcl_list_string(list(reversed(split_tcl_list(argv[0]))))

    def _cmd_lsort(self, argv: List[str]) -> str:
        if len(argv) != 1:
            raise _TclEvalError(
                f"lsort-options-not-supported:{argv[1] if len(argv) > 1 else ''}")
        return _tcl_list_string(sorted(split_tcl_list(argv[0])))

    def _cmd_join(self, argv: List[str]) -> str:
        if len(argv) not in (1, 2):
            raise _TclEvalError("join-wrong-args")
        separator = argv[1] if len(argv) == 2 else " "
        return separator.join(split_tcl_list(argv[0]))

    def _cmd_split(self, argv: List[str]) -> str:
        if len(argv) not in (1, 2):
            raise _TclEvalError("split-wrong-args")
        text = argv[0]
        separators = argv[1] if len(argv) == 2 else " \t\n\r"
        if separators == "":
            return _tcl_list_string(list(text))
        return _tcl_list_string(re.split("[" + re.escape(separators) + "]", text))

    def _cmd_concat(self, argv: List[str]) -> str:
        return " ".join(arg.strip() for arg in argv if arg.strip())

    def _cmd_list(self, argv: List[str]) -> str:
        return _tcl_list_string(argv)

    def _cmd_string(self, argv: List[str]) -> str:
        if not argv:
            raise _TclEvalError("string-wrong-args")
        sub, args = argv[0], argv[1:]
        if sub not in _STRING_SUBCOMMANDS:
            raise _TclEvalError(f"string-subcommand-not-executed:{sub}")
        if sub == "length":
            if len(args) != 1:
                raise _TclEvalError("string-length-wrong-args")
            return str(len(args[0]))
        if sub == "range":
            if len(args) != 3:
                raise _TclEvalError("string-range-wrong-args")
            text = args[0]
            first = _list_index(args[1], len(text))
            last = _list_index(args[2], len(text))
            if first is None:
                raise _TclEvalError(f"string-range-index-not-integer:{args[1]}")
            if last is None:
                raise _TclEvalError(f"string-range-index-not-integer:{args[2]}")
            first = max(first, 0)
            last = min(last, len(text) - 1)
            return text[first:last + 1] if first <= last else ""
        if sub in ("tolower", "toupper"):
            if len(args) != 1:
                raise _TclEvalError(f"string-{sub}-wrong-args")
            return args[0].lower() if sub == "tolower" else args[0].upper()
        if sub in ("trim", "trimleft", "trimright"):
            if len(args) not in (1, 2):
                raise _TclEvalError(f"string-{sub}-wrong-args")
            chars = args[1] if len(args) == 2 else None
            if sub == "trim":
                return args[0].strip(chars)
            if sub == "trimleft":
                return args[0].lstrip(chars)
            return args[0].rstrip(chars)
        # equal / compare
        if len(args) != 2:
            raise _TclEvalError(f"string-{sub}-wrong-args")
        if sub == "equal":
            return "1" if args[0] == args[1] else "0"
        if args[0] == args[1]:
            return "0"
        return "-1" if args[0] < args[1] else "1"

    # -- top-level commands -------------------------------------------------

    def _do_set_scope(self, rec: CommandRecord, words: List[_Word],
                      depth: int = 0) -> CommandRecord:
        """Track a top-level ``set_scope`` so later substitutions see it.

        The record itself is kept (the model builder applies the same change
        through the shared :func:`scope_transition`); this only keeps the
        expander's scope variable in step with the command stream.
        """
        markers: List[str] = []
        argv: List[str] = []
        for idx, w in enumerate(words[1:], start=1):
            if w.kind == "brace":
                argv.append(w.value)
                continue
            val, ok = self._subst_text(w.value, markers, depth)
            if not ok:
                return _mark(rec, markers, (idx,))
            argv.append(val)
        self.scope = scope_transition(self.scope, argv[0] if argv else ".")
        if markers:
            return _mark(rec, markers)
        parts = ["set_scope"] + [_scope_word(a) for a in argv]
        return CommandRecord(text=" ".join(parts), file=rec.file,
                             line=rec.line)

    def _do_set(self, rec: CommandRecord, words: List[_Word],
                depth: int = 0) -> CommandRecord:
        markers: List[str] = []
        unresolved_words: List[int] = []
        if len(words) < 2:
            return rec
        name_val, ok = self._subst_text(words[1].value, markers, depth)
        if not ok:
            return _mark(rec, markers, (1,))
        name = name_val
        if len(words) == 2:
            # `set x` reads x; nothing to model, but an unresolved read is real.
            if name in self.env:
                if self.env[name] is None:
                    markers.append(f"unresolved-variable:${name}")
            else:
                markers.append(f"undefined-variable:${name}")
            return _mark(rec, markers)
        values: List[str] = []
        for idx, w in enumerate(words[2:], start=2):
            if w.kind == "brace":
                values.append(w.value)
                continue
            val, ok = self._subst_text(w.value, markers, depth)
            if not ok:
                unresolved_words.append(idx)
            values.append(val)
        if unresolved_words:
            self.env[name] = None
        else:
            value = " ".join(values)
            if len(value) > MAX_VARIABLE_LENGTH:
                # A variable that grew past the cap is not safe to substitute:
                # mark it unresolved instead of carrying a huge string.
                self.env[name] = None
                markers.append("variable-value-cap")
            else:
                self.env[name] = value
        return _mark(rec, markers, unresolved_words)

    def _do_incr(self, rec: CommandRecord, words: List[_Word],
                 depth: int) -> CommandRecord:
        markers: List[str] = []
        argv: List[str] = []
        for idx, w in enumerate(words[1:], start=1):
            if w.kind == "brace":
                argv.append(w.value)
                continue
            val, ok = self._subst_text(w.value, markers, depth)
            if not ok:
                return _mark(rec, markers, (idx,))
            argv.append(val)
        try:
            self._cmd_incr(argv)
        except _TclEvalError as exc:
            markers.append(exc.reason)
        return _mark(rec, markers)

    def _do_if(self, rec: CommandRecord, words: List[_Word],
               depth: int) -> List[CommandRecord]:
        if depth >= MAX_EXPANSION_DEPTH:
            return [_mark(rec, ("if-depth-cap",))]
        i = 1
        while i < len(words):
            word = words[i]
            if word.kind != "brace" and word.value == "else":
                i += 1
                if i >= len(words):
                    return [_mark(rec, ("if-missing-body",))]
                body = words[i]
                if body.kind != "brace":
                    return [_mark(rec, ("if-body-not-literal",))]
                return self.expand(self._body_records(rec, body), depth + 1)
            if word.kind != "brace" and word.value == "elseif":
                i += 1
                if i >= len(words):
                    return [_mark(rec, ("if-missing-condition",))]
                word = words[i]
            condition = word
            i += 1
            if i < len(words) and words[i].kind != "brace" \
                    and words[i].value == "then":
                i += 1
            if i >= len(words):
                return [_mark(rec, ("if-missing-body",))]
            body = words[i]
            i += 1
            markers: List[str] = []
            value = self._eval_condition(condition, markers, depth + 1)
            if value is None:
                return [_mark(rec, tuple(markers) or ("if-condition-unresolved",))]
            if value:
                if body.kind != "brace":
                    return [_mark(rec, ("if-body-not-literal",))]
                return [rec] + self.expand(self._body_records(rec, body),
                                           depth + 1)
        return [rec]

    def _eval_condition(self, word: _Word, markers: List[str],
                        depth: int) -> Optional[int]:
        # Tcl's ``if`` hands the condition to ``expr``, which performs its own
        # substitution - so even a braced condition may contain ``$var`` or a
        # ``[command]``. Substituting first resolves ``if {[llength $L] > 2}``;
        # a failed substitution stays literal and ``expr`` reports it too.
        text, _ok = self._subst_text(word.value, markers, depth)
        try:
            return _eval_expr(text, self.env)
        except _TclEvalError as exc:
            markers.append(exc.reason)
            return None

    def _body_records(self, rec: CommandRecord,
                      body: _Word) -> List[CommandRecord]:
        records = _lex_commands(body.value, rec.file)
        return [
            CommandRecord(text=r.text, file=r.file, line=rec.line + r.line - 1)
            for r in records
        ]

    def _do_foreach(self, rec: CommandRecord, words: List[_Word],
                    depth: int) -> List[CommandRecord]:
        if depth >= MAX_EXPANSION_DEPTH:
            return [_mark(rec, ("foreach-depth-cap",))]
        if len(words) < 4 or (len(words) - 2) % 2 != 0:
            return [_mark(rec, ("foreach-unparsed",))]
        body = words[-1]
        pairs = words[1:-1]
        if body.kind != "brace":
            return [_mark(rec, ("foreach-body-not-literal",))]

        # Each (varlist, list) pair iterates in parallel; a varlist with N
        # names consumes N elements per iteration (Tcl foreach semantics).
        groups: List[Tuple[List[str], List[str]]] = []
        for k in range(0, len(pairs), 2):
            var_names = split_tcl_list(pairs[k].value)
            if not var_names:
                return [_mark(rec, ("foreach-empty-varlist",))]
            if pairs[k + 1].kind == "brace":
                # Braces suppress substitution: the list is literal.
                val, ok = pairs[k + 1].value, True
            else:
                val, ok = self._subst_text(pairs[k + 1].value, [], depth)
            if not ok:
                return [_mark(rec, ("foreach-list-unresolved",))]
            groups.append((var_names, split_tcl_list(val)))

        need = max((-(len(items) // -len(names))  # ceil division
                    for names, items in groups), default=0)
        iterations = min(need, MAX_FOREACH_ITERATIONS)
        markers: Tuple[str, ...] = ()
        if need > MAX_FOREACH_ITERATIONS:
            markers = ("foreach-iteration-cap:%d" % MAX_FOREACH_ITERATIONS,)

        body_records = self._body_records(rec, body)

        out: List[CommandRecord] = [
            CommandRecord(text=rec.text, file=rec.file, line=rec.line,
                          unresolved=markers)
        ]
        all_vars = [v for names, _ in groups for v in names]
        sentinel = object()
        saved = {v: self.env.get(v, sentinel) for v in all_vars}
        for it in range(iterations):
            if self.budget <= 0:
                out.append(_mark(rec, ("expansion-budget-exhausted",)))
                break
            for names, items in groups:
                span = len(names)
                for j, v in enumerate(names):
                    pos = it * span + j
                    self.env[v] = items[pos] if pos < len(items) else ""
            out.extend(self.expand(body_records, depth + 1))
        for v, old in saved.items():
            if old is sentinel:
                self.env.pop(v, None)
            else:
                self.env[v] = old
        return out


def _expand_tcl(records: List[CommandRecord],
                initial_scope: str = ".") -> List[CommandRecord]:
    """Interpret the bounded Tcl subset over one file's command stream."""
    return _TclExpander(initial_scope).expand(records)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def preprocess(text: str, file: str = "<string>",
               initial_scope: Optional[str] = None) -> List[CommandRecord]:
    """Split UPF/Tcl text into command records and expand the Tcl subset.

    Lexical splitting (comments, continuations, brace/bracket/quote state) is
    followed by the bounded Tcl expansion described in the module docstring.
    Each emitted record carries its first physical line as provenance.

    ``initial_scope`` is the scope the file is loaded into (the project
    manifest knows it). It seeds the expander's scope tracking and is attached
    to the first record, so the model builder starts the file in the same
    scope. ``None`` keeps the historical behavior (a file starts at the top
    scope or at the scope a preceding ``load_upf -scope`` established).
    """
    records = _expand_tcl(_lex_commands(text, file), initial_scope or ".")
    if initial_scope is not None and records:
        records[0] = replace(records[0],
                             initial_scope=normalize_scope(initial_scope))
    return records


def preprocess_file(path: str | Path,
                    initial_scope: Optional[str] = None) -> List[CommandRecord]:
    """Preprocess a single .upf file into command records.

    Decoding is strict on purpose. ``errors="replace"`` used to turn an
    undecodable byte into U+FFFD, which is invisible in the output: a domain
    named ``PD_caf\xe9`` became ``PD_caf�`` in the model and could then never
    match its own references, manufacturing false UPF-024/025 findings against
    a file that was merely saved in the wrong encoding. For a signoff artifact
    a wrong verdict is worse than no verdict, so the mis-decode is raised with
    the file and offset instead of being papered over.
    """
    p = Path(path)
    data = p.read_bytes()
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(
            f"{p}: not valid UTF-8 at byte {exc.start} "
            f"({exc.reason}); re-save the file as UTF-8"
        ) from exc
    return preprocess(text, str(p), initial_scope=initial_scope)


def preprocess_many(paths: Iterable[str | Path],
                    initial_scopes: Optional[Iterable[str]] = None
                    ) -> List[CommandRecord]:
    """Preprocess multiple files in load order into one command stream.

    ``initial_scopes`` optionally gives one initial scope per path (parallel
    to ``paths``): the scope the file is loaded into. The same file listed
    twice with two scopes is processed twice - a module instantiated at two
    scopes needs its power intent at both. Without it, files keep the
    historical behavior (scope is per-file state, seeded by
    ``load_upf -scope`` records seen earlier in the stream).
    """
    scopes: List[str] = list(initial_scopes) if initial_scopes is not None else []
    records: List[CommandRecord] = []
    for index, path in enumerate(paths):
        scope = scopes[index] if index < len(scopes) else None
        records.extend(preprocess_file(path, initial_scope=scope))
    return records


__all__ = [
    "CommandRecord",
    "MAX_EXPANDED_CHARS",
    "MAX_EXPANDED_RECORDS",
    "MAX_EXPANSION_DEPTH",
    "MAX_EXPR_INT_BITS",
    "MAX_EXPR_LENGTH",
    "MAX_EXPR_NODES",
    "MAX_FOREACH_ITERATIONS",
    "MAX_VARIABLE_LENGTH",
    "normalize_scope",
    "preprocess",
    "preprocess_file",
    "preprocess_many",
    "scope_transition",
    "split_tcl_list",
    "tcl_list_elements",
    "tcl_raw_words",
    "tcl_words",
]
