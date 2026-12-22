within;
model V13ComponentProbe
  "Independent numeric cases for V13Planar, sampled together in one run"
  parameter Real mirrorFaces[6] = V13Planar.mirrorFaces(1.0, {0.4, 0.1}, 2.5);
  parameter Real mirrorLevels[7] = V13Planar.mirrorLevels({0.2, 0.11, 0.05});

  V13Planar.Vehicle air(bodyMass=10, lockedPitchInertia=3,
    wheelInertia={0.5}, radius={0.2}, gravity=9, initialBodyZ=3);

  V13Planar.Vehicle flatCase(bodyMass=20, lockedPitchInertia=3,
    wheelInertia={0.5}, radius={0.2}, contactK=1000, contactC=100,
    initialBodyZ=0.18, initialVz=-0.03);

  V13Planar.Vehicle combined(nFaces=1, terrainFaces={1.0}, terrainLevels={0.0, 0.3},
    bodyMass=20, lockedPitchInertia=3, wheelInertia={0.5}, radius={0.2},
    contactK=1000, contactC=100, initialBodyX=0.86, initialBodyZ=0.18,
    initialVx=0.02, initialVz=-0.03);

  V13Planar.Vehicle corner(nFaces=1, terrainFaces={1.0}, terrainLevels={0.0, 0.3},
    bodyMass=20, lockedPitchInertia=3, wheelInertia={0.5}, radius={0.125},
    contactK=1000, contactC=100, frictionMu=0.5, slipScale=0.1, gravity=0,
    initialBodyX=0.92, initialBodyZ=0.36, initialVx=0.3, initialVz=-0.4,
    initialOmega={2.0});

  output Real sampleX;
  output Real sampleHeight;
  output Real floorForceZ;
  output Real combinedForceX;
  output Real combinedForceZ;
  output Real cornerNormal;
  output Real cornerContactX;
  output Real cornerContactZ;
  output Real cornerSlip;
  output Real cornerNormalSpeed;
  output Real cornerContactTorque;
  output Real cornerContactPower;
  output Real cornerDampingPower;
  output Real cornerFrictionPower;
  output Real cornerElasticEnergy;
  output Real cornerEnergyResidual;
  output Real airX;
  output Real airZ;
  output Real airVZ;
  output Real airPitch;
  output Real airPitchRate;
  output Real airOmega;
  output Real airForceX;
  output Real airForceZ;
  output Real airDriveWork;
  output Real airEnergyResidual;

initial equation
  assert(max({abs(error) for error in mirrorFaces - {1.0, 1.4, 1.5, 2.5, 2.6, 3.0}}) < 1e-12,
    "Asymmetric riser spacing was not reflected in reverse order.");
  assert(max({abs(error) for error in mirrorLevels - {0.0, 0.2, 0.31, 0.36, 0.31, 0.2, 0.0}}) < 1e-12,
    "Asymmetric riser heights were not reflected in reverse order.");
  assert(abs(V13Planar.terrainHeight(2.5, mirrorFaces, mirrorLevels) - 0.31) < 1e-12,
    "The first descending face must start at the descent entry.");
  assert(abs(V13Planar.intrusionDepth(0.9, 0.15, {1.0}, {0.0, 0.3})) < 1e-12
    and abs(V13Planar.intrusionDepth(1.01, 0.15, {1.0}, {0.0, 0.3}) - 0.01) < 1e-12,
    "The center intrusion must distinguish exterior from short horizontal penetration.");
  assert(abs(floorForceZ - 23) < 1e-8 and abs(combinedForceX + 62) < 1e-8
    and abs(combinedForceZ - 23) < 1e-8,
    "Floor and riser loads must be unilateral and simultaneously active.");
  assert(abs(cornerNormal - 73) < 1e-8 and abs(cornerContactX - 1) < 1e-8
    and abs(cornerContactZ - 0.3) < 1e-8 and corner.supportStep[1] == 1
    and abs(corner.contactUp[1] - 43.8) < 1e-8 and corner.topSupport[1] > 0,
    "The convex corner must report its actual application point and ascent support.");
  assert(abs(cornerNormalSpeed + 0.48) < 1e-8 and abs(cornerSlip + 0.34) < 1e-8
    and abs(cornerContactTorque + 3.65*tanh(3.4)) < 1e-8
    and abs(cornerContactPower + 35.04 + 0.34*36.5*tanh(3.4)) < 1e-8
    and abs(cornerDampingPower - 23.04) < 1e-8
    and abs(cornerFrictionPower - 0.34*36.5*tanh(3.4)) < 1e-8
    and abs(cornerElasticEnergy - 0.3125) < 1e-8,
    "The corner force, moment and slip power must use the same physical point.");
equation
  air.driveTorque = {2.0};
  flatCase.driveTorque = {0.0};
  combined.driveTorque = {0.0};
  corner.driveTorque = {0.0};
  sampleX = 0.95 + 22*time;
  sampleHeight = V13Planar.terrainHeight(sampleX, mirrorFaces, mirrorLevels);
  floorForceZ = flatCase.netContactZ[1];
  combinedForceX = combined.netContactX[1];
  combinedForceZ = combined.netContactZ[1];
  cornerNormal = corner.contactNormal[1];
  cornerContactX = corner.contactX[1];
  cornerContactZ = corner.contactZ[1];
  cornerSlip = corner.wheelTerrain[1].patches[4].slip;
  cornerNormalSpeed = corner.wheelTerrain[1].patches[4].normalSpeed;
  cornerContactTorque = corner.netContactTorqueCW[1];
  cornerContactPower = corner.wheelTerrain[1].patches[4].power;
  cornerDampingPower = corner.wheelTerrain[1].patches[4].dampingPower;
  cornerFrictionPower = corner.wheelTerrain[1].patches[4].frictionPower;
  cornerElasticEnergy = corner.wheelTerrain[1].patches[4].elasticEnergy;
  cornerEnergyResidual = corner.energyResidual;
  airX = air.bodyX;
  airZ = air.bodyZ;
  airVZ = air.vz;
  airPitch = air.pitch;
  airPitchRate = air.pitchRate;
  airOmega = air.omega[1];
  airForceX = air.netContactX[1];
  airForceZ = air.netContactZ[1];
  airDriveWork = air.driveWork;
  airEnergyResidual = air.energyResidual;

  when terminal() then
    assert(abs(airX) < 1e-8 and abs(airZ - 2.955) < 1e-7 and abs(airVZ + 0.9) < 1e-7
      and abs(airForceX) < 1e-8 and abs(airForceZ) < 1e-8,
      "Internal drive may not impart net force to the isolated chassis.");
    assert(abs(airPitch - 0.004) < 1e-7 and abs(airPitchRate - 0.08) < 1e-7
      and abs(airOmega - 0.4) < 1e-7 and abs(airDriveWork - 0.048) < 1e-7
      and abs(airEnergyResidual) < 1e-6,
      "The drive must spin the wheel, react on the chassis, and supply relative work.");
    assert(abs(cornerEnergyResidual) < 1e-5,
      "Corner mechanical energy and dissipated work must close.");
  end when;

  annotation(experiment(StartTime=0, StopTime=0.1, Interval=0.001, Tolerance=1e-8));
end V13ComponentProbe;
