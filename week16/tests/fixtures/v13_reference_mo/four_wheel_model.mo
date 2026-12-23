within;
model V13MultiBodyVehicle
  "Deterministically assembled V13MultiBody vehicle model"
  import MB = Modelica.Mechanics.MultiBody;

  // === V13_LOCKED_PARAMS_BEGIN ===
  parameter Real chassisMass = 27.0;
  parameter Real chassisPitchInertia = 4.3722;
  parameter Real chassisCmX = 0.0;
  parameter Real chassisCmZ = 0.0;
  parameter Real chassisBodyDamping = 0.0;
  parameter Real chassisPitchDamping = 0.0;
  parameter Real initialBodyX = -0.8;
  parameter Real initialBodyZ = 0.2;
  parameter Real initialPitch = 0.0;
  parameter Real initialVx = 0.0;
  parameter Real initialVz = 0.0;
  parameter Real initialPitchRate = 0.0;
  parameter Real gravity = 9.81;
  parameter Real speedTarget = 0.12;
  parameter Real speedScale = 0.05;
  parameter Real frontPair_dx = 0.415;
  parameter Real frontPair_dz = 0.0;
  parameter Real frontPair_radius = 0.2;
  parameter Real frontPair_wheelMass = 4.0;
  parameter Real frontPair_wheelInertia = 0.08;
  parameter Real frontPair_contactK = 200000.0;
  parameter Real frontPair_contactC = 500.0;
  parameter Real frontPair_frictionMu = 0.9;
  parameter Real frontPair_slipScale = 0.01;
  parameter Real frontPair_bearingDamping = 0.0;
  parameter Real frontPair_initialRelOmega = 0.0;
  parameter Real frontPair_torqueLimit = 60.0;
  parameter Real rearPair_dx = -0.415;
  parameter Real rearPair_dz = 0.0;
  parameter Real rearPair_radius = 0.2;
  parameter Real rearPair_wheelMass = 4.0;
  parameter Real rearPair_wheelInertia = 0.08;
  parameter Real rearPair_contactK = 200000.0;
  parameter Real rearPair_contactC = 500.0;
  parameter Real rearPair_frictionMu = 0.9;
  parameter Real rearPair_slipScale = 0.01;
  parameter Real rearPair_bearingDamping = 0.0;
  parameter Real rearPair_initialRelOmega = 0.0;
  parameter Real rearPair_torqueLimit = 60.0;
  parameter Integer nFaces = 5;
  parameter Real terrainStartZ = 0.0;
  parameter Real terrainEndZ = 0.44999999999999996;
  parameter Real terrainPeakZ = 0.44999999999999996;
  parameter Integer stepCount = 5;
  parameter Real firstRiserX = 0.0;
  parameter Real stepRise = 0.09;
  parameter Real stepRun = 0.32;
  final parameter Real totalVehicleMass = 35.0;
  parameter Real faces[nFaces] = {0.0, 0.32, 0.64, 0.96, 1.28};
  parameter Real levels[nFaces + 1] = {0.0, 0.09, 0.18, 0.27, 0.36, 0.44999999999999996};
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
  V13MultiBody.Mount2D mount_frontPair(dx=frontPair_dx, dz=frontPair_dz);
  Real frontPair_cmdTorque;
  V13MultiBody.WheelContactUnit frontPair(
    nFaces=nFaces,
    faces=faces,
    levels=levels,
    radius=frontPair_radius,
    wheelMass=frontPair_wheelMass,
    wheelInertia=frontPair_wheelInertia,
    contactK=frontPair_contactK,
    contactC=frontPair_contactC,
    frictionMu=frontPair_frictionMu,
    slipScale=frontPair_slipScale,
    bearingDamping=frontPair_bearingDamping,
    initialRelOmega=frontPair_initialRelOmega);
  V13MultiBody.Mount2D mount_rearPair(dx=rearPair_dx, dz=rearPair_dz);
  Real rearPair_cmdTorque;
  V13MultiBody.WheelContactUnit rearPair(
    nFaces=nFaces,
    faces=faces,
    levels=levels,
    radius=rearPair_radius,
    wheelMass=rearPair_wheelMass,
    wheelInertia=rearPair_wheelInertia,
    contactK=rearPair_contactK,
    contactC=rearPair_contactC,
    frictionMu=rearPair_frictionMu,
    slipScale=rearPair_slipScale,
    bearingDamping=rearPair_bearingDamping,
    initialRelOmega=rearPair_initialRelOmega);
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
  output Real frontPair_x;
  output Real frontPair_z;
  output Real frontPair_vx;
  output Real frontPair_omegaCW;
  output Real frontPair_relOmega;
  output Integer frontPair_supportStep;
  output Real frontPair_topSupport;
  output Real frontPair_contactX;
  output Real frontPair_contactZ;
  output Real frontPair_contactUp;
  output Real frontPair_contactNormal;
  output Real frontPair_compression;
  output Real frontPair_compressionRatio;
  output Real frontPair_centerIntrusion;
  output Real frontPair_driveTorque;
  output Real rearPair_x;
  output Real rearPair_z;
  output Real rearPair_vx;
  output Real rearPair_omegaCW;
  output Real rearPair_relOmega;
  output Integer rearPair_supportStep;
  output Real rearPair_topSupport;
  output Real rearPair_contactX;
  output Real rearPair_contactZ;
  output Real rearPair_contactUp;
  output Real rearPair_contactNormal;
  output Real rearPair_compression;
  output Real rearPair_compressionRatio;
  output Real rearPair_centerIntrusion;
  output Real rearPair_driveTorque;
  // === V13_LOCKED_COMPONENTS_END ===

  // === V13_AI_CONTROL_VARS_BEGIN ===
  // 轮地法向力一阶低通状态（防止 contactNormal 跳变直接馈入驱动包络引发抖振）
  Real frontFnFilt(start=0.0, fixed=true);
  Real rearFnFilt(start=0.0, fixed=true);
  // 起步短软斜坡后的轮缘速度目标
  Real vTargetRamp;
  // 前/后主轴轮组附着包络与打滑感知平滑轮驱原语
  V13ControlPrimitives.TractionWheelDrive drvFront(
    radius=frontPair_radius,
    torqueLimit=frontPair_torqueLimit,
    frictionMu=frontPair_frictionMu,
    maxFrictionUtil=0.85,
    kpVel=300.0,
    kvSpin=40.0,
    minAirborneTorque=0.5,
    fnRef=50.0,
    smoothWidth=1.0);
  V13ControlPrimitives.TractionWheelDrive drvRear(
    radius=rearPair_radius,
    torqueLimit=rearPair_torqueLimit,
    frictionMu=rearPair_frictionMu,
    maxFrictionUtil=0.85,
    kpVel=300.0,
    kvSpin=40.0,
    minAirborneTorque=0.5,
    fnRef=50.0,
    smoothWidth=1.0);
  // === V13_AI_CONTROL_VARS_END ===

equation
  // === V13_LOCKED_TOPOLOGY_BEGIN ===
  connect(world.frame_b, chassis.frame_world);
  connect(chassis.frame_b, mount_frontPair.frame_a);
  connect(mount_frontPair.frame_b, frontPair.frame_a);
  frontPair.driveTorque = frontPair_cmdTorque;
  connect(chassis.frame_b, mount_rearPair.frame_a);
  connect(mount_rearPair.frame_b, rearPair.frame_a);
  rearPair.driveTorque = rearPair_cmdTorque;
  ledger.mechanicalEnergy = chassis.mechanicalEnergy + frontPair.mechanicalEnergy + rearPair.mechanicalEnergy;
  ledger.drivePower = frontPair.drivePower + rearPair.drivePower;
  ledger.dissipatedPower = chassis.dissipatedPower + frontPair.dissipatedPower + rearPair.dissipatedPower;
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
  maxCenterIntrusion = max(frontPair.centerIntrusion, rearPair.centerIntrusion);
  maxCompressionRatio = max(frontPair.compressionRatio, rearPair.compressionRatio);
  maxStopPenetration = 0.0;
  frontPair_x = frontPair.x;
  frontPair_z = frontPair.z;
  frontPair_vx = frontPair.vx;
  frontPair_omegaCW = frontPair.omegaCW;
  frontPair_relOmega = frontPair.relOmega;
  frontPair_supportStep = frontPair.supportStep;
  frontPair_topSupport = frontPair.topSupport;
  frontPair_contactX = frontPair.contactX;
  frontPair_contactZ = frontPair.contactZ;
  frontPair_contactUp = frontPair.contactUp;
  frontPair_contactNormal = frontPair.contactNormal;
  frontPair_compression = frontPair.compression;
  frontPair_compressionRatio = frontPair.compressionRatio;
  frontPair_centerIntrusion = frontPair.centerIntrusion;
  frontPair_driveTorque = frontPair.driveTorque;
  rearPair_x = rearPair.x;
  rearPair_z = rearPair.z;
  rearPair_vx = rearPair.vx;
  rearPair_omegaCW = rearPair.omegaCW;
  rearPair_relOmega = rearPair.relOmega;
  rearPair_supportStep = rearPair.supportStep;
  rearPair_topSupport = rearPair.topSupport;
  rearPair_contactX = rearPair.contactX;
  rearPair_contactZ = rearPair.contactZ;
  rearPair_contactUp = rearPair.contactUp;
  rearPair_contactNormal = rearPair.contactNormal;
  rearPair_compression = rearPair.compression;
  rearPair_compressionRatio = rearPair.compressionRatio;
  rearPair_centerIntrusion = rearPair.centerIntrusion;
  rearPair_driveTorque = rearPair.driveTorque;
  // === V13_LOCKED_TOPOLOGY_END ===

  // === V13_AI_CONTROL_EQUATIONS_BEGIN ===
  // 1) 法向接触力一阶低通（时间常数 0.05 s），供附着包络使用
  der(frontFnFilt) = (frontPair.contactNormal - frontFnFilt) / 0.05;
  der(rearFnFilt) = (rearPair.contactNormal - rearFnFilt) / 0.05;

  // 2) 平地静止起步的短软斜坡（唯一时间阈值 1.0 s <= 3.0 s），随后恒速目标
  vTargetRamp = speedTarget * noEvent(min(1.0, max(0.0, time / 1.0)));

  // 3) 前主轴左右轮组：轮缘速度闭环 + 附着包络 + 打滑阻尼
  drvFront.vTarget = vTargetRamp;
  drvFront.vActual = frontPair.vx;
  drvFront.omegaCW = frontPair.omegaCW;
  drvFront.fn = frontFnFilt;
  frontPair_cmdTorque = drvFront.torque;

  // 4) 后主轴左右轮组：同构独立闭环（错相轴距下依靠差速滚动连续上阶）
  drvRear.vTarget = vTargetRamp;
  drvRear.vActual = rearPair.vx;
  drvRear.omegaCW = rearPair.omegaCW;
  drvRear.fn = rearFnFilt;
  rearPair_cmdTorque = drvRear.torque;
  // === V13_AI_CONTROL_EQUATIONS_END ===

  // === V13_LOCKED_FOOTER_BEGIN ===
  annotation(experiment(StartTime=0.0, StopTime=60.0, Interval=0.01, Tolerance=1e-06));
  // === V13_LOCKED_FOOTER_END ===
end V13MultiBodyVehicle;
