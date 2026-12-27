"""Find every place in a Verilog file where a small, realistic bug can be planted."""

from dataclasses import dataclass
from pathlib import Path

from pyslang import Bag, SourceManager
from pyslang.parsing import PreprocessorOptions, Token, TokenKind
from pyslang.syntax import SyntaxKind, SyntaxTree

from mutant_rtl import MutantError

SWAPS = {
    SyntaxKind.EqualityExpression: ("!=", "equal became not equal"),
    SyntaxKind.InequalityExpression: ("==", "not equal became equal"),
    SyntaxKind.LessThanExpression: ("<=", "less than became less or equal"),
    SyntaxKind.LessThanEqualExpression: ("<", "less or equal became less than"),
    SyntaxKind.GreaterThanExpression: (">=", "greater than became greater or equal"),
    SyntaxKind.GreaterThanEqualExpression: (">", "greater or equal became greater than"),
    SyntaxKind.LogicalAndExpression: ("||", "and became or"),
    SyntaxKind.LogicalOrExpression: ("&&", "or became and"),
    SyntaxKind.BinaryAndExpression: ("|", "bitwise and became or"),
    SyntaxKind.BinaryOrExpression: ("&", "bitwise or became and"),
    SyntaxKind.BinaryXorExpression: ("|", "xor became or"),
    SyntaxKind.AddExpression: ("-", "plus became minus"),
    SyntaxKind.SubtractExpression: ("+", "minus became plus"),
    SyntaxKind.LogicalShiftLeftExpression: (">>", "left shift became right shift"),
    SyntaxKind.LogicalShiftRightExpression: ("<<", "right shift became left shift"),
    SyntaxKind.ArithmeticShiftRightExpression: (">>", "signed shift became unsigned"),
}
NOTS = {
    SyntaxKind.UnaryLogicalNotExpression: "the not is missing",
    SyntaxKind.UnaryBitwiseNotExpression: "the inversion is missing",
}
# Bugs here would change sizes, timing or the test itself rather than the logic.
SKIPPED = {
    SyntaxKind.ParameterDeclarationStatement, SyntaxKind.ParameterPortList, SyntaxKind.AnsiPortList,
    SyntaxKind.NonAnsiPortList, SyntaxKind.PortDeclaration, SyntaxKind.VariableDimension,
    SyntaxKind.ElementSelect, SyntaxKind.EventControlWithExpression, SyntaxKind.ImplicitEventControl,
    SyntaxKind.DelayControl, SyntaxKind.InitialBlock, SyntaxKind.FinalBlock,
    SyntaxKind.ConcurrentAssertionMember, SyntaxKind.AssertPropertyStatement,
    SyntaxKind.ImmediateAssertStatement, SyntaxKind.ImmediateAssertionMember,
    SyntaxKind.PropertyDeclaration, SyntaxKind.SequenceDeclaration, SyntaxKind.AttributeInstance,
    SyntaxKind.ParameterValueAssignment, SyntaxKind.SpecifyBlock, SyntaxKind.CovergroupDeclaration,
}  # fmt: skip
ASSIGNMENTS = {SyntaxKind.NonblockingAssignmentExpression, SyntaxKind.AssignmentExpression}
VALUES = {SyntaxKind.EqualsValueClause, SyntaxKind.NamedPortConnection, SyntaxKind.ReturnStatement}
RADIX = {"b": 2, "o": 8, "d": 10, "h": 16}


@dataclass(frozen=True)
class Bug:
    file: str
    line: int
    start: int  # byte offsets in the file
    end: int
    old: str
    new: str
    what: str
    source: str  # the original line
    column: int

    def apply(self, data: bytes) -> bytes:
        return data[: self.start] + self.new.encode() + data[self.end :]

    def changed_line(self) -> str:
        """The line as it looks with the bug, or the change alone when it spans lines."""
        if "\n" in self.old:
            return self.new
        return self.source[: self.column] + self.new + self.source[self.column + len(self.old) :]


def read(path: Path) -> bytes:
    try:
        data = path.read_bytes()
    except OSError as error:
        raise MutantError(f"cannot read {path}: {error.strerror}") from error
    try:
        data.decode()
        return data
    except UnicodeDecodeError:
        return data.decode("latin-1").encode()


def find(path: Path, includes: list[str] = (), defines: list[str] = ()) -> list[Bug]:
    """All bugs for one file, in the order of the source."""
    data = read(path)
    options = PreprocessorOptions()
    options.predefines = list(defines)
    options.additionalIncludePaths = [str(i) for i in includes]
    manager = SourceManager()
    tree = SyntaxTree.fromText(data.decode(), manager, str(path), str(path), Bag([options]))
    errors = [d for d in tree.diagnostics if d.isError()]
    if errors:
        line = manager.getLineNumber(errors[0].location)
        raise MutantError(f"{path}:{line}: this file does not parse ({errors[0].code})")
    finder = _Finder(str(path), data, manager)
    finder.visit(tree.root, clocked=False, value=False)
    return sorted(finder.bugs, key=lambda b: (b.start, b.end, b.new))


class _Finder:
    def __init__(self, name: str, data: bytes, manager: SourceManager):
        self.name, self.data, self.manager = name, data, manager
        self.bugs: list[Bug] = []

    def visit(self, node, clocked: bool, value: bool) -> None:
        """Walk the tree. `value` is true inside a right-hand side or a condition."""
        kind = node.kind
        if kind in SKIPPED:
            return
        if kind == SyntaxKind.IfGenerate:  # its condition is about parameters, its body is logic
            for part in (node.block, node.elseClause):
                if part:
                    self.visit(part, clocked, value)
            return
        if kind == SyntaxKind.LoopGenerate:
            return self.visit(node.block, clocked, value)
        if kind == SyntaxKind.ForLoopStatement:
            return self.visit(node.statement, clocked, value)
        if kind == SyntaxKind.MultipleConcatenationExpression:  # keep the repeat count
            return self.visit(node.concatenation, clocked, value)
        if kind == SyntaxKind.TimingControlStatement:
            clocked = _has_edge(node.timingControl)
        if kind == SyntaxKind.ConditionalStatement:
            condition = node.predicate
            self.add(condition, "1'b1", "the condition is always true")
            self.add(condition, "1'b0", "the condition is never true")
            self.visit(condition, clocked, True)
            self.visit(node.statement, clocked, value)
            if node.elseClause:
                self.visit(node.elseClause, clocked, value)
            return
        if kind in ASSIGNMENTS:
            return self.visit(node.right, clocked, True)
        if kind == SyntaxKind.ExpressionStatement and node.expr.kind in ASSIGNMENTS and clocked:
            self.add(node, ";", "the assignment is missing")
        if value:
            self.expression(node)
        if kind in (SyntaxKind.StandardCaseItem, SyntaxKind.PatternCaseItem):
            return self.visit(node.clause, clocked, value)
        if kind == SyntaxKind.CaseStatement:
            self.visit(node.expr, clocked, True)
            for item in node.items:
                self.visit(item, clocked, value)
            return
        for child in node:
            if child is not None and not isinstance(child, Token):
                self.visit(child, clocked, value or kind in VALUES)

    def expression(self, node) -> None:
        kind = node.kind
        if kind in SWAPS:
            new, what = SWAPS[kind]
            self.add(node.operatorToken, new, what)
        elif kind in NOTS:
            self.add(node.operatorToken, "", NOTS[kind])
        elif kind == SyntaxKind.ConditionalExpression:
            left, right = self.text(node.left), self.text(node.right)
            if left is not None and right is not None and left != right:
                self.add_range(node.left, node.right, f"{right} : {left}", "the two choices are swapped")
        elif kind == SyntaxKind.IntegerLiteralExpression:
            number = int(node.literal.valueText.replace("_", ""))
            self.add(node, str(number + 1), "the number is one too high")
        elif kind == SyntaxKind.IntegerVectorExpression:
            self.vector(node)

    def vector(self, node) -> None:
        text = self.text(node)
        base = node.base.valueText.lower().strip("'").replace("s", "")
        digits = node.value.valueText.replace("_", "")
        try:
            number = int(digits, RADIX[base])
        except (ValueError, KeyError):  # x and z digits
            return
        size = node.size.valueText
        if text is None or not size.isdigit():
            return
        number += 1 if number + 1 < 1 << int(size) else -1
        if number < 0:  # a zero-width number
            return
        shown = {"b": f"{number:0{len(digits)}b}", "o": f"{number:o}", "d": str(number), "h": f"{number:x}"}
        self.add(node, f"{size}{node.base.valueText}{shown[base]}", "the number is off by one")

    # Text and positions

    def place(self, node) -> tuple[int, int] | None:
        """Byte range of a node, or None when it comes from a macro or another file."""
        span = node.range if isinstance(node, Token) else node.sourceRange
        for end in (span.start, span.end):
            if not self.manager.isFileLoc(end) or self.manager.isIncludedFileLoc(end):
                return None
        return span.start.offset, span.end.offset

    def text(self, node) -> str | None:
        place = self.place(node)
        return self.data[place[0] : place[1]].decode() if place else None

    def add(self, node, new: str, what: str) -> None:
        self.add_range(node, node, new, what)

    def add_range(self, first, last, new: str, what: str) -> None:
        begin, finish = self.place(first), self.place(last)
        if not begin or not finish:
            return
        start, end = begin[0], finish[1]
        old = self.data[start:end].decode()
        if old == new:
            return
        opening = self.data.rfind(b"\n", 0, start) + 1
        closing = self.data.find(b"\n", start)
        line = self.data[opening : closing if closing >= 0 else None].decode().rstrip()
        number = self.data.count(b"\n", 0, start) + 1
        column = len(self.data[opening:start].decode())
        self.bugs.append(Bug(self.name, number, start, end, old, new, what, line, column))


def _has_edge(node) -> bool:
    if isinstance(node, Token):
        return node.kind in (TokenKind.PosEdgeKeyword, TokenKind.NegEdgeKeyword)
    return any(_has_edge(child) for child in node if child is not None)
