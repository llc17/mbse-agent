package MultirotorUAV_Hexacopter_3xStress {
    doc /* V15 M0-b 真实 3 倍规模（字符/行数/单机/端口/流均 ≥ 3x）六旋翼全展开压力测试样板 */
    private import ScalarValues::*;

    package Library {
        metadata def Locked {
            attribute source : String;
        }
        metadata def Origin {
            attribute level : String;
            attribute refId : String;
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
        item def Regulated12V {
            attribute voltageV : Real;
            attribute currentA : Real;
        }
        item def PwmSignal {
            attribute rateHz : Real;
        }
        item def TelemetryData {
            attribute baudRate : Integer;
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
        port def AuxPowerOutPort {
            out item v12 : Regulated12V;
        }
        port def AuxPowerInPort {
            in item v12 : Regulated12V;
        }
        port def SignalOutPort {
            out item cmd : PwmSignal;
        }
        port def SignalInPort {
            in item cmd : PwmSignal;
        }
        port def DataOutPort {
            out item msg : TelemetryData;
        }
        port def DataInPort {
            in item msg : TelemetryData;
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
        interface def AuxSupplyInterface {
            end supplier : AuxPowerOutPort;
            end consumer : AuxPowerInPort;
        }
        interface def ControlSignalInterface {
            end sender : SignalOutPort;
            end receiver : SignalInPort;
        }
        interface def DataLinkInterface {
            end tx : DataOutPort;
            end rx : DataInPort;
        }
        interface def MechMountInterface {
            end rotor : MechPort;
            end mount : MechMountPort;
        }

        part def AirframeHex {
            attribute dryMassKg : Real = 1.450;
            attribute wheelbaseM : Real = 0.850;
            attribute cdAreaM2 : Real = 0.110;
            port arm1Mount : MechMountPort;
            port arm2Mount : MechMountPort;
            port arm3Mount : MechMountPort;
            port arm4Mount : MechMountPort;
            port arm5Mount : MechMountPort;
            port arm6Mount : MechMountPort;
            port payloadMount : MechMountPort;
        }
        part def BatteryPack {
            attribute cells : Integer = 6;
            attribute capacityAh : Real = 10.0;
            attribute massKg : Real = 1.250;
            attribute rPackOhm : Real = 0.036;
            attribute vCutoffCellV : Real = 3.50;
            attribute maxCRate : Real = 25.0;
            port pwrOut : PowerOutPort;
        }
        part def PowerDistributionBoard {
            attribute contCurrentMaxA : Real = 150.0;
            attribute burstCurrentMaxA : Real = 220.0;
            attribute massKg : Real = 0.095;
            port batIn : PowerInPort;
            port esc1Out : PowerOutPort;
            port esc2Out : PowerOutPort;
            port esc3Out : PowerOutPort;
            port esc4Out : PowerOutPort;
            port esc5Out : PowerOutPort;
            port esc6Out : PowerOutPort;
            port becFcOut : LogicPowerOutPort;
            port becNavOut : LogicPowerOutPort;
            port becRadioOut : LogicPowerOutPort;
            port auxPayloadOut : AuxPowerOutPort;
        }
        part def FlightController {
            attribute avionicsPowerW : Real = 10.0;
            attribute massKg : Real = 0.088;
            port v5In : LogicPowerInPort;
            port gpsIn : DataInPort;
            port radioIn : DataInPort;
            port gimbalCmdOut : DataOutPort;
            port pwm1Out : SignalOutPort;
            port pwm2Out : SignalOutPort;
            port pwm3Out : SignalOutPort;
            port pwm4Out : SignalOutPort;
            port pwm5Out : SignalOutPort;
            port pwm6Out : SignalOutPort;
        }
        part def GnssModule {
            attribute powerW : Real = 1.2;
            attribute massKg : Real = 0.032;
            port v5In : LogicPowerInPort;
            port navOut : DataOutPort;
        }
        part def TelemetryRadio {
            attribute powerW : Real = 1.5;
            attribute massKg : Real = 0.028;
            port v5In : LogicPowerInPort;
            port linkOut : DataOutPort;
        }
        part def PayloadGimbal {
            attribute massKg : Real = 1.200;
            attribute powerW : Real = 12.0;
            port v12In : AuxPowerInPort;
            port cmdIn : DataInPort;
            port mountOut : MechPort;
        }
        part def ElectronicSpeedController {
            attribute contCurrentMaxA : Real = 40.0;
            attribute burstCurrentMaxA : Real = 60.0;
            attribute massKg : Real = 0.042;
            port pwrIn : PowerInPort;
            port pwmIn : SignalInPort;
            port phaseOut : PowerOutPort;
        }
        part def BrushlessMotor {
            attribute kv : Real = 330.0;
            attribute maxPowerW : Real = 750.0;
            attribute maxCurrentA : Real = 25.0;
            attribute rMotorOhm : Real = 0.085;
            attribute massKg : Real = 0.171;
            port phaseIn : PowerInPort;
            port shaftOut : MechPort;
        }
        part def Propeller {
            attribute diameterM : Real = 0.381;
            attribute pitchM : Real = 0.127;
            attribute massKg : Real = 0.024;
            port hubIn : MechMountPort;
            port thrustOut : MechPort;
        }
    }

    package Mission {
        private import Library::*;
        // 1.20 kg 光电吊舱已作为部件 <U7> gimbal.massKg 单一口径计入整机 BOM，此处仅计 BOM 外附加任务载荷（消除 +1.20 kg 双计）
        attribute payloadMassKg : Real = 0.0 { @Locked { source = "user"; } }
        attribute cruiseRangeM : Real = 2500.0 { @Locked { source = "user"; } }
        attribute cruiseSpeedMps : Real = 10.0 { @Locked { source = "user"; } }
        attribute cruiseAltM : Real = 60.0 { @Locked { source = "user"; } }
        attribute targetHoverS : Real = 300.0 { @Locked { source = "user"; } }
        attribute maxTakeoffMassKg : Real = 6.50 { @Locked { source = "user"; } }
        attribute minReserveSoc : Real = 0.20 { @Locked { source = "user"; } }
        attribute maxDescentMps : Real = 2.0 { @Locked { source = "safety"; } }
    }

    package Vehicle {
        private import Library::*;
        part def HexacopterX6 {
            @BackendHint { backend = "V15MultirotorOMC"; }

            part <U1> airframe : AirframeHex {
                doc /* 六旋翼碳纤维中心板与六机臂机架 */
                :>> dryMassKg = 1.450 { @Origin { level = "L0"; refId = "hex_stress"; } }
                :>> wheelbaseM = 0.850 { @Locked { source = "kit"; } }
                :>> cdAreaM2 = 0.110 { @Origin { level = "L0"; refId = "hex_stress"; } }
            }
            part <U2> battery : BatteryPack {
                doc /* 6S 10000mAh 高能动力电池包 */
                :>> cells = 6 { @Locked { source = "kit"; } }
                :>> capacityAh = 10.0 { @Locked { source = "user"; } }
                :>> massKg = 1.250 { @Origin { level = "L0"; refId = "hex_stress"; } }
                :>> rPackOhm = 0.036 { @Origin { level = "L0"; refId = "hex_stress"; } }
                :>> vCutoffCellV = 3.50 { @Locked { source = "safety"; } }
                :>> maxCRate = 25.0 { @Origin { level = "L0"; refId = "hex_stress"; } }
            }
            part <U3> pdb : PowerDistributionBoard {
                doc /* 六路大电流分电板与双路 BEC */
                :>> contCurrentMaxA = 150.0 { @Origin { level = "L0"; refId = "hex_stress"; } }
                :>> burstCurrentMaxA = 220.0;
                :>> massKg = 0.095;
            }
            part <U4> fc : FlightController {
                doc /* 主飞控与六路 PWM 混控输出 */
                :>> avionicsPowerW = 10.0 { @Origin { level = "L0"; refId = "hex_stress"; } }
                :>> massKg = 0.088;
            }
            part <U5> gnss : GnssModule {
                doc /* 双频 GNSS 定位导航模块 */
                :>> powerW = 1.2 { @Origin { level = "L0"; refId = "hex_stress"; } }
                :>> massKg = 0.032;
            }
            part <U6> radio : TelemetryRadio {
                doc /* 915MHz 数传电台 */
                :>> powerW = 1.5 { @Origin { level = "L0"; refId = "hex_stress"; } }
                :>> massKg = 0.028;
            }
            part <U7> gimbal : PayloadGimbal {
                doc /* 三轴光电巡检吊舱任务载荷（全机唯一载荷质量计量口径 1.200 kg） */
                :>> massKg = 1.200 { @Locked { source = "user"; } }
                :>> powerW = 12.0 { @Origin { level = "L0"; refId = "hex_stress"; } }
            }

            part <E1> esc1 : ElectronicSpeedController {
                doc /* 1 号机臂 40A 无刷电调 */
                :>> contCurrentMaxA = 40.0 { @Origin { level = "L1"; refId = "mn4014_kit"; } }
                :>> burstCurrentMaxA = 60.0;
                :>> massKg = 0.042;
            }
            part <E2> esc2 : ElectronicSpeedController {
                doc /* 2 号机臂 40A 无刷电调 */
                :>> contCurrentMaxA = 40.0 { @Origin { level = "L1"; refId = "mn4014_kit"; } }
                :>> burstCurrentMaxA = 60.0;
                :>> massKg = 0.042;
            }
            part <E3> esc3 : ElectronicSpeedController {
                doc /* 3 号机臂 40A 无刷电调 */
                :>> contCurrentMaxA = 40.0 { @Origin { level = "L1"; refId = "mn4014_kit"; } }
                :>> burstCurrentMaxA = 60.0;
                :>> massKg = 0.042;
            }
            part <E4> esc4 : ElectronicSpeedController {
                doc /* 4 号机臂 40A 无刷电调 */
                :>> contCurrentMaxA = 40.0 { @Origin { level = "L1"; refId = "mn4014_kit"; } }
                :>> burstCurrentMaxA = 60.0;
                :>> massKg = 0.042;
            }
            part <E5> esc5 : ElectronicSpeedController {
                doc /* 5 号机臂 40A 无刷电调 */
                :>> contCurrentMaxA = 40.0 { @Origin { level = "L1"; refId = "mn4014_kit"; } }
                :>> burstCurrentMaxA = 60.0;
                :>> massKg = 0.042;
            }
            part <E6> esc6 : ElectronicSpeedController {
                doc /* 6 号机臂 40A 无刷电调 */
                :>> contCurrentMaxA = 40.0 { @Origin { level = "L1"; refId = "mn4014_kit"; } }
                :>> burstCurrentMaxA = 60.0;
                :>> massKg = 0.042;
            }

            part <M1> motor1 : BrushlessMotor {
                doc /* 1 号机臂 T-Motor MN4014 KV330 电机 */
                :>> kv = 330.0 { @Origin { level = "L1"; refId = "tmotor_mn4014_kv330"; } }
                :>> maxPowerW = 750.0 { @Origin { level = "L1"; refId = "tmotor_mn4014_kv330"; } }
                :>> maxCurrentA = 25.0;
                :>> rMotorOhm = 0.085;
                :>> massKg = 0.171;
            }
            part <M2> motor2 : BrushlessMotor {
                doc /* 2 号机臂 T-Motor MN4014 KV330 电机 */
                :>> kv = 330.0 { @Origin { level = "L1"; refId = "tmotor_mn4014_kv330"; } }
                :>> maxPowerW = 750.0 { @Origin { level = "L1"; refId = "tmotor_mn4014_kv330"; } }
                :>> maxCurrentA = 25.0;
                :>> rMotorOhm = 0.085;
                :>> massKg = 0.171;
            }
            part <M3> motor3 : BrushlessMotor {
                doc /* 3 号机臂 T-Motor MN4014 KV330 电机 */
                :>> kv = 330.0 { @Origin { level = "L1"; refId = "tmotor_mn4014_kv330"; } }
                :>> maxPowerW = 750.0 { @Origin { level = "L1"; refId = "tmotor_mn4014_kv330"; } }
                :>> maxCurrentA = 25.0;
                :>> rMotorOhm = 0.085;
                :>> massKg = 0.171;
            }
            part <M4> motor4 : BrushlessMotor {
                doc /* 4 号机臂 T-Motor MN4014 KV330 电机 */
                :>> kv = 330.0 { @Origin { level = "L1"; refId = "tmotor_mn4014_kv330"; } }
                :>> maxPowerW = 750.0 { @Origin { level = "L1"; refId = "tmotor_mn4014_kv330"; } }
                :>> maxCurrentA = 25.0;
                :>> rMotorOhm = 0.085;
                :>> massKg = 0.171;
            }
            part <M5> motor5 : BrushlessMotor {
                doc /* 5 号机臂 T-Motor MN4014 KV330 电机 */
                :>> kv = 330.0 { @Origin { level = "L1"; refId = "tmotor_mn4014_kv330"; } }
                :>> maxPowerW = 750.0 { @Origin { level = "L1"; refId = "tmotor_mn4014_kv330"; } }
                :>> maxCurrentA = 25.0;
                :>> rMotorOhm = 0.085;
                :>> massKg = 0.171;
            }
            part <M6> motor6 : BrushlessMotor {
                doc /* 6 号机臂 T-Motor MN4014 KV330 电机 */
                :>> kv = 330.0 { @Origin { level = "L1"; refId = "tmotor_mn4014_kv330"; } }
                :>> maxPowerW = 750.0 { @Origin { level = "L1"; refId = "tmotor_mn4014_kv330"; } }
                :>> maxCurrentA = 25.0;
                :>> rMotorOhm = 0.085;
                :>> massKg = 0.171;
            }

            part <P1> prop1 : Propeller {
                doc /* 1 号机臂 15x5 CF 碳纤维桨 */
                :>> diameterM = 0.381 { @Origin { level = "L1"; refId = "tmotor_15x5cf"; } }
                :>> pitchM = 0.127;
                :>> massKg = 0.024;
            }
            part <P2> prop2 : Propeller {
                doc /* 2 号机臂 15x5 CF 碳纤维桨 */
                :>> diameterM = 0.381 { @Origin { level = "L1"; refId = "tmotor_15x5cf"; } }
                :>> pitchM = 0.127;
                :>> massKg = 0.024;
            }
            part <P3> prop3 : Propeller {
                doc /* 3 号机臂 15x5 CF 碳纤维桨 */
                :>> diameterM = 0.381 { @Origin { level = "L1"; refId = "tmotor_15x5cf"; } }
                :>> pitchM = 0.127;
                :>> massKg = 0.024;
            }
            part <P4> prop4 : Propeller {
                doc /* 4 号机臂 15x5 CF 碳纤维桨 */
                :>> diameterM = 0.381 { @Origin { level = "L1"; refId = "tmotor_15x5cf"; } }
                :>> pitchM = 0.127;
                :>> massKg = 0.024;
            }
            part <P5> prop5 : Propeller {
                doc /* 5 号机臂 15x5 CF 碳纤维桨 */
                :>> diameterM = 0.381 { @Origin { level = "L1"; refId = "tmotor_15x5cf"; } }
                :>> pitchM = 0.127;
                :>> massKg = 0.024;
            }
            part <P6> prop6 : Propeller {
                doc /* 6 号机臂 15x5 CF 碳纤维桨 */
                :>> diameterM = 0.381 { @Origin { level = "L1"; refId = "tmotor_15x5cf"; } }
                :>> pitchM = 0.127;
                :>> massKg = 0.024;
            }

            interface <IF01> batToPdb : PowerBusInterface connect battery.pwrOut to pdb.batIn;
            interface <IF02> pdbToFc : LogicSupplyInterface connect pdb.becFcOut to fc.v5In;
            interface <IF03> pdbToGnss : LogicSupplyInterface connect pdb.becNavOut to gnss.v5In;
            interface <IF04> pdbToRadio : LogicSupplyInterface connect pdb.becRadioOut to radio.v5In;
            interface <IF05> pdbToGimbal : AuxSupplyInterface connect pdb.auxPayloadOut to gimbal.v12In;
            interface <IF06> gnssToFc : DataLinkInterface connect gnss.navOut to fc.gpsIn;
            interface <IF07> radioToFc : DataLinkInterface connect radio.linkOut to fc.radioIn;
            interface <IF08> fcToGimbal : DataLinkInterface connect fc.gimbalCmdOut to gimbal.cmdIn;
            interface <IF09> gimbalToFrame : MechMountInterface connect gimbal.mountOut to airframe.payloadMount;

            interface <IF11> pdbToEsc1 : PowerBusInterface connect pdb.esc1Out to esc1.pwrIn;
            interface <IF12> pdbToEsc2 : PowerBusInterface connect pdb.esc2Out to esc2.pwrIn;
            interface <IF13> pdbToEsc3 : PowerBusInterface connect pdb.esc3Out to esc3.pwrIn;
            interface <IF14> pdbToEsc4 : PowerBusInterface connect pdb.esc4Out to esc4.pwrIn;
            interface <IF15> pdbToEsc5 : PowerBusInterface connect pdb.esc5Out to esc5.pwrIn;
            interface <IF16> pdbToEsc6 : PowerBusInterface connect pdb.esc6Out to esc6.pwrIn;

            interface <IF21> fcToEsc1 : ControlSignalInterface connect fc.pwm1Out to esc1.pwmIn;
            interface <IF22> fcToEsc2 : ControlSignalInterface connect fc.pwm2Out to esc2.pwmIn;
            interface <IF23> fcToEsc3 : ControlSignalInterface connect fc.pwm3Out to esc3.pwmIn;
            interface <IF24> fcToEsc4 : ControlSignalInterface connect fc.pwm4Out to esc4.pwmIn;
            interface <IF25> fcToEsc5 : ControlSignalInterface connect fc.pwm5Out to esc5.pwmIn;
            interface <IF26> fcToEsc6 : ControlSignalInterface connect fc.pwm6Out to esc6.pwmIn;

            interface <IF31> esc1ToM1 : PowerBusInterface connect esc1.phaseOut to motor1.phaseIn;
            interface <IF32> esc2ToM2 : PowerBusInterface connect esc2.phaseOut to motor2.phaseIn;
            interface <IF33> esc3ToM3 : PowerBusInterface connect esc3.phaseOut to motor3.phaseIn;
            interface <IF34> esc4ToM4 : PowerBusInterface connect esc4.phaseOut to motor4.phaseIn;
            interface <IF35> esc5ToM5 : PowerBusInterface connect esc5.phaseOut to motor5.phaseIn;
            interface <IF36> esc6ToM6 : PowerBusInterface connect esc6.phaseOut to motor6.phaseIn;

            interface <IF41> m1ToP1 : MechMountInterface connect motor1.shaftOut to prop1.hubIn;
            interface <IF42> m2ToP2 : MechMountInterface connect motor2.shaftOut to prop2.hubIn;
            interface <IF43> m3ToP3 : MechMountInterface connect motor3.shaftOut to prop3.hubIn;
            interface <IF44> m4ToP4 : MechMountInterface connect motor4.shaftOut to prop4.hubIn;
            interface <IF45> m5ToP5 : MechMountInterface connect motor5.shaftOut to prop5.hubIn;
            interface <IF46> m6ToP6 : MechMountInterface connect motor6.shaftOut to prop6.hubIn;

            interface <IF51> p1ToFrame : MechMountInterface connect prop1.thrustOut to airframe.arm1Mount;
            interface <IF52> p2ToFrame : MechMountInterface connect prop2.thrustOut to airframe.arm2Mount;
            interface <IF53> p3ToFrame : MechMountInterface connect prop3.thrustOut to airframe.arm3Mount;
            interface <IF54> p4ToFrame : MechMountInterface connect prop4.thrustOut to airframe.arm4Mount;
            interface <IF55> p5ToFrame : MechMountInterface connect prop5.thrustOut to airframe.arm5Mount;
            interface <IF56> p6ToFrame : MechMountInterface connect prop6.thrustOut to airframe.arm6Mount;

            flow <FL01> of DCBusPower from battery.pwrOut.pwr to pdb.batIn.pwr;
            flow <FL02> of Regulated5V from pdb.becFcOut.v5 to fc.v5In.v5;
            flow <FL03> of Regulated5V from pdb.becNavOut.v5 to gnss.v5In.v5;
            flow <FL04> of Regulated5V from pdb.becRadioOut.v5 to radio.v5In.v5;
            flow <FL05> of Regulated12V from pdb.auxPayloadOut.v12 to gimbal.v12In.v12;
            flow <FL06> of TelemetryData from gnss.navOut.msg to fc.gpsIn.msg;
            flow <FL07> of TelemetryData from radio.linkOut.msg to fc.radioIn.msg;
            flow <FL08> of TelemetryData from fc.gimbalCmdOut.msg to gimbal.cmdIn.msg;

            flow <FL11> of DCBusPower from pdb.esc1Out.pwr to esc1.pwrIn.pwr;
            flow <FL12> of DCBusPower from pdb.esc2Out.pwr to esc2.pwrIn.pwr;
            flow <FL13> of DCBusPower from pdb.esc3Out.pwr to esc3.pwrIn.pwr;
            flow <FL14> of DCBusPower from pdb.esc4Out.pwr to esc4.pwrIn.pwr;
            flow <FL15> of DCBusPower from pdb.esc5Out.pwr to esc5.pwrIn.pwr;
            flow <FL16> of DCBusPower from pdb.esc6Out.pwr to esc6.pwrIn.pwr;

            flow <FL21> of PwmSignal from fc.pwm1Out.cmd to esc1.pwmIn.cmd;
            flow <FL22> of PwmSignal from fc.pwm2Out.cmd to esc2.pwmIn.cmd;
            flow <FL23> of PwmSignal from fc.pwm3Out.cmd to esc3.pwmIn.cmd;
            flow <FL24> of PwmSignal from fc.pwm4Out.cmd to esc4.pwmIn.cmd;
            flow <FL25> of PwmSignal from fc.pwm5Out.cmd to esc5.pwmIn.cmd;
            flow <FL26> of PwmSignal from fc.pwm6Out.cmd to esc6.pwmIn.cmd;

            flow <FL31> of DCBusPower from esc1.phaseOut.pwr to motor1.phaseIn.pwr;
            flow <FL32> of DCBusPower from esc2.phaseOut.pwr to motor2.phaseIn.pwr;
            flow <FL33> of DCBusPower from esc3.phaseOut.pwr to motor3.phaseIn.pwr;
            flow <FL34> of DCBusPower from esc4.phaseOut.pwr to motor4.phaseIn.pwr;
            flow <FL35> of DCBusPower from esc5.phaseOut.pwr to motor5.phaseIn.pwr;
            flow <FL36> of DCBusPower from esc6.phaseOut.pwr to motor6.phaseIn.pwr;

            flow <FL41> of RotorForce from prop1.thrustOut.force to airframe.arm1Mount.force;
            flow <FL42> of RotorForce from prop2.thrustOut.force to airframe.arm2Mount.force;
            flow <FL43> of RotorForce from prop3.thrustOut.force to airframe.arm3Mount.force;
            flow <FL44> of RotorForce from prop4.thrustOut.force to airframe.arm4Mount.force;
            flow <FL45> of RotorForce from prop5.thrustOut.force to airframe.arm5Mount.force;
            flow <FL46> of RotorForce from prop6.thrustOut.force to airframe.arm6Mount.force;
        }
    }

    package Requirements {
        private import Library::*;
        private import Vehicle::*;

        requirement def <R1> ThrustWeightRatioReq {
            doc /* 满载静态推重比不低于 2.0 */
            @JudgeBinding { metricKey = "propulsion.twr"; unitScale = 1.0; autoVerifiable = true; }
            subject uav : HexacopterX6;
            attribute twr : Real;
            require constraint { twr >= 2.0 }
        }
        requirement def <R2> LandingSocReq {
            doc /* 落地剩余电量 SOC 不低于 20% */
            @JudgeBinding { metricKey = "battery.soc_end"; unitScale = 1.0; autoVerifiable = true; }
            subject uav : HexacopterX6;
            attribute socEnd : Real;
            require constraint { socEnd >= 0.20 }
        }
        requirement def <R3> MinBusVoltageReq {
            doc /* 6S 全程母线动态端电压不低于 21.0 V */
            @JudgeBinding { metricKey = "battery.v_bus_min"; unitScale = 1.0; autoVerifiable = true; }
            subject uav : HexacopterX6;
            attribute vBusMin : Real;
            require constraint { vBusMin >= 21.0 }
        }
        requirement def <R4> MaxEscCurrentReq {
            doc /* 单路电调电流不超过 40.0 A */
            @JudgeBinding { metricKey = "esc.i_max_a"; unitScale = 1.0; autoVerifiable = true; }
            subject uav : HexacopterX6;
            attribute iEscMax : Real;
            require constraint { iEscMax <= 40.0 }
        }
        requirement def <R5> TipClearanceReq {
            doc /* 六旋翼相邻桨尖安全间隙大于 0 m */
            @JudgeBinding { metricKey = "geometry.tip_clearance_m"; unitScale = 1.0; autoVerifiable = true; }
            subject uav : HexacopterX6;
            attribute tipClearanceM : Real;
            require constraint { tipClearanceM > 0.0 }
        }
        requirement def <R6> MaxTakeoffMassReq {
            doc /* 最大起飞总重不超过 6.50 kg */
            @JudgeBinding { metricKey = "mass.mtow_kg"; unitScale = 1.0; autoVerifiable = true; }
            subject uav : HexacopterX6;
            attribute mtowKg : Real;
            require constraint { mtowKg <= 6.50 }
        }

        part uav : HexacopterX6;
        requirement r1 : ThrustWeightRatioReq;
        requirement r2 : LandingSocReq;
        requirement r3 : MinBusVoltageReq;
        requirement r4 : MaxEscCurrentReq;
        requirement r5 : TipClearanceReq;
        requirement r6 : MaxTakeoffMassReq;
        satisfy r1 by uav;
        satisfy r2 by uav;
        satisfy r3 by uav;
        satisfy r4 by uav;
        satisfy r5 by uav;
        satisfy r6 by uav;

        verification def SimulationJudge {
            subject uav : HexacopterX6;
            objective {
                verify r1;
                verify r2;
                verify r3;
                verify r4;
                verify r5;
                verify r6;
            }
        }
    }
}
