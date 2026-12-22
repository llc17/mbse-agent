within;
model V13MultiBodyVehicle
  "Deterministically assembled V13MultiBody vehicle model"
  import MB = Modelica.Mechanics.MultiBody;

  // === V13_LOCKED_PARAMS_BEGIN ===
  parameter Real chassisMass = 21.0;
  parameter Real chassisPitchInertia = 1.3628059523809521;
  parameter Real chassisCmX = -0.065;
  parameter Real chassisCmZ = 0.0009523809523809529;
  parameter Real chassisBodyDamping = 0.0;
  parameter Real chassisPitchDamping = 0.0;
  parameter Real initialBodyX = 0.45;
  parameter Real initialBodyZ = 0.185;
  parameter Real initialPitch = 0.0;
  parameter Real initialVx = 0.0;
  parameter Real initialVz = 0.0;
  parameter Real initialPitchRate = 0.0;
  parameter Real gravity = 9.81;
  parameter Real speedTarget = 0.22;
  parameter Real speedScale = 0.05;
  parameter Real frontMain_dx = 0.23;
  parameter Real frontMain_dz = -0.035;
  parameter Real frontMain_radius = 0.15;
  parameter Real frontMain_wheelMass = 2.0;
  parameter Real frontMain_wheelInertia = 0.0225;
  parameter Real frontMain_contactK = 1000000.0;
  parameter Real frontMain_contactC = 1000.0;
  parameter Real frontMain_frictionMu = 0.88;
  parameter Real frontMain_slipScale = 0.01;
  parameter Real frontMain_bearingDamping = 0.0;
  parameter Real frontMain_initialRelOmega = 0.0;
  parameter Real frontMain_torqueLimit = 32.0;
  parameter Real rearMain_dx = -0.23;
  parameter Real rearMain_dz = -0.035;
  parameter Real rearMain_radius = 0.15;
  parameter Real rearMain_wheelMass = 2.0;
  parameter Real rearMain_wheelInertia = 0.0225;
  parameter Real rearMain_contactK = 1000000.0;
  parameter Real rearMain_contactC = 1000.0;
  parameter Real rearMain_frictionMu = 0.88;
  parameter Real rearMain_slipScale = 0.01;
  parameter Real rearMain_bearingDamping = 0.0;
  parameter Real rearMain_initialRelOmega = 0.0;
  parameter Real rearMain_torqueLimit = 32.0;
  parameter Real noseWheels_dx = 0.0;
  parameter Real noseWheels_dz = 0.0;
  parameter Real noseWheels_radius = 0.07;
  parameter Real noseWheels_wheelMass = 0.5;
  parameter Real noseWheels_wheelInertia = 0.001225;
  parameter Real noseWheels_contactK = 1000000.0;
  parameter Real noseWheels_contactC = 1000.0;
  parameter Real noseWheels_frictionMu = 0.88;
  parameter Real noseWheels_slipScale = 0.01;
  parameter Real noseWheels_bearingDamping = 0.0;
  parameter Real noseWheels_initialRelOmega = 0.0;
  parameter Real noseWheels_torqueLimit = 8.0;
  parameter Real arm_dx = 0.32;
  parameter Real arm_dz = 0.04;
  parameter Real arm_armDx = 0.18;
  parameter Real arm_armDz = 0.0;
  parameter Real arm_phiMinDeg = -25.0;
  parameter Real arm_phiMaxDeg = 35.0;
  parameter Real arm_phiInitDeg = 0.0;
  parameter Real arm_wInit = 0.0;
  parameter Real arm_armMass = 1.5;
  parameter Real arm_armInertia = 0.015;
  parameter Real arm_armCmDx = 0.09;
  parameter Real arm_armCmDz = 0.0;
  parameter Real arm_maxTorque = 40.0;
  parameter Real arm_maxOmega = 1.2;
  parameter Real arm_kp = 12.0;
  parameter Real arm_kw = 200.0;
  parameter Real arm_jointDamping = 0.8;
  parameter Real arm_stopStiffness = 20000.0;
  parameter Real arm_stopDamping = 60.0;
  parameter Real extension_dx = 0.0;
  parameter Real extension_dz = 0.0;
  parameter Real extension_axisX = 1.0;
  parameter Real extension_axisZ = 0.0;
  parameter Real extension_sMin = 0.0;
  parameter Real extension_sMax = 0.1;
  parameter Real extension_sInit = 0.0;
  parameter Real extension_vInit = 0.0;
  parameter Real extension_sliderMass = 1.0;
  parameter Real extension_sliderInertia = 0.005;
  parameter Real extension_sliderCmX = 0.0;
  parameter Real extension_sliderCmZ = 0.0;
  parameter Real extension_maxForce = 300.0;
  parameter Real extension_maxSpeed = 0.12;
  parameter Real extension_kp = 12.0;
  parameter Real extension_kv = 3000.0;
  parameter Real extension_jointDamping = 15.0;
  parameter Real extension_stopStiffness = 600000.0;
  parameter Real extension_stopDamping = 1500.0;
  parameter Integer nFaces = 6;
  parameter Real terrainStartZ = 0.0;
  parameter Real terrainEndZ = 0.0;
  parameter Real terrainPeakZ = 0.255;
  parameter Integer stepCount = 3;
  parameter Real firstRiserX = 1.0;
  parameter Real firstDropX = 2.9000000000000004;
  parameter Real landingRun = 1.3;
  parameter Real stepRise = 0.085;
  parameter Real stepRun = 0.3;
  final parameter Real totalVehicleMass = 28.0;
  parameter Real faces[nFaces] = {1.0, 1.3, 1.6, 2.9000000000000004, 3.2, 3.5000000000000004};
  parameter Real levels[nFaces + 1] = {0.0, 0.085, 0.17, 0.255, 0.17, 0.085, 0.0};
  // === V13_LOCKED_PARAMS_END ===

  // === V13_LOCKED_COMPONENTS_BEGIN ===
  inner MB.World world(n={0.0, 0.0, -1.0}, g=gravity, enableAnimation=false);
  V13MultiBody.Chassis2D chassis(
    mass=chassisMass,
    pitchInertia=chassisPitchInertia,
    cmX=chassisCmX,
    cmZ=chassisCmZ,
    bodyDamping=chassisBodyDamping,
    pitchDamping=chassisPitchDamping,
    initialX=initialBodyX,
    initialZ=initialBodyZ,
    initialPitch=initialPitch,
    initialVx=initialVx,
    initialVz=initialVz,
    initialPitchRate=initialPitchRate);
  V13MultiBody.Mount2D mount_arm(dx=arm_dx, dz=arm_dz);
  Real arm_cmdDeg;
  Modelica.Blocks.Sources.RealExpression arm_cmdExpr(y=arm_cmdDeg * Modelica.Constants.pi / 180.0);
  V13MultiBody.RevoluteActuator arm(
    useDirectTorque=false,
    armDx=arm_armDx,
    armDz=arm_armDz,
    armMass=arm_armMass,
    armCmDx=arm_armCmDx,
    armCmDz=arm_armCmDz,
    armInertia=arm_armInertia,
    phiMin=arm_phiMinDeg * Modelica.Constants.pi / 180.0,
    phiMax=arm_phiMaxDeg * Modelica.Constants.pi / 180.0,
    phiInit=arm_phiInitDeg * Modelica.Constants.pi / 180.0,
    wInit=arm_wInit,
    maxTorque=arm_maxTorque,
    maxOmega=arm_maxOmega,
    kp=arm_kp,
    kw=arm_kw,
    jointDamping=arm_jointDamping,
    stopStiffness=arm_stopStiffness,
    stopDamping=arm_stopDamping);
  V13MultiBody.Mount2D mount_extension(dx=extension_dx, dz=extension_dz);
  Real extension_cmdS;
  Modelica.Blocks.Sources.RealExpression extension_cmdExpr(y=extension_cmdS);
  V13MultiBody.PrismaticActuator extension(
    useDirectForce=false,
    axisX=extension_axisX,
    axisZ=extension_axisZ,
    sMin=extension_sMin,
    sMax=extension_sMax,
    sInit=extension_sInit,
    vInit=extension_vInit,
    sliderMass=extension_sliderMass,
    sliderInertia=extension_sliderInertia,
    sliderCmX=extension_sliderCmX,
    sliderCmZ=extension_sliderCmZ,
    maxForce=extension_maxForce,
    maxSpeed=extension_maxSpeed,
    kp=extension_kp,
    kv=extension_kv,
    jointDamping=extension_jointDamping,
    stopStiffness=extension_stopStiffness,
    stopDamping=extension_stopDamping);
  V13MultiBody.Mount2D mount_frontMain(dx=frontMain_dx, dz=frontMain_dz);
  Real frontMain_cmdTorque;
  V13MultiBody.WheelContactUnit frontMain(
    nFaces=nFaces,
    faces=faces,
    levels=levels,
    radius=frontMain_radius,
    wheelMass=frontMain_wheelMass,
    wheelInertia=frontMain_wheelInertia,
    contactK=frontMain_contactK,
    contactC=frontMain_contactC,
    frictionMu=frontMain_frictionMu,
    slipScale=frontMain_slipScale,
    bearingDamping=frontMain_bearingDamping,
    initialRelOmega=frontMain_initialRelOmega);
  V13MultiBody.Mount2D mount_rearMain(dx=rearMain_dx, dz=rearMain_dz);
  Real rearMain_cmdTorque;
  V13MultiBody.WheelContactUnit rearMain(
    nFaces=nFaces,
    faces=faces,
    levels=levels,
    radius=rearMain_radius,
    wheelMass=rearMain_wheelMass,
    wheelInertia=rearMain_wheelInertia,
    contactK=rearMain_contactK,
    contactC=rearMain_contactC,
    frictionMu=rearMain_frictionMu,
    slipScale=rearMain_slipScale,
    bearingDamping=rearMain_bearingDamping,
    initialRelOmega=rearMain_initialRelOmega);
  V13MultiBody.Mount2D mount_noseWheels(dx=noseWheels_dx, dz=noseWheels_dz);
  Real noseWheels_cmdTorque;
  V13MultiBody.WheelContactUnit noseWheels(
    nFaces=nFaces,
    faces=faces,
    levels=levels,
    radius=noseWheels_radius,
    wheelMass=noseWheels_wheelMass,
    wheelInertia=noseWheels_wheelInertia,
    contactK=noseWheels_contactK,
    contactC=noseWheels_contactC,
    frictionMu=noseWheels_frictionMu,
    slipScale=noseWheels_slipScale,
    bearingDamping=noseWheels_bearingDamping,
    initialRelOmega=noseWheels_initialRelOmega);
  V13MultiBody.EnergyLedger ledger;
  output Real xBody;
  output Real zBody;
  output Real pitch;
  output Real vx;
  output Real vz;
  output Real pitchRate;
  output Real mechanicalEnergy;
  output Real driveWork;
  output Real dissipatedEnergy;
  output Real energyResidual;
  output Real energyResidualRatio;
  output Real maxCenterIntrusion;
  output Real maxCompressionRatio;
  output Real maxStopPenetration;
  output Real frontMain_x;
  output Real frontMain_z;
  output Real frontMain_vx;
  output Real frontMain_omegaCW;
  output Real frontMain_relOmega;
  output Integer frontMain_supportStep;
  output Real frontMain_topSupport;
  output Real frontMain_contactX;
  output Real frontMain_contactZ;
  output Real frontMain_contactUp;
  output Real frontMain_contactNormal;
  output Real frontMain_compression;
  output Real frontMain_compressionRatio;
  output Real frontMain_centerIntrusion;
  output Real frontMain_driveTorque;
  output Real rearMain_x;
  output Real rearMain_z;
  output Real rearMain_vx;
  output Real rearMain_omegaCW;
  output Real rearMain_relOmega;
  output Integer rearMain_supportStep;
  output Real rearMain_topSupport;
  output Real rearMain_contactX;
  output Real rearMain_contactZ;
  output Real rearMain_contactUp;
  output Real rearMain_contactNormal;
  output Real rearMain_compression;
  output Real rearMain_compressionRatio;
  output Real rearMain_centerIntrusion;
  output Real rearMain_driveTorque;
  output Real noseWheels_x;
  output Real noseWheels_z;
  output Real noseWheels_vx;
  output Real noseWheels_omegaCW;
  output Real noseWheels_relOmega;
  output Integer noseWheels_supportStep;
  output Real noseWheels_topSupport;
  output Real noseWheels_contactX;
  output Real noseWheels_contactZ;
  output Real noseWheels_contactUp;
  output Real noseWheels_contactNormal;
  output Real noseWheels_compression;
  output Real noseWheels_compressionRatio;
  output Real noseWheels_centerIntrusion;
  output Real noseWheels_driveTorque;
  output Real arm_phiDeg;
  output Real arm_w;
  output Real arm_tauDrive;
  output Real arm_stopTipPenetration;
  output Real extension_s;
  output Real extension_v;
  output Real extension_fDrive;
  output Real extension_stopPenetration;
  // === V13_LOCKED_COMPONENTS_END ===

  // === V13_AI_CONTROL_VARS_BEGIN ===
  constant Real ctlStartTime = 0.6;
  constant Real ctlXStopBegin = 4.20;
  constant Real ctlXStopEnd = 4.50;
  Real ctlStartRamp;
  Real ctlStopRamp;
  Real ctlVTarget;
  Real ctlU1;
  Real ctlU2;
  Real ctlU3;
  Real ctlU4;
  Real ctlH1;
  Real ctlH2;
  Real ctlH3;
  Real ctlH4;
  Real ctlArmDeg;
  Real ctlArmExt;
  // === V13_AI_CONTROL_VARS_END ===

equation
  // === V13_LOCKED_TOPOLOGY_BEGIN ===
  connect(world.frame_b, chassis.frame_world);
  connect(chassis.frame_b, mount_arm.frame_a);
  connect(mount_arm.frame_b, arm.frame_a);
  connect(arm_cmdExpr.y, arm.phiTarget);
  connect(arm.frame_b, mount_extension.frame_a);
  connect(mount_extension.frame_b, extension.frame_a);
  connect(extension_cmdExpr.y, extension.sTarget);
  connect(chassis.frame_b, mount_frontMain.frame_a);
  connect(mount_frontMain.frame_b, frontMain.frame_a);
  frontMain.driveTorque = frontMain_cmdTorque;
  connect(chassis.frame_b, mount_rearMain.frame_a);
  connect(mount_rearMain.frame_b, rearMain.frame_a);
  rearMain.driveTorque = rearMain_cmdTorque;
  connect(extension.frame_b, mount_noseWheels.frame_a);
  connect(mount_noseWheels.frame_b, noseWheels.frame_a);
  noseWheels.driveTorque = noseWheels_cmdTorque;
  ledger.mechanicalEnergy = chassis.mechanicalEnergy + arm.mechanicalEnergy + extension.mechanicalEnergy + frontMain.mechanicalEnergy + rearMain.mechanicalEnergy + noseWheels.mechanicalEnergy;
  ledger.drivePower = arm.drivePower + extension.drivePower + frontMain.drivePower + rearMain.drivePower + noseWheels.drivePower;
  ledger.dissipatedPower = chassis.dissipatedPower + arm.dissipatedPower + extension.dissipatedPower + frontMain.dissipatedPower + rearMain.dissipatedPower + noseWheels.dissipatedPower;
  xBody = chassis.x;
  zBody = chassis.z;
  pitch = chassis.pitch;
  vx = chassis.vx;
  vz = chassis.vz;
  pitchRate = chassis.pitchRate;
  mechanicalEnergy = ledger.mechanicalEnergy;
  driveWork = ledger.driveWork;
  dissipatedEnergy = ledger.dissipatedEnergy;
  energyResidual = ledger.energyResidual;
  energyResidualRatio = ledger.energyResidualRatio;
  maxCenterIntrusion = max(max(frontMain.centerIntrusion, rearMain.centerIntrusion), noseWheels.centerIntrusion);
  maxCompressionRatio = max(max(frontMain.compressionRatio, rearMain.compressionRatio), noseWheels.compressionRatio);
  maxStopPenetration = max(arm.stopTipPenetration, extension.stopPenetration);
  frontMain_x = frontMain.x;
  frontMain_z = frontMain.z;
  frontMain_vx = frontMain.vx;
  frontMain_omegaCW = frontMain.omegaCW;
  frontMain_relOmega = frontMain.relOmega;
  frontMain_supportStep = frontMain.supportStep;
  frontMain_topSupport = frontMain.topSupport;
  frontMain_contactX = frontMain.contactX;
  frontMain_contactZ = frontMain.contactZ;
  frontMain_contactUp = frontMain.contactUp;
  frontMain_contactNormal = frontMain.contactNormal;
  frontMain_compression = frontMain.compression;
  frontMain_compressionRatio = frontMain.compressionRatio;
  frontMain_centerIntrusion = frontMain.centerIntrusion;
  frontMain_driveTorque = frontMain.driveTorque;
  rearMain_x = rearMain.x;
  rearMain_z = rearMain.z;
  rearMain_vx = rearMain.vx;
  rearMain_omegaCW = rearMain.omegaCW;
  rearMain_relOmega = rearMain.relOmega;
  rearMain_supportStep = rearMain.supportStep;
  rearMain_topSupport = rearMain.topSupport;
  rearMain_contactX = rearMain.contactX;
  rearMain_contactZ = rearMain.contactZ;
  rearMain_contactUp = rearMain.contactUp;
  rearMain_contactNormal = rearMain.contactNormal;
  rearMain_compression = rearMain.compression;
  rearMain_compressionRatio = rearMain.compressionRatio;
  rearMain_centerIntrusion = rearMain.centerIntrusion;
  rearMain_driveTorque = rearMain.driveTorque;
  noseWheels_x = noseWheels.x;
  noseWheels_z = noseWheels.z;
  noseWheels_vx = noseWheels.vx;
  noseWheels_omegaCW = noseWheels.omegaCW;
  noseWheels_relOmega = noseWheels.relOmega;
  noseWheels_supportStep = noseWheels.supportStep;
  noseWheels_topSupport = noseWheels.topSupport;
  noseWheels_contactX = noseWheels.contactX;
  noseWheels_contactZ = noseWheels.contactZ;
  noseWheels_contactUp = noseWheels.contactUp;
  noseWheels_contactNormal = noseWheels.contactNormal;
  noseWheels_compression = noseWheels.compression;
  noseWheels_compressionRatio = noseWheels.compressionRatio;
  noseWheels_centerIntrusion = noseWheels.centerIntrusion;
  noseWheels_driveTorque = noseWheels.driveTorque;
  arm_phiDeg = arm.phiDeg;
  arm_w = arm.w;
  arm_tauDrive = arm.tauDrive;
  arm_stopTipPenetration = arm.stopTipPenetration;
  extension_s = extension.s;
  extension_v = extension.v;
  extension_fDrive = extension.fDrive;
  extension_stopPenetration = extension.stopPenetration;
  // === V13_LOCKED_TOPOLOGY_END ===

  // === V13_AI_CONTROL_EQUATIONS_BEGIN ===
  // ---- 起步软启动与出口平稳停车目标轮缘速度 ----
  ctlStartRamp = noEvent(min(1.0, max(0.0, time / ctlStartTime)));
  ctlStopRamp = noEvent(min(1.0, max(0.0, (ctlXStopEnd - chassis.x) / (ctlXStopEnd - ctlXStopBegin))));
  ctlVTarget = speedTarget * ctlStartRamp * ctlStopRamp;

  // ---- 串联机构平滑调度（平滑步进，零速起止，避免阶跃激励）----
  ctlU1 = noEvent(min(1.0, max(0.0, (chassis.x - 0.55) / 0.25)));
  ctlU2 = noEvent(min(1.0, max(0.0, (chassis.x - 1.95) / 0.30)));
  ctlU3 = noEvent(min(1.0, max(0.0, (chassis.x - 2.25) / 0.30)));
  ctlU4 = noEvent(min(1.0, max(0.0, (chassis.x - 3.55) / 0.30)));
  ctlH1 = ctlU1 * ctlU1 * (3.0 - 2.0 * ctlU1);
  ctlH2 = ctlU2 * ctlU2 * (3.0 - 2.0 * ctlU2);
  ctlH3 = ctlU3 * ctlU3 * (3.0 - 2.0 * ctlU3);
  ctlH4 = ctlU4 * ctlU4 * (3.0 - 2.0 * ctlU4);
  ctlArmDeg = 12.0 * ctlH1 - 12.0 * ctlH2 - 18.0 * ctlH3 + 18.0 * ctlH4;
  ctlArmExt = 0.06 * ctlH1 - 0.06 * ctlH2 + 0.07 * ctlH3 - 0.07 * ctlH4;
  arm_cmdDeg = noEvent(min(arm_phiMaxDeg, max(arm_phiMinDeg, ctlArmDeg)));
  extension_cmdS = noEvent(min(extension_sMax, max(extension_sMin, ctlArmExt)));

  // ---- 六轮各自轮缘线速度独立闭环（上楼限速防飞车，下楼负扭矩制动）----
  frontMain_cmdTorque = noEvent(frontMain_torqueLimit * max(-1.0, min(1.0, (ctlVTarget - frontMain.omegaCW * frontMain_radius) / speedScale)));
  rearMain_cmdTorque = noEvent(rearMain_torqueLimit * max(-1.0, min(1.0, (ctlVTarget - rearMain.omegaCW * rearMain_radius) / speedScale)));
  noseWheels_cmdTorque = noEvent(noseWheels_torqueLimit * max(-1.0, min(1.0, (ctlVTarget - noseWheels.omegaCW * noseWheels_radius) / speedScale)));
  // === V13_AI_CONTROL_EQUATIONS_END ===

  // === V13_LOCKED_FOOTER_BEGIN ===
  annotation(experiment(StartTime=0.0, StopTime=40.0, Interval=0.01, Tolerance=1e-06));
  // === V13_LOCKED_FOOTER_END ===
end V13MultiBodyVehicle;
