package MultirotorUAV_FastFallback {
    doc /* V15 M0-b 快路径备选样板：使用多类 port def + connection connect + 元数据流标记（不含 interface/item/flow） */
    private import ScalarValues::*;

    package Library {
        metadata def Locked { attribute source : String; }
        metadata def Origin { attribute level : String; attribute refId : String; }
        metadata def Equivalent { attribute members : String; attribute count : Integer; attribute note : String; }
        metadata def BackendHint { attribute backend : String; }
        metadata def FlowMeta { attribute domain : String; attribute medium : String; attribute direction : String; }
        metadata def JudgeBinding { attribute metricKey : String; attribute unitScale : Real; attribute autoVerifiable : Boolean; }

        port def PowerPort;
        port def SignalPort;
        port def MechPort;

        connection def PowerBusConn { end port src : PowerPort; end port dst : PowerPort; }
        connection def SignalConn { end port src : SignalPort; end port dst : SignalPort; }
        connection def MechMountConn { end port src : MechPort; end port dst : MechPort; }

        part def Airframe {
            attribute dryMassKg : Real = 0.782;
            attribute wheelbaseM : Real = 0.480;
            attribute cdAreaM2 : Real = 0.060;
            port armMount : MechPort;
        }
        part def BatteryPack {
            attribute cells : Integer = 4;
            attribute capacityAh : Real = 5.0;
            attribute massKg : Real = 0.480;
            attribute rPackOhm : Real = 0.050;
            port pwrOut : PowerPort;
        }
        part def PowerDistributionBoard {
            attribute contCurrentMaxA : Real = 60.0;
            attribute massKg : Real = 0.045;
            port batIn : PowerPort;
            port escOut : PowerPort;
            port bec5vOut : PowerPort;
        }
        part def FlightController {
            attribute avionicsPowerW : Real = 8.0;
            attribute massKg : Real = 0.088;
            port v5In : PowerPort;
            port pwmOut : SignalPort;
        }
        part def ElectronicSpeedController {
            attribute contCurrentMaxA : Real = 20.0;
            attribute massKg : Real = 0.021;
            port pwrIn : PowerPort;
            port pwmIn : SignalPort;
            port phaseOut : PowerPort;
        }
        part def BrushlessMotor {
            attribute kv : Real = 920.0;
            attribute maxPowerW : Real = 272.0;
            attribute massKg : Real = 0.064;
            port phaseIn : PowerPort;
            port shaftOut : MechPort;
        }
        part def Propeller {
            attribute diameterM : Real = 0.254;
            attribute pitchM : Real = 0.1143;
            attribute massKg : Real = 0.013;
            port hubIn : MechPort;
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
                :>> dryMassKg = 0.782 { @Origin { level = "L1"; refId = "holybro_s500_v2"; } }
                :>> wheelbaseM = 0.480 { @Locked { source = "kit"; } }
                :>> cdAreaM2 = 0.060;
            }
            part <U2> battery : BatteryPack {
                :>> cells = 4;
                :>> capacityAh = 5.0 { @Locked { source = "user"; } }
                :>> massKg = 0.480;
                :>> rPackOhm = 0.050;
            }
            part <U3> pdb : PowerDistributionBoard {
                :>> contCurrentMaxA = 60.0;
                :>> massKg = 0.045;
            }
            part <U4> fc : FlightController {
                :>> avionicsPowerW = 8.0;
                :>> massKg = 0.088;
            }
            part <U5> escGroup : ElectronicSpeedController {
                @Equivalent { members = "ESC1..4"; count = 4; note = "四旋翼对称等效"; }
                :>> contCurrentMaxA = 20.0;
                :>> massKg = 0.021;
            }
            part <U6> motorGroup : BrushlessMotor {
                @Equivalent { members = "M1..4"; count = 4; note = "四旋翼对称等效"; }
                :>> kv = 920.0;
                :>> maxPowerW = 272.0;
                :>> massKg = 0.064;
            }
            part <U7> propGroup : Propeller {
                @Equivalent { members = "P1..4"; count = 4; note = "四旋翼对称等效"; }
                :>> diameterM = 0.254;
                :>> pitchM = 0.1143;
                :>> massKg = 0.013;
            }

            connection <C1> batToPdb : PowerBusConn connect battery.pwrOut to pdb.batIn {
                @FlowMeta { domain = "electrical"; medium = "DCBusPower"; direction = "out_to_in"; }
            }
            connection <C2> pdbToEsc : PowerBusConn connect pdb.escOut to escGroup.pwrIn {
                @FlowMeta { domain = "electrical"; medium = "DCBusPower"; direction = "out_to_in"; }
            }
            connection <C3> pdbToFc : PowerBusConn connect pdb.bec5vOut to fc.v5In {
                @FlowMeta { domain = "electrical"; medium = "Regulated5V"; direction = "out_to_in"; }
            }
            connection <C4> fcToEsc : SignalConn connect fc.pwmOut to escGroup.pwmIn {
                @FlowMeta { domain = "signal"; medium = "PwmSignal"; direction = "out_to_in"; }
            }
            connection <C5> escToMotor : PowerBusConn connect escGroup.phaseOut to motorGroup.phaseIn {
                @FlowMeta { domain = "electrical"; medium = "ThreePhasePower"; direction = "out_to_in"; }
            }
            connection <C6> motorToProp : MechMountConn connect motorGroup.shaftOut to propGroup.hubIn {
                @FlowMeta { domain = "mechanical"; medium = "ShaftTorque"; direction = "out_to_in"; }
            }
            connection <C7> propToFrame : MechMountConn connect propGroup.thrustOut to airframe.armMount {
                @FlowMeta { domain = "mechanical"; medium = "RotorForce"; direction = "out_to_in"; }
            }
        }
    }

    package Requirements {
        private import Library::*;
        private import Vehicle::*;

        requirement def <R1> ThrustWeightRatioReq {
            @JudgeBinding { metricKey = "propulsion.twr"; unitScale = 1.0; autoVerifiable = true; }
            subject uav : QuadrotorS500;
            attribute twr : Real;
            require constraint { twr >= 2.0 }
        }
        requirement def <R2> LandingSocReq {
            @JudgeBinding { metricKey = "battery.soc_end"; unitScale = 1.0; autoVerifiable = true; }
            subject uav : QuadrotorS500;
            attribute socEnd : Real;
            require constraint { socEnd >= 0.20 }
        }
        requirement def <R3> MinBusVoltageReq {
            @JudgeBinding { metricKey = "battery.v_bus_min"; unitScale = 1.0; autoVerifiable = true; }
            subject uav : QuadrotorS500;
            attribute vBusMin : Real;
            require constraint { vBusMin >= 14.0 }
        }
        requirement def <R4> MaxEscCurrentReq {
            @JudgeBinding { metricKey = "esc.i_max_a"; unitScale = 1.0; autoVerifiable = true; }
            subject uav : QuadrotorS500;
            attribute iEscMax : Real;
            require constraint { iEscMax <= 20.0 }
        }
        requirement def <R5> TipClearanceReq {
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
