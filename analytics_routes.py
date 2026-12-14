"""
analytics_routes.py  -  Results analytics dashboard + Results Archive downloads
══════════════════════════════════════════════════════════════════════════════
  /analytics/              dashboard: students per class, A1-F9 counts, class average per subject
  /analytics/students      ranked student list for one class + subject
  /analytics/downloads     every semester that has results (current AND archived) with download buttons
  /analytics/download      Excel / CSV file for any year, semester, class, subject

Who sees what
  Administrator : analytics and all results downloads.
  Teacher       : analytics only, limited to their own subject and classes.
  Everyone else (parents, students): 403.

INSTALLATION
  1. app.py, with the other blueprint imports:      from analytics_routes import results_analytics_bp
  2. app.py, with the other register_blueprint():   app.register_blueprint(results_analytics_bp)
  3. app.py, replace the whole old analytics_dashboard() route with the 3-line version in
     INSTALL_analytics.txt (it keeps /analytics working and removes the parent-access hole).
  4. Copy into templates/:  analytics_dashboard.html  analytics_students.html
                            results_downloads.html  _analytics_css.html  base.html
  5. Replace analytics.py with the new analytics.py.
"""

from __future__ import annotations

import csv
import io
import re
from datetime import datetime, timezone

from flask import (Blueprint, abort, current_app, flash, redirect, render_template, request,
                   send_file, url_for)
from flask_login import current_user
from sqlalchemy.exc import SQLAlchemyError

import analytics as an
import template_export as tx
from db import db
from models import ActivityLog, Assessment, Setting, Student

results_analytics_bp = Blueprint('results_analytics', __name__, url_prefix='/analytics')

MAX_DOWNLOAD_ROWS = 250_000


# ── access control ───────────────────────────────────────────────────────────

@results_analytics_bp.before_request
def _staff_only():
    if not current_user.is_authenticated:
        return current_app.login_manager.unauthorized()
    admin, teacher = getattr(current_user, 'is_admin', None), getattr(current_user, 'is_teacher', None)
    if not ((callable(admin) and admin()) or (callable(teacher) and teacher())):
        abort(403)


def _admin_only():
    if not current_user.is_admin():
        abort(403)


@results_analytics_bp.after_request
def _no_store(response):
    response.headers['Cache-Control'] = 'no-store'      # student results must never be cached
    return response


@results_analytics_bp.app_template_filter('raw_fmt')
def raw_fmt(value):
    """45.0 -> '45', 45.5 -> '45.5', None -> ''  (same filter the raw-score pages use)"""
    if value is None:
        return ''
    text = f'{float(value):.2f}'.rstrip('0').rstrip('.')
    return text or '0'


# ── request parsing ──────────────────────────────────────────────────────────

def _scope():
    return an.scope_for(current_user)


def _read_filters(scope):
    cur_term, cur_year = an.current_period()
    year = an.norm_year(request.args.get('year')) or cur_year
    term = (request.args.get('term') or '').strip() or cur_term
    if not year or not term:                       # no settings yet: fall back to the newest semester with results
        newest = (an.available_periods(scope) or [{}])[0]
        year, term = year or newest.get('year'), term or newest.get('term')
    source = request.args.get('source', 'all')
    exam = request.args.get('exam', 'required')
    f = {
        'year': year, 'term': term,
        'class_name': (request.args.get('class_name') or '').strip(),
        'subject': (request.args.get('subject') or '').strip(),
        'study_area': (request.args.get('study_area') or '').strip(),
        'source': source if source in an.SOURCES else 'all',
        'exam': exam if exam in ('required', 'any') else 'required',
    }
    if not scope.is_admin:                                   # a teacher's subject is fixed
        f['subject'] = next(iter(scope.subjects), '') if scope.subjects else ''
        if scope.class_names and an.norm(f['class_name']) not in {an.norm(c) for c in scope.class_names}:
            f['class_name'] = ''
    return f


def _load(f, scope, **override):
    args = dict(term=f['term'], year=f['year'], source=f['source'], scope=scope, class_name=f['class_name'],
                subject=f['subject'], study_area=f['study_area'], require_exam=(f['exam'] == 'required'))
    args.update(override)
    return an.load_results(**args)


def _options(scope):
    """Dropdown contents, limited to what the person is allowed to see."""
    periods = an.available_periods(scope)
    years = sorted({p['year'] for p in periods}, reverse=True)
    classes = {}
    for (name,) in db.session.query(Assessment.class_name).filter(Assessment.class_name.isnot(None)).distinct():
        classes.setdefault(an.norm(name), name)
    for (name,) in db.session.query(Student.class_name).filter(Student.class_name.isnot(None)).distinct():
        classes.setdefault(an.norm(name), name)
    if not scope.is_admin and scope.classes is not None:
        classes = {k: v for k, v in classes.items() if k in scope.classes}
    class_list = sorted(classes.values(), key=an.class_order_index)
    subjects = {}
    for (name,) in db.session.query(Assessment.subject).distinct():
        subjects.setdefault(an.norm(name), name)
    if not scope.is_admin:
        subjects = {k: v for k, v in subjects.items() if k in (scope.subjects or ())}
    subject_list = sorted(((k, an.pretty(v)) for k, v in subjects.items()), key=lambda kv: kv[1].lower())
    areas = [r[0] for r in db.session.query(Student.study_area).filter(Student.study_area.isnot(None)).distinct() if r[0]]
    return {
        'periods': periods, 'years': [(y, an.year_label(y)) for y in years],
        'terms': [(k, an.term_label(k)) for k in an.term_order()],
        'classes': [(c, an.class_label(c)) for c in class_list], 'subjects': subject_list,
        'areas': [(a, an.pretty(a)) for a in sorted(areas)],
    }


def _log(action, details):
    try:
        db.session.add(ActivityLog(user_id=current_user.id, action=action, details=details[:500],
                                   ip_address=request.remote_addr))
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception('Failed to record results download activity')


def _school():
    s = Setting.query.first()
    return s


def _registered_for_view(rs, f, scope):
    """A teacher's results only cover their subject, so class size must come from every subject."""
    if scope.is_admin:
        return rs.registered
    strength = an.class_strength(f['term'], f['year'], f['source'])
    first = (an.term_order() or [''])[0]
    return {(an.norm_year(f['year']), f['term'] or first, ck): n for ck, n in strength.items()}


# ── dashboard ────────────────────────────────────────────────────────────────

@results_analytics_bp.get('/')
def index():
    scope = _scope()
    f = _read_filters(scope)
    opts = _options(scope)
    rs = _load(f, scope)
    registered = _registered_for_view(rs, f, scope)
    teachers = an.teacher_lookup() if scope.is_admin else [(next(iter(scope.subjects or ()), ''), scope.classes, current_user.username)]
    summary = an.summarize(rs.rows, registered, teachers)
    view = an.overview(rs.rows, summary)
    link_args = {k: v for k, v in f.items() if v}
    return render_template(
        'analytics_dashboard.html', f=f, opts=opts, scope=scope, summary=summary, view=view, rs=rs,
        grade_order=an.GRADE_ORDER, bands=an.BANDS, link_args=link_args, school=_school(),
        year_label=an.year_label(f['year']), term_label=an.term_label(f['term']),
        source_labels=an.SOURCE_LABELS, is_past=_is_past(f),
    )


def _is_past(f):
    cur_term, cur_year = an.current_period()
    return bool(f['year'] and (an.norm_year(f['year']) != an.norm_year(cur_year) or f['term'] != cur_term))


@results_analytics_bp.get('/students')
def students():
    scope = _scope()
    f = _read_filters(scope)
    if not f['class_name'] or not f['subject']:
        flash('Choose a class and a subject to see the students.', 'info')
        return redirect(url_for('results_analytics.index', **{k: v for k, v in f.items() if v}))
    rs = _load(f, scope)
    ranked = an.rank_students(rs.rows)
    summary = an.summarize(rs.rows, _registered_for_view(rs, f, scope))
    return render_template(
        'analytics_students.html', f=f, scope=scope, rows=ranked, stats=summary[0] if summary else None,
        grade_order=an.GRADE_ORDER, rs=rs, year_label=an.year_label(f['year']), term_label=an.term_label(f['term']),
        class_label=an.class_label(f['class_name']), subject_label=an.pretty(f['subject']),
        back_args={k: v for k, v in f.items() if v and k not in ('subject',)}, school=_school(),
    )


# ── Results Archive (download centre) ────────────────────────────────────────

@results_analytics_bp.get('/downloads')
def downloads():
    _admin_only()
    scope = _scope()
    opts = _options(scope)
    cur_term, cur_year = an.current_period()
    return render_template('results_downloads.html', opts=opts, scope=scope, school=_school(),
                           cur_year=an.norm_year(cur_year), cur_term=cur_term,
                           source_labels=an.SOURCE_LABELS)


@results_analytics_bp.get('/download')
def download():
    _admin_only()
    scope = _scope()
    f = _read_filters(scope)
    fmt = request.args.get('format', 'xlsx')
    if fmt not in ('xlsx', 'csv'):
        abort(400)
    layout = request.args.get('layout', 'template')          # 'template' = the school's Excel template (default)
    if layout not in ('template', 'analysis'):
        abort(400)
    all_terms = request.args.get('term') == 'all'
    rs = _load(f, scope, term=None if all_terms else f['term'])
    if not rs.rows:
        flash('There are no results for that selection, so there is nothing to download.', 'warning')
        return redirect(url_for('results_analytics.downloads'))
    if len(rs.rows) > MAX_DOWNLOAD_ROWS:
        flash('That selection is very large. Choose a single class or subject and try again.', 'warning')
        return redirect(url_for('results_analytics.downloads'))

    if fmt == 'xlsx' and layout == 'template':
        return _template_download(rs, f, all_terms)

    summary = an.summarize(rs.rows, rs.registered, an.teacher_lookup() if scope.is_admin else None)
    rows = sorted(rs.rows, key=lambda r: (r['year'], an.term_sort_key(r['term']), an.class_order_index(r['class']),
                                         r['subject'].lower(), r['sort_name'].lower()))
    meta = {'school': _school(), 'scope': scope.label, 'by': current_user.username, 'filters': f,
            'all_terms': all_terms, 'incomplete': rs.incomplete, 'archived_records': rs.archived_records}
    base = _filename(f, all_terms)
    _log('results_download', f"{fmt.upper()} {base}: {len(rows)} results, {rs.archived_records} archived records")
    if fmt == 'csv':
        return send_file(io.BytesIO(_csv_bytes(rows)), as_attachment=True, download_name=base + '.csv',
                         mimetype='text/csv', max_age=0)
    return send_file(io.BytesIO(build_workbook(rows, summary, meta)), as_attachment=True, download_name=base + '.xlsx',
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', max_age=0)


def _template_download(rs, f, all_terms):
    """The school's own student_template.xlsx, filled with the chosen (possibly archived) results."""
    try:
        data, ext, n_terms = tx.build_template_download(rs.rows)
    except tx.TemplateMissing as exc:
        flash(str(exc), 'danger')
        return redirect(url_for('results_analytics.downloads'))
    except Exception as exc:                                    # a template/openpyxl problem must not become a 500 page
        current_app.logger.exception('School template export failed')
        flash(f'The school template could not be filled in ({exc}). The analysis workbook is still available.', 'danger')
        return redirect(url_for('results_analytics.downloads'))
    base = _filename(f, all_terms) + ('_SchoolTemplate' if ext == 'xlsx' else '_SchoolTemplates')
    _log('results_download', f'School template {base}.{ext}: {len(rs.rows)} results, {rs.archived_records} archived records, '
                             f'{n_terms} semester(s)')
    mime = ('application/vnd.openxmlformats-officedocument.spreadsheetml.sheet' if ext == 'xlsx' else 'application/zip')
    return send_file(io.BytesIO(data), as_attachment=True, download_name=f'{base}.{ext}', mimetype=mime, max_age=0)


def _filename(f, all_terms):
    parts = ['Results', an.year_label(f['year']).replace('/', '-') or 'AllYears',
             'AllSemesters' if all_terms else re.sub(r'\W+', '-', an.term_label(f['term'])),
             re.sub(r'\W+', '-', an.class_label(f['class_name'])) if f['class_name'] else 'AllClasses']
    if f['subject']:
        parts.append(re.sub(r'\W+', '-', an.pretty(f['subject'])))
    return '_'.join(parts)


# ── file builders ────────────────────────────────────────────────────────────

RESULT_COLUMNS = [
    ('Academic year', 'year_label', 13), ('Semester', 'term_label', 14), ('Class', 'class_label', 12),
    ('Study area', 'study_area', 16), ('Student no.', 'number', 13), ('Student name', 'name', 28), ('Subject', 'subject', 22),
    ('Mid Sem /100', 'raw.mid_term', 11), ('Practical Portfolio /100', 'raw.practical', 14),
    ('ICA 1 /50', 'raw.ica1', 9), ('ICA 2 /50', 'raw.ica2', 9), ('Individual Assessments /100', 'ica_total', 14),
    ('GP 1 /50', 'raw.gp1', 9), ('GP 2 /50', 'raw.gp2', 9), ('Group Project / Research /100', 'gp_total', 14),
    ('Total class score /400', 'class_total', 13), ('Class score 100%', 'class_pct', 11),
    ('End of Term Exam /100', 'raw.end_term', 12), ('Final mark /100', 'final', 11), ('Grade', 'grade', 8),
    ('Record source', 'source', 12),
]


def _cell(row, key):
    if key == 'source':
        return 'Archived' if row['archived'] else 'Current'
    if key.startswith('raw.'):
        return row['raw'].get(key[4:])
    if key == 'study_area':
        return an.pretty(row.get('study_area'))
    return row.get(key)


def _csv_bytes(rows):
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow([h for h, _, _ in RESULT_COLUMNS])
    for r in rows:
        w.writerow([('' if (v := _cell(r, k)) is None else v) for _, k, _ in RESULT_COLUMNS])
    return b'\xef\xbb\xbf' + out.getvalue().encode('utf-8')          # BOM so Excel reads accents correctly


def build_workbook(rows, summary, meta):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    ink, gold = '0B1623', 'C9A84C'
    head_fill = PatternFill('solid', fgColor=ink)
    head_font = Font(bold=True, color='FFFFFF', name='Calibri')
    gold_line = Border(bottom=Side(style='medium', color=gold))
    band_fill = PatternFill('solid', fgColor='F5ECD4')
    thin = Side(style='thin', color='E7DDC9')

    def style_header(ws, row, ncols):
        for c in range(1, ncols + 1):
            cell = ws.cell(row=row, column=c)
            cell.fill, cell.font, cell.border = head_fill, head_font, gold_line
            cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
        ws.row_dimensions[row].height = 34

    def widths(ws, values):
        for i, w in enumerate(values, start=1):
            ws.column_dimensions[get_column_letter(i)].width = w

    wb = Workbook()

    # ── Summary ──
    ws = wb.active
    ws.title = 'Summary'
    f, school = meta['filters'], meta['school']
    ws['A1'] = (school.school_name if school and school.school_name else 'Results')
    ws['A1'].font = Font(bold=True, size=16, color=ink)
    ws['A2'] = 'Results analysis and raw scores'
    ws['A2'].font = Font(size=11, color='5C7089')
    period = ('All semesters of ' if meta['all_terms'] else an.term_label(f['term']) + ', ') + (an.year_label(f['year']) or 'all years')
    facts = [
        ('Period', period),
        ('Class', an.class_label(f['class_name']) if f['class_name'] else 'All classes'),
        ('Subject', an.pretty(f['subject']) if f['subject'] else 'All subjects'),
        ('Records', an.SOURCE_LABELS.get(f['source'], '')),
        ('Includes', 'Students with an end-of-term exam mark' if f['exam'] == 'required' else 'Every student with any mark'),
        ('Students', len({r['student_id'] for r in rows})),
        ('Results (student x subject)', len(rows)),
        ('From the archive', sum(1 for r in rows if r['archived'])),
        ('Left out (no exam mark yet)', meta['incomplete'] if f['exam'] == 'required' else 0),
        ('Access level', meta['scope']),
        ('Generated', datetime.now(timezone.utc).strftime('%d %b %Y, %H:%M UTC') + ' by ' + meta['by']),
    ]
    for i, (k, v) in enumerate(facts, start=4):
        ws.cell(row=i, column=1, value=k).font = Font(bold=True, color=ink)
        ws.cell(row=i, column=2, value=v)
    n = 4 + len(facts) + 1
    notes = ['How to read this file',
             'Raw scores are the marks exactly as recorded for each assessment.',
             'Total class score = Individual Assessments + Group Project + Practical + Mid Sem (out of 400).',
             'Final mark = half of the class score (as a percentage) plus half of the exam score, graded A1 to F9.',
             'A credit pass is grade C6 or better (45 and above).']
    for i, text in enumerate(notes):
        c = ws.cell(row=n + i, column=1, value=text)
        c.font = Font(bold=(i == 0), color=ink if i == 0 else '5C7089')
    widths(ws, [30, 62])

    # ── Analysis ──
    wa = wb.create_sheet('Analysis')
    head = ['Academic year', 'Semester', 'Class', 'Subject', 'Teacher(s)', 'Students in class', 'Students analysed'] + an.GRADE_ORDER + \
           ['Average', 'Highest', 'Lowest', 'Median', 'Credit pass %', 'From archive']
    wa.append(head)
    style_header(wa, 1, len(head))
    for s in summary:
        wa.append([s['year_label'], s['term_label'], s['class_label'], s['subject'], ', '.join(s['teachers']), s['in_class'], s['analysed']]
                  + [s['grades'][g] for g in an.GRADE_ORDER]
                  + [s['average'], s['highest'], s['lowest'], s['median'], s['credit_rate'], 'Yes' if s['archived'] else 'No'])
    for row in wa.iter_rows(min_row=2):
        for c in row[7 + len(an.GRADE_ORDER):7 + len(an.GRADE_ORDER) + 4]:
            c.number_format = '0.0#'
    widths(wa, [13, 14, 12, 22, 22, 11, 11] + [6] * len(an.GRADE_ORDER) + [10, 9, 9, 9, 12, 11])
    wa.freeze_panes = 'E2'
    wa.auto_filter.ref = wa.dimensions

    # ── Results (raw scores) ──
    wr = wb.create_sheet('Results')
    wr.append([h for h, _, _ in RESULT_COLUMNS])
    style_header(wr, 1, len(RESULT_COLUMNS))
    for r in rows:
        wr.append([_cell(r, k) for _, k, _ in RESULT_COLUMNS])
    for row in wr.iter_rows(min_row=2):
        for c in row[7:19]:
            c.number_format = '0.##'
        row[19].alignment = Alignment(horizontal='center')
    widths(wr, [w for _, _, w in RESULT_COLUMNS])
    wr.freeze_panes = 'H2'
    wr.auto_filter.ref = wr.dimensions

    # ── Broadsheets: one per class and semester ──
    groups = {}
    for r in rows:
        groups.setdefault((r['year'], r['term'], r['class_key']), []).append(r)
    used = {'Summary', 'Analysis', 'Results'}
    for (year, term, ck), items in sorted(groups.items(), key=lambda kv: (kv[0][0], an.term_sort_key(kv[0][1]), an.class_order_index(items_class(kv[1])))):
        subjects = sorted({i['subject'] for i in items})
        by_student = {}
        for i in items:
            st = by_student.setdefault(i['student_id'], {'number': i['number'], 'name': i['name'], 'sort': i['sort_name'], 'marks': {}})
            st['marks'][i['subject']] = i['final']
        table = []
        for st in by_student.values():
            vals = [st['marks'][s] for s in subjects if s in st['marks']]
            table.append((st, round(sum(vals) / len(vals), 2) if vals else None))
        table.sort(key=lambda t: (-(t[1] if t[1] is not None else -1), t[0]['sort'].lower()))
        title = re.sub(r'[\[\]:*?/\\]', '', f"{an.class_label(items[0]['class'])} {an.term_label(term)}")[:28]
        name, k = title, 2
        while name in used:
            name = f'{title[:26]} {k}'
            k += 1
        used.add(name)
        wsb = wb.create_sheet(name)
        wsb['A1'] = f"{an.class_label(items[0]['class'])} · {an.term_label(term)} · {an.year_label(year)} · final marks out of 100"
        wsb['A1'].font = Font(bold=True, size=12, color=ink)
        header = ['Position', 'Student no.', 'Student name'] + subjects + ['Average']
        wsb.append([])
        wsb.append(header)
        style_header(wsb, 3, len(header))
        pos, prev = 0, object()
        for i, (st, avg) in enumerate(table, start=1):
            if avg != prev:
                pos, prev = i, avg
            wsb.append([pos, st['number'], st['name']] + [st['marks'].get(s) for s in subjects] + [avg])
        for row in wsb.iter_rows(min_row=4):
            for c in row[3:]:
                c.number_format = '0.##'
            row[-1].fill = band_fill
            row[-1].font = Font(bold=True)
        widths(wsb, [9, 13, 28] + [13] * len(subjects) + [10])
        wsb.freeze_panes = 'D4'

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def items_class(items):
    return items[0]['class']
