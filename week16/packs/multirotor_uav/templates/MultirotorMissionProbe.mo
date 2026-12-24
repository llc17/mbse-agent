model MultirotorMissionProbe
  "V15 M0-a acyclic 3-step inverse-dynamics multirotor mission & battery probe"

  // --- Mode & configuration parameters (Evaluate=false for safe -override batching) ---
  parameter Integer mode = 0 "0 = hover benchmark, 1 = 5-segment mission" annotation(Evaluate=false);
  parameter Integer forward_power_bound = 0 "0 = lower bound, 1 = upper bound" annotation(Evaluate=false);
  parameter Integer n_rotors = 4 annotation(Evaluate=false);

  // --- Aircraft & environment ---
  parameter Real m_total = 1.395 "Total aircraft mass [kg]" annotation(Evaluate=false);
  parameter Real g = 9.80665 "Gravitational acceleration [m/s2]" annotation(Evaluate=false);
  parameter Real rho_air = 1.225 "Air density [kg/m3]" annotation(Evaluate=false);
  parameter Real cd_a = 0.060 "Equivalent flat-plate drag area [m2]" annotation(Evaluate=false);
  parameter Real p_avionics = 8.0 "Steady avionics electrical power [W]" annotation(Evaluate=false);

  // --- Single-rotor L1 static propulsion curve: P(T) = c0 + c1*T + c2*T^1.5 (T in N, c0>=0, c1>=0, c2>0) ---
  parameter Real c0_w = 7.968869 "Curve constant term [W]" annotation(Evaluate=false);
  parameter Real c1_w_per_n = 0.0 "Curve linear term [W/N]" annotation(Evaluate=false);
  parameter Real c2_w_per_n15 = 5.315903 "Curve T^1.5 term [W/N^1.5]" annotation(Evaluate=false);
  parameter Real t_max_ref_n = 13.0624578 "Single-rotor max thrust at v_ref [N]" annotation(Evaluate=false);
  parameter Real v_ref = 16.0 "Bench test reference voltage [V]" annotation(Evaluate=false);
  parameter Real eta_prop_em = 0.65 "Upper-bound incremental prop-EM efficiency [-]" annotation(Evaluate=false);
  parameter Real descent_power_min_ratio = 0.85 "Descent power clamp ratio vs hover [-]" annotation(Evaluate=false);

  // --- Battery equivalent circuit & redlines ---
  parameter Integer n_cells = 4 annotation(Evaluate=false);
  parameter Real c_eff_ah = 4.75 "Effective pack capacity [Ah]" annotation(Evaluate=false);
  parameter Real r_pack = 0.050 "Pack + harness equivalent resistance [Ohm]" annotation(Evaluate=false);
  parameter Real soc_init = 1.0 "Initial SOC [-]" annotation(Evaluate=false);
  parameter Real soc_cutoff = 0.20 "SOC cutoff A [-]" annotation(Evaluate=false);
  parameter Real v_cutoff_cell = 3.50 "Per-cell load voltage cutoff B [V]" annotation(Evaluate=false);
  parameter Real i_esc_max = 20.0 "Single ESC continuous current limit [A]" annotation(Evaluate=false);
  parameter Real i_bat_max = 60.0 "Pack/PDB continuous current limit [A]" annotation(Evaluate=false);
  parameter Real v_extrap_ratio = 0.85 "Calibration voltage extrapolation warning ratio [-]" annotation(Evaluate=false);

  // --- 5-segment mission profile parameters (used when mode == 1) ---
  parameter Real z_cruise = 30.0 "Cruise altitude [m]" annotation(Evaluate=false);
  parameter Real v_climb = 2.5 "Climb speed [m/s]" annotation(Evaluate=false);
  parameter Real v_descent = 1.5 "Descent speed [m/s] (clamped <= 2.0 to avoid VRS)" annotation(Evaluate=false);
  parameter Real range_oneway = 600.0 "One-way horizontal distance [m]" annotation(Evaluate=false);
  parameter Real v_cruise = 8.0 "Horizontal cruise speed [m/s]" annotation(Evaluate=false);
  parameter Real t_hover_target = 180.0 "Target-point hover duration [s]" annotation(Evaluate=false);
  parameter Real a_z_max = 1.5 "Max vertical acceleration [m/s2]" annotation(Evaluate=false);
  parameter Real a_x_max = 2.0 "Max horizontal acceleration [m/s2]" annotation(Evaluate=false);

  // --- Pure helper functions ---
  function ocvCell
    "Frozen L0 1S LiPo piecewise-linear OCV(SOC) curve"
    input Real soc_in;
    output Real v_cell;
  protected
    Real s = min(max(soc_in, 0.0), 1.0);
    Real bp_s[14] = {0.00, 0.05, 0.10, 0.15, 0.20, 0.30, 0.40, 0.50, 0.60, 0.70, 0.80, 0.90, 0.95, 1.00};
    Real bp_v[14] = {3.00, 3.45, 3.61, 3.69, 3.73, 3.77, 3.80, 3.84, 3.87, 3.95, 4.02, 4.11, 4.15, 4.20};
    Integer idx;
    Real frac;
  algorithm
    if s <= bp_s[1] then
      v_cell := bp_v[1];
    elseif s >= bp_s[14] then
      v_cell := bp_v[14];
    else
      v_cell := bp_v[14];
      for i in 1:13 loop
        if s >= bp_s[i] and s <= bp_s[i + 1] then
          frac := (s - bp_s[i]) / (bp_s[i + 1] - bp_s[i]);
          v_cell := bp_v[i] + frac * (bp_v[i + 1] - bp_v[i]);
          break;
        end if;
      end for;
    end if;
  end ocvCell;

  function trapDuration
    "Duration of a 1D rest-to-rest trapezoidal (or triangular) motion"
    input Real dist;
    input Real v_lim;
    input Real a_lim;
    output Real dur;
  protected
    Real d = max(dist, 0.0);
    Real vm = max(v_lim, 1e-6);
    Real am = max(a_lim, 1e-6);
    Real ta;
  algorithm
    if d <= 0.0 then
      dur := 0.0;
    elseif d >= (vm * vm) / am then
      ta := vm / am;
      dur := 2.0 * ta + (d - vm * ta) / vm;
    else
      dur := 2.0 * sqrt(d / am);
    end if;
  end trapDuration;

  function trapEval
    "Evaluate position, velocity, acceleration of 1D rest-to-rest trapezoid at local time tau"
    input Real tau;
    input Real dist;
    input Real v_lim;
    input Real a_lim;
    output Real pos;
    output Real vel;
    output Real acc;
  protected
    Real d = max(dist, 0.0);
    Real vm = max(v_lim, 1e-6);
    Real am = max(a_lim, 1e-6);
    Real ta;
    Real tc;
    Real dur;
    Real td;
  algorithm
    if d <= 0.0 then
      pos := 0.0;
      vel := 0.0;
      acc := 0.0;
    else
      if d >= (vm * vm) / am then
        ta := vm / am;
        tc := (d - vm * ta) / vm;
      else
        ta := sqrt(d / am);
        tc := 0.0;
      end if;
      dur := 2.0 * ta + tc;
      if tau <= 0.0 then
        pos := 0.0;
        vel := 0.0;
        acc := 0.0;
      elseif tau < ta then
        acc := am;
        vel := am * tau;
        pos := 0.5 * am * tau * tau;
      elseif tau < ta + tc then
        acc := 0.0;
        vel := am * ta;
        pos := 0.5 * am * ta * ta + (am * ta) * (tau - ta);
      elseif tau < dur then
        td := dur - tau;
        acc := -am;
        vel := am * td;
        pos := d - 0.5 * am * td * td;
      else
        pos := d;
        vel := 0.0;
        acc := 0.0;
      end if;
    end if;
  end trapEval;

  function evalTrajectory
    "Closed-form C1 trajectory generator for mode=0 (hover) and mode=1 (5-segment mission)"
    input Real t;
    input Integer m;
    input Real zc;
    input Real vc;
    input Real vd;
    input Real rng;
    input Real vx_lim;
    input Real thov;
    input Real az_lim;
    input Real ax_lim;
    output Real x_out;
    output Real z_out;
    output Real vx_out;
    output Real vz_out;
    output Real ax_out;
    output Real az_out;
    output Real t_end_out;
    output Integer phase_out;
  protected
    Real vd_safe = min(max(vd, 0.1), 2.0);
    Real d1;
    Real d2;
    Real d3;
    Real d4;
    Real d5;
    Real t1;
    Real t2;
    Real t3;
    Real t4;
    Real t5;
    Real p_tmp;
    Real v_tmp;
    Real a_tmp;
  algorithm
    if m == 0 then
      // Hover mode: smooth rise to 2.0 m in 4.0 s, then steady hover
      (z_out, vz_out, az_out) := trapEval(t, 2.0, 1.0, 0.5);
      x_out := 0.0;
      vx_out := 0.0;
      ax_out := 0.0;
      t_end_out := 1.0e9;
      phase_out := if t < 4.0 then 1 else 3;
    else
      d1 := trapDuration(zc, vc, az_lim);
      d2 := trapDuration(rng, vx_lim, ax_lim);
      d3 := max(thov, 0.0);
      d4 := d2;
      d5 := trapDuration(zc, vd_safe, az_lim);
      t1 := d1;
      t2 := t1 + d2;
      t3 := t2 + d3;
      t4 := t3 + d4;
      t5 := t4 + d5;
      t_end_out := t5;
      if t < t1 then
        (z_out, vz_out, az_out) := trapEval(t, zc, vc, az_lim);
        x_out := 0.0;
        vx_out := 0.0;
        ax_out := 0.0;
        phase_out := 1;
      elseif t < t2 then
        (x_out, vx_out, ax_out) := trapEval(t - t1, rng, vx_lim, ax_lim);
        z_out := zc;
        vz_out := 0.0;
        az_out := 0.0;
        phase_out := 2;
      elseif t < t3 then
        x_out := rng;
        vx_out := 0.0;
        ax_out := 0.0;
        z_out := zc;
        vz_out := 0.0;
        az_out := 0.0;
        phase_out := 3;
      elseif t < t4 then
        (p_tmp, v_tmp, a_tmp) := trapEval(t - t3, rng, vx_lim, ax_lim);
        x_out := rng - p_tmp;
        vx_out := -v_tmp;
        ax_out := -a_tmp;
        z_out := zc;
        vz_out := 0.0;
        az_out := 0.0;
        phase_out := 4;
      elseif t < t5 then
        (p_tmp, v_tmp, a_tmp) := trapEval(t - t4, zc, vd_safe, az_lim);
        x_out := 0.0;
        vx_out := 0.0;
        ax_out := 0.0;
        z_out := zc - p_tmp;
        vz_out := -v_tmp;
        az_out := -a_tmp;
        phase_out := 5;
      else
        x_out := 0.0;
        vx_out := 0.0;
        ax_out := 0.0;
        z_out := 0.0;
        vz_out := 0.0;
        az_out := 0.0;
        phase_out := 6;
      end if;
    end if;
  end evalTrajectory;

  // --- Step 1 variables: trajectory, thrust, load power (no dependence on v_bus) ---
  Real x_ref;
  Real z_ref;
  Real vx_ref;
  Real vz_ref;
  Real ax_ref;
  Real az_ref;
  Real t_mission_end;
  Integer phase;

  Real fz_req;
  Real fx_req;
  Real f_drag;
  Real t_req;
  Real t_motor;
  Real t_hover_motor;
  Real p_hover_motor;
  Real p_motor_static;
  Real p_drag;
  Real p_climb;
  Real p_kin;
  Real p_upper_extra_motor;
  Real p_motor_raw;
  Real p_elec_motor;
  Real p_load;

  // --- Step 2 variables: battery equivalent circuit & energy/coulomb states ---
  Real soc(start = soc_init, fixed = true);
  Real e_ocv_j(start = 0.0, fixed = true);
  Real e_load_j(start = 0.0, fixed = true);
  Real e_int_j(start = 0.0, fixed = true);
  Real e_pload_j(start = 0.0, fixed = true);
  Real q_discharged_as(start = 0.0, fixed = true);

  Real v_oc;
  Real delta;
  Real i_pack;
  Real v_bus;

  // --- Step 3 variables: post-hoc explicit redlines & latched flags (initialized via initial equation) ---
  Real t_max_avail;
  Real i_esc;
  discrete Boolean voltage_collapsed(start = false);
  discrete Boolean thrust_saturated(start = false);
  discrete Boolean esc_overcurrent(start = false);
  discrete Boolean undervoltage(start = false);
  discrete Boolean c_rate_exceeded(start = false);
  discrete Boolean voltage_extrapolation_warn(start = false);
  discrete Real t_soc_cutoff(start = -1.0);
  discrete Real t_v_cutoff(start = -1.0);

initial equation
  voltage_collapsed = (delta <= 1.0e-3);
  thrust_saturated = (t_motor > t_max_avail);
  esc_overcurrent = (i_esc > i_esc_max);
  undervoltage = (v_bus < n_cells * v_cutoff_cell);
  c_rate_exceeded = (i_pack > i_bat_max);
  voltage_extrapolation_warn = (v_bus < v_extrap_ratio * v_ref);
  t_soc_cutoff = if soc <= soc_cutoff then time else -1.0;
  t_v_cutoff = if v_bus <= n_cells * v_cutoff_cell then time else -1.0;

equation
  // === Step 1: Explicit inverse dynamics (no v_bus feedback) ===
  (x_ref, z_ref, vx_ref, vz_ref, ax_ref, az_ref, t_mission_end, phase) =
    evalTrajectory(time, mode, z_cruise, v_climb, v_descent, range_oneway, v_cruise, t_hover_target, a_z_max, a_x_max);

  fz_req = max(m_total * (g + az_ref), 0.0);
  f_drag = 0.5 * rho_air * cd_a * vx_ref * abs(vx_ref);
  fx_req = f_drag + m_total * ax_ref;
  t_req = sqrt(fx_req * fx_req + fz_req * fz_req);
  t_motor = t_req / n_rotors;

  t_hover_motor = (m_total * g) / n_rotors;
  p_hover_motor = c0_w + c1_w_per_n * t_hover_motor + c2_w_per_n15 * (t_hover_motor ^ 1.5);
  p_motor_static = c0_w + c1_w_per_n * t_motor + c2_w_per_n15 * (t_motor ^ 1.5);

  p_drag = abs(f_drag * vx_ref);
  p_climb = max(m_total * g * vz_ref, 0.0);
  p_kin = max(m_total * (vx_ref * ax_ref + vz_ref * az_ref), 0.0);
  p_upper_extra_motor = (p_drag + p_climb + p_kin) / (n_rotors * eta_prop_em);

  p_motor_raw = if forward_power_bound == 1 then (p_motor_static + p_upper_extra_motor) else p_motor_static;
  // Descent no-regen lower clamp
  p_elec_motor = max(p_motor_raw, descent_power_min_ratio * p_hover_motor);
  p_load = n_rotors * p_elec_motor + p_avionics;

  // === Step 2: Battery equivalent circuit closed-form solution ===
  v_oc = n_cells * ocvCell(soc);
  delta = v_oc * v_oc - 4.0 * r_pack * p_load;

  // Explicit voltage collapse termination at bifurcation boundary (delta <= 1e-3 avoids
  // DASSL 1/(2*sqrt(delta)) Jacobian singularity while NEVER masking collapse or continuing)
  when delta <= 1.0e-3 then
    voltage_collapsed = true;
    terminate("Battery voltage collapse (delta <= 1e-3 bifurcation boundary)");
  end when;
  when voltage_collapsed and time > 0.0 then
    terminate("Battery voltage collapse active at t=0 (delta <= 1e-3 bifurcation boundary)");
  end when;

  // Guard sqrt domain with max(delta, 0.0) solely against DASKR pre-event trial-step NaN across
  // discontinuous power jumps (e.g. descent deceleration stepping delta from >0 to <0);
  // voltage collapse is NEVER masked because ``when delta <= 1.0e-3`` terminates immediately.
  i_pack = if delta > 1.0e-6 then (v_oc - sqrt(max(delta, 0.0))) / (2.0 * r_pack) else v_oc / (2.0 * r_pack);
  v_bus = v_oc - i_pack * r_pack;

  der(soc) = -i_pack / (3600.0 * c_eff_ah);
  der(e_ocv_j) = v_oc * i_pack;
  der(e_load_j) = v_bus * i_pack;
  der(e_int_j) = i_pack * i_pack * r_pack;
  der(e_pload_j) = p_load;
  der(q_discharged_as) = i_pack;

  // Hover dual cutoff timestamp capture & safe simulation stop
  when soc <= soc_cutoff and pre(t_soc_cutoff) < 0.0 then
    t_soc_cutoff = time;
  end when;
  when v_bus <= n_cells * v_cutoff_cell and pre(t_v_cutoff) < 0.0 then
    t_v_cutoff = time;
  end when;
  when mode == 0 and soc <= 0.04 then
    terminate("Hover probe completed past both cutoffs");
  end when;
  when mode == 1 and time >= t_mission_end then
    terminate("5-segment mission completed");
  end when;
  when soc <= 0.0 then
    terminate("Battery fully depleted (SOC <= 0)");
  end when;

  // === Step 3: Post-hoc explicit redlines (no feedback loop) ===
  t_max_avail = t_max_ref_n * (v_bus / v_ref) ^ 2;
  i_esc = p_elec_motor / max(v_bus, 0.1);

  when t_motor > t_max_avail then
    thrust_saturated = true;
  end when;
  when i_esc > i_esc_max then
    esc_overcurrent = true;
  end when;
  when v_bus < n_cells * v_cutoff_cell then
    undervoltage = true;
  end when;
  when i_pack > i_bat_max then
    c_rate_exceeded = true;
  end when;
  when v_bus < v_extrap_ratio * v_ref then
    voltage_extrapolation_warn = true;
  end when;

end MultirotorMissionProbe;
