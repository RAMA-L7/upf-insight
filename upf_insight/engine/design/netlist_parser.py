"""Pragmatic structural Verilog/SystemVerilog parsing into a DesignContext.

UPF-Insight v1 ships no netlist parser; this module adds a stdlib-only,
deterministic reader for *structural* HDL (ports, nets, instances, hierarchy)
so design-aware rules can run against a real ``.v/.sv`` file instead of
requiring a hand-written JSON snapshot.

Scope and honesty boundary:

- supports ``module ... endmodule`` (ANSI and non-ANSI port styles),
  ``macromodule``, and instance declarations with optional parameter
  overrides (``mod #(...) u (...);``), instance arrays (``u [3:0] (...)``),
  named and positional connections, and ``.*`` implicit connections when the
  child module's ports are known;
- expands buses into per-bit names (plus the base name) when the range is a
  numeric literal; a parameter/macro width is kept as the base name only,
  because the parser does not elaborate parameters;
- runs a bounded preprocessor instead of just blanking directives:
  ``ifdef/ifndef/elsif/else/endif`` are evaluated from macros defined earlier
  in the same source plus an optional ``defines=`` argument. When a
  conditional references a macro that is unknown at that point, both
  branches are kept (union semantics) and reported, because the macro may
  come from an include that was not expanded. Object-like macros
  (``define NAME value``) are expanded with a bounded number of passes;
  function-like macros are left unexpanded and reported. ``include is
  expanded only from allowed directories (the including file's directory for
  :func:`parse_verilog`, plus optional ``include_dirs``) with a depth cap and
  a visited set - never outside those directories;
- follows labelled ``begin ... end`` blocks (including generate loops) as
  hierarchy segments, but does NOT unroll generate loops: ``INST_LOOP[0]``
  and ``INST_LOOP[1]`` collapse to the single scope ``INST_LOOP`` (unrolling
  would need per-iteration instance renaming and would break the documented
  index-normalization contract that UPF element matching relies on);
- detects sequential content heuristically (flop-like module names or
  ``always @(posedge|negedge ...)`` / ``always_ff`` blocks);
- masks and reports non-structural ``interface``/``package``/``program``
  units, and records remaining unsupported constructs as issues instead of
  dropping them silently: unexpanded macro references and duplicate module
  definitions;
- never raises on malformed input - problems are returned as issues.

Richer information lives alongside the flat view:

- ``context.port_directions``: ``{port_name: "input"|"output"|"inout"|"unknown"}``
  (root ports; a plain attribute consumed via ``getattr``);
- ``context.children``: ``{parent_scope_path: [child_instance_names]}``;
- ``context.scoped_instances``: ``{hierarchical_path: Instance}`` so two
  instances of the same block under different parents stay distinct;
- ``context.ports_by_module``: every module's bus-expanded ports;
- ``context.scoped_signals``: ``{scope_path: {signal: {driver, receivers}}}``.

Hierarchical paths start at the root module name (``soc_top/u_cpu/u_alu``)
and a child path is ``parent + "/" + name``; labelled blocks add a segment
(``soc_top/u_gen/INST_LOOP/ram_instance``). Recursive module instantiation is
cut off (a module never expands inside itself) and expansion is capped, so
malformed or pathological input cannot recurse forever. Everything is sorted
before returning, so parsing is deterministic.
"""

from __future__ import annotations

import bisect
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

from .design_context import DesignContext, Instance

__all__ = ["parse_verilog", "parse_verilog_text", "load_design"]

VERILOG_EXTENSIONS = (".v", ".sv", ".vh")

_SEQ_HINTS = (
    "dff", "dfx", "_df", "sdf", "sdff", "dfr", "dfs", "fd", "cnf",
    "latch", "dlatch", "rff", "srff", "jkff", "tff", "ret_ff", "_ff",
)

_PG_PIN_RE = re.compile(
    r"^(vdd|vddpe|vddce|vcca|vcc|vpp|vss|vsso|gnd|vnw|vpw)$", re.IGNORECASE
)
_NUMERIC_RANGE_RE = re.compile(r"\[\s*(-?\d+)\s*:\s*(-?\d+)\s*\]")
# Any bracketed range, including parameter/macro widths like [WIDTH-1:0].
_RANGE_RE = re.compile(r"\[[^\[\]]*\]")
_DIRECTION_RE = re.compile(r"^(input|output|inout)\b")
_NET_DECL_RE = re.compile(
    r"^(wire|reg|logic|tri|tri0|tri1|wand|wor|uwire|bit|var|supply0|supply1)\b")
_ASSIGN_RE = re.compile(r"^assign\b")
_IDENT_RE = re.compile(r"^[A-Za-z_]\w*$")
_LEADING_IDENT_RE = re.compile(r"^([A-Za-z_]\w*)\s*")
_CONNECTION_RE = re.compile(r"\.\s*([A-Za-z_]\w*)\s*\(")
_MODULE_KEYWORD_RE = re.compile(r"\b(module|macromodule)\b(?!\w)")
_ENDMODULE_KEYWORD_RE = re.compile(r"\bendmodule\b(?!\w)")
_ALWAYS_EDGE_RE = re.compile(
    r"\balways(?:_ff|_comb|_latch)?\b\s*@?\s*\([^;{}]*?\b(posedge|negedge)\b")
_MACRO_TOKEN_RE = re.compile(r"`[A-Za-z_]\w*")
_PKG_QUALIFIER_RE = re.compile(r"\b[A-Za-z_]\w*\s*::\s*")
_BASED_LITERAL_RE = re.compile(r"\d*\s*'[sS]?[bBoOdDhH]\s*[0-9a-fA-FxXzZ_?]+")
_LEADING_REF_RE = re.compile(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*")
_ATTR_RE = re.compile(r"^\(\*.*?\*\)\s*", re.DOTALL)

# Declaration noise that is not a port/net name.
_DECL_KEYWORDS_RE = re.compile(
    r"\b(reg|wire|logic|signed|unsigned|supply0|supply1|var|bit|tri|tri0|"
    r"tri1|wand|wor|uwire|integer|genvar|const|static|automatic|interconnect)\b")

_RESERVED = {
    "assign", "always", "always_ff", "always_comb", "always_latch", "initial",
    "final", "if", "else", "case", "casex", "casez", "endcase", "begin", "end",
    "for", "foreach", "forever", "while", "repeat", "wait", "posedge",
    "negedge", "or", "and", "not", "buf", "xor", "xnor", "nand", "nor", "bufif0",
    "bufif1", "notif0", "notif1", "nmos", "pmos", "cmos", "rpmos", "rnmos",
    "rcmos", "tran", "tranif0", "tranif1", "rtran", "rtranif0", "rtranif1",
    "pullup", "pulldown", "generate", "endgenerate", "function", "endfunction",
    "task", "endtask", "module", "endmodule", "macromodule", "parameter",
    "localparam", "defparam", "integer", "real", "realtime", "time", "genvar",
    "input", "output", "inout", "wire", "reg", "logic", "tri", "tri0", "tri1",
    "supply0", "supply1", "default", "disable", "deassign", "force",
    "release", "fork", "join", "join_any", "join_none", "specify",
    "endspecify", "primitive", "endprimitive", "config", "endconfig",
    "interface", "endinterface", "modport", "clocking", "endclocking",
    "package", "endpackage", "import", "export", "program", "endprogram",
    "class", "endclass", "virtual", "typedef", "struct", "union", "enum",
    "packed", "assert", "assume", "cover", "restrict", "expect", "property",
    "endproperty", "sequence", "endsequence", "covergroup", "endgroup",
    "rand", "randc", "constraint", "extends", "implements", "pure", "extern",
    "context", "super", "this", "new", "null", "ref", "const", "static",
    "automatic", "unique", "priority", "inside", "with", "matches", "tagged",
    "void", "type", "signed", "unsigned", "bit", "byte", "shortint", "int",
    "longint", "string", "chandle", "event", "semaphore", "mailbox", "process",
    "checker", "endchecker", "bind", "let", "alias", "global", "var",
    "interconnect", "nettype", "lifetime", "wait_order", "std", "return",
    "break", "continue", "do", "iff", "wildcard", "edge", "set", "reset",
}

_MAX_EXPANDED_BITS = 4096
_MAX_HIERARCHY_DEPTH = 64
_MAX_HIERARCHY_SCOPES = 100_000


# ---------------------------------------------------------------------------
# Lexical helpers
# ---------------------------------------------------------------------------

def _looks_sequential(module_name: str,
                      extra_cells: Optional[set] = None) -> bool:
    low = module_name.lower()
    if extra_cells and low in extra_cells:
        return True
    return any(hint in low for hint in _SEQ_HINTS)


def _blank_segment(out: List[str], segment: str) -> None:
    for ch in segment:
        out.append(ch if ch == "\n" else " ")


def _strip_comments(text: str, keep_strings: bool = False) -> str:
    """Blank comments (and optionally string literals), preserving offsets.

    The preprocessor needs string literals intact to read ``include "file"``
    arguments, so it asks for ``keep_strings=True`` and blanks them afterwards
    via :func:`_blank_strings`.
    """
    out: List[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "/":
            j = text.find("\n", i)
            if j == -1:
                j = n
            _blank_segment(out, text[i:j])
            i = j
        elif ch == "/" and nxt == "*":
            j = text.find("*/", i + 2)
            end = n if j == -1 else j + 2
            _blank_segment(out, text[i:end])
            i = end
        elif ch == '"':
            j = i + 1
            while j < n and text[j] != '"':
                if text[j] == "\\" and j + 1 < n:
                    j += 1
                j += 1
            segment = text[i:min(j + 1, n)]
            if keep_strings:
                out.append(segment)
            else:
                _blank_segment(out, segment)
            i = j + 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _blank_strings(text: str) -> str:
    """Blank string literals (after the preprocessor has read them)."""
    return _strip_comments(text, keep_strings=False) if '"' in text else text


def _line_of(clean: str, index: int) -> int:
    return clean.count("\n", 0, index) + 1


def _extract_group(s: str, open_idx: int) -> Optional[Tuple[str, int]]:
    """Return ``(inner, close_idx)`` for the balanced group at open_idx."""
    pairs = {"(": ")", "{": "}", "[": "]"}
    if open_idx >= len(s) or s[open_idx] not in pairs:
        return None
    opening = s[open_idx]
    closing = pairs[opening]
    depth = 0
    for i in range(open_idx, len(s)):
        ch = s[i]
        if ch == opening:
            depth += 1
        elif ch == closing:
            depth -= 1
            if depth == 0:
                return s[open_idx + 1:i], i
    return None


def _extract_balanced(s: str, open_idx: int) -> Optional[Tuple[str, int]]:
    """Paren-specific alias kept for readability at call sites."""
    return _extract_group(s, open_idx)


def _split_top(s: str, sep: str) -> List[str]:
    parts: List[str] = []
    depth = 0
    start = 0
    for i, ch in enumerate(s):
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch == sep and depth == 0:
            parts.append(s[start:i])
            start = i + 1
    parts.append(s[start:])
    return parts


def _expand_bus(name: str, rng: Optional[Tuple[int, int]]) -> List[str]:
    if rng is None:
        return [name]
    lo, hi = min(rng), max(rng)
    if hi - lo > _MAX_EXPANDED_BITS:
        return [name]
    return [name] + [f"{name}[{i}]" for i in range(lo, hi + 1)]


def _numeric_range(expr: str) -> Optional[Tuple[int, int]]:
    m = _NUMERIC_RANGE_RE.fullmatch(expr.strip())
    if m is None:
        return None
    return int(m.group(1)), int(m.group(2))


def _word_at(s: str, i: int, word: str) -> bool:
    if not s.startswith(word, i):
        return False
    before = s[i - 1] if i else ""
    j = i + len(word)
    after = s[j] if j < len(s) else ""
    return (not before or not (before.isalnum() or before == "_")) and (
        not after or not (after.isalnum() or after == "_"))


def _finalize_issues(issues: List[dict]) -> List[dict]:
    """Collapse identical messages so real-world input stays readable.

    Order follows first occurrence; repeated messages gain an occurrence
    count. Deterministic by construction.
    """
    counts: Dict[Tuple[str, str], int] = {}
    first: Dict[Tuple[str, str], dict] = {}
    order: List[Tuple[str, str]] = []
    for issue in issues:
        key = (issue.get("kind", "parse"), issue.get("message", ""))
        if key not in counts:
            counts[key] = 0
            first[key] = issue
            order.append(key)
        counts[key] += 1
    out: List[dict] = []
    for key in order:
        issue = dict(first[key])
        if counts[key] > 1:
            issue["message"] = f"{issue['message']} [{counts[key]} occurrences]"
        out.append(issue)
    return out


# ---------------------------------------------------------------------------
# Preprocessor: conditional evaluation, object-like macros, includes
# ---------------------------------------------------------------------------

_PP_DIRECTIVES = frozenset({
    "ifdef", "ifndef", "elsif", "else", "endif", "include", "define", "undef",
    "timescale", "default_nettype", "resetall", "celldefine", "endcelldefine",
    "line", "pragma", "begin_keywords", "end_keywords", "unconnected_drive",
    "nounconnected_drive", "default_decay_time", "default_trireg_strength",
    "delay_mode_distributed", "delay_mode_path", "delay_mode_unit",
    "delay_mode_zero", "accelerate", "noaccelerate", "protect", "endprotect",
    "protected", "endprotected", "expand_vectornets", "autoexpand_vectornets",
    "noexpand_vectornets", "remove_gatenames", "noremove_gatenames",
    "remove_netnames", "noremove_netnames", "suppress_faults",
    "enable_portfaults", "disable_portfaults", "nosuppress_faults", "signed",
    "uselib", "nounconnected_drive",
})
_PP_LINE_RE = re.compile(r"^[ \t]*`([A-Za-z_]\w*)")
_CONTINUATION_RE = re.compile(r"\\\s*$")
_MACRO_USE_RE = re.compile(r"`([A-Za-z_]\w*)")
_INCLUDE_ARG_RE = re.compile(
    r'^[ \t]*`include[ \t]+(?:"([^"\n]+)"|<([^>\n]+)>)')

_MAX_INCLUDE_DEPTH = 16
_MAX_MACRO_PASSES = 32
_MAX_MACRO_REPLACEMENTS = 100_000
_MAX_MACRO_VALUE = 64_000


@dataclass
class _PreprocessInfo:
    conditionals: int = 0            # ifdef/ifndef groups
    conditionals_unknown: int = 0   # groups with a macro unknown at that point
    conditionals_forward: int = 0   # decisions using a later `define
    includes: int = 0
    includes_expanded: int = 0
    includes_skipped: int = 0
    include_cycles: int = 0
    defines: int = 0
    macros_expanded: int = 0
    expansion_truncated: int = 0
    unclosed_conditionals: int = 0
    unexpanded_macros: int = 0       # counted on the final preprocessed text


@dataclass
class _CondFrame:
    parent_active: bool
    active: bool
    taken: bool = False
    union: bool = False


def _blank_line(line: str) -> str:
    return re.sub(r"[^\n]", " ", line)


def _is_within(path: Path, root: Path) -> bool:
    try:
        return path.is_relative_to(root)
    except (OSError, ValueError):
        return False


class _Preprocessor:
    """Bounded single-pass directive processor.

    Semantics, chosen to stay honest without a full preprocessor:

    - conditional selection is the real behaviour for macros known at that
      point (``defines=`` argument, an earlier ``define``, or - because the
      input is often a concatenation whose config header sits at the end - a
      ``define`` later in the source; the last case is reported);
      an unknown macro keeps every branch of that group (union semantics)
      because it may be defined by an include that was not expanded - the
      union is reported;
    - object-like macros are expanded with bounded passes; a macro that keeps
      producing itself stops as soon as a pass changes nothing;
    - ``include`` is expanded only from allowed directories, with a depth cap
      and a visited set (cycles are skipped and reported).
    """

    def __init__(self, defines: Optional[Dict[str, str]] = None,
                 include_dirs: Optional[Iterable[Path]] = None,
                 forward: Optional[Dict[str, str]] = None) -> None:
        self.defines: Dict[str, str] = dict(defines or {})
        # Macros defined somewhere in the source but not yet reached: used
        # only when the single-pass order cannot decide (reported).
        self.forward: Dict[str, str] = dict(forward or {})
        self.suppressed: set = set()
        self.function_like: set = set()
        self.include_dirs = [Path(d) for d in (include_dirs or ())]
        self.allowed_roots: List[Path] = []
        for directory in self.include_dirs:
            try:
                self.allowed_roots.append(Path(directory).resolve())
            except OSError:
                self.allowed_roots.append(Path(directory))
        self.visited: set = set()
        self.info = _PreprocessInfo()
        self._replacements = 0

    # -- helpers ------------------------------------------------------------
    @staticmethod
    def _active(stack: List[_CondFrame]) -> bool:
        return stack[-1].active if stack else True

    def _lookup(self, name: str) -> Optional[str]:
        if name in self.defines:
            return self.defines[name]
        if name in self.forward and name not in self.suppressed:
            return self.forward[name]
        return None

    def _defined(self, name: str) -> bool:
        return (name in self.defines or name in self.function_like
                or (name in self.forward and name not in self.suppressed))

    def _known(self, name: str) -> bool:
        """Whether the macro's presence is decidable (defined or undefined)."""
        return (name in self.defines or name in self.function_like
                or name in self.forward or name in self.suppressed)

    def _uses_forward(self, name: str) -> bool:
        return (name not in self.defines and name not in self.function_like
                and name in self.forward and name not in self.suppressed)

    def _define(self, text: str) -> None:
        stripped = text.strip()
        m = _LEADING_IDENT_RE.match(stripped)
        if m is None:
            return
        name = m.group(1)
        self.info.defines += 1
        self.forward.pop(name, None)
        self.suppressed.discard(name)
        after = stripped[m.end(1):]
        if after.startswith("("):
            # Function-like macro: tracked for `ifdef presence only.
            self.function_like.add(name)
            self.defines.pop(name, None)
            return
        value = after.strip()
        if len(value) > _MAX_MACRO_VALUE:
            value = value[:_MAX_MACRO_VALUE]
        self.function_like.discard(name)
        self.defines[name] = value

    def _expand_line(self, line: str) -> str:
        current = line
        for _ in range(_MAX_MACRO_PASSES):
            changed = False

            def repl(match: "re.Match[str]") -> str:
                nonlocal changed
                value = self._lookup(match.group(1))
                if value is None:
                    return match.group(0)
                if self._replacements >= _MAX_MACRO_REPLACEMENTS:
                    self.info.expansion_truncated += 1
                    return match.group(0)
                self._replacements += 1
                self.info.macros_expanded += 1
                changed = True
                return value

            nxt = _MACRO_USE_RE.sub(repl, current)
            if not changed or nxt == current:
                return nxt
            current = nxt
        self.info.expansion_truncated += 1
        return current

    def _resolve_include(self, name: str, base_dir: Optional[Path],
                         quoted: bool) -> Optional[Path]:
        candidates: List[Path] = []
        if quoted and base_dir is not None:
            candidates.append(Path(base_dir) / name)
        for directory in self.include_dirs:
            candidates.append(Path(directory) / name)
        for candidate in candidates:
            try:
                resolved = candidate.resolve()
            except OSError:
                continue
            # Never read outside the allowed directories.
            if not any(_is_within(resolved, root) for root in self.allowed_roots):
                continue
            try:
                if resolved.is_file():
                    return resolved
            except OSError:
                continue
        return None

    # -- main pass ----------------------------------------------------------
    def process(self, text: str, base_dir: Optional[Path] = None,
                depth: int = 0) -> str:
        out: List[str] = []
        stack: List[_CondFrame] = []
        lines = text.splitlines(keepends=True)
        i = 0
        while i < len(lines):
            line = lines[i]
            i += 1
            m = _PP_LINE_RE.match(line)
            if m is None:
                out.append(self._expand_line(line) if self._active(stack)
                           else _blank_line(line))
                continue
            name = m.group(1)
            if name == "define":
                pieces = [line]
                while _CONTINUATION_RE.search(pieces[-1]) and i < len(lines):
                    pieces.append(lines[i])
                    i += 1
                for piece in pieces:
                    out.append(_blank_line(piece))
                if self._active(stack):
                    joined = re.sub(r"\\[ \t]*\r?\n", " ", "".join(pieces))
                    dm = _PP_LINE_RE.match(joined)
                    if dm is not None:
                        self._define(joined[dm.end():])
                continue
            if name in ("ifdef", "ifndef"):
                self.info.conditionals += 1
                arg_m = _LEADING_IDENT_RE.match(line[m.end():].lstrip())
                arg = arg_m.group(1) if arg_m else ""
                parent = self._active(stack)
                if self._known(arg):
                    if self._uses_forward(arg):
                        self.info.conditionals_forward += 1
                    cond = self._defined(arg)
                    if name == "ifndef":
                        cond = not cond
                    stack.append(_CondFrame(parent, parent and cond,
                                            taken=cond))
                else:
                    if parent:
                        self.info.conditionals_unknown += 1
                    stack.append(_CondFrame(parent, parent, union=True))
                out.append(_blank_line(line))
                continue
            if name == "elsif":
                arg_m = _LEADING_IDENT_RE.match(line[m.end():].lstrip())
                arg = arg_m.group(1) if arg_m else ""
                if stack:
                    frame = stack[-1]
                    if frame.union or not self._known(arg):
                        if not self._known(arg) and frame.parent_active:
                            self.info.conditionals_unknown += 1
                        frame.union = True
                        frame.active = frame.parent_active
                    elif frame.taken:
                        frame.active = False
                    else:
                        if self._uses_forward(arg):
                            self.info.conditionals_forward += 1
                        frame.taken = True
                        frame.active = frame.parent_active
                out.append(_blank_line(line))
                continue
            if name == "else":
                if stack:
                    frame = stack[-1]
                    if frame.union:
                        frame.active = frame.parent_active
                    else:
                        frame.active = frame.parent_active and not frame.taken
                        frame.taken = True
                out.append(_blank_line(line))
                continue
            if name == "endif":
                if stack:
                    stack.pop()
                out.append(_blank_line(line))
                continue
            if name == "undef":
                arg_m = _LEADING_IDENT_RE.match(line[m.end():].lstrip())
                if self._active(stack) and arg_m:
                    macro = arg_m.group(1)
                    self.defines.pop(macro, None)
                    self.forward.pop(macro, None)
                    self.suppressed.add(macro)
                    self.function_like.discard(macro)
                out.append(_blank_line(line))
                continue
            if name == "include":
                self.info.includes += 1
                out.append(_blank_line(line))
                if not self._active(stack):
                    continue
                im = _INCLUDE_ARG_RE.match(line)
                if im is None or depth >= _MAX_INCLUDE_DEPTH:
                    self.info.includes_skipped += 1
                    continue
                quoted = im.group(1) is not None
                target = im.group(1) if quoted else im.group(2)
                resolved = self._resolve_include(target, base_dir, quoted)
                if resolved is None:
                    self.info.includes_skipped += 1
                    continue
                if resolved in self.visited:
                    self.info.include_cycles += 1
                    continue
                self.visited.add(resolved)
                try:
                    included = resolved.read_text(encoding="utf-8",
                                                  errors="replace")
                except OSError:
                    self.info.includes_skipped += 1
                    continue
                self.info.includes_expanded += 1
                included = _strip_comments(included, keep_strings=True)
                out.append(self.process(included, resolved.parent, depth + 1))
                continue
            if name in _PP_DIRECTIVES:
                out.append(_blank_line(line))
                continue
            # A macro invocation, not a directive: expand like any other line.
            out.append(self._expand_line(line) if self._active(stack)
                       else _blank_line(line))
        if stack:
            self.info.unclosed_conditionals += len(stack)
        return "".join(out)


def _normalize_defines(defines) -> Dict[str, str]:
    """Accept a mapping (name -> value) or an iterable of macro names."""
    if not defines:
        return {}
    if hasattr(defines, "items"):
        return {str(k): str(v) for k, v in defines.items() if str(k)}
    return {str(name): "" for name in defines if str(name)}


def _prescan_macros(text: str) -> Dict[str, str]:
    """Collect ``define`` values from the whole source for forward references.

    Concatenated source sets often put their config header after the RTL that
    uses it, so a strict single pass treats every earlier conditional as
    unknown. This pre-scan supplies a value only when the macro is not
    defined yet; live definitions always win, and every conditional decided
    this way is reported.

    Defines inside their own ``ifndef NAME`` guard are excluded so include
    guards keep working (the guard body defines the macro when first seen).
    Function-like macros are not collected (they are not expanded).
    """
    defines: Dict[str, str] = {}
    guards: List[str] = []
    lines = text.splitlines(keepends=True)
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        m = _PP_LINE_RE.match(line)
        if m is None:
            continue
        name = m.group(1)
        if name in ("ifdef", "ifndef"):
            arg_m = _LEADING_IDENT_RE.match(line[m.end():].lstrip())
            guards.append(arg_m.group(1) if (name == "ifndef" and arg_m) else "")
        elif name in ("elsif", "else"):
            if guards:
                guards[-1] = ""
        elif name == "endif":
            if guards:
                guards.pop()
        elif name == "define":
            pieces = [line]
            while _CONTINUATION_RE.search(pieces[-1]) and i < len(lines):
                pieces.append(lines[i])
                i += 1
            joined = re.sub(r"\\[ \t]*\r?\n", " ", "".join(pieces))
            dm = _PP_LINE_RE.match(joined)
            if dm is None:
                continue
            stripped = joined[dm.end():].strip()
            mm = _LEADING_IDENT_RE.match(stripped)
            if mm is None:
                continue
            macro = mm.group(1)
            if any(guard == macro for guard in guards):
                continue
            after = stripped[mm.end(1):]
            if after.startswith("("):
                continue
            defines[macro] = after.strip()
    return defines


def _preprocess(
    text: str,
    defines: Optional[Dict[str, str]] = None,
    include_dirs: Optional[Iterable[Path]] = None,
    base_dir: Optional[Path] = None,
    visited: Optional[set] = None,
) -> Tuple[str, _PreprocessInfo]:
    forward = _prescan_macros(text)
    for name in (defines or {}):
        forward.pop(name, None)
    processor = _Preprocessor(defines, include_dirs, forward)
    if visited:
        processor.visited |= visited
    out = processor.process(text, base_dir=base_dir)
    return out, processor.info


# ---------------------------------------------------------------------------
# Model of one module
# ---------------------------------------------------------------------------

@dataclass
class _InstanceDecl:
    name: str
    module: str
    connections: Dict[str, str] = field(default_factory=dict)
    positional: Tuple[str, ...] = ()
    scope_prefix: str = ""
    implicit_all: bool = False


class _ModuleInfo:
    def __init__(self, name: str, line: int) -> None:
        self.name = name
        self.line = line
        self.port_dirs: Dict[str, str] = {}
        self.port_ranges: Dict[str, Optional[Tuple[int, int]]] = {}
        self.nets: Dict[str, Optional[Tuple[int, int]]] = {}
        self.assign_drivers: List[str] = []
        self.instances: List[_InstanceDecl] = []
        self.has_edge_always: bool = False


def _record_port(info: _ModuleInfo, name: str, direction: str,
                 rng: Optional[Tuple[int, int]]) -> None:
    old = info.port_dirs.get(name)
    new_dir = direction or "unknown"
    # A non-ANSI body declaration may supply the direction/range the header
    # only named; never let an 'unknown' override a real direction.
    if old is None or (old in ("", "unknown") and new_dir != "unknown"):
        info.port_dirs[name] = new_dir
    old_rng = info.port_ranges.get(name)
    if name not in info.port_ranges or (old_rng is None and rng is not None):
        info.port_ranges[name] = rng


def _clean_decl_tail(text: str) -> str:
    """Remove ranges, declaration keywords, macro and package qualifiers."""
    text = _RANGE_RE.sub(" ", text)
    text = _DECL_KEYWORDS_RE.sub(" ", text)
    text = _MACRO_TOKEN_RE.sub(" ", text)
    text = _PKG_QUALIFIER_RE.sub(" ", text)
    return text


def _parse_port_item(item: str, info: _ModuleInfo, direction: str,
                     rng: Optional[Tuple[int, int]],
                     issues: List[dict], line: int
                     ) -> Tuple[str, Optional[Tuple[int, int]]]:
    dm = _DIRECTION_RE.match(item)
    if dm:
        direction = dm.group(1).lower()
        item = item[dm.end():].strip()
        rng = None  # a new direction does not inherit the previous range
    rm = _RANGE_RE.search(item)
    if rm:
        rng = _numeric_range(rm.group(0))
        item = _RANGE_RE.sub(" ", item)
    cleaned = _clean_decl_tail(item)
    tokens = [tok for tok in cleaned.split() if tok]
    if not tokens:
        return direction, rng
    name = tokens[-1]
    if _IDENT_RE.match(name):
        _record_port(info, name, direction, rng)
    else:
        issues.append({
            "kind": "parse",
            "message": f"unrecognized port token '{name}'",
            "line": line,
        })
    return direction, rng


def _parse_header_port_list(header_rest: str, info: _ModuleInfo,
                            issues: List[dict], line: int) -> None:
    rest = header_rest.strip()
    direction = ""
    rng: Optional[Tuple[int, int]] = None
    for raw in _split_top(rest, ","):
        item = raw.strip()
        if not item or item.startswith("."):
            continue
        direction, rng = _parse_port_item(item, info, direction, rng, issues, line)


def _assignment_targets(lhs: str) -> List[str]:
    """Base signal references driven by an ``assign`` left-hand side."""
    return _connection_refs(lhs)


def _connection_refs(expr: str) -> List[str]:
    """Signal references inside one port-connection expression.

    Keeps the leading hierarchical/member reference of each concatenation
    element (``addr_i[rp*2]`` -> ``addr_i``, ``pkt_i.immed`` -> ``pkt_i.immed``)
    and drops constants, based literals and macro tokens. Expressions the
    structural model cannot represent simply contribute no reference rather
    than polluting the signal map with raw expression text.
    """
    refs: List[str] = []
    _collect_refs(expr.strip(), refs)
    out: List[str] = []
    for ref in refs:
        if ref.lower() in _RESERVED or ref in out:
            continue
        out.append(ref)
    return out


def _collect_refs(expr: str, refs: List[str]) -> None:
    expr = expr.strip()
    while expr and expr[0] in "~!&|^+- ":
        expr = expr[1:].lstrip()
    if not expr:
        return
    if expr[0] in "{([":
        got = _extract_group(expr, 0)
        if got is not None:
            inner = got[0]
            if expr[0] == "{":
                for part in _split_top(inner, ","):
                    _collect_refs(part, refs)
            else:
                _collect_refs(inner, refs)
            return
    if expr[0] in "'\"`$" or expr[0].isdigit():
        return
    m = _LEADING_REF_RE.match(expr)
    if m:
        refs.append(m.group(0))


def _parse_body_statement(stmt: str, info: _ModuleInfo,
                          issues: List[dict], line: int,
                          scope_prefix: str = "") -> None:
    text = stmt.strip()
    # Attributes and stray block keywords can precede a real statement
    # because statement splitting is ';'-based, not a full grammar.
    while True:
        attr = _ATTR_RE.match(text)
        if attr is not None:
            text = text[attr.end():].lstrip()
            continue
        noise = re.match(
            r"^(?:generate|endgenerate|endcase|fork|join_any|join_none|join)\b\s*",
            text)
        if noise is not None:
            text = text[noise.end():]
            continue
        break
    if not text:
        return
    lead = _LEADING_IDENT_RE.match(text)
    if lead is None:
        return
    first = lead.group(1)
    lowered = first.lower()
    if _ALWAYS_EDGE_RE.search(text):
        info.has_edge_always = True
    if _DIRECTION_RE.match(text):
        direction = ""
        rng: Optional[Tuple[int, int]] = None
        for part in _split_top(text[len(first):].lstrip(), ","):
            direction, rng = _parse_port_item(part.strip(), info, direction, rng,
                                              issues, line)
        return
    if _NET_DECL_RE.match(text):
        rm = _RANGE_RE.search(text)
        rng2 = _numeric_range(rm.group(0)) if rm else None
        tail = _clean_decl_tail(text)
        for part in _split_top(tail, ","):
            decl = part.partition("=")[0].strip().rstrip(")")
            tokens = [tok for tok in decl.split() if tok]
            if not tokens:
                continue
            name = tokens[-1]
            if _IDENT_RE.match(name):
                info.nets.setdefault(name, rng2)
            else:
                issues.append({
                    "kind": "parse",
                    "message": f"unrecognized net declaration '{part.strip()}'",
                    "line": line,
                })
        return
    if _ASSIGN_RE.match(text):
        am = re.match(r"^assign\s+(.+?)\s*=\s*(.+)$", text, re.DOTALL)
        if am:
            lhs = am.group(1).strip()
            targets = _assignment_targets(lhs)
            if targets:
                info.assign_drivers.extend(targets)
            elif lhs:
                issues.append({
                    "kind": "parse",
                    "message": f"unrecognized assign target '{lhs}'",
                    "line": line,
                })
        return
    if lowered in _RESERVED:
        return
    parsed = _try_instance(text)
    if parsed is None:
        return
    mod_name, inst_name, args = parsed
    connections: Dict[str, str] = {}
    positional: Tuple[str, ...] = ()
    implicit_all = False
    if args.strip():
        if re.sub(r"\s+", "", args).find(".*") != -1:
            # Expanded later against the child module's port order (the child
            # may be declared after this instance); reported if it stays
            # unknown.
            implicit_all = True
        if _CONNECTION_RE.search(args):
            for cm in _CONNECTION_RE.finditer(args):
                got = _extract_balanced(args, cm.end() - 1)
                if got is None:
                    issues.append({
                        "kind": "parse",
                        "message": f"unbalanced connection on instance '{inst_name}'",
                        "line": line,
                    })
                    continue
                sig = got[0].strip()
                if sig:
                    connections[cm.group(1)] = sig
        else:
            positional = tuple(
                part.strip() for part in _split_top(args, ",")
                if part.strip() and part.strip() != ".*")
    info.instances.append(_InstanceDecl(
        name=inst_name, module=mod_name, connections=connections,
        positional=positional, scope_prefix=scope_prefix,
        implicit_all=implicit_all))


def _try_instance(stmt: str) -> Optional[Tuple[str, str, str]]:
    m = _LEADING_IDENT_RE.match(stmt)
    if m is None:
        return None
    mod_name = m.group(1)
    if mod_name.lower() in _RESERVED:
        return None
    rest = stmt[m.end():].lstrip()
    if rest.startswith("#"):
        op = rest.find("(")
        if op == -1:
            return None
        got = _extract_balanced(rest, op)
        if got is None:
            return None
        rest = rest[got[1] + 1:].lstrip()
    im = re.match(r"^([A-Za-z_]\w*)\s*(?:\[[^\]]*\]\s*)?\(", rest)
    if im is None:
        return None
    got = _extract_balanced(rest, im.end() - 1)
    if got is None:
        return None
    return mod_name, im.group(1), got[0]


# ---------------------------------------------------------------------------
# Statement scanning: top-level ';' plus labelled begin/end tracking
# ---------------------------------------------------------------------------

_BLOCK_PAIRS = (
    ("function", "endfunction"), ("task", "endtask"),
    ("specify", "endspecify"), ("property", "endproperty"),
    ("sequence", "endsequence"), ("covergroup", "endgroup"),
    ("class", "endclass"), ("clocking", "endclocking"),
)


def _mask_blocks(text: str, start_kw: str, end_kw: str) -> str:
    """Blank ``start_kw ... end_kw`` regions, preserving newlines/offsets."""
    pattern = re.compile(r"\b(%s|%s)\b" % (start_kw, end_kw))
    chars = list(text)
    depth = 0
    start = -1
    for m in pattern.finditer(text):
        if m.group(1) == start_kw:
            if depth == 0:
                start = m.start()
            depth += 1
        elif depth:
            depth -= 1
            if depth == 0:
                for k in range(start, m.end()):
                    if chars[k] != "\n":
                        chars[k] = " "
    return "".join(chars)


def _mask_subprograms(body: str) -> str:
    for start_kw, end_kw in _BLOCK_PAIRS:
        body = _mask_blocks(body, start_kw, end_kw)
    return body


def _iter_statements(body: str) -> Iterable[Tuple[str, str, int]]:
    """Yield ``(text, scope_prefix, offset)`` for top-level body statements.

    Splits on ``;`` at bracket depth zero and follows labelled
    ``begin : label ... end`` blocks so instances inside generate blocks get
    the block label as a hierarchy segment. Loops are not unrolled.
    """
    stack: List[str] = []
    depth = 0
    start = 0
    i = 0
    n = len(body)
    while i < n:
        ch = body[i]
        if ch in "([{":
            depth += 1
            i += 1
            continue
        if ch in ")]}":
            if depth:
                depth -= 1
            i += 1
            continue
        if depth == 0:
            if ch == ";":
                yield body[start:i], "/".join(x for x in stack if x), start
                start = i + 1
                i += 1
                continue
            if _word_at(body, i, "begin"):
                seg = body[start:i]
                if seg.strip():
                    yield seg, "/".join(x for x in stack if x), start
                j = i + len("begin")
                lm = re.match(r"\s*:\s*([A-Za-z_]\w*)", body[j:])
                if lm:
                    stack.append(lm.group(1))
                    j += lm.end()
                else:
                    stack.append("")
                start = j
                i = j
                continue
            if _word_at(body, i, "end"):
                seg = body[start:i]
                if seg.strip():
                    yield seg, "/".join(x for x in stack if x), start
                if stack:
                    stack.pop()
                start = i + len("end")
                i = start
                continue
        i += 1
    tail = body[start:]
    if tail.strip():
        yield tail, "/".join(x for x in stack if x), start


# ---------------------------------------------------------------------------
# Unit scanning (modules + honest skips for interface/package/program)
# ---------------------------------------------------------------------------

_SKIPPED_UNIT_RE = re.compile(
    r"^[ \t]*(interface|package|program)\b(?!\w)", re.MULTILINE)
_SKIPPED_UNIT_END = {
    "interface": "endinterface",
    "package": "endpackage",
    "program": "endprogram",
}


def _mask_skipped_units(clean: str, issues: List[dict]) -> str:
    """Report non-structural compilation units and mask their contents.

    ``interface``/``package``/``program`` bodies are not modeled, so they are
    blanked (offsets and line numbers preserved) instead of being silently
    parsed as if they were structural Verilog. Each unit is reported.
    """
    if not _SKIPPED_UNIT_RE.search(clean):
        return clean
    chars = list(clean)
    cursor = 0
    for m in _SKIPPED_UNIT_RE.finditer(clean):
        if m.start() < cursor:
            continue
        kind = m.group(1)
        em = re.search(r"\b%s\b" % _SKIPPED_UNIT_END[kind], clean[m.end():])
        name_region = clean[m.end():m.end() + em.start()] if em else clean[m.end():]
        stop = m.end() + em.end() if em else len(clean)
        nm = _LEADING_IDENT_RE.match(name_region.lstrip())
        name = nm.group(1) if nm else "?"
        issues.append({
            "kind": "parse",
            "message": f"{kind} '{name}' is not modeled; its contents are skipped",
            "line": _line_of(clean, m.start()),
        })
        for k in range(m.start(), stop):
            if chars[k] != "\n":
                chars[k] = " "
        cursor = stop
    return "".join(chars)


def _parse_module_chunk(chunk: str, line: int, issues: List[dict],
                        modules: Dict[str, _ModuleInfo]) -> None:
    keyword = _LEADING_IDENT_RE.match(chunk)
    kw = keyword.group(1) if keyword else "module"
    tail = chunk[len(kw):].lstrip()
    hm = _LEADING_IDENT_RE.match(tail)
    # 'module automatic foo' / 'module static foo' lifetime qualifiers
    while hm is not None and hm.group(1) in ("automatic", "static"):
        tail = tail[hm.end():].lstrip()
        hm = _LEADING_IDENT_RE.match(tail)
    if hm is None:
        issues.append({"kind": "parse", "message": "module without a name", "line": line})
        return
    name = hm.group(1)
    if name.lower() in _RESERVED:
        issues.append({"kind": "parse", "message": f"invalid module name '{name}'",
                       "line": line})
        return
    info = _ModuleInfo(name, line)
    rest = tail[hm.end():].lstrip()
    # Drop import/export items between the name and the parameter/port list.
    while True:
        im = re.match(r"^(import|export)\b[^;]*;", rest)
        if im is None:
            break
        rest = rest[im.end():].lstrip()
    if rest.startswith("#"):
        op = rest.find("(")
        got = _extract_balanced(rest, op) if op != -1 else None
        if got is None:
            issues.append({
                "kind": "parse",
                "message": f"unterminated parameter list on module '{name}'",
                "line": line,
            })
            modules[name] = info
            return
        rest = rest[got[1] + 1:].lstrip()
    if rest.startswith("("):
        got = _extract_balanced(rest, 0)
        if got is None:
            issues.append({
                "kind": "parse",
                "message": f"unterminated port list on module '{name}'",
                "line": line,
            })
            modules[name] = info
            return
        _parse_header_port_list(got[0], info, issues, line)
        body_start = got[1] + 1
    else:
        body_start = 0
    semi = rest.find(";")
    if semi != -1:
        body = rest[semi + 1:]
    else:
        body = rest[body_start:]
    em = _ENDMODULE_KEYWORD_RE.search(body)
    if em is not None:
        body = body[:em.start()]
    else:
        issues.append({
            "kind": "parse",
            "message": f"missing endmodule for '{name}'",
            "line": line,
        })
    for sm in _ALWAYS_EDGE_RE.finditer(body):
        info.has_edge_always = True
        break
    body = _mask_subprograms(body)
    body_line = line + chunk[:len(chunk) - len(body)].count("\n")
    newlines = [m.start() for m in re.finditer("\n", body)]

    def line_at(offset: int) -> int:
        return body_line + bisect.bisect_right(newlines, offset)

    for stmt, prefix, offset in _iter_statements(body):
        _parse_body_statement(stmt, info, issues, line_at(offset), prefix)
    if name in modules:
        issues.append({
            "kind": "parse",
            "message": f"duplicate module definition '{name}'",
            "line": line,
        })
    else:
        modules[name] = info


# ---------------------------------------------------------------------------
# Hierarchy and signals
# ---------------------------------------------------------------------------

def _resolved_connections(decl: _InstanceDecl,
                          modules: Dict[str, _ModuleInfo]) -> Dict[str, str]:
    """Resolved port connections for one instance.

    Named connections win; ``.*`` fills every remaining child port with the
    signal of the same name (child port order); positional args are mapped to
    the child's port order when no named connection exists. Unknown children
    contribute nothing.
    """
    sub = modules.get(decl.module)
    conns: Dict[str, str] = dict(decl.connections)
    if decl.implicit_all and sub is not None:
        for port in sub.port_dirs:
            conns.setdefault(port, port)
    if conns:
        return conns
    if not decl.positional or sub is None:
        return {}
    ordered = list(sub.port_dirs)
    for index, arg in enumerate(decl.positional):
        if index < len(ordered):
            conns[ordered[index]] = arg
    return conns


def _scope_signal_entries(
    info: _ModuleInfo,
    modules: Dict[str, _ModuleInfo],
) -> Dict[str, dict]:
    """Signal view owned by one module scope (same semantics as the flat view).

    A scope owns the nets it declares, the signals its ``assign`` statements
    drive, and the nets wired to its direct child instances. Identical logic
    to the flat aggregation, but evaluated per scope so a name reused in two
    block instances yields two independent entries.
    """
    entries: Dict[str, dict] = {}

    def entry_for(sig: str) -> dict:
        return entries.setdefault(sig, {"driver": "", "receivers": []})

    for pname, rng in sorted(info.nets.items()):
        for expanded in _expand_bus(pname, rng):
            entry_for(expanded)
    for lhs in sorted(set(info.assign_drivers)):
        entry = entry_for(lhs)
        if not entry["driver"]:
            entry["driver"] = "assign"
    for decl in info.instances:
        sub = modules.get(decl.module)
        conns = _resolved_connections(decl, modules)
        if sub is None:
            for expr in conns.values():
                for ref in _connection_refs(expr):
                    entry_for(ref)
            continue
        for conn_port in sorted(conns):
            direction = sub.port_dirs.get(conn_port, "")
            for ref in _connection_refs(conns[conn_port]):
                entry = entry_for(ref)
                if direction == "output" and not entry["driver"]:
                    entry["driver"] = decl.name
                elif direction == "input":
                    if decl.name not in entry["receivers"]:
                        entry["receivers"].append(decl.name)
    for entry in entries.values():
        entry["receivers"] = sorted(entry["receivers"])
    return {k: entries[k] for k in sorted(entries)}


def _build_scoped_hierarchy(
    modules: Dict[str, _ModuleInfo],
    order: List[str],
    roots: List[str],
    extra_seq: Optional[set],
) -> Tuple[Dict[str, Instance], Dict[str, List[str]],
           Dict[str, Dict[str, dict]], List[dict]]:
    """Expand the module hierarchy into scope-qualified views.

    Returns ``(scoped_instances, children, scoped_signals, issues)``. Repeated
    instantiation of the same module under different parents expands once per
    parent; a module already on the current path is never expanded inside
    itself, and the total scope count is capped. Labelled ``begin`` blocks
    (generate loops) become intermediate scopes but are not unrolled.
    """
    scoped: Dict[str, Instance] = {}
    children: Dict[str, List[str]] = {}
    scoped_signals: Dict[str, Dict[str, dict]] = {}
    issues: List[dict] = []
    walked: set = set()
    truncated = False

    def walk(module_name: str, scope: str,
             ancestors: Tuple[str, ...], depth: int) -> None:
        nonlocal truncated
        if depth > _MAX_HIERARCHY_DEPTH or module_name in ancestors:
            return
        info = modules.get(module_name)
        if info is None:
            return
        walked.add(module_name)
        signals = _scope_signal_entries(info, modules)
        if signals:
            scoped_signals[scope] = signals
        sequential_here = (info.has_edge_always
                           or _looks_sequential(module_name, extra_seq))
        next_ancestors = ancestors + (module_name,)
        for decl in info.instances:
            if len(scoped) >= _MAX_HIERARCHY_SCOPES:
                if not truncated:
                    truncated = True
                    issues.append({
                        "kind": "parse",
                        "message": "hierarchy too large; scoped expansion "
                                   f"truncated at {_MAX_HIERARCHY_SCOPES} instances",
                        "line": None,
                    })
                return
            parent = scope
            for label in decl.scope_prefix.split("/") if decl.scope_prefix else ():
                if not label:
                    continue
                label_path = f"{parent}/{label}" if parent else label
                children.setdefault(parent, []).append(label)
                parent = label_path
            child_path = f"{parent}/{decl.name}" if parent else decl.name
            sequential = sequential_here or _looks_sequential(decl.module, extra_seq)
            sub = modules.get(decl.module)
            if sub is not None and sub.has_edge_always:
                sequential = True
            scoped.setdefault(child_path, Instance(
                name=decl.name, module=decl.module, sequential=sequential))
            children.setdefault(parent, []).append(decl.name)
            if decl.module in next_ancestors:
                issues.append({
                    "kind": "parse",
                    "message": f"recursive instantiation of '{decl.module}' at "
                               f"'{child_path}' ignored",
                    "line": modules[decl.module].line if decl.module in modules else None,
                })
                continue
            walk(decl.module, child_path, next_ancestors, depth + 1)

    root_names = roots if roots else list(order)
    for root in root_names:
        walk(root, root, (), 0)
    # Unreachable islands (e.g. a module cycle with no root) still get a
    # scope of their own, matching the old module-keyed children coverage.
    for name in order:
        if name not in walked:
            walk(name, name, (), 0)
    return scoped, children, scoped_signals, issues


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------

def parse_verilog_text(
    text: str,
    sequential_cells: Optional[Iterable[str]] = None,
    defines: Optional[Dict[str, str] | Iterable[str]] = None,
    include_dirs: Optional[Iterable[str | Path]] = None,
) -> Tuple[DesignContext, List[dict]]:
    """Parse Verilog/SystemVerilog source text into ``(DesignContext, issues)``.

    ``defines`` seeds the preprocessor (a mapping ``name -> value`` or just an
    iterable of names) and ``include_dirs`` are the only directories
    ``include is allowed to read from; without them includes stay unexpanded
    and are reported.
    """
    return _parse_text(
        text,
        sequential_cells=sequential_cells,
        defines=defines,
        include_dirs=include_dirs,
        base_dir=None,
        visited=None,
    )


def _parse_text(
    text: str,
    *,
    sequential_cells: Optional[Iterable[str]] = None,
    defines: Optional[Dict[str, str] | Iterable[str]] = None,
    include_dirs: Optional[Iterable[str | Path]] = None,
    base_dir: Optional[Path] = None,
    visited: Optional[set] = None,
) -> Tuple[DesignContext, List[dict]]:
    extra_seq = {c.strip().lower() for c in sequential_cells if c and c.strip()} if sequential_cells else None
    issues: List[dict] = []
    clean = _strip_comments(text, keep_strings=True)
    clean, pp_info = _preprocess(
        clean,
        defines=_normalize_defines(defines),
        include_dirs=[Path(d) for d in (include_dirs or ())],
        base_dir=base_dir,
        visited=visited,
    )
    clean = _blank_strings(clean)
    pp_info.unexpanded_macros = len(_MACRO_TOKEN_RE.findall(clean))
    clean = _mask_skipped_units(clean, issues)
    modules: Dict[str, _ModuleInfo] = {}
    order: List[str] = []
    for m in _MODULE_KEYWORD_RE.finditer(clean):
        em = _ENDMODULE_KEYWORD_RE.search(clean, m.start())
        end = em.end() if em is not None else len(clean)
        chunk = clean[m.start():end]
        line = _line_of(clean, m.start())
        before = len(modules)
        _parse_module_chunk(chunk, line, issues, modules)
        for name in modules:
            if name not in order:
                order.append(name)
        if len(modules) == before:
            continue
    context = DesignContext()
    instantiated = {decl.module for info in modules.values()
                    for decl in info.instances}
    roots = [name for name in order if name not in instantiated]
    port_source_names = roots if roots else list(order)

    port_directions: Dict[str, str] = {}
    port_set: Dict[str, None] = {}
    for name in port_source_names:
        info = modules[name]
        for pname in sorted(info.port_dirs):
            direction = info.port_dirs[pname]
            rng = info.port_ranges[pname]
            for expanded in _expand_bus(pname, rng):
                port_set.setdefault(expanded, None)
                port_directions[expanded] = direction
    context.ports = sorted(port_set)

    ports_by_module: Dict[str, List[str]] = {}
    for name in order:
        info = modules[name]
        expanded_ports: Dict[str, None] = {}
        for pname in sorted(info.port_dirs):
            for expanded in _expand_bus(pname, info.port_ranges[pname]):
                expanded_ports.setdefault(expanded, None)
        ports_by_module[name] = sorted(expanded_ports)

    signal_entries: Dict[str, dict] = {}
    pg_pins: Dict[str, List[str]] = {}

    def entry_for(sig: str) -> dict:
        return signal_entries.setdefault(
            sig, {"driver": "", "receivers": []})

    for mod_name in order:
        info = modules[mod_name]
        sequential_here = info.has_edge_always or _looks_sequential(mod_name, extra_seq)
        for pname, rng in sorted(info.nets.items()):
            for expanded in _expand_bus(pname, rng):
                entry_for(expanded)
        for lhs in sorted(set(info.assign_drivers)):
            entry = entry_for(lhs)
            if not entry["driver"]:
                entry["driver"] = "assign"
        for decl in info.instances:
            sequential = sequential_here or _looks_sequential(decl.module, extra_seq)
            if decl.module in modules and modules[decl.module].has_edge_always:
                sequential = True
            context.instances[decl.name] = Instance(
                name=decl.name, module=decl.module, sequential=sequential
            )
            conns = _resolved_connections(decl, modules)
            for conn_port in sorted(conns):
                if _PG_PIN_RE.match(conn_port):
                    pins = pg_pins.setdefault(decl.module, [])
                    if conn_port not in pins:
                        pins.append(conn_port)
            sub = modules.get(decl.module)
            if sub is None:
                for expr in conns.values():
                    for ref in _connection_refs(expr):
                        entry_for(ref)
                continue
            for conn_port in sorted(conns):
                direction = sub.port_dirs.get(conn_port, "")
                for ref in _connection_refs(conns[conn_port]):
                    entry = entry_for(ref)
                    if direction == "output" and not entry["driver"]:
                        entry["driver"] = decl.name
                    elif direction == "input":
                        if decl.name not in entry["receivers"]:
                            entry["receivers"].append(decl.name)

    for entry in signal_entries.values():
        entry["receivers"] = sorted(entry["receivers"])
    context.signals = {k: signal_entries[k] for k in sorted(signal_entries)}
    context.pg_pins = {k: sorted(v) for k, v in sorted(pg_pins.items())}
    context.port_directions = {k: port_directions[k] for k in sorted(port_directions)}

    scoped_instances, hierarchy_children, scoped_signals, hierarchy_issues = \
        _build_scoped_hierarchy(modules, order, roots, extra_seq)
    issues.extend(hierarchy_issues)
    context.scoped_instances = {
        k: scoped_instances[k] for k in sorted(scoped_instances)}
    context.children = {
        k: sorted(set(v)) for k, v in sorted(hierarchy_children.items())}
    context.ports_by_module = {
        k: ports_by_module[k] for k in sorted(ports_by_module)}
    context.scoped_signals = {
        k: scoped_signals[k] for k in sorted(scoped_signals)}

    # Aggregate support-boundary notes: honest, deterministic, low noise.
    if pp_info.conditionals_forward:
        issues.append({
            "kind": "parse",
            "message": f"{pp_info.conditionals_forward} conditional(s) evaluated "
                       "using macro(s) defined later in the source (source order "
                       "is not modeled; a strict preprocessor would not see them)",
            "line": None,
        })
    if pp_info.conditionals_unknown:
        issues.append({
            "kind": "parse",
            "message": "conditional compilation: "
                       f"{pp_info.conditionals_unknown} conditional(s) reference "
                       "macro(s) unknown at that point; both branches kept for "
                       "those (union semantics)",
            "line": None,
        })
    if pp_info.unclosed_conditionals:
        issues.append({
            "kind": "parse",
            "message": f"{pp_info.unclosed_conditionals} unterminated "
                       "`ifdef/`ifndef block(s) at end of input",
            "line": None,
        })
    if pp_info.includes_skipped or pp_info.include_cycles:
        issues.append({
            "kind": "parse",
            "message": f"{pp_info.includes_skipped} of {pp_info.includes} "
                       "`include directive(s) not expanded (missing file, no "
                       "include directory, depth limit or cycle); declarations "
                       "from included files are visible only when the files "
                       "are concatenated into the input",
            "line": None,
        })
    if pp_info.expansion_truncated:
        issues.append({
            "kind": "parse",
            "message": "macro expansion stopped at the pass/replacement cap on "
                       f"{pp_info.expansion_truncated} line(s) (self-referential "
                       "or deeply nested macros); remaining references are "
                       "unexpanded",
            "line": None,
        })
    if pp_info.unexpanded_macros:
        issues.append({
            "kind": "parse",
            "message": f"{pp_info.unexpanded_macros} unexpanded macro "
                       "reference(s) remain (unknown or function-like macros); "
                       "affected names or widths may be missing",
            "line": None,
        })
    implicit_unresolved = sum(
        1 for info in modules.values() for decl in info.instances
        if decl.implicit_all and decl.module not in modules)
    if implicit_unresolved:
        issues.append({
            "kind": "parse",
            "message": f"{implicit_unresolved} implicit '.*' port connection(s) "
                       "on instances of unknown modules were not expanded",
            "line": None,
        })
    generate_count = len(re.findall(r"\bgenerate\b", clean))
    if generate_count:
        issues.append({
            "kind": "parse",
            "message": f"{generate_count} generate block(s) parsed without loop "
                       "unrolling; indexed references (e.g. "
                       "INST_LOOP[0].ram_instance) collapse to one scope",
            "line": None,
        })
    return context, _finalize_issues(issues)


def parse_verilog(
    path: str | Path,
    sequential_cells: Optional[Iterable[str]] = None,
    defines: Optional[Dict[str, str] | Iterable[str]] = None,
    include_dirs: Optional[Iterable[str | Path]] = None,
) -> Tuple[DesignContext, List[dict]]:
    """Parse a structural Verilog/SystemVerilog file into ``(DesignContext, issues)``.

    ``include is resolved relative to the file's own directory (plus any
    extra ``include_dirs``) with a depth cap and a visited set. Never raises:
    unreadable or malformed files yield an empty context plus recorded issues.
    """
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return DesignContext(), [{"kind": "io", "message": f"cannot read {p}: {exc}",
                                  "line": None}]
    search_dirs: List[Path] = []
    visited: set = set()
    try:
        resolved = p.resolve()
        search_dirs.append(resolved.parent)
        visited.add(resolved)
    except OSError:
        search_dirs.append(p.parent)
    for directory in include_dirs or ():
        search_dirs.append(Path(directory))
    try:
        return _parse_text(
            text,
            sequential_cells=sequential_cells,
            defines=defines,
            include_dirs=search_dirs,
            base_dir=search_dirs[0],
            visited=visited,
        )
    except Exception as exc:
        return DesignContext(), [{"kind": "parse",
                                  "message": f"unrecoverable parse failure: {exc}",
                                  "line": None}]


def load_design(
    path: str | Path,
    sequential_cells: Optional[Iterable[str]] = None,
) -> DesignContext:
    """Load a design context, dispatching by extension.

    ``.json`` delegates to :meth:`DesignContext.load`; everything else
    (``.v`` / ``.sv`` / ``.vh`` and unknown extensions) goes through
    :func:`parse_verilog`. Never raises; failures return an empty context.
    """
    p = Path(path)
    ext = p.suffix.lower()
    if ext == ".json":
        try:
            return DesignContext.load(p)
        except Exception:
            return DesignContext()
    context, _issues = parse_verilog(p, sequential_cells=sequential_cells)
    return context
