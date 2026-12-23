within;
package V13MultiBody
  "Generic 2D planar multi-body building blocks on official Modelica.Mechanics.MultiBody + V13Planar.WheelTerrain"

  import MB = Modelica.Mechanics.MultiBody;
  import Frames = Modelica.Mechanics.MultiBody.Frames;

  // =========================================================================
  // General polyline stair terrain helpers (one-way, two-way, asymmetric)
  // =========================================================================

  function ascentFaces
    "Riser x-positions for a general ascending stair (infinite entry flat < faces[1], infinite top flat >= faces[n])"
    input Real firstRiserX;
    input Real gaps[:];
    output Real faces[size(gaps, 1) + 1];
  protected
    Integer n = size(gaps, 1) + 1;
  algorithm
    faces[1] := firstRiserX;
    for i in 2:n loop
      assert(gaps[i - 1] > 0.0, "Ascent tread gaps must be strictly positive.");
      faces[i] := faces[i - 1] + gaps[i - 1];
    end for;
  end ascentFaces;

  function ascentLevels
    "Tread heights for a general ascending stair starting at z = 0"
    input Real rises[:];
    output Real levels[size(rises, 1) + 1];
  protected
    Integer n = size(rises, 1);
  algorithm
    assert(n >= 1, "Ascent stair requires at least one step.");
    levels[1] := 0.0;
    for i in 1:n loop
      assert(rises[i] > 0.0, "Ascent step rises must be strictly positive.");
      levels[i + 1] := levels[i] + rises[i];
    end for;
  end ascentLevels;

  function descentFaces
    "Drop-face x-positions for a general descending stair (infinite top flat < faces[1], infinite bottom flat >= faces[n])"
    input Real firstDropX;
    input Real gaps[:];
    output Real faces[size(gaps, 1) + 1];
  protected
    Integer n = size(gaps, 1) + 1;
  algorithm
    faces[1] := firstDropX;
    for i in 2:n loop
      assert(gaps[i - 1] > 0.0, "Descent tread gaps must be strictly positive.");
      faces[i] := faces[i - 1] + gaps[i - 1];
    end for;
  end descentFaces;

  function descentLevels
    "Tread heights for a general descending stair ending at z = 0"
    input Real drops[:];
    output Real levels[size(drops, 1) + 1];
  protected
    Integer n = size(drops, 1);
  algorithm
    assert(n >= 1, "Descent stair requires at least one step.");
    levels[1] := sum(drops);
    for i in 1:n loop
      assert(drops[i] > 0.0, "Descent step drops must be strictly positive.");
      levels[i + 1] := levels[i] - drops[i];
    end for;
    levels[n + 1] := 0.0;
  end descentLevels;

  function upDownFaces
    "Face x-positions for a general (possibly asymmetric) ascent + landing + descent stair"
    input Real firstRiserX;
    input Real upGaps[:];
    input Real landingRun;
    input Real downGaps[:];
    output Real faces[size(upGaps, 1) + size(downGaps, 1) + 2];
  protected
    Integer nUp = size(upGaps, 1) + 1;
    Integer nDown = size(downGaps, 1) + 1;
  algorithm
    assert(landingRun > 0.0, "Top landing run must be strictly positive.");
    faces[1] := firstRiserX;
    for i in 2:nUp loop
      assert(upGaps[i - 1] > 0.0, "Ascent tread gaps must be strictly positive.");
      faces[i] := faces[i - 1] + upGaps[i - 1];
    end for;
    faces[nUp + 1] := faces[nUp] + landingRun;
    for i in 2:nDown loop
      assert(downGaps[i - 1] > 0.0, "Descent tread gaps must be strictly positive.");
      faces[nUp + i] := faces[nUp + i - 1] + downGaps[i - 1];
    end for;
  end upDownFaces;

  function upDownLevels
    "Tread heights for a general (possibly asymmetric) ascent + landing + descent stair"
    input Real upRises[:];
    input Real downDrops[:];
    output Real levels[size(upRises, 1) + size(downDrops, 1) + 1];
  protected
    Integer nUp = size(upRises, 1);
    Integer nDown = size(downDrops, 1);
  algorithm
    assert(nUp >= 1 and nDown >= 1, "Up-down stair requires at least one ascent and one descent step.");
    levels[1] := 0.0;
    for i in 1:nUp loop
      assert(upRises[i] > 0.0, "Ascent rises must be strictly positive.");
      levels[i + 1] := levels[i] + upRises[i];
    end for;
    for i in 1:nDown loop
      assert(downDrops[i] > 0.0, "Descent drops must be strictly positive.");
      levels[nUp + 1 + i] := levels[nUp + i] - downDrops[i];
    end for;
  end upDownLevels;

  function uniformAscentFaces
    "Face x-positions for a uniform nSteps ascending stair (supports nSteps >= 1)"
    input Real firstRiserX;
    input Integer nSteps(min=1);
    input Real stepRun;
    output Real faces[nSteps];
  algorithm
    assert(nSteps >= 1, "nSteps must be at least 1.");
    assert(stepRun > 0.0, "stepRun must be strictly positive.");
    for i in 1:nSteps loop
      faces[i] := firstRiserX + (i - 1)*stepRun;
    end for;
  end uniformAscentFaces;

  function uniformAscentLevels
    "Tread heights for a uniform nSteps ascending stair starting at z = 0"
    input Integer nSteps(min=1);
    input Real stepRise;
    output Real levels[nSteps + 1];
  algorithm
    assert(nSteps >= 1, "nSteps must be at least 1.");
    assert(stepRise > 0.0, "stepRise must be strictly positive.");
    for i in 1:(nSteps + 1) loop
      levels[i] := (i - 1)*stepRise;
    end for;
  end uniformAscentLevels;

  function uniformDescentFaces
    "Face x-positions for a uniform nSteps descending stair (supports nSteps >= 1)"
    input Real firstDropX;
    input Integer nSteps(min=1);
    input Real stepRun;
    output Real faces[nSteps];
  algorithm
    assert(nSteps >= 1, "nSteps must be at least 1.");
    assert(stepRun > 0.0, "stepRun must be strictly positive.");
    for i in 1:nSteps loop
      faces[i] := firstDropX + (i - 1)*stepRun;
    end for;
  end uniformDescentFaces;

  function uniformDescentLevels
    "Tread heights for a uniform nSteps descending stair ending at z = 0"
    input Integer nSteps(min=1);
    input Real stepDrop;
    output Real levels[nSteps + 1];
  algorithm
    assert(nSteps >= 1, "nSteps must be at least 1.");
    assert(stepDrop > 0.0, "stepDrop must be strictly positive.");
    for i in 1:(nSteps + 1) loop
      levels[i] := (nSteps + 1 - i)*stepDrop;
    end for;
  end uniformDescentLevels;

  function uniformUpDownFaces
    "Face x-positions for a uniform nSteps ascent + landing + nSteps descent stair"
    input Real firstRiserX;
    input Integer nSteps(min=1);
    input Real stepRun;
    input Real landingRun;
    output Real faces[2*nSteps];
  protected
    Real downEntryX;
  algorithm
    assert(nSteps >= 1, "nSteps must be at least 1.");
    assert(stepRun > 0.0 and landingRun > 0.0, "stepRun and landingRun must be strictly positive.");
    for i in 1:nSteps loop
      faces[i] := firstRiserX + (i - 1)*stepRun;
    end for;
    downEntryX := faces[nSteps] + landingRun;
    for i in 1:nSteps loop
      faces[nSteps + i] := downEntryX + (i - 1)*stepRun;
    end for;
  end uniformUpDownFaces;

  function uniformUpDownLevels
    "Tread heights for a uniform nSteps ascent + landing + nSteps descent stair"
    input Integer nSteps(min=1);
    input Real stepRise;
    output Real levels[2*nSteps + 1];
  algorithm
    assert(nSteps >= 1, "nSteps must be at least 1.");
    assert(stepRise > 0.0, "stepRise must be strictly positive.");
    for i in 1:(nSteps + 1) loop
      levels[i] := (i - 1)*stepRise;
    end for;
    for i in 1:nSteps loop
      levels[nSteps + 1 + i] := (nSteps - i)*stepRise;
    end for;
  end uniformUpDownLevels;

  // =========================================================================
  // Core decoupled 2D multi-body building blocks
  // =========================================================================

  model Chassis2D
    "Free planar rigid chassis (+X forward, +Z upward, +pitch nose-up around -Y) with optional damping"
    MB.Interfaces.Frame_a frame_world "Connect to world.frame_b";
    MB.Interfaces.Frame_b frame_b "Chassis body-fixed reference frame for mounting wheels and mechanisms";

    parameter Real mass(unit="kg", min=1e-4) = 40.0 "Chassis mass excluding wheel/actuator sub-bodies";
    parameter Real pitchInertia(unit="kg.m2", min=1e-6) = 2.0 "Chassis pitch inertia about CM";
    parameter Real cmX(unit="m") = 0.0 "Chassis CM x-offset in frame_b";
    parameter Real cmZ(unit="m") = 0.0 "Chassis CM z-offset in frame_b";
    parameter Real bodyDamping(unit="N.s/m", min=0.0) = 0.0 "Horizontal viscous damping";
    parameter Real pitchDamping(unit="N.m.s/rad", min=0.0) = 0.0 "Pitch viscous damping";
    parameter Real initialX(unit="m") = 0.0 "Initial x of frame_b origin";
    parameter Real initialZ(unit="m") = 0.3 "Initial z of frame_b origin";
    parameter Real initialPitch(unit="rad") = 0.0 "Initial pitch angle (+ lifts forward end)";
    parameter Real initialVx(unit="m/s") = 0.0 "Initial horizontal velocity of frame_b origin";
    parameter Real initialVz(unit="m/s") = 0.0 "Initial vertical velocity of frame_b origin";
    parameter Real initialPitchRate(unit="rad/s") = 0.0 "Initial pitch rate";

    output Real x(unit="m");
    output Real z(unit="m");
    output Real pitch(unit="rad");
    output Real vx(unit="m/s");
    output Real vz(unit="m/s");
    output Real pitchRate(unit="rad/s");
    output Real mechanicalEnergy(unit="J");
    output Real dissipatedPower(unit="W");

    MB.Joints.Planar planar(
      n={0.0, -1.0, 0.0},
      n_x={1.0, 0.0, 0.0},
      animation=false,
      stateSelect=StateSelect.always,
      s_x(start=initialX, fixed=true),
      s_y(start=initialZ, fixed=true),
      phi(start=initialPitch, fixed=true),
      v_x(start=initialVx, fixed=true),
      v_y(start=initialVz, fixed=true),
      w(start=initialPitchRate, fixed=true));
    MB.Parts.Body body(
      m=mass,
      r_CM={cmX, 0.0, cmZ},
      I_11=pitchInertia,
      I_22=pitchInertia,
      I_33=pitchInertia,
      animation=false);
    MB.Forces.WorldForce linearDrag(
      resolveInFrame=MB.Types.ResolveInFrameB.world,
      animation=false);
    MB.Forces.WorldTorque pitchDrag(
      resolveInFrame=MB.Types.ResolveInFrameB.world,
      animation=false);
  protected
    outer MB.World world;
    final parameter Real rCM[3] = {cmX, 0.0, cmZ};
    Real r_CM_0[3];
    Real v_CM_a[3];
  initial equation
    assert(mass > 0.0 and pitchInertia > 0.0, "Chassis2D mass and pitchInertia must be strictly positive.");
    assert(bodyDamping >= 0.0 and pitchDamping >= 0.0, "Chassis2D damping values must be nonnegative.");
  equation
    connect(frame_world, planar.frame_a);
    connect(planar.frame_b, body.frame_a);
    connect(planar.frame_b, frame_b);
    connect(linearDrag.frame_b, body.frame_a);
    connect(pitchDrag.frame_b, body.frame_a);

    x = planar.s_x;
    z = planar.s_y;
    pitch = planar.phi;
    vx = planar.v_x;
    vz = planar.v_y;
    pitchRate = planar.w;

    // +pitch rotates around -Y, so a +Y world torque opposes +pitchRate.
    linearDrag.force = {-bodyDamping*vx, 0.0, 0.0};
    pitchDrag.torque = {0.0, pitchDamping*pitchRate, 0.0};

    r_CM_0 = body.frame_a.r_0 + Frames.resolve1(body.frame_a.R, rCM);
    v_CM_a = Frames.resolve2(body.frame_a.R, body.v_0) + cross(body.w_a, rCM);
    mechanicalEnergy = 0.5*mass*(v_CM_a*v_CM_a)
                     + 0.5*(body.w_a*(body.I*body.w_a))
                     + mass*world.g*r_CM_0[3];
    dissipatedPower = bodyDamping*vx^2 + pitchDamping*pitchRate^2;
  end Chassis2D;

  model Mount2D
    "Rigid 2D mounting offset (frame_a -> frame_b) in the X-Z plane"
    MB.Interfaces.Frame_a frame_a;
    MB.Interfaces.Frame_b frame_b;
    parameter Real dx(unit="m") = 0.0 "Offset along local +X";
    parameter Real dz(unit="m") = 0.0 "Offset along local +Z";

    MB.Parts.FixedTranslation link(
      r={dx, 0.0, dz},
      animation=false,
      lengthDirection={1.0, 0.0, 0.0});
  equation
    connect(frame_a, link.frame_a);
    connect(link.frame_b, frame_b);
  end Mount2D;

  model WheelContactUnit
    "Decoupled driven circular wheel/axle group (frame_a -> V13Planar.WheelTerrain)"
    MB.Interfaces.Frame_a frame_a "Wheel hub mounting frame";
    Modelica.Blocks.Interfaces.RealInput driveTorque(unit="N.m") "Clockwise driving torque (+Y axis, rolls forward along +X)";

    parameter Integer nFaces(min=0) = 0;
    parameter Real faces[nFaces] = fill(0.0, nFaces);
    parameter Real levels[nFaces + 1] = fill(0.0, nFaces + 1);
    parameter Real radius(unit="m", min=1e-4) = 0.12;
    parameter Real wheelMass(unit="kg", min=1e-4) = 1.0 "Effective wheel/axle mass";
    parameter Real wheelInertia(unit="kg.m2", min=1e-6) = 0.01 "Effective wheel/axle spin inertia";
    parameter Real contactK = 6.0e4;
    parameter Real contactC = 1200.0;
    parameter Real frictionMu = 0.90;
    parameter Real slipScale = 0.02;
    parameter Real bearingDamping(unit="N.m.s/rad", min=0.0) = 0.0;
    parameter Real initialRelOmega(unit="rad/s") = 0.0;

    output Real x(unit="m");
    output Real z(unit="m");
    output Real vx(unit="m/s");
    output Real vz(unit="m/s");
    output Real omegaCW(unit="rad/s");
    output Real relOmega(unit="rad/s");
    output Real forceX(unit="N");
    output Real forceZ(unit="N");
    output Real torqueCW(unit="N.m");
    output Real compression(unit="m");
    output Real compressionRatio;
    output Real centerIntrusion(unit="m");
    output Integer supportStep;
    output Real topSupport(unit="N");
    output Real contactX(unit="m");
    output Real contactZ(unit="m");
    output Real contactUp(unit="N");
    output Real contactTangent(unit="N");
    output Real contactNormal(unit="N");
    output Real elasticEnergy(unit="J");
    output Real bodyEnergy(unit="J");
    output Real mechanicalEnergy(unit="J");
    output Real drivePower(unit="W");
    output Real dissipatedPower(unit="W");

    MB.Joints.Revolute spin(
      n={0.0, 1.0, 0.0},
      useAxisFlange=true,
      animation=false,
      stateSelect=StateSelect.always,
      phi(start=0.0, fixed=true),
      w(start=initialRelOmega, fixed=true));
    MB.Parts.Body wheelBody(
      m=wheelMass,
      r_CM={0.0, 0.0, 0.0},
      I_11=wheelInertia,
      I_22=wheelInertia,
      I_33=wheelInertia,
      animation=false);
    MB.Forces.WorldForce contactForce(
      resolveInFrame=MB.Types.ResolveInFrameB.world,
      animation=false);
    MB.Forces.WorldTorque contactTorque(
      resolveInFrame=MB.Types.ResolveInFrameB.world,
      animation=false);
    Modelica.Mechanics.Rotational.Sources.Torque motorTorque(useSupport=false);
    V13Planar.WheelTerrain wheelTerrain(
      nFaces=nFaces,
      faces=faces,
      levels=levels,
      radius=radius,
      stiffness=contactK,
      damping=contactC,
      mu=frictionMu,
      slipScale=slipScale);
  protected
    outer MB.World world;
    Real wWorld[3];
  initial equation
    assert(radius > 0.0 and wheelMass > 0.0 and wheelInertia > 0.0,
      "WheelContactUnit radius, wheelMass, and wheelInertia must be strictly positive.");
    assert(contactK > 0.0 and contactC >= 0.0 and frictionMu >= 0.0 and slipScale > 0.0 and bearingDamping >= 0.0,
      "WheelContactUnit contact or damping parameter is invalid.");
    for i in 2:nFaces loop
      assert(faces[i] > faces[i - 1], "WheelContactUnit faces must be strictly increasing.");
    end for;
  equation
    connect(frame_a, spin.frame_a);
    connect(spin.frame_b, wheelBody.frame_a);
    connect(contactForce.frame_b, wheelBody.frame_a);
    connect(contactTorque.frame_b, wheelBody.frame_a);
    connect(motorTorque.flange, spin.axis);

    wWorld = Frames.resolve1(wheelBody.frame_a.R, wheelBody.w_a);
    x = wheelBody.r_0[1];
    z = wheelBody.r_0[3];
    vx = wheelBody.v_0[1];
    vz = wheelBody.v_0[3];
    omegaCW = wWorld[2];
    relOmega = spin.w;

    wheelTerrain.x = x;
    wheelTerrain.z = z;
    wheelTerrain.vx = vx;
    wheelTerrain.vz = vz;
    wheelTerrain.omega = omegaCW;

    contactForce.force = {wheelTerrain.forceX, 0.0, wheelTerrain.forceZ};
    contactTorque.torque = {0.0, wheelTerrain.torqueCW, 0.0};
    motorTorque.tau = driveTorque - bearingDamping*spin.w;

    forceX = wheelTerrain.forceX;
    forceZ = wheelTerrain.forceZ;
    torqueCW = wheelTerrain.torqueCW;
    compression = wheelTerrain.compression;
    compressionRatio = wheelTerrain.compression/radius;
    centerIntrusion = wheelTerrain.centerIntrusion;
    supportStep = wheelTerrain.supportStep;
    topSupport = wheelTerrain.topSupport;
    contactX = wheelTerrain.contactX;
    contactZ = wheelTerrain.contactZ;
    contactUp = wheelTerrain.contactUp;
    contactTangent = wheelTerrain.contactTangent;
    contactNormal = wheelTerrain.contactNormal;
    elasticEnergy = wheelTerrain.elasticEnergy;
    bodyEnergy = 0.5*wheelMass*(wheelBody.v_0*wheelBody.v_0)
               + 0.5*(wheelBody.w_a*(wheelBody.I*wheelBody.w_a))
               + wheelMass*world.g*wheelBody.r_0[3];
    mechanicalEnergy = bodyEnergy + elasticEnergy;
    drivePower = driveTorque*spin.w;
    dissipatedPower = wheelTerrain.dissipatedPower + bearingDamping*spin.w^2;
  end WheelContactUnit;

  model PrismaticActuator
    "Decoupled linear telescopic actuator (frame_a -> frame_b) with dual-mode input, force/speed limits, unilateral hard stops, and moving body"
    MB.Interfaces.Frame_a frame_a;
    MB.Interfaces.Frame_b frame_b;

    parameter Boolean useDirectForce = false
      "= false: position-servo via sTarget (speed+force limited); = true: direct force via fCmd (force limited)"
      annotation(Evaluate=true);
    Modelica.Blocks.Interfaces.RealInput sTarget(unit="m") if not useDirectForce
      "Target extension (active when useDirectForce = false)";
    Modelica.Blocks.Interfaces.RealInput fCmd(unit="N") if useDirectForce
      "Direct actuation force command (active when useDirectForce = true)";

    parameter Real axisX = 0.0 "Translation axis X-component in frame_a";
    parameter Real axisZ = -1.0 "Translation axis Z-component in frame_a";
    parameter Real sMin(unit="m") = 0.0 "Lower mechanical hard stop";
    parameter Real sMax(unit="m") = 0.12 "Upper mechanical hard stop";
    parameter Real sInit(unit="m") = 0.0 "Initial extension";
    parameter Real vInit(unit="m/s") = 0.0 "Initial extension velocity";
    parameter Real sliderMass(unit="kg", min=1e-4) = 1.5 "Moving slider body mass";
    parameter Real sliderInertia(unit="kg.m2", min=1e-6) = 0.005 "Moving slider body inertia";
    parameter Real sliderCmX(unit="m") = 0.0 "Slider CM x-offset in frame_b";
    parameter Real sliderCmZ(unit="m") = 0.0 "Slider CM z-offset in frame_b";
    parameter Real maxForce(unit="N", min=0.0) = 300.0 "Actuator thrust limit";
    parameter Real maxSpeed(unit="m/s", min=1e-6) = 0.15 "Actuator speed limit (position-servo mode)";
    parameter Real kp(unit="1/s", min=0.0) = 12.0 "Position loop gain";
    parameter Real kv(unit="N.s/m", min=0.0) = 3000.0 "Velocity loop gain";
    parameter Real jointDamping(unit="N.s/m", min=0.0) = 15.0 "Viscous damping";
    parameter Real stopStiffness(unit="N/m", min=0.0) = 6.0e5 "Hard-stop contact stiffness";
    parameter Real stopDamping(unit="N.s/m", min=0.0) = 1500.0 "Hard-stop contact damping";

    output Real s(unit="m");
    output Real v(unit="m/s");
    output Real fDrive(unit="N");
    output Real fStop(unit="N");
    output Real stopPenetration(unit="m");
    output Real stopElasticEnergy(unit="J");
    output Real bodyEnergy(unit="J");
    output Real mechanicalEnergy(unit="J");
    output Real drivePower(unit="W");
    output Real dissipatedPower(unit="W");

    MB.Joints.Prismatic joint(
      n={axisX, 0.0, axisZ},
      useAxisFlange=true,
      animation=false,
      stateSelect=StateSelect.always,
      s(start=sInit, fixed=true),
      v(start=vInit, fixed=true));
    MB.Parts.Body sliderBody(
      m=sliderMass,
      r_CM={sliderCmX, 0.0, sliderCmZ},
      I_11=sliderInertia,
      I_22=sliderInertia,
      I_33=sliderInertia,
      animation=false);
    Modelica.Mechanics.Translational.Sources.Force actuatorForce(useSupport=false);
  protected
    outer MB.World world;
    final parameter Real sliderCM[3] = {sliderCmX, 0.0, sliderCmZ};
    Modelica.Blocks.Routing.RealPassThrough sTargetMux;
    Modelica.Blocks.Routing.RealPassThrough fCmdMux;
    Modelica.Blocks.Sources.Constant zeroS(k=0.0) if useDirectForce;
    Modelica.Blocks.Sources.Constant zeroF(k=0.0) if not useDirectForce;
    Real vRef(unit="m/s");
    Real penLo(unit="m");
    Real vPenLo(unit="m/s");
    Real fStopLo(unit="N");
    Real penHi(unit="m");
    Real vPenHi(unit="m/s");
    Real fStopHi(unit="N");
    Real stopDissipatedPower(unit="W");
    Real r_CM_0[3];
    Real v_CM_a[3];
  initial equation
    assert(axisX^2 + axisZ^2 > 1e-12, "PrismaticActuator axis (axisX, axisZ) must be nonzero.");
    assert(sMax >= sMin, "PrismaticActuator requires sMax >= sMin.");
    assert(sliderMass > 0.0 and sliderInertia > 0.0, "PrismaticActuator sliderMass and sliderInertia must be positive.");
    assert(maxForce >= 0.0 and maxSpeed > 0.0 and jointDamping >= 0.0 and stopStiffness >= 0.0 and stopDamping >= 0.0,
      "PrismaticActuator limits or damping parameters are invalid.");
  equation
    connect(frame_a, joint.frame_a);
    connect(joint.frame_b, sliderBody.frame_a);
    connect(joint.frame_b, frame_b);
    connect(actuatorForce.flange, joint.axis);
    connect(sTarget, sTargetMux.u);
    connect(zeroS.y, sTargetMux.u);
    connect(fCmd, fCmdMux.u);
    connect(zeroF.y, fCmdMux.u);

    s = joint.s;
    v = joint.v;

    vRef = if not useDirectForce
           then noEvent(max(-maxSpeed, min(maxSpeed, kp*(sTargetMux.y - s))))
           else 0.0;
    fDrive = if not useDirectForce
             then noEvent(max(-maxForce, min(maxForce, kv*(vRef - v))))
             else noEvent(max(-maxForce, min(maxForce, fCmdMux.y)));

    penLo = noEvent(if s < sMin then sMin - s else 0.0);
    vPenLo = -v;
    fStopLo = noEvent(if penLo > 0.0 then max(0.0, stopStiffness*penLo + stopDamping*vPenLo) else 0.0);

    penHi = noEvent(if s > sMax then s - sMax else 0.0);
    vPenHi = v;
    fStopHi = noEvent(if penHi > 0.0 then max(0.0, stopStiffness*penHi + stopDamping*vPenHi) else 0.0);

    fStop = fStopLo - fStopHi;
    actuatorForce.f = fDrive - jointDamping*v + fStop;

    stopPenetration = max(penLo, penHi);
    stopElasticEnergy = 0.5*stopStiffness*(penLo^2 + penHi^2);
    stopDissipatedPower = (fStopLo - stopStiffness*penLo)*vPenLo
                        + (fStopHi - stopStiffness*penHi)*vPenHi;

    r_CM_0 = sliderBody.frame_a.r_0 + Frames.resolve1(sliderBody.frame_a.R, sliderCM);
    v_CM_a = Frames.resolve2(sliderBody.frame_a.R, sliderBody.v_0) + cross(sliderBody.w_a, sliderCM);
    bodyEnergy = 0.5*sliderMass*(v_CM_a*v_CM_a)
               + 0.5*(sliderBody.w_a*(sliderBody.I*sliderBody.w_a))
               + sliderMass*world.g*r_CM_0[3];
    mechanicalEnergy = bodyEnergy + stopElasticEnergy;
    drivePower = fDrive*v;
    dissipatedPower = jointDamping*v^2 + stopDissipatedPower;
  end PrismaticActuator;

  model RevoluteActuator
    "Decoupled revolute swing-arm actuator (frame_a -> frame_b) with dual-mode input, torque/omega limits, angle hard stops, and arm body"
    MB.Interfaces.Frame_a frame_a;
    MB.Interfaces.Frame_b frame_b;

    parameter Boolean useDirectTorque = false
      "= false: angle-servo via phiTarget (omega+torque limited); = true: direct torque via tauCmd (torque limited)"
      annotation(Evaluate=true);
    Modelica.Blocks.Interfaces.RealInput phiTarget(unit="rad") if not useDirectTorque
      "Target swing angle (active when useDirectTorque = false)";
    Modelica.Blocks.Interfaces.RealInput tauCmd(unit="N.m") if useDirectTorque
      "Direct actuation torque command (active when useDirectTorque = true)";

    parameter Real armDx(unit="m") = 0.25 "Pivot-to-tip X-offset in arm frame";
    parameter Real armDz(unit="m") = 0.0 "Pivot-to-tip Z-offset in arm frame";
    parameter Real armMass(unit="kg", min=1e-4) = 2.0 "Swing arm link mass";
    parameter Real armCmDx(unit="m") = 0.5*armDx "Arm CM X-offset in arm frame";
    parameter Real armCmDz(unit="m") = 0.5*armDz "Arm CM Z-offset in arm frame";
    parameter Real armInertia(unit="kg.m2", min=1e-6) = 0.015 "Arm link inertia about CM";
    parameter Real phiMin(unit="rad") = -30.0*Modelica.Constants.pi/180.0 "Lower angle hard stop";
    parameter Real phiMax(unit="rad") = 45.0*Modelica.Constants.pi/180.0 "Upper angle hard stop";
    parameter Real phiInit(unit="rad") = 0.0 "Initial swing angle";
    parameter Real wInit(unit="rad/s") = 0.0 "Initial angular speed";
    parameter Real maxTorque(unit="N.m", min=0.0) = 40.0 "Actuator torque limit";
    parameter Real maxOmega(unit="rad/s", min=1e-6) = 1.5 "Actuator angular speed limit (angle-servo mode)";
    parameter Real kp(unit="1/s", min=0.0) = 12.0 "Angle loop gain";
    parameter Real kw(unit="N.m.s/rad", min=0.0) = 200.0 "Angular velocity loop gain";
    parameter Real jointDamping(unit="N.m.s/rad", min=0.0) = 0.8 "Viscous damping";
    parameter Real stopStiffness(unit="N.m/rad", min=0.0) = 2.0e4 "Angular hard-stop stiffness";
    parameter Real stopDamping(unit="N.m.s/rad", min=0.0) = 60.0 "Angular hard-stop damping";

    output Real phi(unit="rad");
    output Real phiDeg(unit="deg");
    output Real w(unit="rad/s");
    output Real tauDrive(unit="N.m");
    output Real tauStop(unit="N.m");
    output Real stopPenetrationRad(unit="rad");
    output Real stopTipPenetration(unit="m");
    output Real stopElasticEnergy(unit="J");
    output Real bodyEnergy(unit="J");
    output Real mechanicalEnergy(unit="J");
    output Real drivePower(unit="W");
    output Real dissipatedPower(unit="W");

    MB.Joints.Revolute joint(
      n={0.0, -1.0, 0.0},
      useAxisFlange=true,
      animation=false,
      stateSelect=StateSelect.always,
      phi(start=phiInit, fixed=true),
      w(start=wInit, fixed=true));
    MB.Parts.Body armBody(
      m=armMass,
      r_CM={armCmDx, 0.0, armCmDz},
      I_11=armInertia,
      I_22=armInertia,
      I_33=armInertia,
      animation=false);
    MB.Parts.FixedTranslation armLink(
      r={armDx, 0.0, armDz},
      animation=false,
      lengthDirection={1.0, 0.0, 0.0});
    Modelica.Mechanics.Rotational.Sources.Torque actuatorTorque(useSupport=false);
  protected
    outer MB.World world;
    final parameter Real armCM[3] = {armCmDx, 0.0, armCmDz};
    final parameter Real armLength = sqrt(armDx^2 + armDz^2);
    Modelica.Blocks.Routing.RealPassThrough phiTargetMux;
    Modelica.Blocks.Routing.RealPassThrough tauCmdMux;
    Modelica.Blocks.Sources.Constant zeroPhi(k=0.0) if useDirectTorque;
    Modelica.Blocks.Sources.Constant zeroTau(k=0.0) if not useDirectTorque;
    Real wRef(unit="rad/s");
    Real penLo(unit="rad");
    Real vPenLo(unit="rad/s");
    Real tauStopLo(unit="N.m");
    Real penHi(unit="rad");
    Real vPenHi(unit="rad/s");
    Real tauStopHi(unit="N.m");
    Real stopDissipatedPower(unit="W");
    Real r_CM_0[3];
    Real v_CM_a[3];
  initial equation
    assert(phiMax >= phiMin, "RevoluteActuator requires phiMax >= phiMin.");
    assert(armMass > 0.0 and armInertia > 0.0, "RevoluteActuator armMass and armInertia must be positive.");
    assert(maxTorque >= 0.0 and maxOmega > 0.0 and jointDamping >= 0.0 and stopStiffness >= 0.0 and stopDamping >= 0.0,
      "RevoluteActuator limits or damping parameters are invalid.");
  equation
    connect(frame_a, joint.frame_a);
    connect(joint.frame_b, armBody.frame_a);
    connect(joint.frame_b, armLink.frame_a);
    connect(armLink.frame_b, frame_b);
    connect(actuatorTorque.flange, joint.axis);
    connect(phiTarget, phiTargetMux.u);
    connect(zeroPhi.y, phiTargetMux.u);
    connect(tauCmd, tauCmdMux.u);
    connect(zeroTau.y, tauCmdMux.u);

    phi = joint.phi;
    phiDeg = joint.phi*180.0/Modelica.Constants.pi;
    w = joint.w;

    wRef = if not useDirectTorque
           then noEvent(max(-maxOmega, min(maxOmega, kp*(phiTargetMux.y - phi))))
           else 0.0;
    tauDrive = if not useDirectTorque
               then noEvent(max(-maxTorque, min(maxTorque, kw*(wRef - w))))
               else noEvent(max(-maxTorque, min(maxTorque, tauCmdMux.y)));

    penLo = noEvent(if phi < phiMin then phiMin - phi else 0.0);
    vPenLo = -w;
    tauStopLo = noEvent(if penLo > 0.0 then max(0.0, stopStiffness*penLo + stopDamping*vPenLo) else 0.0);

    penHi = noEvent(if phi > phiMax then phi - phiMax else 0.0);
    vPenHi = w;
    tauStopHi = noEvent(if penHi > 0.0 then max(0.0, stopStiffness*penHi + stopDamping*vPenHi) else 0.0);

    tauStop = tauStopLo - tauStopHi;
    actuatorTorque.tau = tauDrive - jointDamping*w + tauStop;

    stopPenetrationRad = max(penLo, penHi);
    stopTipPenetration = stopPenetrationRad*armLength;
    stopElasticEnergy = 0.5*stopStiffness*(penLo^2 + penHi^2);
    stopDissipatedPower = (tauStopLo - stopStiffness*penLo)*vPenLo
                        + (tauStopHi - stopStiffness*penHi)*vPenHi;

    r_CM_0 = armBody.frame_a.r_0 + Frames.resolve1(armBody.frame_a.R, armCM);
    v_CM_a = Frames.resolve2(armBody.frame_a.R, armBody.v_0) + cross(armBody.w_a, armCM);
    bodyEnergy = 0.5*armMass*(v_CM_a*v_CM_a)
               + 0.5*(armBody.w_a*(armBody.I*armBody.w_a))
               + armMass*world.g*r_CM_0[3];
    mechanicalEnergy = bodyEnergy + stopElasticEnergy;
    drivePower = tauDrive*w;
    dissipatedPower = jointDamping*w^2 + stopDissipatedPower;
  end RevoluteActuator;

  model EnergyLedger
    "Unified vehicle energy conservation ledger matching V13Planar.Vehicle residual definition"
    Modelica.Blocks.Interfaces.RealInput mechanicalEnergy(unit="J") "Total instantaneous mechanical + elastic energy";
    Modelica.Blocks.Interfaces.RealInput drivePower(unit="W") "Sum of active actuator/wheel drive powers";
    Modelica.Blocks.Interfaces.RealInput dissipatedPower(unit="W") "Sum of contact, damping, and hard-stop dissipated powers";

    output Real driveWork(unit="J", start=0.0, fixed=true);
    output Real dissipatedEnergy(unit="J", start=0.0, fixed=true);
    output Real energyResidual(unit="J");
    output Real energyResidualRatio;
    parameter Real initialMechanicalEnergy(unit="J", fixed=false);
  initial equation
    initialMechanicalEnergy = mechanicalEnergy;
  equation
    der(driveWork) = drivePower;
    der(dissipatedEnergy) = dissipatedPower;
    energyResidual = mechanicalEnergy - initialMechanicalEnergy - driveWork + dissipatedEnergy;
    energyResidualRatio = abs(energyResidual)/max(1.0, abs(mechanicalEnergy - initialMechanicalEnergy)
                          + abs(driveWork) + dissipatedEnergy);
  end EnergyLedger;

end V13MultiBody;
