"""Vendored copy of week15/v14_sysml/parser.py (V14 baseline commit f3bab07).

Isolated inside week16/m0_probe/_vendor_v14/ so V15 never imports read-only week15 directly.

Two-stage SLL -> LL ANTLR parser wrapper around sysmlpy's low-level ANTLR grammar.

NEVER calls ``sysmlpy.loads()`` or ``sysmlpy.analyze()`` (per M0 probe conclusions).
Provides exact ``SourceSpan`` extraction for both syntax elements and scalar RHS ``value_span``.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import time
from typing import Any

from antlr4 import CommonTokenStream, InputStream
from antlr4.atn.PredictionMode import PredictionMode
from antlr4.error.ErrorStrategy import BailErrorStrategy
from antlr4.error.Errors import ParseCancellationException
from sysmlpy.antlr_parser import (
    ANTLRErrorListener,
    SysMLSyntaxError,
    SysMLv2Lexer,
    SysMLv2Parser,
)


@dataclass(frozen=True)
class SourceSpan:
    """Exact 1-based line, 0-based column, and 0-based Python slice char offsets."""

    start_line: int
    start_col: int
    end_line: int
    end_col: int
    start_char: int
    end_char: int

    def slice_text(self, source: str) -> str:
        """Return the exact substring from *source* covered by this span."""
        return source[self.start_char:self.end_char]

    def to_dict(self) -> dict[str, int]:
        return asdict(self)


@dataclass(frozen=True)
class ParseResult:
    """Output of two-stage SLL -> LL parsing."""

    tree: Any
    source: str
    mode: str  # "SLL" or "LL-fallback"
    elapsed_s: float


def span_from_node(node: Any) -> SourceSpan | None:
    """Compute a ``SourceSpan`` from any ANTLR ``ParserRuleContext`` or ``TerminalNode``."""
    if node is None:
        return None
    # TerminalNode has .symbol; ParserRuleContext has .start and .stop
    if hasattr(node, "symbol") and node.symbol is not None:
        tok = node.symbol
        text = tok.text or ""
        lines = text.split("\n")
        if len(lines) == 1:
            end_line = tok.line
            end_col = tok.column + len(text)
        else:
            end_line = tok.line + len(lines) - 1
            end_col = len(lines[-1])
        return SourceSpan(
            start_line=tok.line,
            start_col=tok.column,
            end_line=end_line,
            end_col=end_col,
            start_char=tok.start,
            end_char=tok.stop + 1,
        )
    start = getattr(node, "start", None)
    stop = getattr(node, "stop", None)
    if start is None or stop is None:
        return None
    stop_text = stop.text or ""
    lines = stop_text.split("\n")
    if len(lines) == 1:
        end_line = stop.line
        end_col = stop.column + len(stop_text)
    else:
        end_line = stop.line + len(lines) - 1
        end_col = len(lines[-1])
    return SourceSpan(
        start_line=start.line,
        start_col=start.column,
        end_line=end_line,
        end_col=end_col,
        start_char=start.start,
        end_char=stop.stop + 1,
    )


def extract_value_span(feature_value_ctx: Any) -> SourceSpan | None:
    """Extract the exact RHS expression ``SourceSpan`` from a ``FeatureValueContext`` node.

    In SysMLv2 grammar, ``FeatureValueContext`` has shape ``['=' | ':=' | 'default' ...] OwnedExpressionContext``.
    Returning the span of the ``OwnedExpressionContext`` allows M2 to perform surgical in-place
    value replacement while preserving comments, indentation, and trailing ``@Locked`` metadata.
    """
    if feature_value_ctx is None or not hasattr(feature_value_ctx, "getChildCount"):
        return None
    for i in range(feature_value_ctx.getChildCount()):
        child = feature_value_ctx.getChild(i)
        if type(child).__name__ == "OwnedExpressionContext":
            return span_from_node(child)
    return None


def _build_parser(source: str, *, collect_errors: bool) -> tuple[SysMLv2Parser, ANTLRErrorListener | None]:
    lexer = SysMLv2Lexer(InputStream(source))
    lexer.removeErrorListeners()
    listener = ANTLRErrorListener() if collect_errors else None
    if listener is not None:
        lexer.addErrorListener(listener)
    tokens = CommonTokenStream(lexer)
    parser = SysMLv2Parser(tokens)
    parser.removeErrorListeners()
    if listener is not None:
        parser.addErrorListener(listener)
    return parser, listener


def parse_sysml(source: str) -> ParseResult:
    """Parse SysML v2 *source* using standard ANTLR two-stage SLL -> LL prediction.

    Raises ``SysMLSyntaxError`` with line/column diagnostics on any syntax error.
    """
    if not isinstance(source, str) or not source.strip():
        raise SysMLSyntaxError("Syntax error at 1:0: SysML source is empty.")

    # Normalize UTF-8 BOM if present while keeping caller string indexing consistent
    clean_source = source.lstrip("\ufeff")
    t0 = time.perf_counter()

    # Stage 1: fast SLL mode with immediate bail-out on any ambiguity/error.
    # Also attach a lightweight lexer error listener so invalid lexer tokens (like bad numbers/chars)
    # don't sneak past SLL without triggering LL error reporting.
    lexer_listener = ANTLRErrorListener()
    lexer = SysMLv2Lexer(InputStream(clean_source))
    lexer.removeErrorListeners()
    lexer.addErrorListener(lexer_listener)
    parser = SysMLv2Parser(CommonTokenStream(lexer))
    parser.removeErrorListeners()
    parser._interp.predictionMode = PredictionMode.SLL
    parser._errHandler = BailErrorStrategy()

    try:
        tree = parser.rootNamespace()
        if not lexer_listener.errors and parser._input.LA(1) == -1:  # Token.EOF == -1
            return ParseResult(
                tree=tree,
                source=clean_source,
                mode="SLL",
                elapsed_s=time.perf_counter() - t0,
            )
    except ParseCancellationException:
        pass

    # Stage 2: full LL fallback with complete syntax error reporting.
    parser_ll, listener_ll = _build_parser(clean_source, collect_errors=True)
    assert listener_ll is not None
    parser_ll._interp.predictionMode = PredictionMode.LL
    tree_ll = parser_ll.rootNamespace()
    if listener_ll.errors:
        raise SysMLSyntaxError("\n".join(listener_ll.errors))
    if parser_ll._input.LA(1) != -1:
        tok = parser_ll._input.LT(1)
        raise SysMLSyntaxError(
            f"Syntax error at {tok.line}:{tok.column}: unexpected trailing token {tok.text!r}"
        )
    return ParseResult(
        tree=tree_ll,
        source=clean_source,
        mode="LL-fallback",
        elapsed_s=time.perf_counter() - t0,
    )


def warmup_parser() -> float:
    """Warm up the ANTLR DFA/ATN caches once per process with a full representative V14 snippet."""
    snippet = """package Warmup {
    doc /* 预热样板 */
    private import ScalarValues::*;
    package Library {
        port def MountPort;
        metadata def Locked { attribute source : String; }
        metadata def Equivalent { attribute members : String; attribute count : Integer; attribute note : String; }
        metadata def BackendHint { attribute backend : String; }
        metadata def JudgeBinding { attribute metricKey : String; attribute unitScale : Real; attribute autoVerifiable : Boolean; }
        part def Payload {
            port base : MountPort;
        }
        part def Wheel {
            attribute dx : Real = 0.0;
            attribute radius : Real;
            attribute wheelMass : Real;
            attribute wheelInertia : Real = 0.5 * wheelMass * radius ** 2;
            attribute driven : Boolean;
            port hub : MountPort;
        }
        part def SwingArm {
            attribute dx : Real = 0.0;
            attribute phiMinDeg : Real;
            port base : MountPort;
            port tip : MountPort;
        }
        connection def RevoluteJoint { end port parent : MountPort; end port child : MountPort; }
        connection def FixedJoint { end port parent : MountPort; end port child : MountPort; }
    }
    package Environment {
        private import Library::*;
        attribute stepCount : Integer = 3 { @Locked { source = "user"; } }
        attribute firstRiserX : Real = 1.0 { @Locked { source = "user"; } }
        attribute faces : Real[*] = (0.0, 0.3);
        attribute empty : Real[*] = ();
    }
    package Solver {
        private import Library::*;
        attribute solverName : String = "DASSL";
        attribute tolerance : Real = 1e-06;
    }
    package Vehicle {
        private import Library::*;
        part def ClimbingVehicle {
            @BackendHint { backend = "V13MultiBody"; }
            part <P0> p : Payload {
                doc /* 预热载荷 */
                @Equivalent { members = "P0"; count = 1; note = "预热"; }
            }
            part <P1> w : Wheel {
                doc /* 预热轮组 */
                @Equivalent { members = "P1"; count = 2; note = "左右等效"; }
                :>> dx = -0.23 { @Locked { source = "user"; } }
                :>> radius = 0.15 { @Locked { source = "user"; } }
                :>> driven = true;
            }
            part <P2> a : SwingArm {
                doc /* 预热摆臂 */
                :>> dx = 0.32;
                :>> phiMinDeg = -25.0 { @Locked { source = "user"; } }
            }
            connection <J0> f : FixedJoint connect a.tip to p.base;
            connection <J1> j : RevoluteJoint connect w.hub to w.hub {
                @Equivalent { members = "J1"; count = 1; note = "预热"; }
            }
        }
    }
    package Requirements {
        private import Library::*;
        private import Vehicle::*;
        requirement def <R1> Req {
            doc /* 预热需求 */
            @JudgeBinding { metricKey = "k"; unitScale = 0.001; autoVerifiable = true; }
            subject vehicle : ClimbingVehicle;
            attribute x : Real;
            require constraint { x <= 1e-07 }
        }
        requirement def <R2> RangeReq {
            doc /* 预热区间需求 */
            @JudgeBinding { metricKey = "k2"; unitScale = 1.0; autoVerifiable = true; }
            subject vehicle : ClimbingVehicle;
            attribute pitchDeg : Real;
            require constraint { pitchDeg > -90.0 and pitchDeg < 90.0 }
        }
        requirement def <R3> MissionReq {
            doc /* 预热过程需求 */
            @JudgeBinding { metricKey = "task.conclusion"; unitScale = 1.0; autoVerifiable = true; }
            subject vehicle : ClimbingVehicle;
            attribute upExitX : Real = 7.56;
        }
        part vehicle : ClimbingVehicle;
        requirement r : Req;
        requirement r2 : RangeReq;
        requirement r3 : MissionReq;
        satisfy r by vehicle;
        satisfy r2 by vehicle;
        satisfy r3 by vehicle;
        verification def SimulationJudge {
            subject vehicle : ClimbingVehicle;
            objective { verify r; verify r2; verify r3; }
        }
    }
}
"""
    res = parse_sysml(snippet)
    return res.elapsed_s


__all__ = [
    "ParseResult",
    "SourceSpan",
    "SysMLSyntaxError",
    "extract_value_span",
    "parse_sysml",
    "span_from_node",
    "warmup_parser",
]
