package MultirotorUAV_v15_agent {
    doc /* V15 多旋翼任务无人机规范模型正本（X4 / kit_6s_18in_heavy / tattu_plus_6s_10000mah_25c） */
    private import ScalarValues::*;

    package Library {
        metadata def Locked {
            attribute source : String;
        }
        metadata def Origin {
            attribute level : String;
            attribute refId : String;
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

        item def DCBusPower {
            attribute voltageV : Real;
            attribute currentA : Real;
        }
        item def Regulated5V {
            attribute voltageV : Real;
            attribute currentA : Real;
        }
        item def PwmSignal {
            attribute rateHz : Real;
        }
        item def RotorForce {
            attribute thrustN : Real;
            attribute torqueNm : Real;
        }

        port def PowerOutPort {
            out item pwr : DCBusPower;
        }
        port def PowerInPort {
            in item pwr : DCBusPower;
        }
        port def LogicPowerOutPort {
            out item v5 : Regulated5V;
        }
        port def LogicPowerInPort {
            in item v5 : Regulated5V;
        }
        port def SignalOutPort {
            out item cmd : PwmSignal;
        }
        port def SignalInPort {
            in item cmd : PwmSignal;
        }
        port def MechPort {
            out item force : RotorForce;
        }
        port def MechMountPort {
            in item force : RotorForce;
        }

        interface def PowerBusInterface {
            end supplier : PowerOutPort;
            end consumer : PowerInPort;
        }
        interface def LogicSupplyInterface {
            end supplier : LogicPowerOutPort;
            end consumer : LogicPowerInPort;
        }
        interface def ControlSignalInterface {
            end sender : SignalOutPort;
            end receiver : SignalInPort;
        }
        interface def MechMountInterface {
            end rotor : MechPort;
            end mount : MechMountPort;
        }

        part def Airframe {
            attribute kitId : String = "kit_6s_18in_heavy" { @Origin { level = "L1"; refId = "kit:kit_6s_18in_heavy"; } }
            attribute dryMassKg : Real = 0.785 { @Origin { level = "L0"; refId = "airframe_l0_family"; } }
            attribute wheelbaseM : Real = 0.8 { @Origin { level = "derived"; refId = "auto_safe_wheelbase"; } }
            attribute cdAreaM2 : Real = 0.1196 { @Origin { level = "L0"; refId = "airframe_l0_family"; } }
            port armMount : MechMountPort;
        }
        part def BatteryPack {
            attribute batteryId : String = "tattu_plus_6s_10000mah_25c" { @Origin { level = "L1"; refId = "battery:tattu_plus_6s_10000mah_25c"; } }
            attribute chemistry : String = "LiPo" { @Origin { level = "L1"; refId = "battery:tattu_plus_6s_10000mah_25c"; } }
            attribute cells : Integer = 6 { @Origin { level = "L1"; refId = "tattu_plus_6s_10000mah_25c_genstattu"; } }
            attribute capacityAh : Real = 10.0 { @Origin { level = "L1"; refId = "tattu_plus_6s_10000mah_25c_genstattu"; } }
            attribute contCRate : Real = 25.0 { @Origin { level = "L1"; refId = "tattu_plus_6s_10000mah_25c_genstattu"; } }
            attribute maxContCurrentA : Real = 80.0 { @Origin { level = "L1"; refId = "battery:tattu_plus_6s_10000mah_25c"; } }
            attribute maxPulseCurrentA : Real = 120.0 { @Origin { level = "L1"; refId = "battery:tattu_plus_6s_10000mah_25c"; } }
            attribute usableCapacityRatio : Real = 0.95 { @Origin { level = "L0"; refId = "frozen_m2_l0"; } }
            attribute massKg : Real = 1.517 { @Origin { level = "L1"; refId = "tattu_plus_6s_10000mah_25c_genstattu"; } }
            attribute rPackOhm : Real = 0.03 { @Origin { level = "L0"; refId = "tattu_plus_15mohm_spec_plus_15mohm_l0_harness"; } }
            attribute vCutoffCellV : Real = 3.5 { @Origin { level = "user"; refId = "spec_12grid_redline"; } }
            port pwrOut : PowerOutPort;
        }
        part def PowerDistributionBoard {
            attribute cellsMin : Integer = 3 { @Origin { level = "L0"; refId = "l0_paired_6s_160a_pdb"; } }
            attribute cellsMax : Integer = 6 { @Origin { level = "L0"; refId = "l0_paired_6s_160a_pdb"; } }
            attribute contCurrentMaxA : Real = 160.0 { @Origin { level = "L0"; refId = "l0_paired_6s_160a_pdb"; } }
            attribute burstCurrentMaxA : Real = 240.0 { @Origin { level = "L0"; refId = "l0_paired_6s_160a_pdb"; } }
            attribute massKg : Real = 0.085 { @Origin { level = "L0"; refId = "l0_paired_6s_160a_pdb"; } }
            port batIn : PowerInPort;
            port escOut : PowerOutPort;
            port bec5vOut : LogicPowerOutPort;
        }
        part def FlightController {
            attribute avionicsPowerW : Real = 8.0 { @Origin { level = "L0"; refId = "L0_m0_frozen_s500_avionics"; } }
            attribute massKg : Real = 0.088 { @Origin { level = "L0"; refId = "L0_m0_frozen_s500_avionics"; } }
            port v5In : LogicPowerInPort;
            port pwmOut : SignalOutPort;
        }
        part def ElectronicSpeedController {
            attribute cellsMin : Integer = 4 { @Origin { level = "L1"; refId = "tmotor_flame_70a_lv_user_guide_pdf"; } }
            attribute cellsMax : Integer = 6 { @Origin { level = "L1"; refId = "tmotor_flame_70a_lv_user_guide_pdf"; } }
            attribute contCurrentMaxA : Real = 60.0 { @Origin { level = "L1"; refId = "tmotor_flame_70a_lv_user_guide_pdf"; } }
            attribute burstCurrentMaxA : Real = 80.0 { @Origin { level = "L1"; refId = "tmotor_flame_70a_lv_user_guide_pdf"; } }
            attribute massKg : Real = 0.055 { @Origin { level = "L1"; refId = "tmotor_flame_70a_lv_user_guide_pdf"; } }
            port pwrIn : PowerInPort;
            port pwmIn : SignalInPort;
            port phaseOut : PowerOutPort;
        }
        part def BrushlessMotor {
            attribute kitId : String = "kit_6s_18in_heavy" { @Origin { level = "L1"; refId = "kit:kit_6s_18in_heavy"; } }
            attribute ratedCells : Integer = 6 { @Origin { level = "L1"; refId = "tmotor_u7_v2_kv280_robotshop_pdf"; } }
            attribute vRefV : Real = 24.0 { @Origin { level = "L1"; refId = "tmotor_u7_v2_kv280_robotshop_pdf"; } }
            attribute c0W : Real = 3.826119 { @Origin { level = "derived"; refId = "nnls:kit_6s_18in_heavy"; } }
            attribute c1WPerN : Real = 0.0 { @Origin { level = "derived"; refId = "nnls:kit_6s_18in_heavy"; } }
            attribute c2WPerN15 : Real = 2.618274 { @Origin { level = "derived"; refId = "nnls:kit_6s_18in_heavy"; } }
            attribute tMaxRefN : Real = 32.391365 { @Origin { level = "L1"; refId = "tmotor_u7_v2_kv280_robotshop_pdf"; } }
            attribute iMaxRefA : Real = 20.5 { @Origin { level = "L1"; refId = "tmotor_u7_v2_kv280_robotshop_pdf"; } }
            attribute kv : Real = 280.0 { @Origin { level = "L1"; refId = "tmotor_u7_v2_kv280_robotshop_pdf"; } }
            attribute maxPowerW : Real = 800.0 { @Origin { level = "L1"; refId = "tmotor_u7_v2_kv280_robotshop_pdf"; } }
            attribute massKg : Real = 0.317 { @Origin { level = "L1"; refId = "tmotor_u7_v2_kv280_robotshop_pdf"; } }
            port phaseIn : PowerInPort;
            port shaftOut : MechPort;
        }
        part def Propeller {
            attribute diameterM : Real = 0.4572 { @Origin { level = "L1"; refId = "tmotor_p18x6p1_cf_official_store"; } }
            attribute pitchM : Real = 0.15494 { @Origin { level = "L1"; refId = "tmotor_p18x6p1_cf_official_store"; } }
            attribute massKg : Real = 0.0315 { @Origin { level = "L1"; refId = "tmotor_p18x6p1_cf_official_store"; } }
            port hubIn : MechMountPort;
            port thrustOut : MechPort;
        }
    }

    package Mission {
        private import Library::*;
        attribute payloadMassKg : Real = 0.95 { @Locked { source = "user"; } @Origin { level = "user"; refId = "spec_12grid"; } }
        attribute rangeOnewayM : Real = 1000.0 { @Locked { source = "user"; } @Origin { level = "user"; refId = "spec_12grid"; } }
        attribute cruiseAltM : Real = 40.0 { @Locked { source = "user"; } @Origin { level = "user"; refId = "spec_12grid"; } }
        attribute targetHoverS : Real = 180.0 { @Locked { source = "user"; } @Origin { level = "user"; refId = "spec_12grid"; } }
        attribute cruiseSpeedMps : Real = 10.5 { @Locked { source = "user"; } @Origin { level = "user"; refId = "spec_12grid"; } }
    }

    package Vehicle {
        private import Library::*;
        part def QuadrotorUAV {
            @BackendHint { backend = "V15MultirotorOMC"; }

            part <U1> airframe : Airframe {
                doc /* 参数化 L0 机架结构（X4，轴距 0.8 m） */
                :>> dryMassKg = 0.785 { @Origin { level = "L0"; refId = "airframe_l0_family"; } }
                :>> wheelbaseM = 0.8 { @Locked { source = "kit"; } @Origin { level = "derived"; refId = "auto_safe_wheelbase"; } }
                :>> cdAreaM2 = 0.1196 { @Origin { level = "L0"; refId = "airframe_l0_family"; } }
            }
            part <U2> battery : BatteryPack {
                doc /* Tattu Plus 10000mAh 6S 25C 22.2V LiPo (AS150+XT150) */
                :>> cells = 6 { @Locked { source = "kit"; } @Origin { level = "L1"; refId = "tattu_plus_6s_10000mah_25c_genstattu"; } }
                :>> capacityAh = 10.0 { @Origin { level = "L1"; refId = "tattu_plus_6s_10000mah_25c_genstattu"; } }
                :>> contCRate = 25.0 { @Origin { level = "L1"; refId = "tattu_plus_6s_10000mah_25c_genstattu"; } }
                :>> massKg = 1.517 { @Origin { level = "L1"; refId = "tattu_plus_6s_10000mah_25c_genstattu"; } }
                :>> rPackOhm = 0.03 { @Origin { level = "L0"; refId = "tattu_plus_15mohm_spec_plus_15mohm_l0_harness"; } }
            }
            part <U3> pdb : PowerDistributionBoard {
                doc /* L0 配套 6S 160A 持续 / 240A 峰值重载分电板 */
                :>> contCurrentMaxA = 160.0 { @Origin { level = "L0"; refId = "l0_paired_6s_160a_pdb"; } }
                :>> burstCurrentMaxA = 240.0 { @Origin { level = "L0"; refId = "l0_paired_6s_160a_pdb"; } }
                :>> massKg = 0.085 { @Origin { level = "L0"; refId = "l0_paired_6s_160a_pdb"; } }
            }
            part <U4> fc : FlightController {
                doc /* Pixhawk 6C + M10 GPS + SiK Telemetry Radio */
                :>> avionicsPowerW = 8.0 { @Origin { level = "L0"; refId = "L0_m0_frozen_s500_avionics"; } }
                :>> massKg = 0.088 { @Origin { level = "L0"; refId = "L0_m0_frozen_s500_avionics"; } }
            }
            part <U5> escGroup : ElectronicSpeedController {
                doc /* T-Motor FLAME 70A LV (4-6S, 60A Cont / 80A Peak)（4 路等效） */
                @Equivalent { members = "ESC1..4"; count = 4; note = "四旋翼对称等效 (X4)"; }
                :>> contCurrentMaxA = 60.0 { @Origin { level = "L1"; refId = "tmotor_flame_70a_lv_user_guide_pdf"; } }
                :>> massKg = 0.055 { @Origin { level = "L1"; refId = "tmotor_flame_70a_lv_user_guide_pdf"; } }
            }
            part <U6> motorGroup : BrushlessMotor {
                doc /* T-Motor / Ligpower U7 V2.0 KV280（4 路等效） */
                @Equivalent { members = "M1..4"; count = 4; note = "四旋翼对称等效 (X4)"; }
                :>> kv = 280.0 { @Origin { level = "L1"; refId = "tmotor_u7_v2_kv280_robotshop_pdf"; } }
                :>> maxPowerW = 800.0 { @Origin { level = "L1"; refId = "tmotor_u7_v2_kv280_robotshop_pdf"; } }
                :>> massKg = 0.317 { @Origin { level = "L1"; refId = "tmotor_u7_v2_kv280_robotshop_pdf"; } }
            }
            part <U7> propGroup : Propeller {
                doc /* T-MOTOR P18*6.1 CF (18x6.1 inch Polished Carbon Fiber)（4 桨等效） */
                @Equivalent { members = "P1..4"; count = 4; note = "四旋翼对称等效 (X4)"; }
                :>> diameterM = 0.4572 { @Origin { level = "L1"; refId = "tmotor_p18x6p1_cf_official_store"; } }
                :>> pitchM = 0.15494 { @Origin { level = "L1"; refId = "tmotor_p18x6p1_cf_official_store"; } }
                :>> massKg = 0.0315 { @Origin { level = "L1"; refId = "tmotor_p18x6p1_cf_official_store"; } }
            }

            interface <IF1> batToPdb : PowerBusInterface connect battery.pwrOut to pdb.batIn;
            interface <IF2> pdbToEsc : PowerBusInterface connect pdb.escOut to escGroup.pwrIn;
            interface <IF3> pdbToFc : LogicSupplyInterface connect pdb.bec5vOut to fc.v5In;
            interface <IF4> fcToEsc : ControlSignalInterface connect fc.pwmOut to escGroup.pwmIn;
            interface <IF5> escToMotor : PowerBusInterface connect escGroup.phaseOut to motorGroup.phaseIn;
            interface <IF6> motorToProp : MechMountInterface connect motorGroup.shaftOut to propGroup.hubIn;
            interface <IF7> propToFrame : MechMountInterface connect propGroup.thrustOut to airframe.armMount;

            flow <FL1> of DCBusPower from battery.pwrOut.pwr to pdb.batIn.pwr;
            flow <FL2> of DCBusPower from pdb.escOut.pwr to escGroup.pwrIn.pwr;
            flow <FL3> of Regulated5V from pdb.bec5vOut.v5 to fc.v5In.v5;
            flow <FL4> of PwmSignal from fc.pwmOut.cmd to escGroup.pwmIn.cmd;
            flow <FL5> of DCBusPower from escGroup.phaseOut.pwr to motorGroup.phaseIn.pwr;
            flow <FL6> of RotorForce from propGroup.thrustOut.force to airframe.armMount.force;
        }
    }

    package Requirements {
        private import Library::*;
        private import Vehicle::*;

        requirement def <R1> ThrustWeightRatioReq {
            doc /* 满电静态推重比不低于 2.0 */
            @JudgeBinding { metricKey = "propulsion.twr"; unitScale = 1.0; autoVerifiable = true; }
            subject uav : QuadrotorUAV;
            attribute twr : Real;
            require constraint { twr >= 2.0 }
        }
        requirement def <R2> LandingSocReq {
            doc /* 任务落地剩余电量 SOC 不低于 20.0% */
            @JudgeBinding { metricKey = "battery.soc_end"; unitScale = 1.0; autoVerifiable = true; }
            subject uav : QuadrotorUAV;
            attribute socEnd : Real;
            require constraint { socEnd >= 0.2 }
        }
        requirement def <R3> MinCellVoltageReq {
            doc /* 全程单节电池最低动态端压不低于 3.5 V/cell（4S/6S 自动无关化） */
            @JudgeBinding { metricKey = "battery.v_cell_min"; unitScale = 1.0; autoVerifiable = true; }
            subject uav : QuadrotorUAV;
            attribute vCellMin : Real;
            require constraint { vCellMin >= 3.5 }
        }
        requirement def <R4> MaxEscCurrentReq {
            doc /* 全程单路电调近似峰值电流不超过 60.0 A（随换档自动联动） */
            @JudgeBinding { metricKey = "esc.i_max_a"; unitScale = 1.0; autoVerifiable = true; }
            subject uav : QuadrotorUAV;
            attribute iEscMax : Real;
            require constraint { iEscMax <= 60.0 }
        }
        requirement def <R5> TipClearanceReq {
            doc /* 相邻桨叶桨尖安全间隙大于 0 m（分析验证：几何解析计算） */
            @JudgeBinding { metricKey = "geometry.tip_clearance_m"; unitScale = 1.0; autoVerifiable = true; }
            subject uav : QuadrotorUAV;
            attribute tipClearanceM : Real;
            require constraint { tipClearanceM > 0.0 }
        }
        requirement def <R6> MissionCompletionReq {
            doc /* 任务全程顺利完成（到达任务终点且未发生电池电压崩溃提前终止） */
            @JudgeBinding { metricKey = "mission.completed"; unitScale = 1.0; autoVerifiable = true; }
            subject uav : QuadrotorUAV;
            attribute completed : Boolean;
            require constraint { completed == true }
        }
        requirement def <R7> DynamicThrustMarginReq {
            doc /* 全程动态可用推重比及瞬时可用/需求推力裕度不低于 1.0（堵死动态推力饱和伪 PASS） */
            @JudgeBinding { metricKey = "propulsion.dynamic_thrust_ratio"; unitScale = 1.0; autoVerifiable = true; }
            subject uav : QuadrotorUAV;
            attribute dynThrustRatio : Real;
            require constraint { dynThrustRatio >= 1.0 }
        }
        requirement def <R8> MaxPackCurrentReq {
            doc /* 全程整包/分电板母线峰值电流不超过 80.0 A（PDB/电池C倍率/BMS持续上限最小值，自动联动） */
            @JudgeBinding { metricKey = "battery.i_pack_max_a"; unitScale = 1.0; autoVerifiable = true; }
            subject uav : QuadrotorUAV;
            attribute iPackMax : Real;
            require constraint { iPackMax <= 80.0 }
        }

        part uav : QuadrotorUAV;
        requirement r1 : ThrustWeightRatioReq;
        requirement r2 : LandingSocReq;
        requirement r3 : MinCellVoltageReq;
        requirement r4 : MaxEscCurrentReq;
        requirement r5 : TipClearanceReq;
        requirement r6 : MissionCompletionReq;
        requirement r7 : DynamicThrustMarginReq;
        requirement r8 : MaxPackCurrentReq;
        satisfy r1 by uav;
        satisfy r2 by uav;
        satisfy r3 by uav;
        satisfy r4 by uav;
        satisfy r5 by uav;
        satisfy r6 by uav;
        satisfy r7 by uav;
        satisfy r8 by uav;

        verification def SimulationJudge {
            subject uav : QuadrotorUAV;
            objective {
                verify r1;
                verify r2;
                verify r3;
                verify r4;
                verify r5;
                verify r6;
                verify r7;
                verify r8;
            }
        }
    }
}
