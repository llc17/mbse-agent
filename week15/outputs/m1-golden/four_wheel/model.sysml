package FourWheelVehicle {
    doc /* 爬楼小车系统架构与验证模型：多体固定轮组构型 */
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
            port frontPairMount : MountPort;
            port rearPairMount : MountPort;
            port payloadMount : MountPort;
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
        attribute terrainType : String = "纯上";
        attribute firstRiserX : Real = 0.0;
        attribute stepCount : Integer = 5;
        attribute stepRise : Real = 0.09;
        attribute stepRun : Real = 0.32;
    }

    package Solver {
        private import Library::*;
        attribute solverName : String = "DASSL";
        attribute stopTime : Real = 60.0;
        attribute outputInterval : Real = 0.01;
        attribute maxStep : Real = 0.001;
        attribute tolerance : Real = 1e-06;
    }

    package Vehicle {
        private import Library::*;

        part def ClimbingVehicle {
            @BackendHint { backend = "V13MultiBody"; }
            part <P1> chassis : Chassis {
                doc /* 刚性车架、电池、控制器及传感器总成 */
                :>> bodyMass = 35.0;
                :>> pitchInertia = 5.91;
                :>> initialBodyX = -0.8;
                :>> initialBodyZ = 0.2;
                :>> initialPitch = 0.0;
                :>> bodyDamping = 0.0;
                :>> pitchDamping = 0.0;
                :>> speedTarget = 0.12;
                :>> speedScale = 0.05;
            }
            part <P2> payload : Payload {
                doc /* 任务载荷 */
                @Equivalent { members = "P2"; count = 1; note = "已并入车身质量"; }
            }
            part <P3> frontPair : Wheel {
                doc /* 前主轴左右轮组 */
                @Equivalent { members = "P3, P4"; count = 2; note = "左右等效 x2"; }
                :>> dx = 0.415;
                :>> dz = 0.0;
                :>> radius = 0.2;
                :>> wheelMass = 4.0;
                :>> driven = true;
                :>> torqueLimit = 60.0;
                :>> contactK = 200000.0;
                :>> contactC = 500.0;
                :>> frictionMu = 0.9;
                :>> slipScale = 0.01;
                :>> role = "main";
            }
            part <P5> rearPair : Wheel {
                doc /* 后主轴左右轮组 */
                @Equivalent { members = "P5, P6"; count = 2; note = "左右等效 x2"; }
                :>> dx = -0.415;
                :>> dz = 0.0;
                :>> radius = 0.2;
                :>> wheelMass = 4.0;
                :>> driven = true;
                :>> torqueLimit = 60.0;
                :>> contactK = 200000.0;
                :>> contactC = 500.0;
                :>> frictionMu = 0.9;
                :>> slipScale = 0.01;
                :>> role = "main";
            }

            connection <J1> frontPairAxle : RevoluteJoint connect chassis.frontPairMount to frontPair.hub {
                @Equivalent { members = "J1, J2"; count = 2; note = "合并等效关节"; }
            }
            connection <J3> rearPairAxle : RevoluteJoint connect chassis.rearPairMount to rearPair.hub {
                @Equivalent { members = "J3, J4"; count = 2; note = "合并等效关节"; }
            }
            connection <J5> payloadFix : FixedJoint connect chassis.payloadMount to payload.base;
        }
    }

    package Requirements {
        private import Library::*;
        private import Vehicle::*;

        requirement def <R_INTRUSION> IntrusionLimit {
            doc /* 各轮轮心穿入地形实体距离不超过可信度上限 */
            @JudgeBinding { metricKey = "credibility.terrain_geometry_by_wheel.*.center_intrusion_m.value"; unitScale = 1.0; autoVerifiable = true; }
            subject vehicle : ClimbingVehicle;
            attribute maxCenterIntrusion : Real;
            require constraint { maxCenterIntrusion <= 1e-07 }
        }
        requirement def <R_COMPRESSION> CompressionLimit {
            doc /* 各轮接触压入量相对半径之比不超过可信度上限 */
            @JudgeBinding { metricKey = "credibility.terrain_geometry_by_wheel.*.penetration_ratio.value"; unitScale = 1.0; autoVerifiable = true; }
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
        requirement def <R_TIP_OVER> TipOverLimit {
            doc /* 全程车身俯仰角保持在非翻覆安全区间内 */
            @JudgeBinding { metricKey = "tip_over.occurred"; unitScale = 1.0; autoVerifiable = true; }
            subject vehicle : ClimbingVehicle;
            attribute pitchDeg : Real;
            require constraint { pitchDeg > -90.0 and pitchDeg < 90.0 }
        }
        requirement def <R_MISSION> MissionCompletion {
            doc /* 过程判定任务完成条件，覆盖阶段：全部车轮登上顶部平台、顶部平台继续前行；最终结论由轨迹判读产出 */
            @JudgeBinding { metricKey = "task.conclusion"; unitScale = 1.0; autoVerifiable = true; }
            subject vehicle : ClimbingVehicle;
        }

        part vehicle : ClimbingVehicle;
        requirement intrusionReq : IntrusionLimit;
        requirement compressionReq : CompressionLimit;
        requirement energyReq : EnergyResidualLimit;
        requirement tipOverReq : TipOverLimit;
        requirement missionReq : MissionCompletion;
        satisfy intrusionReq by vehicle;
        satisfy compressionReq by vehicle;
        satisfy energyReq by vehicle;
        satisfy tipOverReq by vehicle;
        satisfy missionReq by vehicle;

        verification def SimulationJudge {
            subject vehicle : ClimbingVehicle;
            objective {
                verify intrusionReq;
                verify compressionReq;
                verify energyReq;
                verify tipOverReq;
                verify missionReq;
            }
        }
    }
}
