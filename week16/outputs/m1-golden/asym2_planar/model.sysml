package Asym2PlanarVehicle {
    doc /* 爬楼小车系统架构与验证模型：固定高置鼻轮平面构型 */
    private import ScalarValues::*;

    package Library {
        port def MountPort;

        metadata def Locked {
            attribute source : String;
        }
        metadata def Equivalent {
            attribute members : String;
            attribute count : Integer;
            attribute note : String;
        }
        metadata def BackendHint {
            attribute backend : String;
        }
        metadata def JudgeBinding {
            attribute metricKey : String;
            attribute unitScale : Real;
            attribute autoVerifiable : Boolean;
        }

        part def Chassis {
            attribute bodyMass : Real;
            attribute pitchInertia : Real;
            attribute initialBodyX : Real = 0.0;
            attribute initialBodyZ : Real;
            attribute initialPitch : Real = 0.0;
            attribute initialVx : Real = 0.0;
            attribute initialVz : Real = 0.0;
            attribute initialPitchRate : Real = 0.0;
            attribute bodyDamping : Real = 0.0;
            attribute pitchDamping : Real = 0.0;
            attribute speedTarget : Real;
            attribute speedScale : Real;
            port noseMount : MountPort;
            port frontMount : MountPort;
            port rearMount : MountPort;
        }
        part def Payload {
            port base : MountPort;
        }
        part def Wheel {
            attribute dx : Real = 0.0;
            attribute dz : Real = 0.0;
            attribute radius : Real;
            attribute wheelMass : Real = 1.0;
            attribute wheelInertia : Real = 0.5 * wheelMass * radius ** 2;
            attribute driven : Boolean = true;
            attribute torqueLimit : Real = 0.0;
            attribute bearingDamping : Real = 0.0;
            attribute initialRelOmega : Real = 0.0;
            attribute contactK : Real = 60000.0;
            attribute contactC : Real = 1200.0;
            attribute frictionMu : Real = 0.9;
            attribute slipScale : Real = 0.02;
            attribute role : String = "main";
            port hub : MountPort;
        }
        part def SwingArm {
            attribute dx : Real = 0.0;
            attribute dz : Real = 0.0;
            attribute armDx : Real;
            attribute armDz : Real = 0.0;
            attribute phiMinDeg : Real;
            attribute phiMaxDeg : Real;
            attribute phiInitDeg : Real = 0.0;
            attribute wInit : Real = 0.0;
            attribute armMass : Real = 2.0;
            attribute armInertia : Real = 0.015;
            attribute armCmDx : Real = 0.5 * armDx;
            attribute armCmDz : Real = 0.5 * armDz;
            attribute maxTorque : Real;
            attribute maxOmega : Real;
            attribute kp : Real = 12.0;
            attribute kw : Real = 200.0;
            attribute jointDamping : Real = 0.8;
            attribute stopStiffness : Real = 20000.0;
            attribute stopDamping : Real = 60.0;
            port base : MountPort;
            port tip : MountPort;
        }
        part def Slider {
            attribute dx : Real = 0.0;
            attribute dz : Real = 0.0;
            attribute axisX : Real = 0.0;
            attribute axisZ : Real = -1.0;
            attribute sMin : Real;
            attribute sMax : Real;
            attribute sInit : Real = 0.0;
            attribute vInit : Real = 0.0;
            attribute sliderMass : Real = 1.5;
            attribute sliderInertia : Real = 0.005;
            attribute sliderCmX : Real = 0.0;
            attribute sliderCmZ : Real = 0.0;
            attribute maxForce : Real;
            attribute maxSpeed : Real;
            attribute kp : Real = 12.0;
            attribute kv : Real = 3000.0;
            attribute jointDamping : Real = 15.0;
            attribute stopStiffness : Real = 600000.0;
            attribute stopDamping : Real = 1500.0;
            port base : MountPort;
            port tip : MountPort;
        }

        connection def RevoluteJoint {
            end port parent : MountPort;
            end port child : MountPort;
        }
        connection def PrismaticJoint {
            end port parent : MountPort;
            end port child : MountPort;
        }
        connection def FixedJoint {
            end port parent : MountPort;
            end port child : MountPort;
        }
    }

    package Environment {
        private import Library::*;
        attribute gravity : Real = 9.81;
        attribute terrainType : String = "双向对称";
        attribute firstRiserX : Real = 2.0;
        attribute landingRun : Real = 2.0;
        attribute stepCount : Integer = 20;
        attribute stepRise : Real = 0.08;
        attribute stepRun : Real = 0.28;
        attribute lastRise19 : Real = 0.0775;
        attribute lastRise20 : Real = 0.065;
        attribute gap19 : Real = 0.22;
        attribute gap20 : Real = 0.08;
        attribute downEntryX : Real = 9.34;
    }

    package Solver {
        private import Library::*;
        attribute solverName : String = "DASSL";
        attribute stopTime : Real = 300.0;
        attribute outputInterval : Real = 0.01;
        attribute maxStep : Real = 0.002;
        attribute tolerance : Real = 1e-05;
    }

    package Vehicle {
        private import Library::*;

        part def ClimbingVehicle {
            @BackendHint { backend = "V13Planar"; }
            part <P1> chassis : Chassis {
                doc /* 整车车架、载荷与轮组平动质量等效体 */
                :>> bodyMass = 85.0;
                :>> pitchInertia = 20.0;
                :>> initialBodyX = 0.0;
                :>> initialBodyZ = 0.1295;
                :>> initialPitch = 0.0;
                :>> bodyDamping = 50.0;
                :>> pitchDamping = 300.0;
                :>> speedTarget = 0.4;
                :>> speedScale = 0.1;
            }
            part <P2> noseWheel : Wheel {
                doc /* 鼻轮组 */
                @Equivalent { members = "P2"; count = 2; note = "左右等效 x2"; }
                :>> dx = 0.54;
                :>> dz = 0.0705;
                :>> radius = 0.07;
                :>> wheelMass = 0.0;
                :>> wheelInertia = 0.02205;
                :>> driven = true;
                :>> torqueLimit = 17.0;
                :>> contactK = 40000.0;
                :>> contactC = 3000.0;
                :>> frictionMu = 0.85 { @Locked { source = "user"; } }
                :>> slipScale = 0.005;
                :>> role = "auxiliary";
            }
            part <P3> frontMain : Wheel {
                doc /* 前主轮组 */
                @Equivalent { members = "P3"; count = 2; note = "左右等效 x2"; }
                :>> dx = 0.22;
                :>> dz = 0.0;
                :>> radius = 0.1195;
                :>> wheelMass = 0.0;
                :>> wheelInertia = 0.12852225;
                :>> driven = true;
                :>> torqueLimit = 40.0;
                :>> contactK = 40000.0;
                :>> contactC = 3000.0;
                :>> frictionMu = 0.85 { @Locked { source = "user"; } }
                :>> slipScale = 0.005;
                :>> role = "main";
            }
            part <P4> rearMain : Wheel {
                doc /* 后主轮组 */
                @Equivalent { members = "P4"; count = 2; note = "左右等效 x2"; }
                :>> dx = -0.23;
                :>> dz = 0.0;
                :>> radius = 0.1195;
                :>> wheelMass = 0.0;
                :>> wheelInertia = 0.12852225;
                :>> driven = true;
                :>> torqueLimit = 40.0;
                :>> contactK = 40000.0;
                :>> contactC = 3000.0;
                :>> frictionMu = 0.85 { @Locked { source = "user"; } }
                :>> slipScale = 0.005;
                :>> role = "main";
            }

            connection <J1> noseWheelAxle : RevoluteJoint connect chassis.noseMount to noseWheel.hub;
            connection <J2> frontMainAxle : RevoluteJoint connect chassis.frontMount to frontMain.hub;
            connection <J3> rearMainAxle : RevoluteJoint connect chassis.rearMount to rearMain.hub;
        }
    }

    package Requirements {
        private import Library::*;
        private import Vehicle::*;

        requirement def <R_INTRUSION> IntrusionLimit {
            doc /* 各轮轮心穿入地形实体距离不超过可信度上限 */
            @JudgeBinding { metricKey = "credibility.intrusion_by_wheel.*.value"; unitScale = 1.0; autoVerifiable = true; }
            subject vehicle : ClimbingVehicle;
            attribute maxCenterIntrusion : Real;
            require constraint { maxCenterIntrusion <= 1e-07 }
        }
        requirement def <R_COMPRESSION> CompressionLimit {
            doc /* 各轮接触压入量相对半径之比不超过可信度上限 */
            @JudgeBinding { metricKey = "credibility.penetration_by_wheel.*.value"; unitScale = 1.0; autoVerifiable = true; }
            subject vehicle : ClimbingVehicle;
            attribute maxCompressionRatio : Real;
            require constraint { maxCompressionRatio <= 0.2 }
        }
        requirement def <R_ENERGY> EnergyResidualLimit {
            doc /* 系统机械能、驱动功与耗散能量平衡残差比不超过可信度上限 */
            @JudgeBinding { metricKey = "credibility.integrated_energy_residual_ratio.value"; unitScale = 1.0; autoVerifiable = true; }
            subject vehicle : ClimbingVehicle;
            attribute energyResidualRatio : Real;
            require constraint { energyResidualRatio <= 0.01 }
        }
        requirement def <R_MISSION> MissionCompletion {
            doc /* 过程判定任务完成条件，覆盖阶段：上楼逐级通过、上楼完成、下行入口、整路离场与完成、数值可信度与物理解读；最终结论由轨迹判读产出 */
            @JudgeBinding { metricKey = "task.conclusion"; unitScale = 1.0; autoVerifiable = true; }
            subject vehicle : ClimbingVehicle;
            attribute upExitX : Real = 7.56;
            attribute downExitX : Real = 15.18;
            attribute exitBaselineX : Real = 14.68;
        }

        part vehicle : ClimbingVehicle;
        requirement intrusionReq : IntrusionLimit;
        requirement compressionReq : CompressionLimit;
        requirement energyReq : EnergyResidualLimit;
        requirement missionReq : MissionCompletion;
        satisfy intrusionReq by vehicle;
        satisfy compressionReq by vehicle;
        satisfy energyReq by vehicle;
        satisfy missionReq by vehicle;

        verification def SimulationJudge {
            subject vehicle : ClimbingVehicle;
            objective {
                verify intrusionReq;
                verify compressionReq;
                verify energyReq;
                verify missionReq;
            }
        }
    }
}
