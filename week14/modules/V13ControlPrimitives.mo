within;
package V13ControlPrimitives
  "Vehicle-agnostic pre-verified Modelica control primitives for chatter-free, algebraic-loop-free closed-loop actuation"

  pure function anyTrue
    "Return true if any element of Boolean vector v is true"
    input Boolean v[:];
    output Boolean res;
  algorithm
    res := false;
    for i in 1:size(v, 1) loop
      if v[i] then
        res := true;
        return;
      end if;
    end for;
  end anyTrue;

  // =========================================================================
  // 1. ContactConfirm: wheel-ground normal force debounce & hysteresis confirmer
  // =========================================================================

  block ContactConfirm
    "Debounced contact confirmer with hysteresis band and zero Boolean algebraic loops"
    parameter Real FnMin(unit="N", min=0.0) = 20.0
      "Minimum normal force required to start contact hold timer";
    parameter Real FnRelease(unit="N", min=0.0) = 10.0
      "Normal force threshold at or below which release timer runs (FnRelease <= FnMin)";
    parameter Real tHold(unit="s", min=0.0) = 0.05
      "Continuous duration above FnMin required to confirm contact";
    parameter Real tRelease(unit="s", min=0.0) = 0.02
      "Continuous duration at or below FnRelease required to clear contact";
    parameter Boolean initConfirmed = false
      "Initial confirmation state at simulation start";

    Modelica.Blocks.Interfaces.RealInput fn(unit="N")
      "Measured contact normal force";
    Modelica.Blocks.Interfaces.BooleanOutput confirmed
      "Debounced contact confirmation state";
    Modelica.Blocks.Interfaces.RealOutput confirmLevel(unit="1")
      "Normalized confirmation confidence level in [0, 1]";

  protected
    Boolean highContact;
    Boolean lowRelease;
    Boolean confirmEdge;
    Boolean releaseEdge;
    discrete Boolean confirmedState(start=initConfirmed, fixed=true);
    Real holdTimer(unit="s", start=0.0, fixed=true);
    Real releaseTimer(unit="s", start=0.0, fixed=true);

  initial equation
    assert(FnMin >= 0.0 and FnRelease >= 0.0,
      "ContactConfirm requires non-negative FnMin and FnRelease.");
    assert(FnRelease <= FnMin,
      "ContactConfirm requires FnRelease <= FnMin.");
    assert(tHold >= 0.0 and tRelease >= 0.0,
      "ContactConfirm requires non-negative tHold and tRelease.");

  equation
    highContact = (fn >= FnMin);
    lowRelease = if FnRelease < FnMin then (fn <= FnRelease) else (fn < FnRelease);

    der(holdTimer) = if (not confirmedState) and highContact then 1.0 else 0.0;
    der(releaseTimer) = if confirmedState and lowRelease then 1.0 else 0.0;

    confirmEdge = (not pre(confirmedState)) and highContact and (holdTimer >= tHold);
    releaseEdge = pre(confirmedState) and lowRelease and (releaseTimer >= tRelease);

    when confirmEdge then
      confirmedState = true;
    elsewhen releaseEdge then
      confirmedState = false;
    end when;

    when not highContact then
      reinit(holdTimer, 0.0);
    elsewhen confirmEdge then
      reinit(holdTimer, 0.0);
    elsewhen releaseEdge then
      reinit(holdTimer, 0.0);
    end when;

    when not lowRelease then
      reinit(releaseTimer, 0.0);
    elsewhen releaseEdge then
      reinit(releaseTimer, 0.0);
    elsewhen confirmEdge then
      reinit(releaseTimer, 0.0);
    end when;

    confirmed = confirmedState;
    confirmLevel = if confirmedState then
                     (if tRelease > 1e-12 then noEvent(max(0.0, 1.0 - releaseTimer/tRelease)) else 1.0)
                   else
                     (if tHold > 1e-12 then noEvent(min(1.0, holdTimer/tHold)) else 0.0);
  end ContactConfirm;

  // =========================================================================
  // 2. TractionWheelDrive: traction-envelope & slip-aware smooth wheel drive
  // =========================================================================

  block TractionWheelDrive
    "Traction-envelope and slip-aware smooth wheel drive torque limiter"
    parameter Real radius(unit="m", min=1e-4) = 0.15
      "Wheel rolling radius";
    parameter Real torqueLimit(unit="N.m", min=0.0) = 100.0
      "Motor rated torque limit";
    parameter Real frictionMu(unit="1", min=0.0) = 0.8
      "Tire-ground friction coefficient";
    parameter Real maxFrictionUtil(unit="1", min=0.0, max=1.2) = 0.90
      "Maximum utilized fraction of static friction torque";
    parameter Real kpVel(unit="N.m.s/m", min=0.0) = 250.0
      "Translational velocity tracking gain weighted by ground contact";
    parameter Real kvSpin(unit="N.m.s/rad", min=0.0) = 15.0
      "Wheel angular velocity tracking and overspeed slip damping gain";
    parameter Real minAirborneTorque(unit="N.m", min=0.0) = 0.5
      "Torque envelope floor when wheel is airborne (fn <= 0)";
    parameter Real fnRef(unit="N", min=1e-3) = 50.0
      "Half-weight reference normal force for smooth contact weighting";
    parameter Real smoothWidth(unit="N.m", min=1e-4) = 1.0
      "Minimum smoothing width for tanh torque saturation";

    Modelica.Blocks.Interfaces.RealInput vTarget(unit="m/s")
      "Target linear speed";
    Modelica.Blocks.Interfaces.RealInput vActual(unit="m/s")
      "Actual translational speed";
    Modelica.Blocks.Interfaces.RealInput omegaCW(unit="rad/s")
      "Measured wheel angular velocity (clockwise positive)";
    Modelica.Blocks.Interfaces.RealInput fn(unit="N")
      "Measured wheel normal force";

    Modelica.Blocks.Interfaces.RealOutput torque(unit="N.m")
      "Smoothly bounded wheel drive torque";
    Modelica.Blocks.Interfaces.RealOutput torqueEnvelope(unit="N.m")
      "Active upper bound on |torque| from traction and rated limits";
    Modelica.Blocks.Interfaces.RealOutput slipSpeed(unit="m/s")
      "Longitudinal wheel rim slip speed (radius * omegaCW - vActual)";

  protected
    Real fnPos(unit="N");
    Real tauFriction(unit="N.m");
    Real contactWeight(unit="1");
    Real omegaRef(unit="rad/s");
    Real tauRaw(unit="N.m");

  initial equation
    assert(radius > 0.0,
      "TractionWheelDrive requires radius > 0.");
    assert(torqueLimit >= 0.0 and minAirborneTorque >= 0.0,
      "TractionWheelDrive requires non-negative torqueLimit and minAirborneTorque.");
    assert(frictionMu >= 0.0 and maxFrictionUtil >= 0.0 and maxFrictionUtil <= 1.2,
      "TractionWheelDrive frictionMu or maxFrictionUtil out of range.");
    assert(kpVel >= 0.0 and kvSpin >= 0.0,
      "TractionWheelDrive requires non-negative kpVel and kvSpin.");
    assert(fnRef > 0.0 and smoothWidth > 0.0,
      "TractionWheelDrive requires positive fnRef and smoothWidth.");

  equation
    fnPos = noEvent(max(0.0, fn));
    tauFriction = maxFrictionUtil * frictionMu * fnPos * radius;
    torqueEnvelope = noEvent(min(torqueLimit, max(minAirborneTorque, tauFriction)));
    contactWeight = fnPos / (fnPos + fnRef);
    omegaRef = vTarget / radius;
    slipSpeed = radius * omegaCW - vActual;
    tauRaw = kpVel * (vTarget - vActual) * contactWeight + kvSpin * (omegaRef - omegaCW);
    torque = noEvent(
      if torqueEnvelope > 1e-9 then
        torqueEnvelope * tanh(tauRaw / max(torqueEnvelope, smoothWidth))
      else
        0.0);
  end TractionWheelDrive;

  // =========================================================================
  // 3. RateLimitedRamp: C-infinity smooth slew-rate limited reference generator
  // =========================================================================

  block RateLimitedRamp
    "C-infinity smooth slew-rate limited and amplitude-clamped reference generator"
    parameter Real yInit = 0.0
      "Initial output value";
    parameter Real maxRate(min=1e-6) = 0.5
      "Maximum absolute output slew rate";
    parameter Real yMin = -1e9
      "Lower amplitude clamp";
    parameter Real yMax = 1e9
      "Upper amplitude clamp";
    parameter Real smoothCorner(min=1e-6) = 0.01
      "Smoothing width controlling corner transition into target";

    Modelica.Blocks.Interfaces.RealInput u
      "Raw target reference";
    Modelica.Blocks.Interfaces.RealOutput y
      "Smoothly rate-limited and clamped reference";
    Modelica.Blocks.Interfaces.RealOutput dydt
      "Instantaneous output rate of change";

  protected
    Real yState(start=yInit, fixed=true);
    Real uClamped;

  initial equation
    assert(maxRate > 0.0 and smoothCorner > 0.0,
      "RateLimitedRamp requires positive maxRate and smoothCorner.");
    assert(yMax >= yMin,
      "RateLimitedRamp requires yMax >= yMin.");
    assert(yInit >= yMin and yInit <= yMax,
      "RateLimitedRamp requires yInit inside [yMin, yMax].");

  equation
    uClamped = noEvent(min(yMax, max(yMin, u)));
    dydt = maxRate * tanh((uClamped - yState) / smoothCorner);
    der(yState) = dydt;
    y = yState;
  end RateLimitedRamp;

  // =========================================================================
  // 4. SequentialStageLatch: generic N-stage monotonic anti-rollback latch
  // =========================================================================

  block SequentialStageLatch
    "Generic N-stage monotonic progression latch with anti-cascade dwell and optional reset"
    parameter Integer nStages(min=2) = 4
      "Total number of sequential stages (1..nStages)"
      annotation(Evaluate=true);
    parameter Integer initStage(min=1) = 1
      "Initial stage index (1 <= initStage <= nStages)";
    parameter Real minDwell(unit="s", min=1e-4) = 0.05
      "Minimum dwell time in current stage before advancing to the next stage";
    parameter Boolean allowReset = false
      "Enable optional reset input connector returning stage to initStage"
      annotation(Evaluate=true);

    Modelica.Blocks.Interfaces.BooleanInput advance[nStages - 1]
      "Stage transition triggers (advance[k] requests transition k -> k + 1)";
    Modelica.Blocks.Interfaces.BooleanInput reset if allowReset
      "Optional reset input active only when allowReset = true";

    Modelica.Blocks.Interfaces.IntegerOutput stage
      "Active stage index in 1..nStages";
    Modelica.Blocks.Interfaces.BooleanOutput isStage[nStages]
      "One-hot stage indicator vector";
    Modelica.Blocks.Interfaces.RealOutput dwellTime(unit="s")
      "Elapsed continuous dwell time in the active stage";

  protected
    Modelica.Blocks.Routing.BooleanPassThrough resetMux;
    Modelica.Blocks.Sources.BooleanConstant falseReset(k=false) if not allowReset;
    Boolean resetSignal;
    Boolean stageMatch[nStages - 1];
    Boolean nextTrigger;
    Boolean canAdvance;
    Boolean resetTrigger;
    discrete Integer currentStage(start=initStage, fixed=true);
    Real stageTimer(unit="s", start=0.0, fixed=true);

  initial equation
    assert(nStages >= 2,
      "SequentialStageLatch requires nStages >= 2.");
    assert(initStage >= 1 and initStage <= nStages,
      "SequentialStageLatch requires 1 <= initStage <= nStages.");
    assert(minDwell > 0.0,
      "SequentialStageLatch requires minDwell > 0.");

  equation
    connect(reset, resetMux.u);
    connect(falseReset.y, resetMux.u);
    resetSignal = resetMux.y;

    der(stageTimer) = 1.0;

    for k in 1:(nStages - 1) loop
      stageMatch[k] = (pre(currentStage) == k) and advance[k];
    end for;
    nextTrigger = anyTrue(stageMatch);
    canAdvance = (not (allowReset and resetSignal))
                 and (pre(currentStage) < nStages)
                 and (stageTimer >= minDwell);
    resetTrigger = allowReset and resetSignal and (pre(currentStage) <> initStage);

    when resetTrigger then
      currentStage = initStage;
      reinit(stageTimer, 0.0);
    elsewhen canAdvance and nextTrigger then
      currentStage = pre(currentStage) + 1;
      reinit(stageTimer, 0.0);
    end when;

    stage = currentStage;
    for k in 1:nStages loop
      isStage[k] = (currentStage == k);
    end for;
    dwellTime = stageTimer;
  end SequentialStageLatch;

  // =========================================================================
  // 5. PitchGuard: asymmetric smooth pitch protection & speed derating
  // =========================================================================

  block PitchGuard
    "Asymmetric predictive C1 smoothstep pitch guard with speed derating and bounded restorative bias"
    parameter Real pitchSoftPos(unit="rad", min=0.0) = 0.35
      "Positive (nose-up) soft pitch threshold (zero deadband below this)";
    parameter Real pitchHardPos(unit="rad", min=1e-3) = 0.55
      "Positive (nose-up) hard pitch threshold (full derating at or above this)";
    parameter Real pitchSoftNeg(unit="rad", min=0.0) = 0.35
      "Negative (nose-down) soft pitch magnitude threshold";
    parameter Real pitchHardNeg(unit="rad", min=1e-3) = 0.55
      "Negative (nose-down) hard pitch magnitude threshold";
    parameter Real minSpeedScale(unit="1", min=0.0, max=1.0) = 0.15
      "Minimum speed scale factor reached at hard pitch limits";
    parameter Real kpGuard(unit="1/rad", min=0.0) = 1.0
      "Proportional restorative bias gain on pitch excess beyond soft band";
    parameter Real kdGuard(unit="s/rad", min=0.0) = 0.25
      "Severity-weighted derivative restorative bias gain";
    parameter Real maxGuardBias(unit="1", min=0.0) = 1.0
      "Smooth asymptotic upper bound on |guardBias|";
    parameter Real pitchRateWeight(unit="s", min=0.0) = 0.20
      "Predictive lead time weighting pitchRate into predictive pitch";

    Modelica.Blocks.Interfaces.RealInput pitch(unit="rad")
      "Measured pitch angle (nose-up positive)";
    Modelica.Blocks.Interfaces.RealInput pitchRate(unit="rad/s")
      "Measured pitch angular velocity";

    Modelica.Blocks.Interfaces.RealOutput speedScale(unit="1")
      "Smooth speed derating factor in [minSpeedScale, 1]";
    Modelica.Blocks.Interfaces.RealOutput guardBias(unit="1")
      "Smoothly bounded signed restorative bias (negative for nose-up excess, positive for nose-down excess)";
    Modelica.Blocks.Interfaces.RealOutput severity(unit="1")
      "C1 smoothstep protection severity in [0, 1]";
    Modelica.Blocks.Interfaces.BooleanOutput active
      "True whenever protection severity exceeds 1e-6";

  protected
    Real pitchPred(unit="rad");
    Real excessPos(unit="rad");
    Real excessNeg(unit="rad");
    Real uPos(unit="1");
    Real uNeg(unit="1");
    Real sevPos(unit="1");
    Real sevNeg(unit="1");
    Real rawBias(unit="1");

  initial equation
    assert(pitchSoftPos >= 0.0 and pitchHardPos > pitchSoftPos,
      "PitchGuard requires 0 <= pitchSoftPos < pitchHardPos.");
    assert(pitchSoftNeg >= 0.0 and pitchHardNeg > pitchSoftNeg,
      "PitchGuard requires 0 <= pitchSoftNeg < pitchHardNeg.");
    assert(minSpeedScale >= 0.0 and minSpeedScale <= 1.0,
      "PitchGuard requires 0 <= minSpeedScale <= 1.");
    assert(kpGuard >= 0.0 and kdGuard >= 0.0 and maxGuardBias >= 0.0 and pitchRateWeight >= 0.0,
      "PitchGuard requires non-negative kpGuard, kdGuard, maxGuardBias, and pitchRateWeight.");

  equation
    pitchPred = pitch + pitchRateWeight * pitchRate;
    excessPos = noEvent(max(0.0, pitchPred - pitchSoftPos));
    excessNeg = noEvent(max(0.0, -pitchPred - pitchSoftNeg));

    uPos = noEvent(min(1.0, max(0.0, excessPos / (pitchHardPos - pitchSoftPos))));
    uNeg = noEvent(min(1.0, max(0.0, excessNeg / (pitchHardNeg - pitchSoftNeg))));

    sevPos = uPos * uPos * (3.0 - 2.0 * uPos);
    sevNeg = uNeg * uNeg * (3.0 - 2.0 * uNeg);
    severity = noEvent(max(sevPos, sevNeg));

    speedScale = 1.0 - (1.0 - minSpeedScale) * severity;
    rawBias = -(kpGuard * excessPos + kdGuard * sevPos * noEvent(max(0.0, pitchRate)))
              +(kpGuard * excessNeg + kdGuard * sevNeg * noEvent(max(0.0, -pitchRate)));
    guardBias = noEvent(
      if maxGuardBias > 1e-12 then
        maxGuardBias * tanh(rawBias / maxGuardBias)
      else
        0.0);
    active = (severity > 1e-6);
  end PitchGuard;

end V13ControlPrimitives;
