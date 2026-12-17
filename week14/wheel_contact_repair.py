"""Offline repair of the supported standalone orthogonal stair contact routine.

The contact geometry uses explicit ownership of shared endpoints, as in the
product's V13Planar.ContactPatch. This adapter retains the scalar draft's force
law, accumulators and interfaces. It only recognizes the route and local
algorithms whose endpoint ownership can be checked from their source.
"""

from hashlib import sha256
import math
import re


_NAME = r"[A-Za-z_][A-Za-z_0-9]*"
_NUMBER = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
_COMMENTS = re.compile(r'"(?:\\.|[^"\\])*"|/\*[\s\S]*?\*/|//[^\r\n]*')
_TOKEN = re.compile(rf"{_NAME}|\d+(?:\.\d*)?(?:[eE][+-]?\d+)?|:=|<=|>=|==|<>|[^\s]")
_FUNCTION = re.compile(rf"\bfunction\s+({_NAME})\b(?P<body>[\s\S]*?)\bend\s+\1\s*;")
_ROUTE = ("stepCount", "stepRise", "stepRun", "lastRise19", "lastRise20", "gap19", "gap20",
          "firstRiserX", "downEntryX")
_SEGMENT_INPUTS = "px pz r vcx vcz w ax az bx bz nx0 nz0 k c mu slipScale"
_SEGMENT_OUTPUTS = "Fx Fz torque normalForce upwardForce pen contactX contactZ elasticEnergy dissipationRate active"
_SEGMENT_VARS = "abx abz denom tproj qx qz dx dz dist nx nz vn nd nTotal tx tz vt ft penLocal sdfree"
_FORCE_INPUTS = "contactK contactC frictionMu slipScale"
_TERRAIN_OUTPUTS = "Fx Fz contactTorque normalForce upwardForce penetration contactX contactZ elasticEnergy dissipationRate supportUp supportStep"

_PROJECT = """
abx := bx - ax; abz := bz - az; denom := abx*abx + abz*abz;
if denom > 1e-18 then
  tproj := ((px - ax)*abx + (pz - az)*abz)/denom;
  if tproj < 0.0 then tproj := 0.0;
  elseif tproj > 1.0 then tproj := 1.0;
  end if;
else tproj := 0.0;
end if;
qx := ax + tproj*abx;
qz := az + tproj*abz;
"""
_ORTHOGONAL_PROJECT = """
if az == bz then
  qx := min(max(px, ax), bx);
  qz := az;
  atStart := px <= ax;
  atEnd := px >= bx;
else
  qx := ax;
  qz := min(max(pz, min(az, bz)), max(az, bz));
  atStart := if az < bz then pz <= az else pz >= az;
  atEnd := if az < bz then pz >= bz else pz <= bz;
end if;
"""
_FORCE = """
dx := px - qx; dz := pz - qz; dist := sqrt(dx*dx + dz*dz);
if dist > 1e-12 then nx := dx/dist; nz := dz/dist;
else nx := nx0; nz := nz0;
end if;
penLocal := r - dist;
sdfree := (px - ax)*nx0 + (pz - az)*nz0;
if {active} then
  vn := vcx*nx + vcz*nz;
  nd := if vn < 0.0 then -c*vn else 0.0;
  nTotal := k*penLocal + nd;
  tx := nz; tz := -nx; vt := vcx*tx + vcz*tz - r*w;
  ft := -mu*nTotal*tanh(vt/slipScale);
  Fx := nTotal*nx + ft*tx; Fz := nTotal*nz + ft*tz; torque := -r*ft;
  normalForce := nTotal; upwardForce := nTotal*nz; pen := penLocal;
  contactX := qx; contactZ := qz;
  elasticEnergy := 0.5*k*penLocal*penLocal; dissipationRate := -ft*vt - nd*vn;
  active := 1.0;
end if;
"""
_ASCENT = """
if i <= stepCount - 2 then rise := stepRise;
elseif i == stepCount - 1 then rise := lastRise19; else rise := lastRise20;
end if;
zCur := zPrev + rise;
if i <= stepCount - 3 then xNext := xCur + stepRun;
elseif i == stepCount - 2 then xNext := xCur + gap19;
elseif i == stepCount - 1 then xNext := xCur + gap20; else xNext := downEntryX;
end if;
"""
_DESCENT = """
if i == 1 then drop := lastRise20;
elseif i == 2 then drop := lastRise19; else drop := stepRise;
end if;
zCur := {level};
if i == 1 then xNext := xCur + gap20;
elseif i == 2 then xNext := xCur + gap19;
elseif i < stepCount then xNext := xCur + stepRun; else xNext := xCur + 10.0;
end if;
"""
_GEOMETRY_VARS = "Real xCur; Real xNext; Real zPrev; Real zCur; Real rise; Real drop;"
_TREAD = "xCur, zCur, xNext, zCur, 0.0, 1.0"
_ASCENT_FACE = "xCur, zPrev, xCur, zCur, -1.0, 0.0"
_DESCENT_FACE = "xCur, zPrev, xCur, zCur, 1.0, 0.0"
_TOP_HEIGHT = "zTop := (stepCount - 2)*stepRise + lastRise19 + lastRise20;"
_FACE_OWNERSHIP = ", not (cx >= xCur and cz - zPrev > -1e-10), not (cx <= xCur and cz - zCur > -1e-10)"
_MEMBERSHIP = """
if not found then
  if px >= xCur and px < xNext then zGround := zCur; found := true; end if;
end if;
"""
# This is the same finite-boundary projection used by V13Planar.intrusionDepth.
_NEAREST_BOUNDARY = """
qz := min(max(pz, min(zPrev, zCur)), max(zPrev, zCur));
nearest := min(nearest, sqrt((px - xCur)^2 + (pz - qz)^2));
qx := {tread_x};
nearest := min(nearest, sqrt((px - qx)^2 + (pz - zCur)^2));
"""
_DUPLICATE = "Modelica 同一轮的相邻地形线段会重复累计共享端点的接触力、功和弹性能。"
_VERTICAL_DEPTH = "Modelica 轮心侵入量仅取竖直高度差，须采用轮心至暴露实体边界的最短距离。"
_UNSUPPORTED = "Modelica 线段接触或轮心侵入写法未能通过本地静态核验，无法安全应用共享端点修复。"


def _declare(names, prefix="", kind="Real"):
    return "\n".join(f"{prefix}{kind} {name};" for name in names.split())


def _route_inputs():
    return "input Integer stepCount;\n" + _declare(" ".join(_ROUTE[1:]), "input ")


def _segment(repaired):
    variables = _SEGMENT_VARS.split()
    ownership = local = ""
    active = "penLocal > 0.0 and sdfree > -1e-10"
    if repaired:
        variables = variables[4:]
        ownership = "input Boolean keepStart = true; input Boolean keepEnd = true;"
        local = "Boolean atStart; Boolean atEnd;"
        active += " and (not atStart or keepStart) and (not atEnd or keepEnd)"
    return "\n".join([
        _declare(_SEGMENT_INPUTS, "input "), ownership, _declare(_SEGMENT_OUTPUTS, "output "),
        "protected", _declare(" ".join(variables)), local, "algorithm",
        " ".join(f"{name} := 0.0;" for name in _SEGMENT_OUTPUTS.split()),
        _ORTHOGONAL_PROJECT if repaired else _PROJECT, _FORCE.format(active=active),
    ])


def _contact_candidate(segment_name, coordinates, ownership="", ascent_support=False):
    return f"""
(fx1, fz1, tq1, n1, up1, pen1, qx1, qz1, el1, ds1, act1) :=
  {segment_name}(cx, cz, r, vcx, vcz, w, {coordinates}, contactK, contactC, frictionMu, slipScale{ownership});
if act1 > 0.5 then
  fxAcc := fxAcc + fx1; fzAcc := fzAcc + fz1; tqAcc := tqAcc + tq1;
  nAcc := nAcc + n1; upAcc := upAcc + up1;
  if pen1 > penMax then penMax := pen1; end if;
  weightAcc := weightAcc + n1; cxWeight := cxWeight + n1*qx1; czWeight := czWeight + n1*qz1;
  elAcc := elAcc + el1; dsAcc := dsAcc + ds1;
  {"if up1 > 0.0 then suppAcc := suppAcc + up1; if i > stepAccInt then stepAccInt := i; end if; end if;" if ascent_support else ""}
end if;
"""


def _stair_loops(ascent, descent, repaired):
    pre_descent = "" if repaired else "zPrev := zTop;"
    level = "if i == stepCount then 0.0 else zPrev - drop" if repaired else "zPrev - drop"
    return f"""
xCur := firstRiserX; zPrev := 0.0;
for i in 1:stepCount loop
{_ASCENT}
{ascent}
xCur := xNext; zPrev := zCur;
end for;
xCur := downEntryX; {pre_descent}
for i in 1:stepCount loop
{_DESCENT.format(level=level)}
{descent}
xCur := xNext; zPrev := zCur;
end for;
"""


def _terrain(segment_name, repaired):
    acc = "fxAcc fzAcc tqAcc nAcc upAcc penMax cxWeight czWeight weightAcc elAcc dsAcc suppAcc"
    ownership = _FACE_OWNERSHIP if repaired else ""
    return "\n".join([
        _declare("cx cz r vcx vcz w", "input "), _route_inputs(), _declare(_FORCE_INPUTS, "input "),
        _declare(_TERRAIN_OUTPUTS, "output "), "protected", _declare(acc), "Integer stepAccInt;",
        _declare("fx1 fz1 tq1 n1 up1 pen1 qx1 qz1 el1 ds1 act1"), "Integer i;", _GEOMETRY_VARS,
        "" if repaired else "Real zTop;", "algorithm",
        " ".join(f"{name} := 0.0;" for name in acc.split()), "stepAccInt := 0;",
        "" if repaired else _TOP_HEIGHT,
        _contact_candidate(segment_name, "firstRiserX - 30.0, 0.0, firstRiserX, 0.0, 0.0, 1.0"),
        _stair_loops(_contact_candidate(segment_name, _ASCENT_FACE, ownership)
                     + _contact_candidate(segment_name, _TREAD, ascent_support=True),
                     _contact_candidate(segment_name, _DESCENT_FACE, ownership)
                     + _contact_candidate(segment_name, _TREAD), repaired),
        """Fx := fxAcc; Fz := fzAcc; contactTorque := tqAcc; normalForce := nAcc;
        upwardForce := upAcc; penetration := penMax;
        if weightAcc > 1e-12 then contactX := cxWeight/weightAcc; contactZ := czWeight/weightAcc;
        else contactX := 0.0; contactZ := 0.0; end if;
        elasticEnergy := elAcc; dissipationRate := dsAcc;
        supportUp := suppAcc; supportStep := 1.0*stepAccInt;""",
    ])


def _intrusion(repaired):
    nearest_start = nearest_up = nearest_down = ""
    membership_down = _MEMBERSHIP
    finish = "intrusion := zGround - pz; if intrusion < 0.0 then intrusion := 0.0; end if;"
    if repaired:
        nearest_start = "nearest := sqrt((px - min(px, firstRiserX))^2 + pz^2);"
        nearest_up = _NEAREST_BOUNDARY.format(tread_x="min(max(px, xCur), xNext)")
        nearest_down = _NEAREST_BOUNDARY.format(
            tread_x="if i == stepCount then max(px, xCur) else min(max(px, xCur), xNext)"
        )
        membership_down = _MEMBERSHIP.replace("px < xNext", "(i == stepCount or px < xNext)")
        finish = "intrusion := if pz < zGround then nearest else 0.0;"
    return "\n".join([
        _declare("px pz", "input "), _route_inputs(), "output Real intrusion; protected Real zGround;",
        "Real nearest; Real qx; Real qz;" if repaired else "Real zTop;",
        "Integer i;", _GEOMETRY_VARS, "Boolean found; algorithm",
        "" if repaired else _TOP_HEIGHT,
        "zGround := 0.0; found := false; if px < firstRiserX then zGround := 0.0; found := true; end if;",
        nearest_start, _stair_loops(_MEMBERSHIP + nearest_up, membership_down + nearest_down, repaired), finish,
    ])


def _masked(source):
    return _COMMENTS.sub(lambda match: re.sub(r"[^\r\n]", " ", match[0]), source)


def _model_layout(code, functions):
    """Keep bound wheel calls and supported positive, ordered geometry attributable."""
    model = _FUNCTION.sub(" ", code)
    if not re.fullmatch(rf"\s*(?:within\s*;\s*)?model\s+({_NAME})\b[\s\S]*\bend\s+\1\s*;\s*", model):
        return False
    if re.search(r"\b(?:function|package|model|extends|redeclare)\b", model[model.index("model") + 5:]):
        return False
    values = {}
    for name in _ROUTE:
        kind = "Integer" if name == "stepCount" else "Real"
        found = re.findall(rf"\bparameter\s+{kind}\s+{name}\s*=\s*({_NUMBER})\s*;", model)
        if len(found) != 1:
            return False
        values[name] = float(found[0])
    if not all(math.isfinite(value) for value in values.values()):
        return False
    count = values["stepCount"]
    if not count.is_integer() or count < 3 or any(values[name] <= 0 for name in _ROUTE[1:7]):
        return False
    # Geometry follows the same ordered list in both contact and intrusion.
    rises = (values["stepRise"], values["lastRise19"], values["lastRise20"])
    steps = (values["stepRun"], values["gap19"], values["gap20"])
    height = (count - 2) * rises[0] + rises[1] + rises[2]
    first, entry = values["firstRiserX"], values["downEntryX"]
    length = (count - 3) * steps[0] + steps[1] + steps[2]
    end = entry + length
    if (not math.isfinite(height) or not math.isfinite(end) or first + length >= entry
            or height - min(rises) >= height or end - min(steps) >= end or end + 10 <= end
            or first - 30 >= first):
        return False

    segment, terrain, intrusion = functions
    if re.search(rf"\b{segment}\b", model):
        return False
    # These functions have scalar wheel state, so each call creates an independent contact set.
    route = tuple(_ROUTE)
    wheels = set()
    centers = set()
    for name, count, target in [(terrain, 6, wheels), (intrusion, 2, centers)]:
        calls = list(re.finditer(rf"\b{name}\s*\(([^()]*)\)", model))
        if not calls or len(re.findall(rf"\b{name}\b", model)) != len(calls):
            return False
        tail = route + (tuple(_FORCE_INPUTS.split()) if count == 6 else ())
        for call in calls:
            args = tuple(arg.strip() for arg in call[1].split(","))
            if args[count:] != tail or any(not re.fullmatch(_NAME, arg) for arg in args[:count]):
                return False
            target.add(args[:2])
    return wheels == centers


def _inspect(source):
    code = _masked(source)
    functions = list(_FUNCTION.finditer(code))
    segment_candidates = [fn for fn in functions if re.search(r"\btproj\s*:=|\batStart\s*:=", fn["body"])]
    terrain_candidates = [fn for fn in functions if re.search(r"\belAcc\s*:=|\bstepAccInt\s*:=", fn["body"])]
    intrusion_candidates = [fn for fn in functions if re.search(r"\bintrusion\s*:=|\bzGround\s*:=", fn["body"])]
    candidates = (segment_candidates, terrain_candidates, intrusion_candidates)
    if not any(candidates) and not re.search(r"\b(?:segmentContact|terrainContact|terrainIntrusion)\b", code):
        return "NOT_RECOGNIZED", [], []
    if any(len(items) != 1 for items in candidates):
        return "FAIL", [_UNSUPPORTED], []
    segment, terrain, intrusion = (items[0] for items in candidates)
    owned = (segment, terrain, intrusion)
    names = [fn[1] for fn in owned]
    if (len(set(names)) != len(names) or any(sum(fn[1] == name for fn in functions) != 1 for name in names)
            or not _model_layout(code, names)):
        return "FAIL", [_UNSUPPORTED], []
    for fn in functions:
        if fn not in owned and any(re.search(rf"\b{name}\b", fn["body"]) for name in names):
            return "FAIL", [_UNSUPPORTED], []
    expected = (_segment(False), _terrain(segment[1], False), _intrusion(False))
    corrected = (_segment(True), _terrain(segment[1], True), _intrusion(True))
    modes = []
    for fn, original, repaired in zip(owned, expected, corrected):
        actual = _TOKEN.findall(fn["body"])
        if actual == _TOKEN.findall(original):
            modes.append(False)
        elif actual == _TOKEN.findall(repaired):
            modes.append(True)
        else:
            return "FAIL", [_UNSUPPORTED], []
    if modes[0] != modes[1]:
        return "FAIL", [_UNSUPPORTED], []
    issues = []
    if not modes[0]:
        issues.append(_DUPLICATE)
    if not modes[2]:
        issues.append(_VERTICAL_DEPTH)
    replacements = [(fn, body) for fn, body, valid in zip(owned, corrected, modes) if not valid]
    return "FAIL" if issues else "PASS", issues, replacements


def check_wheel_contact(source: str) -> dict:
    """Check only endpoint ownership and intrusion for the supported scalar routine."""
    status, issues, _ = _inspect(source)
    details = {"scope": "standalone_orthogonal_stair_contact", "recognized": status == "PASS" or
               any(issue in {_DUPLICATE, _VERTICAL_DEPTH} for issue in issues)}
    return {"status": status, "issues": issues, "details": details}


def repair_wheel_contact(source: str) -> tuple[str, dict] | None:
    """Return a new source and exact in-source differences for an attributable repair."""
    _, issues, replacements = _inspect(source)
    if not replacements:
        return None
    revised = source
    edits = []
    newline = "\r\n" if "\r\n" in source else "\n"
    for fn, body in sorted(replacements, key=lambda item: item[0].start(), reverse=True):
        start, end = fn.span("body")
        after = newline + newline.join("  " + line if line else "" for line in body.strip().splitlines()) + newline
        edits.append({"function": fn[1], "start": start, "end": end,
                      "before": source[start:end], "after": after})
        revised = revised[:start] + after + revised[end:]
    if check_wheel_contact(revised)["status"] != "PASS":
        return None
    return revised, {"kind": "orthogonal_stair_contact", "original_sha256": sha256(source.encode()).hexdigest(),
                     "repaired_sha256": sha256(revised.encode()).hexdigest(), "issues_before": issues,
                     "edits": list(reversed(edits))}
