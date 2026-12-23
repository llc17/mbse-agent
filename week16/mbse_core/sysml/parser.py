"""V15 two-stage SLL -> LL SysML v2 parser with mixed vehicle+UAV warmup and async background warmup.

Strictly uses low-level ``sysmlpy.antlr_parser`` (``SysMLv2Lexer`` / ``SysMLv2Parser``);
NEVER calls ``sysmlpy.loads()`` or ``sysmlpy.analyze()``.
Zero dependency on ``v14_*``.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import sys
import threading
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

# Guard ANTLR's shared class-level _decisionToDFA during concurrent background warmup / parses
_PARSE_LOCK = threading.RLock()
_WARMUP_STATE_LOCK = threading.Lock()
_WARMUP_DONE = False
_WARMUP_ELAPSED_S: float | None = None
_WARMUP_THREAD: threading.Thread | None = None
_WARMUP_ERROR: BaseException | None = None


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
        return source[self.start_char : self.end_char]

    def to_dict(self) -> dict[str, int]:
        return asdict(self)


@dataclass(frozen=True)
class ParseResult:
    """Output of two-stage SLL -> LL parsing."""

    tree: Any
    source: str
    mode: str  # "SLL" | "LL-fallback"
    elapsed_s: float


def span_from_node(node: Any) -> SourceSpan | None:
    """Compute a ``SourceSpan`` from any ANTLR ``ParserRuleContext`` or ``TerminalNode``."""
    if node is None:
        return None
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
    """Extract the exact RHS expression ``SourceSpan`` from a ``FeatureValueContext`` node."""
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
    """Parse SysML v2 *source* using standard ANTLR two-stage SLL -> LL prediction."""
    if not isinstance(source, str) or not source.strip():
        raise SysMLSyntaxError("Syntax error at 1:0: SysML source is empty.")

    clean_source = source.lstrip("\ufeff")
    t0 = time.perf_counter()

    with _PARSE_LOCK:
        # Stage 1: fast SLL mode with immediate bail-out on ambiguity/syntax error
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
            if not lexer_listener.errors and parser._input.LA(1) == -1:
                return ParseResult(
                    tree=tree,
                    source=clean_source,
                    mode="SLL",
                    elapsed_s=time.perf_counter() - t0,
                )
        except ParseCancellationException:
            pass

        # Stage 2: full LL fallback with exact syntax diagnostics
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


# Mixed stair-climber + multirotor UAV representative warmup snippet covering every V15 DFA path.
MIXED_WARMUP_SNIPPET = """package V15MixedWarmup {
    doc /* 爬楼车 + 无人机混合语法 DFA 预热样板 */
    private import ScalarValues::*;

    package Library {
        metadata def Locked { attribute source : String; }
        metadata def Origin { attribute level : String; attribute refId : String; }
        metadata def Equivalent { attribute members : String; attribute count : Integer; attribute note : String; }
        metadata def BackendHint { attribute backend : String; }
        metadata def JudgeBinding { attribute metricKey : String; attribute unitScale : Real; attribute autoVerifiable : Boolean; }

        // Stair-climber mechanical constructs
        port def MountPort;
        part def Wheel {
            attribute dx : Real = 0.0;
            attribute radius : Real;
            attribute wheelMass : Real;
            attribute wheelInertia : Real = 0.5 * wheelMass * radius ** 2;
            attribute driven : Boolean;
            port hub : MountPort;
        }
        connection def RevoluteJoint { end port parent : MountPort; end port child : MountPort; }

        // Multirotor UAV electrical / signal / mechanical item, port, conjugation, interface, flow constructs
        item def DCBusPower { attribute voltageV : Real; attribute currentA : Real; }
        item def PwmSignal { attribute rateHz : Real; }
        port def PowerOutPort { out item pwr : DCBusPower; }
        port def PowerInPort { in item pwr : DCBusPower; }
        port def SignalPort { inout item cmd : PwmSignal; }
        interface def PowerBusInterface {
            end supplier : PowerOutPort;
            end consumer : ~PowerOutPort;
        }
        part def BatteryPack {
            attribute cells : Integer = 4;
            attribute capacityAh : Real = 5.0;
            port pwrOut : PowerOutPort;
        }
        part def EscUnit {
            attribute contCurrentMaxA : Real = 20.0;
            port pwrIn : ~PowerOutPort;
            port pwrInDirect : PowerInPort;
            port pwmIn : SignalPort;
        }
    }

    package Environment {
        private import Library::*;
        attribute stepCount : Integer = 3 { @Locked { source = "user"; } }
        attribute faces : Real[*] = (0.0, 0.3);
        attribute empty : Real[*] = ();
        attribute payloadMassKg : Real = 0.30 { @Origin { level = "L1"; refId = "warmup"; } }
    }

    package Vehicle {
        private import Library::*;
        part def HybridWarmupSystem {
            @BackendHint { backend = "V15Generic"; }
            part <P1> w : Wheel {
                doc /* 预热轮组 */
                @Equivalent { members = "W1..2"; count = 2; note = "左右等效"; }
                :>> dx = -0.23 { @Locked { source = "user"; } }
                :>> radius = 0.15;
                :>> driven = true;
            }
            part <U1> bat : BatteryPack {
                doc /* 预热电池 */
                :>> cells = 4 { @Locked { source = "kit"; } }
                :>> capacityAh = 5.0 { @Origin { level = "L1"; refId = "bat_ref"; } }
            }
            part <U2> esc : EscUnit {
                doc /* 预热电调 */
                @Equivalent { members = "ESC1..4"; count = 4; note = "四路等效"; }
                :>> contCurrentMaxA = 20.0 { @Origin { level = "L0"; refId = "frozen"; } }
            }
            connection <J1> j : RevoluteJoint connect w.hub to w.hub;
            interface <IF1> batToEsc : PowerBusInterface connect bat.pwrOut to esc.pwrIn;
            flow <FL1> of DCBusPower from bat.pwrOut.pwr to esc.pwrIn.pwr;
        }
    }

    package Requirements {
        private import Library::*;
        private import Vehicle::*;
        requirement def <R1> WarmupReq {
            doc /* 预热区间与指标约束 */
            @JudgeBinding { metricKey = "propulsion.twr"; unitScale = 1.0; autoVerifiable = true; }
            subject sys : HybridWarmupSystem;
            attribute x : Real;
            require constraint { x >= 2.0 and x < 90.0 }
        }
        part sys : HybridWarmupSystem;
        requirement r1 : WarmupReq;
        satisfy r1 by sys;
        verification def SimulationJudge {
            subject sys : HybridWarmupSystem;
            objective { verify r1; }
        }
    }
}
"""


def warmup_parser() -> float:
    """Warm up ANTLR DFA/ATN caches with the mixed stair-climber + UAV snippet."""
    global _WARMUP_DONE, _WARMUP_ELAPSED_S, _WARMUP_ERROR
    with _PARSE_LOCK:
        with _WARMUP_STATE_LOCK:
            if _WARMUP_DONE and _WARMUP_ELAPSED_S is not None:
                return _WARMUP_ELAPSED_S
        res = parse_sysml(MIXED_WARMUP_SNIPPET)
        with _WARMUP_STATE_LOCK:
            _WARMUP_DONE = True
            _WARMUP_ELAPSED_S = res.elapsed_s
            _WARMUP_ERROR = None
        return res.elapsed_s


def is_parser_warmed() -> bool:
    with _WARMUP_STATE_LOCK:
        return _WARMUP_DONE


def get_warmup_elapsed_s() -> float | None:
    with _WARMUP_STATE_LOCK:
        return _WARMUP_ELAPSED_S


def start_async_warmup() -> threading.Thread | None:
    """Start idempotent daemon-thread background parser warmup (non-blocking)."""
    global _WARMUP_THREAD
    with _WARMUP_STATE_LOCK:
        if _WARMUP_DONE:
            return None
        if _WARMUP_THREAD is not None and _WARMUP_THREAD.is_alive():
            return _WARMUP_THREAD

        def _worker() -> None:
            global _WARMUP_ERROR
            try:
                warmup_parser()
            except BaseException as exc:  # pragma: no cover - defensive
                with _WARMUP_STATE_LOCK:
                    _WARMUP_ERROR = exc

        t = threading.Thread(target=_worker, name="v15-sysml-warmup", daemon=True)
        _WARMUP_THREAD = t
        t.start()
        return t


def wait_for_warmup_if_running(
    *,
    announce: bool = False,
    wait_timeout: float | None = None,
) -> float | None:
    """Block until any active background warmup thread finishes without starting a new warmup.

    Raises ``TimeoutError`` if *wait_timeout* expires while the background warmup is still running,
    or ``RuntimeError`` if the background warmup failed with an exception.
    """
    with _WARMUP_STATE_LOCK:
        if _WARMUP_DONE and _WARMUP_ELAPSED_S is not None:
            return _WARMUP_ELAPSED_S
        running = _WARMUP_THREAD if (_WARMUP_THREAD is not None and _WARMUP_THREAD.is_alive()) else None
        if running is None:
            if _WARMUP_ERROR is not None:
                raise RuntimeError(f"SysML 后台预热失败：{_WARMUP_ERROR}") from _WARMUP_ERROR
            return None

    if announce:
        print(
            "[SysML] 正在等待后台 SysML v2 解析器预热同步完成（消除多线程解析竞态）...",
            file=sys.stderr,
            flush=True,
        )

    running.join(timeout=wait_timeout)
    with _WARMUP_STATE_LOCK:
        if _WARMUP_ERROR is not None:
            raise RuntimeError(f"SysML 后台预热失败：{_WARMUP_ERROR}") from _WARMUP_ERROR
        if _WARMUP_DONE and _WARMUP_ELAPSED_S is not None:
            return _WARMUP_ELAPSED_S
    if running.is_alive():
        raise TimeoutError(
            f"SysML 后台预热在 {wait_timeout} 秒内尚未完成，已停止等待且未触发二次预热。"
        )
    return get_warmup_elapsed_s()


def ensure_parser_warmed(*, announce: bool = True, wait_timeout: float | None = None) -> float:
    """Ensure the mixed SysML v2 parser DFA is warmed, printing a friendly Chinese notice on cold start.

    If an async background warmup is already in progress and does not finish within *wait_timeout*,
    raises ``TimeoutError`` instead of falling through to a duplicate ``warmup_parser()`` call.
    """
    with _WARMUP_STATE_LOCK:
        if _WARMUP_DONE and _WARMUP_ELAPSED_S is not None:
            return _WARMUP_ELAPSED_S
        running = _WARMUP_THREAD if (_WARMUP_THREAD is not None and _WARMUP_THREAD.is_alive()) else None

    if announce:
        print(
            "[SysML] 正在首次预热 SysML v2 解析器（首次约需 15–22 秒，同进程后续解析将进入毫秒级 SLL 快路径）...",
            file=sys.stderr,
            flush=True,
        )

    if running is not None:
        running.join(timeout=wait_timeout)
        with _WARMUP_STATE_LOCK:
            if _WARMUP_ERROR is not None:
                raise RuntimeError(f"SysML 后台预热失败：{_WARMUP_ERROR}") from _WARMUP_ERROR
            if _WARMUP_DONE and _WARMUP_ELAPSED_S is not None:
                return _WARMUP_ELAPSED_S
        if running.is_alive():
            raise TimeoutError(
                f"SysML 解析器后台预热在 {wait_timeout} 秒内尚未完成（已避免触发二次预热）。"
            )

    return warmup_parser()


__all__ = [
    "MIXED_WARMUP_SNIPPET",
    "ParseResult",
    "SourceSpan",
    "SysMLSyntaxError",
    "ensure_parser_warmed",
    "extract_value_span",
    "get_warmup_elapsed_s",
    "is_parser_warmed",
    "parse_sysml",
    "span_from_node",
    "start_async_warmup",
    "wait_for_warmup_if_running",
    "warmup_parser",
]
