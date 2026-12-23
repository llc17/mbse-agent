package MultirotorUAV_Full {
    doc /* V15 M0-b 标准四旋翼 7 单机全端口/接口/流 SysML v2 样板 */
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
            attribute dryMassKg : Real = 0.390;
            attribute wheelbaseM : Real = 0.480;
            attribute cdAreaM2 : Real = 0.060;
            port armMount : MechMountPort;
        }
        part def BatteryPack {
            attribute cells : Integer = 4;
            attribute capacityAh : Real = 5.0;
            attribute massKg : Real = 0.480;
            attribute rPackOhm : Real = 0.050;
            attribute vCutoffCellV : Real = 3.50;
            port pwrOut : PowerOutPort;
        }
        part def PowerDistributionBoard {
            attribute contCurrentMaxA : Real = 60.0;
            attribute burstCurrentMaxA : Real = 100.0;
            attribute massKg : Real = 0.045;
            port batIn : PowerInPort;
            port escOut : PowerOutPort;
            port bec5vOut : LogicPowerOutPort;
        }
        part def FlightController {
            attribute avionicsPowerW : Real = 8.0;
            attribute massKg : Real = 0.088;
            port v5In : LogicPowerInPort;
            port pwmOut : SignalOutPort;
        }
        part def ElectronicSpeedController {
            attribute contCurrentMaxA : Real = 20.0;
            attribute massKg : Real = 0.021;
            port pwrIn : PowerInPort;
            port pwmIn : SignalInPort;
            port phaseOut : PowerOutPort;
        }
        part def BrushlessMotor {
            attribute kv : Real = 920.0;
            attribute maxPowerW : Real = 272.0;
            attribute massKg : Real = 0.064;
            port phaseIn : PowerInPort;
            port shaftOut : MechPort;
        }
        part def Propeller {
            attribute diameterM : Real = 0.254;
            attribute pitchM : Real = 0.1143;
            attribute massKg : Real = 0.013;
            port hubIn : MechMountPort;
            port thrustOut : MechPort;
        }
    }

    package Mission {
        private import Library::*;
        attribute payloadMassKg : Real = 0.30 { @Locked { source = "user"; } }
        attribute cruiseRangeM : Real = 600.0 { @Locked { source = "user"; } }
        attribute cruiseSpeedMps : Real = 8.0 { @Locked { source = "user"; } }
        attribute cruiseAltM : Real = 30.0 { @Locked { source = "user"; } }
        attribute targetHoverS : Real = 180.0 { @Locked { source = "user"; } }
    }

    package Vehicle {
        private import Library::*;
        part def QuadrotorS500 {
            @BackendHint { backend = "V15MultirotorOMC"; }

            part <U1> airframe : Airframe {
                doc /* S500 V2 纯空机架结构（由 L1 ARF 0.782 kg 扣除动力组 4*(0.021+0.064+0.013)=0.392 kg 推导） */
                :>> dryMassKg = 0.390 { @Origin { level = "derived"; refId = "holybro_s500_v2_arf_minus_propulsion"; } }
                :>> wheelbaseM = 0.480 { @Locked { source = "kit"; } }
                :>> cdAreaM2 = 0.060 { @Origin { level = "L0"; refId = "frozen_m0"; } }
            }
            part <U2> battery : BatteryPack {
                doc /* 4S 5000mAh 动力电池 */
                :>> cells = 4 { @Locked { source = "kit"; } }
                :>> capacityAh = 5.0 { @Locked { source = "user"; } }
                :>> massKg = 0.480 { @Origin { level = "L1"; refId = "gens_ace_4s_5000"; } }
                :>> rPackOhm = 0.050 { @Origin { level = "L0"; refId = "frozen_m0"; } }
                :>> vCutoffCellV = 3.50 { @Origin { level = "L0"; refId = "frozen_m0"; } }
            }
            part <U3> pdb : PowerDistributionBoard {
                doc /* 机底分电板与 PM02 电源模块 */
                :>> contCurrentMaxA = 60.0 { @Origin { level = "L1"; refId = "holybro_s500_v2"; } }
                :>> massKg = 0.045 { @Origin { level = "L0"; refId = "holybro_s500_v2_bom_split"; } }
            }
            part <U4> fc : FlightController {
                doc /* Pixhawk 6C + M10 GPS + SiK 数传 */
                :>> avionicsPowerW = 8.0 { @Origin { level = "L0"; refId = "frozen_m0"; } }
                :>> massKg = 0.088 { @Origin { level = "L0"; refId = "holybro_s500_v2_bom_split"; } }
            }
            part <U5> escGroup : ElectronicSpeedController {
                doc /* BLHeli S 20A 四路电调组 */
                @Equivalent { members = "ESC1..4"; count = 4; note = "四旋翼对称等效"; }
                :>> contCurrentMaxA = 20.0 { @Origin { level = "L1"; refId = "holybro_s500_v2"; } }
                :>> massKg = 0.021 { @Origin { level = "L1"; refId = "air20a_esc"; } }
            }
            part <U6> motorGroup : BrushlessMotor {
                doc /* 2216 920KV 四路电机组 */
                @Equivalent { members = "M1..4"; count = 4; note = "四旋翼对称等效"; }
                :>> kv = 920.0 { @Origin { level = "L1"; refId = "air2216ii_920kv"; } }
                :>> maxPowerW = 272.0 { @Origin { level = "L1"; refId = "air2216ii_920kv"; } }
                :>> massKg = 0.064 { @Origin { level = "L1"; refId = "air2216ii_920kv"; } }
            }
            part <U7> propGroup : Propeller {
                doc /* 1045 四桨组 */
                @Equivalent { members = "P1..4"; count = 4; note = "四旋翼对称等效"; }
                :>> diameterM = 0.254 { @Origin { level = "L1"; refId = "t1045"; } }
                :>> pitchM = 0.1143 { @Origin { level = "L1"; refId = "t1045"; } }
                :>> massKg = 0.013 { @Origin { level = "L1"; refId = "t1045"; } }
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
            doc /* 满载静态推重比不低于 2.0 */
            @JudgeBinding { metricKey = "propulsion.twr"; unitScale = 1.0; autoVerifiable = true; }
            subject uav : QuadrotorS500;
            attribute twr : Real;
            require constraint { twr >= 2.0 }
        }
        requirement def <R2> LandingSocReq {
            doc /* 任务落地剩余电量 SOC 不低于 20% */
            @JudgeBinding { metricKey = "battery.soc_end"; unitScale = 1.0; autoVerifiable = true; }
            subject uav : QuadrotorS500;
            attribute socEnd : Real;
            require constraint { socEnd >= 0.20 }
        }
        requirement def <R3> MinBusVoltageReq {
            doc /* 全程母线动态端电压不低于 14.0 V (3.5 V/cell) */
            @JudgeBinding { metricKey = "battery.v_bus_min"; unitScale = 1.0; autoVerifiable = true; }
            subject uav : QuadrotorS500;
            attribute vBusMin : Real;
            require constraint { vBusMin >= 14.0 }
        }
        requirement def <R4> MaxEscCurrentReq {
            doc /* 全程单路电调近似电流不超过 20.0 A */
            @JudgeBinding { metricKey = "esc.i_max_a"; unitScale = 1.0; autoVerifiable = true; }
            subject uav : QuadrotorS500;
            attribute iEscMax : Real;
            require constraint { iEscMax <= 20.0 }
        }
        requirement def <R5> TipClearanceReq {
            doc /* 相邻桨叶桨尖安全间隙大于 0 m */
            @JudgeBinding { metricKey = "geometry.tip_clearance_m"; unitScale = 1.0; autoVerifiable = true; }
            subject uav : QuadrotorS500;
            attribute tipClearanceM : Real;
            require constraint { tipClearanceM > 0.0 }
        }

        part uav : QuadrotorS500;
        requirement r1 : ThrustWeightRatioReq;
        requirement r2 : LandingSocReq;
        requirement r3 : MinBusVoltageReq;
        requirement r4 : MaxEscCurrentReq;
        requirement r5 : TipClearanceReq;
        satisfy r1 by uav;
        satisfy r2 by uav;
        satisfy r3 by uav;
        satisfy r4 by uav;
        satisfy r5 by uav;

        verification def SimulationJudge {
            subject uav : QuadrotorS500;
            objective {
                verify r1;
                verify r2;
                verify r3;
                verify r4;
                verify r5;
            }
        }
    }
}
