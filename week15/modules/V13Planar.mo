within;
package V13Planar
  "Planar rigid chassis, driven circular wheels, and exposed stair contacts"

  function mirrorFaces
    input Real firstRiserX;
    input Real gaps[:];
    input Real downEntryX;
    output Real faces[2*(size(gaps, 1) + 1)];
  protected
    Integer n = size(gaps, 1) + 1;
  algorithm
    faces[1] := firstRiserX;
    for i in 2:n loop
      assert(gaps[i - 1] > 0, "Riser gaps must be positive.");
      faces[i] := faces[i - 1] + gaps[i - 1];
    end for;
    assert(downEntryX > faces[n], "Descent must start after the last ascent riser.");
    for i in 1:n loop
      faces[n + i] := downEntryX + (faces[n] - faces[n + 1 - i]);
    end for;
  end mirrorFaces;

  function mirrorLevels
    input Real rises[:];
    output Real levels[2*size(rises, 1) + 1];
  protected
    Integer n = size(rises, 1);
  algorithm
    levels[1] := 0;
    for i in 1:n loop
      assert(rises[i] > 0, "Ascent rises must be positive.");
      levels[i + 1] := levels[i] + rises[i];
    end for;
    for i in 1:n loop
      levels[n + 1 + i] := levels[n + 1 - i];
    end for;
  end mirrorLevels;

  function terrainHeight
    input Real x;
    input Real faces[:];
    input Real levels[size(faces, 1) + 1];
    output Real height;
  algorithm
    height := levels[1];
    for i in 1:size(faces, 1) loop
      if x >= faces[i] then
        height := levels[i + 1];
      end if;
    end for;
  end terrainHeight;

  function intrusionDepth
    "Shortest distance to the exposed stair boundary for an interior point"
    input Real x;
    input Real z;
    input Real faces[:];
    input Real levels[size(faces, 1) + 1];
    output Real depth;
  protected
    Integer n = size(faces, 1);
    Real px;
    Real pz;
  algorithm
    depth := 0;
    if z < terrainHeight(x, faces, levels) then
      px := x;
      if n > 0 then
        px := min(x, faces[1]);
      end if;
      depth := sqrt((x - px)^2 + (z - levels[1])^2);
      for i in 1:n loop
        pz := min(max(z, min(levels[i], levels[i + 1])), max(levels[i], levels[i + 1]));
        depth := min(depth, sqrt((x - faces[i])^2 + (z - pz)^2));
        px := max(x, faces[i]);
        if i < n then
          px := min(px, faces[i + 1]);
        end if;
        depth := min(depth, sqrt((x - px)^2 + (z - levels[i + 1])^2));
      end for;
    end if;
  end intrusionDepth;

  function contactObservation
    "Report the strongest ascent support, or one other loaded patch"
    input Real fallbackX;
    input Real fallbackZ;
    input Integer ascentId[:];
    input Real normalForce[size(ascentId, 1)];
    input Real ascentSupport[size(ascentId, 1)];
    input Real pointX[size(ascentId, 1)];
    input Real pointZ[size(ascentId, 1)];
    input Real normalX[size(ascentId, 1)];
    input Real normalZ[size(ascentId, 1)];
    input Real tangentForce[size(ascentId, 1)];
    output Integer step;
    output Real support;
    output Real x;
    output Real z;
    output Real up;
    output Real tangent;
    output Real normal;
  protected
    Integer selected;
    Real bestNormal;
    Real bestSupport;
  algorithm
    selected := 1;
    bestNormal := 0;
    bestSupport := 0;
    for i in 1:size(normalForce, 1) loop
      if ascentSupport[i] > bestSupport or (bestSupport == 0 and normalForce[i] > bestNormal) then
        bestNormal := normalForce[i];
        bestSupport := ascentSupport[i];
        selected := i;
      end if;
    end for;
    step := if bestSupport > 0 then ascentId[selected] else 0;
    support := bestSupport;
    normal := bestNormal;
    x := if bestNormal > 0 then pointX[selected] else fallbackX;
    z := if bestNormal > 0 then pointZ[selected] else fallbackZ;
    up := normalZ[selected]*bestNormal;
    tangent := -normalX[selected]*tangentForce[selected];
  end contactObservation;

  model ContactPatch
    "One finite tread, outward riser, or convex top corner"
    parameter Integer kind "1 tread, 2 riser, 3 corner";
    parameter Real a;
    parameter Real b;
    parameter Real bottom;
    parameter Real top;
    parameter Integer outward "Horizontal outward normal sign on the riser";
    parameter Boolean boundLeft;
    parameter Boolean boundRight;
    parameter Boolean leftOpen;
    parameter Boolean rightClosed;
    parameter Integer ascentId;
    parameter Real radius;
    parameter Real stiffness;
    parameter Real damping;
    parameter Real mu;
    parameter Real slipScale;

    input Real x;
    input Real z;
    input Real vx;
    input Real vz;
    input Real omega "Absolute clockwise angular speed";

    output Real pointX;
    output Real pointZ;
    output Real normalX;
    output Real normalZ;
    output Real normalSpeed;
    output Real slip;
    output Real compression;
    output Real normalForce;
    output Real tangentForce;
    output Real forceX;
    output Real forceZ;
    output Real torqueCW;
    output Real ascentSupport;
    output Real power;
    output Real dampingPower;
    output Real frictionPower "Nonnegative dissipated power";
    output Real elasticEnergy;
  protected
    Real gap;
    Real squaredRadiusDistance;
    Real armX;
    Real armZ;
    Real pointVX;
    Real pointVZ;
  equation
    squaredRadiusDistance = if kind == 3 then (x - a)^2 + (z - top)^2 else 0;
    if kind == 1 then
      pointX = x;
      pointZ = top;
      normalX = 0;
      normalZ = 1;
      gap = z - top;
      compression = noEvent(if gap >= 0 and gap < radius
        and (not boundLeft or (if leftOpen then x > a else x >= a))
        and (not boundRight or (if rightClosed then x <= b else x < b))
        then radius - gap else 0);
    elseif kind == 2 then
      pointX = a;
      pointZ = z;
      normalX = outward;
      normalZ = 0;
      gap = outward*(x - a);
      compression = noEvent(if outward <> 0 and gap >= 0 and gap < radius
        and z >= bottom and z < top then radius - gap else 0);
    else
      pointX = a;
      pointZ = top;
      gap = noEvent(if outward*(x - a) > 0 and z >= top and squaredRadiusDistance < radius^2
        then sqrt(squaredRadiusDistance) else radius);
      compression = radius - gap;
      normalX = noEvent(if gap > 0 and compression > 0 then (x - a)/gap else 0);
      normalZ = noEvent(if gap > 0 and compression > 0 then (z - top)/gap else 1);
    end if;

    // The same ground point defines the relative contact speed and moment arm.
    armX = pointX - x;
    armZ = pointZ - z;
    pointVX = vx + armZ*omega;
    pointVZ = vz - armX*omega;
    normalSpeed = normalX*pointVX + normalZ*pointVZ;
    slip = normalZ*pointVX - normalX*pointVZ;
    normalForce = noEvent(if compression > 0
      then max(0, stiffness*compression - damping*normalSpeed) else 0);
    tangentForce = noEvent(if normalForce > 0 then -mu*normalForce*tanh(slip/slipScale) else 0);
    forceX = normalX*normalForce + normalZ*tangentForce;
    forceZ = normalZ*normalForce - normalX*tangentForce;
    torqueCW = armZ*forceX - armX*forceZ;
    ascentSupport = if ascentId > 0 then max(0, forceZ) else 0;
    power = forceX*pointVX + forceZ*pointVZ;
    // On unloading, the unilateral clamp can reduce the force to zero before
    // the geometric overlap vanishes. Account for the associated elastic loss.
    dampingPower = (stiffness*compression - normalForce)*normalSpeed;
    frictionPower = -tangentForce*slip;
    elasticEnergy = 0.5*stiffness*compression^2;
  end ContactPatch;

  model WheelTerrain
    "All exposed patches for a single driven wheel"
    parameter Integer nFaces(min=0);
    parameter Real faces[nFaces];
    parameter Real levels[nFaces + 1];
    parameter Real radius;
    parameter Real stiffness;
    parameter Real damping;
    parameter Real mu;
    parameter Real slipScale;
    final parameter Integer nPatches = 3*nFaces + 1;
    final parameter Integer side[nFaces] = {if levels[i + 1] > levels[i] then -1
      else if levels[i + 1] < levels[i] then 1 else 0 for i in 1:nFaces};
    final parameter Real low[nFaces] = {min(levels[i], levels[i + 1]) for i in 1:nFaces};
    final parameter Real high[nFaces] = {max(levels[i], levels[i + 1]) for i in 1:nFaces};
    final parameter Integer ascent[nFaces] = {if side[i] == -1 then i else 0 for i in 1:nFaces};
    final parameter Boolean down[nFaces] = {side[i] == 1 for i in 1:nFaces};

    input Real x;
    input Real z;
    input Real vx;
    input Real vz;
    input Real omega;

    ContactPatch patches[nPatches](
      kind=cat(1, fill(1, nFaces + 1), fill(2, nFaces), fill(3, nFaces)),
      a=cat(1, {0.0}, faces, faces, faces),
      b=cat(1, faces, {0.0}, faces, faces),
      bottom=cat(1, levels, low, high),
      top=cat(1, levels, high, high),
      outward=cat(1, fill(0, nFaces + 1), side, side),
      boundLeft=cat(1, {false}, fill(true, nFaces), fill(false, 2*nFaces)),
      boundRight=cat(1, fill(true, nFaces), fill(false, 2*nFaces + 1)),
      leftOpen=cat(1, {false}, down, fill(false, 2*nFaces)),
      rightClosed=cat(1, down, fill(false, 2*nFaces + 1)),
      ascentId=cat(1, {0}, ascent, fill(0, nFaces), ascent),
      each final radius=radius,
      each final stiffness=stiffness,
      each final damping=damping,
      each final mu=mu,
      each final slipScale=slipScale);

    output Real forceX;
    output Real forceZ;
    output Real torqueCW;
    output Real compression;
    output Real centerIntrusion;
    output Integer supportStep;
    output Real topSupport;
    output Real contactX;
    output Real contactZ;
    output Real contactUp;
    output Real contactTangent;
    output Real contactNormal;
    output Real elasticEnergy;
    output Real dissipatedPower;
  equation
    for i in 1:nPatches loop
      patches[i].x = x;
      patches[i].z = z;
      patches[i].vx = vx;
      patches[i].vz = vz;
      patches[i].omega = omega;
    end for;
    forceX = sum(patches.forceX);
    forceZ = sum(patches.forceZ);
    torqueCW = sum(patches.torqueCW);
    compression = max(patches.compression);
    centerIntrusion = intrusionDepth(x, z, faces, levels);
    (supportStep, topSupport, contactX, contactZ, contactUp, contactTangent, contactNormal) =
      contactObservation(x, z - radius, patches.ascentId, patches.normalForce,
        patches.ascentSupport, patches.pointX, patches.pointZ, patches.normalX,
        patches.normalZ, patches.tangentForce);
    elasticEnergy = sum(patches.elasticEnergy);
    dissipatedPower = sum(patches.dampingPower) + sum(patches.frictionPower);
  end WheelTerrain;

  model Vehicle
    "One free planar rigid body with arbitrary fixed-position driven wheel axes"
    parameter Integer nWheels(min=1) = 1;
    parameter Integer nFaces(min=0) = 0;
    parameter Real terrainFaces[nFaces](each unit="m") = fill(0.0, nFaces);
    parameter Real terrainLevels[nFaces + 1](each unit="m") = fill(0.0, nFaces + 1);
    parameter Real bodyMass(unit="kg") = 1;
    parameter Real lockedPitchInertia(unit="kg.m2") = 1;
    parameter Real axleX[nWheels](each unit="m") = fill(0.0, nWheels);
    parameter Real axleZ[nWheels](each unit="m") = fill(0.0, nWheels);
    parameter Real radius[nWheels](each unit="m") = fill(0.1, nWheels);
    parameter Real wheelInertia[nWheels](each unit="kg.m2") = fill(0.01, nWheels);
    parameter Real contactK = 1000;
    parameter Real contactC = 0;
    parameter Real frictionMu = 0;
    parameter Real slipScale = 0.01;
    parameter Real gravity = 9.81;
    parameter Real bodyDamping = 0 "Horizontal viscous damping";
    parameter Real pitchDamping = 0;
    parameter Real initialBodyX = 0;
    parameter Real initialBodyZ = 1;
    parameter Real initialPitch = 0;
    parameter Real initialVx = 0;
    parameter Real initialVz = 0;
    parameter Real initialPitchRate = 0;
    parameter Real initialOmega[nWheels] = fill(0.0, nWheels);

    input Real driveTorque[nWheels](each unit="N.m") "Clockwise torque applied to wheel";

    output Real bodyX(start=initialBodyX, fixed=true);
    output Real bodyZ(start=initialBodyZ, fixed=true);
    output Real pitch(start=initialPitch, fixed=true) "Positive lifts the forward end";
    output Real vx(start=initialVx, fixed=true);
    output Real vz(start=initialVz, fixed=true);
    output Real pitchRate(start=initialPitchRate, fixed=true);
    output Real omega[nWheels](start=initialOmega, each fixed=true) "Absolute clockwise speed";
    output Real x[nWheels];
    output Real z[nWheels];
    output Integer supportStep[nWheels];
    output Real topSupport[nWheels];
    output Real contactX[nWheels];
    output Real contactZ[nWheels];
    output Real contactUp[nWheels];
    output Real contactTangent[nWheels];
    output Real contactNormal[nWheels];
    output Real compression[nWheels];
    output Real centerIntrusion[nWheels];
    output Real netContactX[nWheels];
    output Real netContactZ[nWheels];
    output Real netContactTorqueCW[nWheels];
    output Real maxCenterIntrusion;
    output Real maxCompressionRatio;
    output Real mechanicalEnergy(unit="J");
    output Real driveWork(unit="J", start=0, fixed=true);
    output Real dissipatedEnergy(unit="J", start=0, fixed=true);
    output Real energyResidual(unit="J");
    output Real energyResidualRatio;
    parameter Real initialMechanicalEnergy(unit="J", fixed=false);

    WheelTerrain wheelTerrain[nWheels](each final nFaces=nFaces,
      each final faces=terrainFaces, each final levels=terrainLevels, final radius=radius,
      each final stiffness=contactK, each final damping=contactC, each final mu=frictionMu,
      each final slipScale=slipScale);
  protected
    final parameter Real pitchInertia = lockedPitchInertia - sum(wheelInertia);
    Real axleWorldX[nWheels];
    Real axleWorldZ[nWheels];
    Real axlePitchTorque[nWheels];
  initial equation
    assert(bodyMass > 0 and pitchInertia > 0 and nWheels >= 1,
      "Mass and pitch inertia excluding wheel spin must be positive.");
    assert(min(radius) > 0 and min(wheelInertia) > 0,
      "All wheel radii and spin inertias must be positive.");
    assert(contactK > 0 and contactC >= 0 and frictionMu >= 0 and slipScale > 0
      and gravity >= 0 and bodyDamping >= 0 and pitchDamping >= 0,
      "Invalid contact, damping, or gravity setting.");
    for i in 2:nFaces loop
      assert(terrainFaces[i] > terrainFaces[i - 1], "Terrain faces must be strictly increasing.");
    end for;
    initialMechanicalEnergy = mechanicalEnergy;
  equation
    der(bodyX) = vx;
    der(bodyZ) = vz;
    der(pitch) = pitchRate;
    for i in 1:nWheels loop
      axleWorldX[i] = cos(pitch)*axleX[i] - sin(pitch)*axleZ[i];
      axleWorldZ[i] = sin(pitch)*axleX[i] + cos(pitch)*axleZ[i];
      x[i] = bodyX + axleWorldX[i];
      z[i] = bodyZ + axleWorldZ[i];
      wheelTerrain[i].x = x[i];
      wheelTerrain[i].z = z[i];
      wheelTerrain[i].vx = vx - pitchRate*axleWorldZ[i];
      wheelTerrain[i].vz = vz + pitchRate*axleWorldX[i];
      wheelTerrain[i].omega = omega[i];
      netContactX[i] = wheelTerrain[i].forceX;
      netContactZ[i] = wheelTerrain[i].forceZ;
      netContactTorqueCW[i] = wheelTerrain[i].torqueCW;
      axlePitchTorque[i] = axleWorldX[i]*netContactZ[i] - axleWorldZ[i]*netContactX[i];
      wheelInertia[i]*der(omega[i]) = driveTorque[i] + netContactTorqueCW[i];
      supportStep[i] = wheelTerrain[i].supportStep;
      topSupport[i] = wheelTerrain[i].topSupport;
      contactX[i] = wheelTerrain[i].contactX;
      contactZ[i] = wheelTerrain[i].contactZ;
      contactUp[i] = wheelTerrain[i].contactUp;
      contactTangent[i] = wheelTerrain[i].contactTangent;
      contactNormal[i] = wheelTerrain[i].contactNormal;
      compression[i] = wheelTerrain[i].compression;
      centerIntrusion[i] = wheelTerrain[i].centerIntrusion;
    end for;
    bodyMass*der(vx) = sum(netContactX) - bodyDamping*vx;
    bodyMass*der(vz) = sum(netContactZ) - bodyMass*gravity;
    // The wheel angular coordinates are absolute and clockwise. The reaction
    // on the counterclockwise chassis is therefore positive in this equation.
    pitchInertia*der(pitchRate) = sum(axlePitchTorque) + sum(driveTorque) - pitchDamping*pitchRate;
    maxCenterIntrusion = max(centerIntrusion);
    maxCompressionRatio = max({compression[i]/radius[i] for i in 1:nWheels});
    mechanicalEnergy = 0.5*bodyMass*(vx^2 + vz^2) + 0.5*pitchInertia*pitchRate^2
      + 0.5*sum({wheelInertia[i]*omega[i]^2 for i in 1:nWheels})
      + bodyMass*gravity*bodyZ + sum(wheelTerrain.elasticEnergy);
    der(driveWork) = sum({driveTorque[i]*(omega[i] + pitchRate) for i in 1:nWheels});
    der(dissipatedEnergy) = sum(wheelTerrain.dissipatedPower) + bodyDamping*vx^2 + pitchDamping*pitchRate^2;
    energyResidual = mechanicalEnergy - initialMechanicalEnergy - driveWork + dissipatedEnergy;
    energyResidualRatio = abs(energyResidual)/max(1, abs(mechanicalEnergy - initialMechanicalEnergy)
      + abs(driveWork) + dissipatedEnergy);
  end Vehicle;
end V13Planar;
