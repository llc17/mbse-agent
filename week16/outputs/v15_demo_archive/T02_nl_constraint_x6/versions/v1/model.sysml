package MultirotorUAV_v15_agent {
    doc /* V15 多旋翼任务无人机规范模型正本（X6 / kit_4s_10in_light / gens_ace_4s_5000mah_45c） */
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
            attribute kitId : String = "kit_4s_10in_light" { @Origin { level = "L1"; refId = "kit:kit_4s_10in_light"; } }
            attribute dryMassKg : Real = 0.6549 { @Origin { level = "L0"; refId = "airframe_l0_family"; } }
            attribute wheelbaseM : Real = 0.6 { @Origin { level = "derived"; refId = "auto_safe_wheelbase"; } }
            attribute cdAreaM2 : Real = 0.0941 { @Origin { level = "L0"; refId = "airframe_l0_family"; } }
            port armMount : MechMountPort;
        }
        part def BatteryPack {
            attribute batteryId : String = "gens_ace_4s_5000mah_45c" { @Origin { level = "L1"; refId = "battery:gens_ace_4s_5000mah_45c"; } }
            attribute chemistry : String = "LiPo" { @Origin { level = "L1"; refId = "battery:gens_ace_4s_5000mah_45c"; } }
            attribute cells : Integer = 4 { @Origin { level = "L1"; refId = "gens_ace_4s_5000mah_45c_genstattu"; } }
            attribute capacityAh : Real = 5.0 { @Origin { level = "L1"; refId = "gens_ace_4s_5000mah_45c_genstattu"; } }
            attribute contCRate : Real = 45.0 { @Origin { level = "L1"; refId = "gens_ace_4s_5000mah_45c_genstattu"; } }
            attribute maxContCurrentA : Real = 0.0 { @Origin { level = "L1"; refId = "battery:gens_ace_4s_5000mah_45c"; } }
            attribute maxPulseCurrentA : Real = 0.0 { @Origin { level = "L1"; refId = "battery:gens_ace_4s_5000mah_45c"; } }
            attribute usableCapacityRatio : Real = 0.95 { @Origin { level = "L0"; refId = "frozen_m2_l0"; } }
            attribute massKg : Real = 0.48 { @Origin { level = "L1"; refId = "gens_ace_4s_5000mah_45c_genstattu"; } }
            attribute rPackOhm : Real = 0.05 { @Origin { level = "L0"; refId = "frozen_m0_4s_loop_50mohm"; } }
            attribute vCutoffCellV : Real = 3.5 { @Origin { level = "user"; refId = "spec_12grid_redline"; } }
            port pwrOut : PowerOutPort;
        }
        part def PowerDistributionBoard {
            attribute cellsMin : Integer = 2 { @Origin { level = "L1"; refId = "holybro_s500_v2_pdb"; } }
            attribute cellsMax : Integer = 6 { @Origin { level = "L1"; refId = "holybro_s500_v2_pdb"; } }
            attribute contCurrentMaxA : Real = 60.0 { @Origin { level = "L1"; refId = "holybro_s500_v2_pdb"; } }
            attribute burstCurrentMaxA : Real = 100.0 { @Origin { level = "L1"; refId = "holybro_s500_v2_pdb"; } }
            attribute massKg : Real = 0.045 { @Origin { level = "L0"; refId = "holybro_s500_v2_bom_split"; } }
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
            attribute cellsMin : Integer = 2 { @Origin { level = "L1"; refId = "holybro_s500_v2_and_air20a"; } }
            attribute cellsMax : Integer = 4 { @Origin { level = "L1"; refId = "holybro_s500_v2_and_air20a"; } }
            attribute contCurrentMaxA : Real = 20.0 { @Origin { level = "L1"; refId = "holybro_s500_v2_and_air20a"; } }
            attribute burstCurrentMaxA : Real = 30.0 { @Origin { level = "L1"; refId = "holybro_s500_v2_and_air20a"; } }
            attribute massKg : Real = 0.021 { @Origin { level = "L1"; refId = "holybro_s500_v2_and_air20a"; } }
            port pwrIn : PowerInPort;
            port pwmIn : SignalInPort;
            port phaseOut : PowerOutPort;
        }
        part def BrushlessMotor {
            attribute kitId : String = "kit_4s_10in_light" { @Origin { level = "L1"; refId = "kit:kit_4s_10in_light"; } }
            attribute ratedCells : Integer = 4 { @Origin { level = "L1"; refId = "air2216ii_920kv_robotshop_pdf"; } }
            attribute vRefV : Real = 16.0 { @Origin { level = "L1"; refId = "air2216ii_920kv_robotshop_pdf"; } }
            attribute c0W : Real = 7.968869 { @Origin { level = "derived"; refId = "nnls:kit_4s_10in_light"; } }
            attribute c1WPerN : Real = 0.0 { @Origin { level = "derived"; refId = "nnls:kit_4s_10in_light"; } }
            attribute c2WPerN15 : Real = 5.315903 { @Origin { level = "derived"; refId = "nnls:kit_4s_10in_light"; } }
            attribute tMaxRefN : Real = 13.062458 { @Origin { level = "L1"; refId = "air2216ii_920kv_robotshop_pdf"; } }
            attribute iMaxRefA : Real = 16.37 { @Origin { level = "L1"; refId = "air2216ii_920kv_robotshop_pdf"; } }
            attribute kv : Real = 920.0 { @Origin { level = "L1"; refId = "air2216ii_920kv_robotshop_pdf"; } }
            attribute maxPowerW : Real = 272.0 { @Origin { level = "L1"; refId = "air2216ii_920kv_robotshop_pdf"; } }
            attribute massKg : Real = 0.064 { @Origin { level = "L1"; refId = "air2216ii_920kv_robotshop_pdf"; } }
            port phaseIn : PowerInPort;
            port shaftOut : MechPort;
        }
        part def Propeller {
            attribute diameterM : Real = 0.254 { @Origin { level = "L1"; refId = "t1045_robotshop_pdf"; } }
            attribute pitchM : Real = 0.1143 { @Origin { level = "L1"; refId = "t1045_robotshop_pdf"; } }
            attribute massKg : Real = 0.013 { @Origin { level = "L1"; refId = "t1045_robotshop_pdf"; } }
            port hubIn : MechMountPort;
            port thrustOut : MechPort;
        }
    }

    package Mission {
        private import Library::*;
        attribute payloadMassKg : Real = 0.45 { @Locked { source = "user"; } @Origin { level = "user"; refId = "spec_12grid"; } }
        attribute rangeOnewayM : Real = 700.0 { @Locked { source = "user"; } @Origin { level = "user"; refId = "spec_12grid"; } }
        attribute cruiseAltM : Real = 35.0 { @Locked { source = "user"; } @Origin { level = "user"; refId = "spec_12grid"; } }
        attribute targetHoverS : Real = 150.0 { @Locked { source = "user"; } @Origin { level = "user"; refId = "spec_12grid"; } }
        attribute cruiseSpeedMps : Real = 8.0 { @Locked { source = "user"; } @Origin { level = "user"; refId = "spec_12grid"; } }
    }

    package Vehicle {
        private import Library::*;
        part def HexarotorUAV {
            @BackendHint { backend = "V15MultirotorOMC"; }

            part <U1> airframe : Airframe {
                doc /* 参数化 L0 机架结构（X6，轴距 0.6 m） */
                :>> dryMassKg = 0.6549 { @Origin { level = "L0"; refId = "airframe_l0_family"; } }
                :>> wheelbaseM = 0.6 { @Locked { source = "kit"; } @Origin { level = "derived"; refId = "auto_safe_wheelbase"; } }
                :>> cdAreaM2 = 0.0941 { @Origin { level = "L0"; refId = "airframe_l0_family"; } }
            }
            part <U2> battery : BatteryPack {
                doc /* Gens ace 5000mAh 4S 45C 14.8V LiPo (Deans/Air Classic) */
                :>> cells = 4 { @Locked { source = "kit"; } @Origin { level = "L1"; refId = "gens_ace_4s_5000mah_45c_genstattu"; } }
                :>> capacityAh = 5.0 { @Origin { level = "L1"; refId = "gens_ace_4s_5000mah_45c_genstattu"; } }
                :>> contCRate = 45.0 { @Origin { level = "L1"; refId = "gens_ace_4s_5000mah_45c_genstattu"; } }
                :>> massKg = 0.48 { @Origin { level = "L1"; refId = "gens_ace_4s_5000mah_45c_genstattu"; } }
                :>> rPackOhm = 0.05 { @Origin { level = "L0"; refId = "frozen_m0_4s_loop_50mohm"; } }
            }
            part <U3> pdb : PowerDistributionBoard {
                doc /* Holybro S500 V2 PDB + PM02 V3 */
                :>> contCurrentMaxA = 60.0 { @Origin { level = "L1"; refId = "holybro_s500_v2_pdb"; } }
                :>> burstCurrentMaxA = 100.0 { @Origin { level = "L1"; refId = "holybro_s500_v2_pdb"; } }
                :>> massKg = 0.045 { @Origin { level = "L0"; refId = "holybro_s500_v2_bom_split"; } }
            }
            part <U4> fc : FlightController {
                doc /* Pixhawk 6C + M10 GPS + SiK Telemetry Radio */
                :>> avionicsPowerW = 8.0 { @Origin { level = "L0"; refId = "L0_m0_frozen_s500_avionics"; } }
                :>> massKg = 0.088 { @Origin { level = "L0"; refId = "L0_m0_frozen_s500_avionics"; } }
            }
            part <U5> escGroup : ElectronicSpeedController {
                doc /* Holybro BLHeli S 20A / AIR 20A（6 路等效） */
                @Equivalent { members = "ESC1..6"; count = 6; note = "六旋翼对称等效 (X6)"; }
                :>> contCurrentMaxA = 20.0 { @Origin { level = "L1"; refId = "holybro_s500_v2_and_air20a"; } }
                :>> massKg = 0.021 { @Origin { level = "L1"; refId = "holybro_s500_v2_and_air20a"; } }
            }
            part <U6> motorGroup : BrushlessMotor {
                doc /* T-Motor / Ligpower AIR2216II-KV920（6 路等效） */
                @Equivalent { members = "M1..6"; count = 6; note = "六旋翼对称等效 (X6)"; }
                :>> kv = 920.0 { @Origin { level = "L1"; refId = "air2216ii_920kv_robotshop_pdf"; } }
                :>> maxPowerW = 272.0 { @Origin { level = "L1"; refId = "air2216ii_920kv_robotshop_pdf"; } }
                :>> massKg = 0.064 { @Origin { level = "L1"; refId = "air2216ii_920kv_robotshop_pdf"; } }
            }
            part <U7> propGroup : Propeller {
                doc /* T1045 (10x4.5 inch Nylon+Glass fiber)（6 桨等效） */
                @Equivalent { members = "P1..6"; count = 6; note = "六旋翼对称等效 (X6)"; }
                :>> diameterM = 0.254 { @Origin { level = "L1"; refId = "t1045_robotshop_pdf"; } }
                :>> pitchM = 0.1143 { @Origin { level = "L1"; refId = "t1045_robotshop_pdf"; } }
                :>> massKg = 0.013 { @Origin { level = "L1"; refId = "t1045_robotshop_pdf"; } }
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
            subject uav : HexarotorUAV;
            attribute twr : Real;
            require constraint { twr >= 2.0 }
        }
        requirement def <R2> LandingSocReq {
            doc /* 任务落地剩余电量 SOC 不低于 20.0% */
            @JudgeBinding { metricKey = "battery.soc_end"; unitScale = 1.0; autoVerifiable = true; }
            subject uav : HexarotorUAV;
            attribute socEnd : Real;
            require constraint { socEnd >= 0.2 }
        }
        requirement def <R3> MinCellVoltageReq {
            doc /* 全程单节电池最低动态端压不低于 3.5 V/cell（4S/6S 自动无关化） */
            @JudgeBinding { metricKey = "battery.v_cell_min"; unitScale = 1.0; autoVerifiable = true; }
            subject uav : HexarotorUAV;
            attribute vCellMin : Real;
            require constraint { vCellMin >= 3.5 }
        }
        requirement def <R4> MaxEscCurrentReq {
            doc /* 全程单路电调近似峰值电流不超过 20.0 A（随换档自动联动） */
            @JudgeBinding { metricKey = "esc.i_max_a"; unitScale = 1.0; autoVerifiable = true; }
            subject uav : HexarotorUAV;
            attribute iEscMax : Real;
            require constraint { iEscMax <= 20.0 }
        }
        requirement def <R5> TipClearanceReq {
            doc /* 相邻桨叶桨尖安全间隙大于 0 m（分析验证：几何解析计算） */
            @JudgeBinding { metricKey = "geometry.tip_clearance_m"; unitScale = 1.0; autoVerifiable = true; }
            subject uav : HexarotorUAV;
            attribute tipClearanceM : Real;
            require constraint { tipClearanceM > 0.0 }
        }
        requirement def <R6> MissionCompletionReq {
            doc /* 任务全程顺利完成（到达任务终点且未发生电池电压崩溃提前终止） */
            @JudgeBinding { metricKey = "mission.completed"; unitScale = 1.0; autoVerifiable = true; }
            subject uav : HexarotorUAV;
            attribute completed : Boolean;
            require constraint { completed == true }
        }
        requirement def <R7> DynamicThrustMarginReq {
            doc /* 全程动态可用推重比及瞬时可用/需求推力裕度不低于 1.0（堵死动态推力饱和伪 PASS） */
            @JudgeBinding { metricKey = "propulsion.dynamic_thrust_ratio"; unitScale = 1.0; autoVerifiable = true; }
            subject uav : HexarotorUAV;
            attribute dynThrustRatio : Real;
            require constraint { dynThrustRatio >= 1.0 }
        }
        requirement def <R8> MaxPackCurrentReq {
            doc /* 全程整包/分电板母线峰值电流不超过 60.0 A（PDB/电池C倍率/BMS持续上限最小值，自动联动） */
            @JudgeBinding { metricKey = "battery.i_pack_max_a"; unitScale = 1.0; autoVerifiable = true; }
            subject uav : HexarotorUAV;
            attribute iPackMax : Real;
            require constraint { iPackMax <= 60.0 }
        }

        part uav : HexarotorUAV;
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
            subject uav : HexarotorUAV;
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
