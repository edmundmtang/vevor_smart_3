"""Smart3 v1.0: SVG -> compensated HPGL -> guarded USB, with X/Y margins."""
import argparse
import hashlib
import json
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / 'engine'))
from smart3_cut import (parse_svg, load_settings, make_hpgl, check_mat_limits,
                        get_physical_bounds, validate_cut_setting)
from blade_tip_clean import CleanConfig, compensate
from loop_closure import relocate, add_same_path_overlap
from corner_transition import Transition, transition_holder

VERSION = '1.0.0'
CONFIRM = 'I_ACCEPT_MOVEMENT'
DEFAULT_TRANSITION = Transition(overshoot_mm=.20, approach_mm=.50,
                                recovery_mm=1.50, easing='quintic')


def digest(data):
    return hashlib.sha256(data).hexdigest()


def validate_margin(value, name):
    if not math.isfinite(value) or value < 0:
        raise ValueError(f'{name} must be a finite nonnegative number of millimeters')
    return float(value)


def resolved_margins(margin_mm=0.0, margin_x_mm=None, margin_y_mm=None):
    common = validate_margin(margin_mm, '--margin-mm')
    x = common if margin_x_mm is None else validate_margin(margin_x_mm, '--margin-x-mm')
    y = common if margin_y_mm is None else validate_margin(margin_y_mm, '--margin-y-mm')
    return x, y


def translated(paths, dx, dy):
    return [[(x + dx, y + dy) for x, y in path] for path in paths]


def command_bounds_for(physical, settings):
    x0, y0, x1, y1 = physical
    xs = [x0 * settings['x_scale'] + settings['x_offset'],
          x1 * settings['x_scale'] + settings['x_offset']]
    ys = [y0 * settings['y_scale'] + settings['y_offset'],
          y1 * settings['y_scale'] + settings['y_offset']]
    return [min(xs), min(ys), max(xs), max(ys)]


def negative_coordinate_message(physical, settings):
    """Describe both physical and calibrated coordinates before HPGL rejects them."""
    command = command_bounds_for(physical, settings)
    if command[0] >= 0 and command[1] >= 0:
        return None
    # A translation of dx in physical space changes command X by dx*x_scale.
    # Negative or zero scale is handled explicitly rather than guessing.
    required = []
    for axis, index, scale_key in (('X', 0, 'x_scale'), ('Y', 1, 'y_scale')):
        low = command[index]
        if low >= 0:
            required.append(f'{axis}: no additional clearance required')
        else:
            scale = settings[scale_key]
            if scale > 0:
                required.append(f'{axis}: add at least {-low / scale:.4f} mm of positive {axis} translation')
            elif scale < 0:
                required.append(f'{axis}: add at least {-low / abs(scale):.4f} mm of negative {axis} translation (negative calibration scale)')
            else:
                required.append(f'{axis}: scale is zero; correct calibration offset')
    return (f'Negative calibrated coordinates: X min={command[0]:.4f} mm, '
            f'Y min={command[1]:.4f} mm; '
            f'holder physical minima: X={physical[0]:.4f} mm, '
            f'Y={physical[1]:.4f} mm. '
            + '; '.join(required)
            + '. Adjust --margin-x-mm / --margin-y-mm or engine/settings.txt offsets.')


def build(svg, cut_force=None, cut_speed=None,
          margin_mm=0.0, margin_x_mm=None, margin_y_mm=None,
          ignore_dashed=False, ignore_no_stroke=False, cut_group=None):
    svg = Path(svg).resolve()
    if not svg.is_file() or svg.suffix.lower() != '.svg':
        raise ValueError('Expected an existing original SVG input file')
    mx, my = resolved_margins(margin_mm, margin_x_mm, margin_y_mm)
    source = svg.read_bytes()
    targets = parse_svg(svg, ignore_dashed=ignore_dashed,
                        ignore_no_stroke=ignore_no_stroke, cut_group=cut_group)
    if not targets:
        raise ValueError('SVG has no cuttable contours')
    settings = load_settings(ROOT / 'engine' / 'settings.txt')
    for key, value in (('cut_force', cut_force), ('cut_speed', cut_speed)):
        if value is not None:
            settings[key] = validate_cut_setting(key, value)

    # Compensate in original SVG coordinates, then translate both geometries.
    # This preserves the inverse model's behavior and applies clearance to the
    # *actual holder path*, including its corner overshoots.
    paths = []
    for original in targets:
        target, _ = relocate(original, 'original')
        target, _ = add_same_path_overlap(target, 0.0)
        closed = len(target) > 2 and math.dist(target[0], target[-1]) < 1e-6
        baseline = compensate(target, CleanConfig(), closed=closed)
        holder = transition_holder(baseline, target, DEFAULT_TRANSITION)
        if len(holder) != len(baseline) or max(math.dist(a, b) for a, b in zip(holder, baseline)) > .200001:
            raise ValueError('Corner correction exceeded configured cap')
        paths.append(holder)

    original_target_bounds = get_physical_bounds(targets)
    original_holder_bounds = get_physical_bounds(paths)
    # Margins are measured from the holder-path bounding box, not the SVG viewBox.
    dx = mx - original_holder_bounds[0]
    dy = my - original_holder_bounds[1]
    targets = translated(targets, dx, dy)
    paths = translated(paths, dx, dy)
    physical = get_physical_bounds(paths)
    issue = negative_coordinate_message(physical, settings)
    if issue:
        raise ValueError(issue)

    hpgl, commands = make_hpgl(paths, settings)
    check_mat_limits(physical, commands, settings)
    report = dict(
        version=VERSION,
        status='physically_tested_configuration_not_universally_validated',
        source=str(svg), source_sha256=digest(source),
        hpgl_sha256=digest(hpgl.encode('ascii')),
        settings=settings, baseline='v0.30 stateful inverse',
        corner=dict(overshoot_mm=.20, approach_mm=.50,
                    recovery_mm=1.50, easing='quintic'),
        margins_mm=dict(x=mx, y=my),
        svg_filters=dict(ignore_dashed=ignore_dashed,
                         ignore_no_stroke=ignore_no_stroke, cut_group=cut_group),
        translation_mm=dict(x=dx, y=dy),
        original_target_bounds_mm=original_target_bounds,
        original_holder_bounds_mm=original_holder_bounds,
        contours=len(paths), holder_bounds_mm=physical,
        command_bounds_mm=commands,
        note='Original SVG input only. Do not double compensate generated holder paths.')
    return hpgl, report, targets, paths


def files(svg, output=None):
    stem = Path(output).resolve() if output else Path(svg).resolve().with_suffix('.hpgl')
    if stem.suffix.lower() != '.hpgl':
        raise ValueError('Output must have .hpgl extension')
    return stem, stem.with_suffix('.json')


def write(svg, output=None, cut_force=None, cut_speed=None,
          margin_mm=0.0, margin_x_mm=None, margin_y_mm=None,
          ignore_dashed=False, ignore_no_stroke=False, cut_group=None):
    hpgl, report, targets, paths = build(svg, cut_force, cut_speed,
                                         margin_mm, margin_x_mm, margin_y_mm,
                                         ignore_dashed, ignore_no_stroke, cut_group)
    hp, js = files(svg, output)
    hp.write_bytes(hpgl.encode('ascii'))
    js.write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    return hp, js, report, targets, paths


def verify(svg, output=None, cut_force=None, cut_speed=None,
           margin_mm=0.0, margin_x_mm=None, margin_y_mm=None,
           ignore_dashed=False, ignore_no_stroke=False, cut_group=None):
    hp, js = files(svg, output)
    if not hp.is_file() or not js.is_file():
        raise ValueError('Missing built HPGL/report; run build first')
    saved = json.loads(js.read_text(encoding='utf-8'))
    hpgl, report, targets, paths = build(svg, cut_force, cut_speed,
                                         margin_mm, margin_x_mm, margin_y_mm,
                                         ignore_dashed, ignore_no_stroke, cut_group)
    if saved != report or hp.read_bytes() != hpgl.encode('ascii'):
        raise ValueError('Job, source, settings or parameters differ from current build; NO CUT SENT')
    return hpgl, report, targets, paths


def preview(svg, targets, paths, output=None):
    import xml.sax.saxutils as xml
    bounds = get_physical_bounds([*targets, *paths])
    x0, y0, x1, y1 = bounds
    margin = 2.0  # Preview framing only; independent of cutting margins.
    width = x1 - x0 + 2 * margin
    height = y1 - y0 + 2 * margin

    def d(points):
        return 'M ' + ' '.join(('L ' if i else '') + f'{x:.5f},{y:.5f}'
                              for i, (x, y) in enumerate(points))

    out = (Path(output).resolve() if output else
           Path(svg).resolve().with_name(Path(svg).stem + '_holder_preview.svg'))
    lines = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width:.4f}mm" height="{height:.4f}mm" viewBox="{x0-margin:.4f} {y0-margin:.4f} {width:.4f} {height:.4f}">',
             '<g fill="none" stroke="#999" stroke-width="0.08" stroke-dasharray="0.4 0.3">']
    lines += [f'<path d="{xml.escape(d(p))}"/>' for p in targets]
    lines += ['</g><g fill="none" stroke="#1765b3" stroke-width="0.10">']
    lines += [f'<path d="{xml.escape(d(p))}"/>' for p in paths]
    lines += ['</g></svg>']
    out.write_text('\n'.join(lines) + '\n', encoding='utf-8')
    return out


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('action', choices=['build', 'check', 'preview', 'cut', 'run'])
    p.add_argument('svg', type=Path, help='ORIGINAL uncompensated SVG (not holder-path SVG)')
    p.add_argument('--output', type=Path, help='HPGL output path')
    p.add_argument('--confirm-live-test', default='')
    p.add_argument('--cut-force', '--force', dest='cut_force', type=int, default=None,
                   help='Override force (1..400; hardware support unverified)')
    p.add_argument('--cut-speed', '--speed', dest='cut_speed', type=int, default=None,
                   help='Override speed (1..300)')
    p.add_argument('--margin-mm', type=float, default=0.0,
                   help='Minimum X and Y holder-path clearance in mm (default: 0)')
    p.add_argument('--margin-x-mm', type=float, default=None,
                   help='Override X clearance in mm')
    p.add_argument('--margin-y-mm', type=float, default=None,
                   help='Override Y clearance in mm')
    p.add_argument('--ignore-dashed', action='store_true',
                   help='Skip geometry with SVG stroke-dasharray other than none')
    p.add_argument('--ignore-no-stroke', action='store_true',
                   help='Skip geometry without a visible SVG stroke')
    p.add_argument('--cut-group', default=None,
                   help='Only cut geometry inside the SVG group with this id')
    a = p.parse_args(argv)
    options = (a.margin_mm, a.margin_x_mm, a.margin_y_mm,
               a.ignore_dashed, a.ignore_no_stroke, a.cut_group)
    try:
        if a.action in ('cut', 'run') and a.confirm_live_test != CONFIRM:
            raise ValueError('Live operation requires --confirm-live-test I_ACCEPT_MOVEMENT')
        if a.action in ('cut', 'run') and sys.platform != 'win32':
            raise ValueError('Live USB cutting is supported on Windows only')
        if a.action in ('build', 'run'):
            hp, js, report, targets, paths = write(a.svg, a.output, a.cut_force,
                                                   a.cut_speed, *options)
            print('BUILT:', hp, '\nREPORT:', js)
        elif a.action == 'preview':
            _, report, targets, paths = build(a.svg, a.cut_force, a.cut_speed, *options)
            print('PREVIEW:', preview(a.svg, targets, paths))
            print('MARGINS (mm):', report['margins_mm'])
            print('NO CUT SENT')
            return 0
        if a.action in ('check', 'cut', 'run'):
            hpgl, report, targets, paths = verify(a.svg, a.output, a.cut_force,
                                                   a.cut_speed, *options)
            print('PASS: source, HPGL, calibration and parameters match')
            if a.action in ('cut', 'run'):
                from smart3_cut import send_live_job
                s = report['settings']
                print('WARNING: live movement. Attend cutter and keep stop accessible.', flush=True)
                n = send_live_job(hpgl, report['command_bounds_mm'],
                                  s['preserve_origin'], s['finish_mode'],
                                  s['cut_force'], s['cut_speed'])
                print(f'USB write returned {n} bytes; physical execution is not confirmed')
        if a.action in ('build', 'check'):
            print(json.dumps({k: report[k] for k in
                              ('version', 'contours', 'corner', 'margins_mm',
                               'translation_mm', 'svg_filters', 'holder_bounds_mm',
                               'command_bounds_mm')}, indent=2))
            print('NO CUT SENT')
        return 0
    except (ValueError, OSError, TypeError, KeyError, ImportError,
            UnicodeError, json.JSONDecodeError) as e:
        p.exit(1, f'BLOCKED: {e}\n')


if __name__ == '__main__':
    sys.exit(main())
