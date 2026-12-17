within;
model V13ControlPrimitivesProbe
  "Analytical and closed-loop offline verification probe for all 5 V13ControlPrimitives blocks"

  // =========================================================================
  // 1. ContactConfirm unit testbench (bounce, hold, hysteresis, dropout, release)
  // =========================================================================
  V13ControlPrimitives.ContactConfirm cc(
    FnMin=20.0,
    FnRelease=10.0,
    tHold=0.05,
    tRelease=0.02,
    initConfirmed=false);

  // =========================================================================
  // 2. TractionWheelDrive unit testbench (airborne, light, heavy, slip, reverse, zero limit)
  // =========================================================================
  V13ControlPrimitives.TractionWheelDrive twd(
    radius=0.15,
    torqueLimit=100.0,
    frictionMu=0.8,
    maxFrictionUtil=0.90,
    kpVel=250.0,
    kvSpin=15.0,
    minAirborneTorque=0.5,
    fnRef=50.0,
    smoothWidth=1.0);
  V13ControlPrimitives.TractionWheelDrive twdRev(
    radius=0.15,
    torqueLimit=100.0,
    frictionMu=0.8,
    maxFrictionUtil=0.90,
    kpVel=250.0,
    kvSpin=15.0,
    minAirborneTorque=0.5,
    fnRef=50.0,
    smoothWidth=1.0);
  V13ControlPrimitives.TractionWheelDrive twdZero(
    radius=0.15,
    torqueLimit=0.0,
    frictionMu=0.8,
    maxFrictionUtil=0.90,
    kpVel=250.0,
    kvSpin=15.0,
    minAirborneTorque=0.5,
    fnRef=50.0,
    smoothWidth=1.0);

  // =========================================================================
  // 3. RateLimitedRamp unit testbench (analytical step + upper/lower clamps)
  // =========================================================================
  V13ControlPrimitives.RateLimitedRamp ramp(
    yInit=0.0,
    maxRate=0.8,
    yMin=-0.15,
    yMax=0.40,
    smoothCorner=0.02);

  // =========================================================================
  // 4. SequentialStageLatch unit testbenches (anti-cascade, reset, closed-loop feedback)
  // =========================================================================
  V13ControlPrimitives.SequentialStageLatch latchCascade(
    nStages=4,
    initStage=1,
    minDwell=0.10,
    allowReset=false);
  V13ControlPrimitives.SequentialStageLatch latchReset(
    nStages=3,
    initStage=1,
    minDwell=0.05,
    allowReset=true);
  Modelica.Blocks.Sources.BooleanExpression latchResetExpr(
    y = (time >= 0.60 and time < 0.65));
  V13ControlPrimitives.SequentialStageLatch latchFb(
    nStages=3,
    initStage=1,
    minDwell=0.05,
    allowReset=false);
  V13ControlPrimitives.RateLimitedRamp latchFbRamp(
    yInit=0.0,
    maxRate=1.0,
    yMin=0.0,
    yMax=1.0,
    smoothCorner=0.01);

  // =========================================================================
  // 5. PitchGuard unit testbench (deadband, asymmetric nose-up/nose-down smoothstep)
  // =========================================================================
  V13ControlPrimitives.PitchGuard pg(
    pitchSoftPos=0.30,
    pitchHardPos=0.50,
    pitchSoftNeg=0.25,
    pitchHardNeg=0.45,
    minSpeedScale=0.20,
    kpGuard=2.0,
    kdGuard=0.5,
    maxGuardBias=1.0,
    pitchRateWeight=0.20);

  // =========================================================================
  // 6. Integrated 5-primitive closed-loop coupling bench
  //    ContactConfirm -> SequentialStageLatch -> RateLimitedRamp + PitchGuard -> TractionWheelDrive
  // =========================================================================
  V13ControlPrimitives.ContactConfirm intContact(
    FnMin=20.0,
    FnRelease=10.0,
    tHold=0.05,
    tRelease=0.02,
    initConfirmed=false);
  V13ControlPrimitives.SequentialStageLatch intLatch(
    nStages=3,
    initStage=1,
    minDwell=0.08,
    allowReset=false);
  V13ControlPrimitives.RateLimitedRamp intRamp(
    yInit=0.0,
    maxRate=0.8,
    yMin=0.0,
    yMax=0.8,
    smoothCorner=0.02);
  V13ControlPrimitives.PitchGuard intPitchGuard(
    pitchSoftPos=0.30,
    pitchHardPos=0.50,
    pitchSoftNeg=0.30,
    pitchHardNeg=0.50,
    minSpeedScale=0.25,
    kpGuard=1.5,
    kdGuard=0.3,
    maxGuardBias=1.0,
    pitchRateWeight=0.15);
  V13ControlPrimitives.TractionWheelDrive intDrive(
    radius=0.15,
    torqueLimit=50.0,
    frictionMu=0.8,
    maxFrictionUtil=0.90,
    kpVel=200.0,
    kvSpin=10.0,
    minAirborneTorque=0.5,
    fnRef=50.0,
    smoothWidth=1.0);

  // Internal plant states for the integrated 5-primitive closed-loop bench
  Real intBodyVel(unit="m/s", start=0.0, fixed=true);
  Real intWheelOmega(unit="rad/s", start=0.0, fixed=true);
  Real intFn(unit="N");
  Real intPitch(unit="rad");
  Real intPitchRate(unit="rad/s");
  Real intTireForce(unit="N");

  // Observable outputs for CSV readback
  output Boolean ccConfirmed = cc.confirmed;
  output Real ccLevel = cc.confirmLevel;

  output Real twdTorque = twd.torque;
  output Real twdEnvelope = twd.torqueEnvelope;
  output Real twdSlip = twd.slipSpeed;
  output Real twdSymErr = twd.torque + twdRev.torque;
  output Real twdZeroTorque = twdZero.torque;

  output Real rampY = ramp.y;
  output Real rampDydt = ramp.dydt;

  output Integer latchCasStage = latchCascade.stage;
  output Real latchCasDwell = latchCascade.dwellTime;
  output Integer latchResStage = latchReset.stage;
  output Real latchResDwell = latchReset.dwellTime;
  output Integer latchFbStage = latchFb.stage;
  output Real latchFbY = latchFbRamp.y;

  output Real pgSpeedScale = pg.speedScale;
  output Real pgGuardBias = pg.guardBias;
  output Real pgSeverity = pg.severity;
  output Boolean pgActive = pg.active;

  output Boolean intConfirmed = intContact.confirmed;
  output Integer intStage = intLatch.stage;
  output Real intRampY = intRamp.y;
  output Real intSpeedScale = intPitchGuard.speedScale;
  output Boolean intGuardActive = intPitchGuard.active;
  output Real intTorque = intDrive.torque;
  output Real intEnvelope = intDrive.torqueEnvelope;
  output Real intVel = intBodyVel;
  output Real intOmega = intWheelOmega;

equation
  // --- 1. ContactConfirm excitation ---
  cc.fn = if time < 0.10 then 0.0
          elseif time < 0.13 then 30.0
          elseif time < 0.20 then 0.0
          elseif time < 0.40 then 30.0
          elseif time < 0.60 then 15.0
          elseif time < 0.61 then 5.0
          elseif time < 0.80 then 15.0
          elseif time < 1.00 then 5.0
          elseif time < 1.03 then 25.0
          elseif time < 1.10 then 15.0
          else 35.0;

  // --- 2. TractionWheelDrive excitation + mirrored reverse symmetry bench ---
  twd.fn = if time < 0.40 then 0.0
           elseif time < 0.80 then 50.0
           elseif time < 1.20 then 2000.0
           else 100.0;
  twd.vTarget = if time < 0.60 then 0.60
                elseif time < 0.80 then 0.30
                elseif time < 1.20 then 1.00
                elseif time < 1.60 then 0.45
                else -0.30;
  twd.vActual = if time < 0.60 then 0.0
                elseif time < 0.80 then 0.28
                elseif time < 1.20 then 0.0
                elseif time < 1.60 then 0.30
                else -0.20;
  twd.omegaCW = if time < 0.20 then 0.0
                elseif time < 0.40 then 4.0
                elseif time < 0.60 then 0.0
                elseif time < 0.80 then 1.9
                elseif time < 1.20 then 0.0
                elseif time < 1.60 then 20.0
                else -1.5;

  twdRev.fn = twd.fn;
  twdRev.vTarget = -twd.vTarget;
  twdRev.vActual = -twd.vActual;
  twdRev.omegaCW = -twd.omegaCW;

  twdZero.fn = 100.0;
  twdZero.vTarget = 1.0;
  twdZero.vActual = 0.0;
  twdZero.omegaCW = 0.0;

  // --- 3. RateLimitedRamp excitation ---
  ramp.u = if time < 0.75 then 0.30
           elseif time < 1.15 then 1.00
           else -1.00;

  // --- 4a. SequentialStageLatch anti-cascade & anti-rollback ---
  latchCascade.advance = {time < 0.50, time < 0.50, time < 0.50};

  // --- 4b. SequentialStageLatch reset test ---
  latchReset.advance[1] = (time >= 0.20 and time < 0.50) or (time >= 0.80);
  latchReset.advance[2] = (time >= 0.40 and time < 0.50);
  connect(latchResetExpr.y, latchReset.reset);

  // --- 4c. SequentialStageLatch closed-loop feedback with RateLimitedRamp ---
  latchFbRamp.u = if latchFb.isStage[1] then 0.25
                  elseif latchFb.isStage[2] then 0.55
                  else 0.85;
  latchFb.advance[1] = (latchFbRamp.y >= 0.22);
  latchFb.advance[2] = (latchFbRamp.y >= 0.52);

  // --- 5. PitchGuard excitation ---
  pg.pitch = if time < 0.40 then 0.10
             elseif time < 0.80 then 0.36
             elseif time < 1.20 then 0.55
             elseif time < 1.60 then -0.31
             else -0.50;
  pg.pitchRate = if time < 0.40 then 0.50
                 elseif time < 0.80 then 0.20
                 elseif time < 1.20 then 0.50
                 elseif time < 1.60 then -0.20
                 else -0.50;

  // --- 6. Integrated 5-primitive closed-loop coupling bench ---
  intFn = if time < 0.10 then 0.0 else 120.0;
  intContact.fn = intFn;

  intLatch.advance[1] = intContact.confirmed;
  intLatch.advance[2] = (intBodyVel >= 0.35);

  intRamp.u = if intLatch.isStage[1] then 0.0
              elseif intLatch.isStage[2] then 0.50
              else 0.60;

  intPitch = 0.45 * exp(-((time - 1.30) / 0.10)^2);
  intPitchRate = -0.45 * 2.0 * ((time - 1.30) / 0.01) * exp(-((time - 1.30) / 0.10)^2);
  intPitchGuard.pitch = intPitch;
  intPitchGuard.pitchRate = intPitchRate;

  intDrive.vTarget = intRamp.y * intPitchGuard.speedScale;
  intDrive.vActual = intBodyVel;
  intDrive.omegaCW = intWheelOmega;
  intDrive.fn = intFn;

  intTireForce = 0.8 * intFn * tanh((0.15 * intWheelOmega - intBodyVel) / 0.05);
  0.05 * der(intWheelOmega) = intDrive.torque - 0.15 * intTireForce - 0.05 * intWheelOmega;
  20.0 * der(intBodyVel) = intTireForce - 5.0 * intBodyVel;

  when terminal() then
    assert(ccConfirmed and abs(ccLevel - 1.0) < 1e-6,
      "ContactConfirm terminal confirmed state check failed.");
    assert(abs(twdSymErr) < 1e-12 and abs(twdZeroTorque) < 1e-12,
      "TractionWheelDrive symmetry or zero-torqueLimit check failed.");
    assert(abs(rampY + 0.15) < 1e-3 and abs(rampDydt) <= 0.8 + 1e-9,
      "RateLimitedRamp terminal lower clamp or rate bound check failed.");
    assert(latchCasStage == 4 and latchResStage == 2 and latchFbStage == 3,
      "SequentialStageLatch terminal stage progression check failed.");
    assert(abs(latchFbY - 0.85) < 1e-3,
      "SequentialStageLatch closed-loop ramp target check failed.");
    assert(pgActive and abs(pgSeverity - 1.0) < 1e-9 and abs(pgSpeedScale - 0.20) < 1e-9 and pgGuardBias > 0.0,
      "PitchGuard terminal nose-down hard limit check failed.");
    assert(intConfirmed and intStage == 3 and intVel > 0.45 and abs(intTorque) <= intEnvelope + 1e-9,
      "Integrated 5-primitive closed-loop terminal check failed.");
  end when;

  annotation(experiment(StartTime=0, StopTime=2.0, Interval=0.005, Tolerance=1e-8));
end V13ControlPrimitivesProbe;
