"""Pure B560 MAT and task evidence reader, with no process or historic authority.

Copied narrowly from the authorized manual case's modify/
b560-lift15-20261119/run_lift15.py. Source SHA256: 889ebf792c09c76ff080384f81e240c05e8aa193df99938571638027e5f728c8
The copied reader does not import or execute the historic runner. Product-side
expected mass and geometry are provided by the newly confirmed candidate.
"""
import math
import re
import struct
import numpy as np
from scipy.io import loadmat
from scipy.io.matlab import MatReadError

GUARDS = ('bodyTerrainGuard', 'driveTerrainGuard', 'bracketTerrainGuard',
          'driveNoseGuard', 'bracketNoseGuard', 'armClearanceMargin')

STATE = ('x', 'z', 'v', 'vz', 'psi', 'theta', 'L', 'Ldot', 'L_target', 'theta_target',
         'omega_arm', 'T_arm', 'F_tel', 'P_tel', 'allExited', 'stopReason', 'rollback',
         'controllerState', 'armTerrainGuard', 'armWheelGuard', 'noseMainGuard',
         *GUARDS, *(f'{name}[{i}]' for name in ('completedStep', 'actualFz', 'cx', 'cz', 'T', 'desiredSpeed')
                    for i in range(1, 4)))

INITIAL_MARKER = '__SWINGARM_INITIAL_ACTUAL__='

def read_receipt(log):
    receipts = [line.partition(INITIAL_MARKER)[2] for line in log.splitlines()
                if INITIAL_MARKER in line]
    numeric = {}
    if len(receipts) != 1:
        return numeric
    for pair in receipts[0].split(','):
        name, _, value = pair.partition('=')
        value = {'true': '1', 'false': '0'}.get(value.strip(), value.strip())
        try:
            number = float(value)
        except ValueError:
            continue
        if math.isfinite(number):
            numeric[name.strip()] = number
    return numeric

def matlab_names(matrix):
    if matrix.dtype.kind in 'US':
        return [''.join(value or '\x00' for value in row).rstrip('\x00 ') for row in matrix]
    return [''.join(chr(int(value)) for value in row).rstrip('\x00 ') for row in matrix]

class Trajectory:
    def __init__(self, path=None, *, data=None):
        if data is None:
            data = loadmat(path, chars_as_strings=False, mat_dtype=False)
        aclass = data['Aclass']
        if aclass.shape[0] == 4 and 'binNormal' in matlab_names(aclass):
            transposed = False
        elif (aclass.shape[0] == 4 and 'binTrans' in matlab_names(aclass)
              or aclass.shape[1] == 4 and 'binTrans' in matlab_names(aclass.T)):
            transposed = True
        else:
            raise ValueError(f'unrecognized MAT format {aclass.shape}')
        self.parameters = data['data_1'] if transposed else data['data_1'].T
        self.trajectories = data['data_2'] if transposed else data['data_2'].T
        name_matrix = data['name'].T if transposed else data['name']
        names = matlab_names(name_matrix)
        rows = data['dataInfo'].T if transposed else data['dataInfo']
        if len(names) != len(rows):
            raise ValueError('MAT name and dataInfo lengths differ')
        self.variables = dict(zip(names, rows, strict=True))
        self.time = self.values('time')
        if self.time.size == 0:
            raise ValueError('MAT output has no trajectory samples')

    def values(self, name):
        block, signed_index, *_ = self.variables[name]
        index = abs(int(signed_index)) - 1
        sign = 1 if signed_index > 0 else -1
        if block == 1:
            return np.full(self.trajectories.shape[1], sign * self.parameters[index, 0])
        if block in (0, 2):
            return sign * self.trajectories[index, :]
        raise ValueError(f'{name} uses unexpected MAT data block {block}')

def live_trajectory(path):
    """Read only fully written columns while the MATv4 header is still open."""
    arrays = {}
    dtypes = ('<f8', '<f4', '<i4', '<i2', '<u2', 'u1')
    with path.open('rb') as stream:
        while header := stream.read(20):
            if len(header) != 20:
                break
            mopt, rows, columns, imaginary, name_length = struct.unpack('<5i', header)
            if not (0 <= mopt < 60 and rows > 0 and 0 < name_length <= 100 and imaginary == 0):
                raise ValueError('unexpected streaming MATv4 header')
            name = stream.read(name_length).rstrip(b'\0').decode('ascii')
            dtype = np.dtype(dtypes[mopt // 10])
            if name == 'data_2':
                body = stream.read()
                stride = rows * dtype.itemsize
                complete = len(body) // stride
                arrays[name] = np.frombuffer(body, dtype=dtype, count=complete * rows).reshape((rows, complete), order='F')
                return Trajectory(data=arrays)
            body = stream.read(rows * columns * dtype.itemsize)
            arrays[name] = np.frombuffer(body, dtype=dtype).reshape((rows, columns), order='F')
    raise ValueError('trajectory data block has not been written')

def number(value):
    return float(value) if math.isfinite(value) else None

def extrema(values, times):
    valid = np.flatnonzero(np.isfinite(values))
    if not valid.size:
        return None
    least = valid[np.argmin(values[valid])]
    most = valid[np.argmax(values[valid])]
    return dict(min=number(values[least]), min_at_s=number(times[least]),
                max=number(values[most]), max_at_s=number(times[most]))

def first_time(condition, times):
    positions = np.flatnonzero(condition)
    return number(times[positions[0]]) if positions.size else None

def switches(values, times):
    positions = np.flatnonzero(np.r_[True, values[1:] != values[:-1]])
    return [{'value': number(values[i]), 'sample_time_s': number(times[i])} for i in positions]

def inspect_result(trajectory, way, expected, receipt):
    times = trajectory.time
    fields = STATE + (('phase', 'stowedReady', 'stowedStarted', 'stowedPhase') if way == 'down'
                      else ('bodyEntityDistance', 'bodyDiagnosticGuard'))
    values = {name: trajectory.values(name) for name in fields if name in trajectory.variables}
    missing = sorted(set(fields) - set(values))
    finite = np.isfinite(times)
    for vector in values.values():
        finite &= np.isfinite(vector)
    intervals = np.diff(times)
    from_mat = {name: number(trajectory.values(name)[0]) for name in expected
                if name in trajectory.variables}
    actual = {**receipt, **{key: value for key, value in from_mat.items() if value is not None}}
    mismatches = {}
    for name, target in expected.items():
        for label, evidence in (('bound', actual), ('MAT', from_mat), ('initial_log', receipt)):
            if name not in evidence and label != 'bound':
                continue
            measured = evidence.get(name)
            if measured is None or not math.isclose(measured, target, abs_tol=1e-10, rel_tol=0):
                mismatches[f'{label}:{name}'] = dict(expected=target, actual=measured)
    initial = {name: number(vector[0]) for name, vector in values.items()}
    for key, target in (('time', 0), ('x', expected['x0']), ('z', expected['z0']), ('psi', 0), ('v', 0)):
        measured = number(times[0]) if key == 'time' else initial.get(key)
        if measured is None or not math.isclose(measured, target, abs_tol=1e-9, rel_tol=0):
            mismatches[f'initial_state:{key}'] = dict(expected=target, actual=measured)
    body_guard = 'bodyDiagnosticGuard' if way == 'up' else 'bodyTerrainGuard'
    if 'bodyTerrainGuard' in values:
        distance = values.get('bodyEntityDistance', values['bodyTerrainGuard'] + expected['clearance'])
        initial['body_entity_distance_m'] = number(distance[0])
        expected_distance = .18 + expected['core_z'] - .04
        if initial['body_entity_distance_m'] is None or not math.isclose(
            initial['body_entity_distance_m'], expected_distance, abs_tol=1e-9, rel_tol=0
        ):
            mismatches['initial_state:body_entity_distance_m'] = dict(
                expected=expected_distance, actual=initial['body_entity_distance_m'])
    else:
        distance = np.full(times.shape, np.nan)
    final = {name: number(vector[-1]) for name, vector in values.items()}
    changes = {name: switches(values[name], times) for name in (
        'completedStep[1]', 'completedStep[2]', 'completedStep[3]', 'allExited', 'stopReason',
        'rollback', 'controllerState', 'phase', 'stowedReady', 'stowedStarted', 'stowedPhase')
        if name in values}
    minimums = {name: extrema(values[name], times) for name in (*GUARDS, body_guard)
                if name in values}
    return dict(mat_variables=list(trajectory.variables), missing_key_trajectories=missing,
                samples=len(times), start_model_time_s=number(times[0]), end_model_time_s=number(times[-1]),
                monotone_sample_time=bool(np.all(intervals >= 0)), finite_key_samples=bool(finite.all()),
                adjacent_duplicate_time_samples=int((intervals == 0).sum()),
                off_5ms_grid_samples=int((np.abs(times / .005 - np.round(times / .005)) > 1e-6).sum()),
                nonfinite_samples=int((~finite).sum()), initial_runtime_receipt=receipt,
                parameter_readback=actual, parameter_readback_mat=from_mat, binding_mismatches=mismatches,
                initial=initial, final=final, sampled_events=changes,
                six_clearance_guard_extrema={name: minimums[name] for name in GUARDS if name in minimums},
                other_guard_extrema={name: extrema(values[name], times) for name in
                                     ('armTerrainGuard', 'armWheelGuard', 'noseMainGuard') if name in values},
                sampled_body_entity_distance_m=extrema(distance, times),
                sampled_body_clearance_above_15mm_m=minimums.get(body_guard),
                first_sample_below_design_body_clearance_s=first_time(distance < .015, times),
                first_sample_below_body_assert_tolerance_s=first_time(distance < .015 - 1e-5, times),
                **task_evidence(values, times, way, expected['exit_line']))

def task_evidence(values, times, way, exit_line):
    nan = np.full(times.shape, np.nan)
    counts = [values.get(f'completedStep[{i}]', nan) for i in range(1, 4)]
    nose_fz = values.get('actualFz[1]', nan)
    nose_t = values.get('T[1]', nan)
    pitch = values.get('psi', nan)
    front_fz = values.get('actualFz[2]', nan)
    rear_fz = values.get('actualFz[3]', nan)
    fw, rw = (values.get(f'cx[{i}]', nan) for i in (2, 3))
    main_wheels = {str(i): [first_time(counts[i - 1] >= step, times) for step in range(1, 5)]
                   for i in (2, 3)}
    first_front, first_rear = (main_wheels[str(i)][0] for i in (2, 3))
    expected_counts = [0, 4, 4] if way == 'down' else [4, 4, 4]
    completion = (values.get('allExited', nan) > .5) & (values.get('stopReason', nan) == 0)
    for series, target in zip(counts, expected_counts):
        completion &= series == target
    if way == 'down':
        completion &= values.get('stowedReady', nan) > .5
    forward_exit = bool(fw[-1] - .18 > exit_line + .5 and rw[-1] - .18 > exit_line + .5)
    stow_ready = first_time(values.get('stowedReady', nan) > .5, times)
    stow_latched = first_time(values.get('stowedStarted', nan) > .5, times)
    drive_command = first_time((values.get('desiredSpeed[2]', nan) > 1e-6)
                               | (values.get('desiredSpeed[3]', nan) > 1e-6), times)
    return dict(completed_step_counts=[number(count[-1]) for count in counts],
                first_complete_sample_s=first_time(completion, times),
                first_main_wheel_step_completion_s=main_wheels,
                first_main_wheel_center_drop_20mm_s={str(i): first_time(
                    values.get(f'cz[{i}]', nan) < values.get(f'cz[{i}]', nan)[0] - .020, times) for i in (2, 3)},
                front_first=bool(first_front is not None and first_rear is not None and first_front < first_rear),
                sampled_positive_facing=bool(np.all(np.cos(pitch) > 0)),
                sampled_front_ahead_of_rear=bool(np.all(fw > rw)), forward_exit=forward_exit,
                final_task_completion=bool(completion[-1]),
                first_stow_ready_sample_s=stow_ready, first_stow_latched_sample_s=stow_latched,
                first_positive_main_drive_command_sample_s=drive_command,
                sampled_stow_latched_before_main_drive=(bool(stow_latched <= drive_command)
                                                        if stow_latched is not None and drive_command is not None
                                                        else None),
                x_m=extrema(values.get('x', nan), times), velocity_m_per_s=extrema(values.get('v', nan), times),
                pitch_rad=extrema(pitch, times),
                main_front_load_n=extrema(front_fz, times), main_rear_load_n=extrema(rear_fz, times),
                main_total_load_n=extrema(front_fz + rear_fz, times),
                nose_fz_n=extrema(nose_fz, times), nose_t_nm=extrema(nose_t, times),
                max_abs_nose_fz_n=number(np.max(np.abs(nose_fz))),
                max_abs_nose_t_nm=number(np.max(np.abs(nose_t))),
                first_nose_load_above_1e_6_n_s=first_time(np.abs(nose_fz) > 1e-6, times),
                nose_and_actuator_extrema={name: extrema(values[name], times) for name in (
                    'theta', 'L', 'L_target', 'theta_target', 'T_arm', 'F_tel', 'P_tel', 'Ldot', 'omega_arm')
                    if name in values})

def identify_log(log):
    lines = log.splitlines()
    assertion_seen = any(re.search(r'assertion has been violated|assertion triggered|assertion failed',
                                  line, flags=re.I) for line in lines)
    physical = [line.strip() for line in lines if INITIAL_MARKER not in line and re.search(
        r'PHYSICAL_|NEW_ASSEMBLY_DESIGN_CLEARANCE_VIOLATION|BODY_.*CLEARANCE.*(?:STOP|VIOLATION)|'
        r'INVALID_(?:WHEEL_CENTER_INSIDE_SOLID|EXCESS_CONTACT_COMPRESSION)|ACTIVE_CONTACT_OVERFLOW', line)]
    relevant = [line.strip() for line in lines if re.search(
        r'assert|violat|error|success|terminated|failure|failed|state events|time events|chatter', line, flags=re.I)
        and INITIAL_MARKER not in line]
    solver_error = any(re.search(r'\|\s*(?:error|fatal)\s*\||simulation execution failed|'
                                 r'DAS(SL|RT).*failed|integrator.*failed', line, flags=re.I) for line in lines)
    return dict(assertion_seen=assertion_seen or bool(physical), physical_assert_lines=physical,
                solver_error=solver_error, relevant_lines=relevant[-40:])

def outcome(meta, result, log):
    if result.get('binding_mismatches'):
        return 'BINDING_MISMATCH'
    last = result.get('final', {})
    if 'binding_mismatches' in result and (log['physical_assert_lines']
        or last.get('stopReason') not in (None, 0) or last.get('controllerState') == 9):
        return 'PHYSICAL_PROTECTION_STOP'
    if meta['process'].get('timeout'):
        return 'PROCESS_TIMEOUT'
    if 'binding_mismatches' not in result:
        return 'TOOL_RESULT_UNAVAILABLE'
    if log['assertion_seen'] or log['solver_error'] or meta['process'].get('returncode') != 0:
        return 'TOOL_OR_OTHER_ASSERT_FAILURE'
    if result['missing_key_trajectories'] or not result['monotone_sample_time']:
        return 'TOOL_EVIDENCE_INCOMPLETE'
    if not result['finite_key_samples']:
        return 'NONFINITE_STATE'
    if not math.isclose(result['end_model_time_s'], meta['settings']['stopTime'], rel_tol=0, abs_tol=1e-6):
        return 'TOOL_INCOMPLETE_MODEL_TIME'
    if result['first_sample_below_body_assert_tolerance_s'] is not None:
        return 'PHYSICAL_CLEARANCE_FAILED'
    if any(guard['min'] < -1e-5 for guard in result['six_clearance_guard_extrema'].values()):
        return 'PHYSICAL_CLEARANCE_FAILED'
    if not result['final_task_completion'] or not result['forward_exit']:
        return 'PHYSICAL_TASK_NOT_COMPLETED'
    if meta['direction'] == 'down' and not all((result['front_first'], result['sampled_positive_facing'],
        result['sampled_front_ahead_of_rear'], result['sampled_stow_latched_before_main_drive'],
        result['max_abs_nose_fz_n'] <= 1e-6,
        result['max_abs_nose_t_nm'] <= 1e-6)):
        return 'PHYSICAL_DOWN_TASK_FAILED'
    return 'PASS'
