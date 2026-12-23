package FlatCruiseVehicle {
    doc /* 平地巡航小车系统架构与验证模型：多体活动机构构型（转动摆臂） */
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
            port frontAxleMount : MountPort;
            port rearAxleMount : MountPort;
            port armPivot : MountPort;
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
        attribute terrainType : String = "自定义折线";
        attribute faces : Real[*] = ();
        attribute levels : Real[*] = (0.0);
    }

    package Solver {
        private import Library::*;
        attribute solverName : String = "DASSL";
        attribute stopTime : Real = 20.0;
        attribute outputInterval : Real = 0.01;
        attribute maxStep : Real = 0.001;
        attribute tolerance : Real = 1e-06;
    }

    package Vehicle {
        private import Library::*;

        part def ClimbingVehicle {
            @BackendHint { backend = "V13MultiBody"; }
            part <P1> chassis : Chassis {
                doc /* 车架-电池-任务载荷组合体 */
                :>> bodyMass = 26.0 { @Locked { source = "user"; } }
                :>> pitchInertia = 1.33;
                :>> initialBodyX = 0.5 { @Locked { source = "user"; } }
                :>> initialBodyZ = 0.155 { @Locked { source = "user"; } }
                :>> initialPitch = 0.0 { @Locked { source = "user"; } }
                :>> bodyDamping = 0.0;
                :>> pitchDamping = 0.0;
                :>> speedTarget = 0.3;
                :>> speedScale = 0.05;
            }
            part <P2> frontWheel : Wheel {
                doc /* 前主轮组 */
                @Equivalent { members = "P2"; count = 2; note = "左右等效 x2"; }
                :>> dx = 0.26 { @Locked { source = "user"; } }
                :>> dz = -0.035 { @Locked { source = "user"; } }
                :>> radius = 0.12 { @Locked { source = "user"; } }
                :>> wheelMass = 2.0;
                :>> driven = true;
                :>> torqueLimit = 20.0 { @Locked { source = "user"; } }
                :>> contactK = 200000.0;
                :>> contactC = 500.0;
                :>> frictionMu = 0.85;
                :>> slipScale = 0.01;
                :>> role = "main";
            }
            part <P3> rearWheel : Wheel {
                doc /* 后主轮组 */
                @Equivalent { members = "P3"; count = 2; note = "左右等效 x2"; }
                :>> dx = -0.26 { @Locked { source = "user"; } }
                :>> dz = -0.035 { @Locked { source = "user"; } }
                :>> radius = 0.12 { @Locked { source = "user"; } }
                :>> wheelMass = 2.0;
                :>> driven = true;
                :>> torqueLimit = 20.0 { @Locked { source = "user"; } }
                :>> contactK = 200000.0;
                :>> contactC = 500.0;
                :>> frictionMu = 0.85;
                :>> slipScale = 0.01;
                :>> role = "main";
            }
            part <P5> noseWheel : Wheel {
                doc /* 鼻轮组 */
                @Equivalent { members = "P5"; count = 2; note = "左右等效 x2"; }
                :>> dx = 0.0;
                :>> dz = 0.0;
                :>> radius = 0.07 { @Locked { source = "user"; } }
                :>> wheelMass = 0.5;
                :>> wheelInertia = 0.0012;
                :>> driven = false;
                :>> torqueLimit = 0.0;
                :>> contactK = 200000.0;
                :>> contactC = 500.0;
                :>> frictionMu = 0.85;
                :>> slipScale = 0.01;
                :>> role = "auxiliary";
            }
            part <P4> armFront : SwingArm {
                doc /* 前置同步摆臂 */
                :>> dx = 0.32 { @Locked { source = "user"; } }
                :>> dz = -0.005 { @Locked { source = "user"; } }
                :>> armDx = 0.18 { @Locked { source = "user"; } }
                :>> phiMinDeg = -20.0 { @Locked { source = "user"; } }
                :>> phiMaxDeg = 30.0 { @Locked { source = "user"; } }
                :>> phiInitDeg = 0.0 { @Locked { source = "user"; } }
                :>> armMass = 1.5;
                :>> maxTorque = 30.0 { @Locked { source = "user"; } }
                :>> maxOmega = 1.2 { @Locked { source = "user"; } }
            }

            connection <J1> frontWheelAxle : RevoluteJoint connect chassis.frontAxleMount to frontWheel.hub;
            connection <J2> rearWheelAxle : RevoluteJoint connect chassis.rearAxleMount to rearWheel.hub;
            connection <J3> armFrontPivot : RevoluteJoint connect chassis.armPivot to armFront.base;
            connection <J4> noseWheelAxle : RevoluteJoint connect armFront.tip to noseWheel.hub;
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
        requirement def <R_STOP_PENETRATION> StopPenetrationLimit {
            doc /* 活动机构机械硬限位最大穿入深度不超过安全上限 */
            @JudgeBinding { metricKey = "credibility.max_stop_penetration_mm"; unitScale = 0.001; autoVerifiable = true; }
            subject vehicle : ClimbingVehicle;
            attribute maxStopPenetration : Real;
            require constraint { maxStopPenetration <= 0.002 }
        }
        requirement def <R_TIP_OVER> TipOverLimit {
            doc /* 全程车身俯仰角保持在非翻覆安全区间内 */
            @JudgeBinding { metricKey = "tip_over.occurred"; unitScale = 1.0; autoVerifiable = true; }
            subject vehicle : ClimbingVehicle;
            attribute pitchDeg : Real;
            require constraint { pitchDeg > -90.0 and pitchDeg < 90.0 }
        }
        requirement def <R_MISSION> MissionCompletion {
            doc /* 过程判定任务完成条件，覆盖阶段：起步、加速、下探、上抬、回正、巡航保持、全程稳定、从动鼻轮核验、零台阶地形、记录与数值可信度；最终结论由轨迹判读产出 */
            @JudgeBinding { metricKey = "task.conclusion"; unitScale = 1.0; autoVerifiable = true; }
            subject vehicle : ClimbingVehicle;
        }

        part vehicle : ClimbingVehicle;
        requirement intrusionReq : IntrusionLimit;
        requirement compressionReq : CompressionLimit;
        requirement energyReq : EnergyResidualLimit;
        requirement stopPenetrationReq : StopPenetrationLimit;
        requirement tipOverReq : TipOverLimit;
        requirement missionReq : MissionCompletion;
        satisfy intrusionReq by vehicle;
        satisfy compressionReq by vehicle;
        satisfy energyReq by vehicle;
        satisfy stopPenetrationReq by vehicle;
        satisfy tipOverReq by vehicle;
        satisfy missionReq by vehicle;

        verification def SimulationJudge {
            subject vehicle : ClimbingVehicle;
            objective {
                verify intrusionReq;
                verify compressionReq;
                verify energyReq;
                verify stopPenetrationReq;
                verify tipOverReq;
                verify missionReq;
            }
        }
    }
}
