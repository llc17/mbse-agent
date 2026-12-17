within;
model V13MultiBodyProbe
  "Analytical micro-physics verification probe for V13MultiBody (6 components, dual-mode actuators, series chaining, and terrain helpers)"
  import MB = Modelica.Mechanics.MultiBody;

  // --- Terrain helper checks ---
  parameter Real aFaces[3] = V13MultiBody.ascentFaces(1.0, {0.4, 0.2});
  parameter Real aLevels[4] = V13MultiBody.ascentLevels({0.15, 0.12, 0.10});
  parameter Real dFaces[2] = V13MultiBody.descentFaces(2.0, {0.3});
  parameter Real dLevels[3] = V13MultiBody.descentLevels({0.10, 0.15});
  parameter Real udFaces[5] = V13MultiBody.upDownFaces(1.0, {0.3, 0.2}, 1.5, {0.4});
  parameter Real udLevels[6] = V13MultiBody.upDownLevels({0.10, 0.10, 0.10}, {0.15, 0.15});
  parameter Real ua1Faces[1] = V13MultiBody.uniformAscentFaces(1.0, 1, 0.28);
  parameter Real ua1Levels[2] = V13MultiBody.uniformAscentLevels(1, 0.10);
  parameter Real udecFaces[2] = V13MultiBody.uniformDescentFaces(2.0, 2, 0.25);
  parameter Real udecLevels[3] = V13MultiBody.uniformDescentLevels(2, 0.12);
  parameter Real uudFaces[4] = V13MultiBody.uniformUpDownFaces(1.0, 2, 0.28, 1.0);
  parameter Real uudLevels[5] = V13MultiBody.uniformUpDownLevels(2, 0.10);

  inner MB.World world(n={0.0, 0.0, -1.0}, g=9.0, enableAnimation=false);

  // --- Case A: Airborne Chassis2D + WheelContactUnit (exact free-fall + pitch reaction) ---
  V13MultiBody.Chassis2D airChassis(
    mass=9.0, pitchInertia=2.5, cmX=0.0, cmZ=0.0,
    bodyDamping=0.0, pitchDamping=0.0,
    initialX=0.0, initialZ=3.0, initialPitch=0.0);
  V13MultiBody.WheelContactUnit airWheel(
    nFaces=0, faces=fill(0.0, 0), levels={0.0},
    radius=0.2, wheelMass=1.0, wheelInertia=0.5,
    contactK=1000.0, contactC=100.0, frictionMu=0.5, slipScale=0.1);
  V13MultiBody.EnergyLedger airLedger;

  // --- Case B: Direct-force PrismaticActuator hitting upper hard stop & rebounding ---
  Modelica.Blocks.Sources.RealExpression prisCmdExpr(y = noEvent(if time < 0.05 then 60.0 else -60.0));
  V13MultiBody.PrismaticActuator prisDirect(
    useDirectForce=true,
    axisX=1.0, axisZ=0.0,
    sMin=0.0, sMax=0.05, sInit=0.045, vInit=0.2,
    sliderMass=2.0, sliderInertia=0.01,
    maxForce=50.0, jointDamping=5.0,
    stopStiffness=6.0e5, stopDamping=1500.0);
  V13MultiBody.EnergyLedger prisLedger;

  // --- Case C: Direct-torque RevoluteActuator (unsaturated 20 N.m -> saturated 30 N.m) & upper hard stop ---
  Modelica.Blocks.Sources.RealExpression revCmdExpr(y = noEvent(if time < 0.02 then 20.0 else 50.0));
  V13MultiBody.RevoluteActuator revDirect(
    useDirectTorque=true,
    armDx=0.20, armDz=0.0, armMass=1.5, armInertia=0.01,
    phiMin=-0.5, phiMax=Modelica.Constants.pi/4.0,
    phiInit=0.75, wInit=0.5,
    maxTorque=30.0, jointDamping=0.5,
    stopStiffness=2.0e4, stopDamping=50.0);
  V13MultiBody.EnergyLedger revLedger;

  // --- Case D: Series chain RevoluteActuator -> PrismaticActuator -> WheelContactUnit ---
  Modelica.Blocks.Sources.RealExpression seriesPhiExpr(y = Modelica.Constants.pi/4.0);
  Modelica.Blocks.Sources.RealExpression seriesSExpr(y = 0.12);
  V13MultiBody.Mount2D seriesBase(dx=0.0, dz=0.0);
  V13MultiBody.RevoluteActuator seriesArm(
    useDirectTorque=false,
    armDx=0.30, armDz=0.0, armMass=2.0, armInertia=0.015,
    phiMin=-Modelica.Constants.pi/3.0, phiMax=Modelica.Constants.pi/3.0,
    phiInit=Modelica.Constants.pi/6.0, wInit=0.0,
    maxTorque=40.0, maxOmega=1.5, kp=12.0, kw=200.0,
    jointDamping=0.8, stopStiffness=2.0e4, stopDamping=60.0);
  V13MultiBody.PrismaticActuator seriesSlider(
    useDirectForce=false,
    axisX=0.0, axisZ=-1.0,
    sMin=0.0, sMax=0.15, sInit=0.10, vInit=0.0,
    sliderMass=1.0, sliderInertia=0.004,
    maxForce=200.0, maxSpeed=0.2, kp=12.0, kv=2000.0,
    jointDamping=10.0, stopStiffness=4.0e5, stopDamping=1000.0);
  V13MultiBody.WheelContactUnit seriesWheel(
    nFaces=0, faces=fill(0.0, 0), levels={-5.0},
    radius=0.07, wheelMass=0.5, wheelInertia=0.003,
    contactK=5.0e4, contactC=1000.0, frictionMu=0.8, slipScale=0.02);
  V13MultiBody.EnergyLedger seriesLedger;

  // Observables
  output Real airX = airChassis.x;
  output Real airZ = airChassis.z;
  output Real airVZ = airChassis.vz;
  output Real airPitch = airChassis.pitch;
  output Real airPitchRate = airChassis.pitchRate;
  output Real airOmegaCW = airWheel.omegaCW;
  output Real airDriveWork = airLedger.driveWork;
  output Real airEnergyResidual = airLedger.energyResidual;

  output Real prisS = prisDirect.s;
  output Real prisFDrive = prisDirect.fDrive;
  output Real prisStopPen = prisDirect.stopPenetration;
  output Real prisEnergyResidual = prisLedger.energyResidual;

  output Real revPhi = revDirect.phi;
  output Real revTauDrive = revDirect.tauDrive;
  output Real revStopTipPen = revDirect.stopTipPenetration;
  output Real revEnergyResidual = revLedger.energyResidual;

  output Real seriesWheelX = seriesWheel.x;
  output Real seriesWheelZ = seriesWheel.z;
  output Real seriesKinErrX = seriesWheel.x - (0.30*cos(seriesArm.phi) + seriesSlider.s*sin(seriesArm.phi));
  output Real seriesKinErrZ = seriesWheel.z - (0.30*sin(seriesArm.phi) - seriesSlider.s*cos(seriesArm.phi));
  output Real seriesEnergyResidual = seriesLedger.energyResidual;

initial equation
  // Terrain helper exact assertions
  assert(max({abs(e) for e in aFaces - {1.0, 1.4, 1.6}}) < 1e-12, "ascentFaces mismatch.");
  assert(max({abs(e) for e in aLevels - {0.0, 0.15, 0.27, 0.37}}) < 1e-12, "ascentLevels mismatch.");
  assert(max({abs(e) for e in dFaces - {2.0, 2.3}}) < 1e-12, "descentFaces mismatch.");
  assert(max({abs(e) for e in dLevels - {0.25, 0.15, 0.0}}) < 1e-12, "descentLevels mismatch.");
  assert(max({abs(e) for e in udFaces - {1.0, 1.3, 1.5, 3.0, 3.4}}) < 1e-12, "upDownFaces mismatch.");
  assert(max({abs(e) for e in udLevels - {0.0, 0.10, 0.20, 0.30, 0.15, 0.0}}) < 1e-12, "upDownLevels mismatch.");
  assert(abs(ua1Faces[1] - 1.0) < 1e-12 and abs(ua1Levels[1]) < 1e-12 and abs(ua1Levels[2] - 0.10) < 1e-12,
    "uniformAscent(nSteps=1) mismatch.");
  assert(max({abs(e) for e in udecFaces - {2.0, 2.25}}) < 1e-12
    and max({abs(e) for e in udecLevels - {0.24, 0.12, 0.0}}) < 1e-12, "uniformDescent mismatch.");
  assert(max({abs(e) for e in uudFaces - {1.0, 1.28, 2.28, 2.56}}) < 1e-12
    and max({abs(e) for e in uudLevels - {0.0, 0.10, 0.20, 0.10, 0.0}}) < 1e-12, "uniformUpDown mismatch.");

  // Series kinematics analytical check at t = 0 (phi = 30 deg, armDx = 0.30, s = 0.10 along local -Z)
  assert(abs(seriesKinErrX) < 1e-10 and abs(seriesKinErrZ) < 1e-10,
    "Series Revolute->Prismatic->Wheel initial kinematics mismatch.");

equation
  // Case A connections
  connect(world.frame_b, airChassis.frame_world);
  connect(airChassis.frame_b, airWheel.frame_a);
  airWheel.driveTorque = 2.0;
  airLedger.mechanicalEnergy = airChassis.mechanicalEnergy + airWheel.mechanicalEnergy;
  airLedger.drivePower = airWheel.drivePower;
  airLedger.dissipatedPower = airChassis.dissipatedPower + airWheel.dissipatedPower;

  // Case B connections
  connect(world.frame_b, prisDirect.frame_a);
  connect(prisCmdExpr.y, prisDirect.fCmd);
  prisLedger.mechanicalEnergy = prisDirect.mechanicalEnergy;
  prisLedger.drivePower = prisDirect.drivePower;
  prisLedger.dissipatedPower = prisDirect.dissipatedPower;

  // Case C connections
  connect(world.frame_b, revDirect.frame_a);
  connect(revCmdExpr.y, revDirect.tauCmd);
  revLedger.mechanicalEnergy = revDirect.mechanicalEnergy;
  revLedger.drivePower = revDirect.drivePower;
  revLedger.dissipatedPower = revDirect.dissipatedPower;

  // Case D connections (series chain!)
  connect(world.frame_b, seriesBase.frame_a);
  connect(seriesBase.frame_b, seriesArm.frame_a);
  connect(seriesArm.frame_b, seriesSlider.frame_a);
  connect(seriesSlider.frame_b, seriesWheel.frame_a);
  connect(seriesPhiExpr.y, seriesArm.phiTarget);
  connect(seriesSExpr.y, seriesSlider.sTarget);
  seriesWheel.driveTorque = 1.5;
  seriesLedger.mechanicalEnergy = seriesArm.mechanicalEnergy + seriesSlider.mechanicalEnergy + seriesWheel.mechanicalEnergy;
  seriesLedger.drivePower = seriesArm.drivePower + seriesSlider.drivePower + seriesWheel.drivePower;
  seriesLedger.dissipatedPower = seriesArm.dissipatedPower + seriesSlider.dissipatedPower + seriesWheel.dissipatedPower;

  when terminal() then
    // Exact free-fall + internal torque reaction assertions
    assert(abs(airX) < 1e-8 and abs(airZ - 2.955) < 1e-7 and abs(airVZ + 0.9) < 1e-7
      and abs(airWheel.forceX) < 1e-8 and abs(airWheel.forceZ) < 1e-8,
      "Airborne free-fall or zero external force check failed.");
    assert(abs(airPitch - 0.004) < 1e-7 and abs(airPitchRate - 0.08) < 1e-7
      and abs(airOmegaCW - 0.4) < 1e-7 and abs(airDriveWork - 0.048) < 1e-7
      and abs(airEnergyResidual) < 1e-6,
      "Internal wheel torque reaction or drive work check failed.");
    // Direct-force clamping & hard-stop energy check
    assert(abs(prisFDrive + 50.0) < 1e-8 and abs(prisEnergyResidual) < 1e-5,
      "Direct-force PrismaticActuator clamping or hard-stop energy check failed.");
    // Direct-torque clamping & hard-stop check
    assert(abs(revTauDrive - 30.0) < 1e-8 and revStopTipPen < 2.0e-3 and abs(revEnergyResidual) < 1e-5,
      "Direct-torque RevoluteActuator clamping or hard-stop energy check failed.");
    // Series chain kinematics & full energy closure check
    assert(abs(seriesKinErrX) < 1e-10 and abs(seriesKinErrZ) < 1e-10
      and abs(seriesEnergyResidual) < 1e-5,
      "Series Revolute->Prismatic->Wheel kinematics or energy check failed.");
  end when;

  annotation(experiment(StartTime=0, StopTime=0.1, Interval=0.001, Tolerance=1e-8));
end V13MultiBodyProbe;
