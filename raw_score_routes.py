"""
raw_score_routes.py  -  Admin Raw Score Dashboard
═════════════════════════════════════════════════
Lets the administrator look up any student's RAW assessment scores (the marks
exactly as recorded), correct a mark when needed, and print a Raw Score
Statement for the student - one student at a time, or a whole class in one go.

Three views, all admin only:
    Overview        every student in a class x every subject (100% mark + grade)
    Subject sheet   every student in a class for ONE subject, all raw marks
    Student         one student, every subject (printable statement)

Columns, per subject (the same chain as the school's Excel template):
    Mid Sem | Practical Portfolio | Individual Assessments (ICA 1 + ICA 2)
    | Group Project / Research (GP 1 + GP 2)
    | Total Class Score (out of 400) | Class Score 100%
    | End of Semester Exam | Final 100% Mark | Grade

Calculated totals come from the app's own
template_updater.calculate_scores_from_template: the ICA and Group Project
subtotals, Total Class Score, Class Score 100%, Final 100% Mark and Grade
therefore agree with the student dashboard, class lists and Order of Merit.
Like that function, a cell showing several records for the same mark shows
the BEST one (scores_from_assessments keeps the highest).

Admin only. Every route on this blueprint is guarded by a before_request
check, so a teacher, parent or student gets a 403 even if they guess the URL.

This blueprint is registered by app.py and uses the templates in templates/.
No database migration is needed. Adjustments are written to the existing
activity_logs table (action = 'adjust_raw_score').

How raw scores are adjusted
───────────────────────────
  * The new mark must be between 0 and the category maximum
    (CATEGORY_MAX_SCORES in app.py), and a reason is required.
  * One raw score per student / subject / category / term / year. If a teacher
    and an admin both entered the same cell, an adjustment updates every
    duplicate so the grade calculation cannot pick up a stale one.
  * Blank cells can be filled in for subjects the student already has marks
    for; a new Assessment record is created (teacher_id stays empty, matching
    how admin-entered marks are treated elsewhere in the app).
  * Old value, new value, reason, admin name and IP are logged.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from datetime import datetime, timezone
from functools import wraps

from flask import (Blueprint, abort, current_app, jsonify, render_template,
                   request)
from flask_login import current_user
from sqlalchemy import or_
from sqlalchemy.exc import SQLAlchemyError

from db import db
from models import ActivityLog, Assessment, Setting, Student
from template_updater import calculate_scores_from_template, scores_from_assessments

raw_scores_bp = Blueprint('raw_scores', __name__, url_prefix='/admin/raw-scores')

# The seven marks that make up a subject's raw score. ICP1/ICP2 are
# supplementary and do not count towards the final grade, so they are not shown
# (they are still passed to the template formula so the 100% mark matches the
# rest of the app).
RAW_SCORE_CATEGORIES = ['mid_term', 'practical', 'ica1', 'ica2', 'gp1', 'gp2', 'end_term']

SHORT_LABELS = {
    'mid_term': 'Mid Sem', 'practical': 'Practical Portfolio',
    'ica1': 'ICA 1', 'ica2': 'ICA 2',
    'gp1': 'GP 1', 'gp2': 'GP 2',
    'end_term': 'End of Semester Exam',
}

# Column groups, in display order. A group with two parts also shows a subtotal.
GROUP_DEFS = [
    ('mid',       'Mid Sem',                   ['mid_term']),
    ('practical', 'Practical Portfolio',       ['practical']),
    ('ica',       'Individual Assessments',    ['ica1', 'ica2']),
    ('gp',        'Group Project / Research',  ['gp1', 'gp2']),
    ('end',       'End of Semester Exam',      ['end_term']),
]

CLASS_TOTAL_MAX = 400.0   # template column S: MIN(400, ICA + GP + Practical + Mid Sem)
ADJUST_ACTION = 'adjust_raw_score'
PRINT_ACTION = 'print_raw_scores'
ROSTER_LIMIT = 300
CLASS_PRINT_LIMIT = 400
MIN_REASON_LENGTH = 5


# ── access control ───────────────────────────────────────────────────────────

@raw_scores_bp.before_request
def _admin_only():
    if not current_user.is_authenticated:
        return current_app.login_manager.unauthorized()
    is_admin = getattr(current_user, 'is_admin', None)
    if not callable(is_admin) or not is_admin():
        abort(403)


# ── small helpers ────────────────────────────────────────────────────────────

@raw_scores_bp.app_template_filter('raw_fmt')
def raw_fmt(value):
    """45.0 -> '45', 45.5 -> '45.5', None -> ''"""
    if value is None:
        return ''
    text = f'{float(value):.2f}'.rstrip('0').rstrip('.')
    return text or '0'


@raw_scores_bp.app_template_filter('term_label')
def term_label(value):
    if not value:
        return ''
    value = str(value).strip()
    match = re.match(r'^term\s*(\d+)$', value, re.I)
    return f'Semester {match.group(1)}' if match else re.sub(
        r'\bterm\b', 'Semester', value, flags=re.I,
    )


def _utcnow():
    return datetime.now(timezone.utc)


def _not_archived():
    return or_(Assessment.archived.is_(False), Assessment.archived.is_(None))


def _max_for(category):
    return float(current_app.config.get('CATEGORY_MAX_SCORES', {}).get(category, 100.0))


def _groups():
    labels = current_app.config.get('CATEGORY_LABELS', {})
    groups = []
    for key, label, parts in GROUP_DEFS:
        part_info = [{'key': k, 'label': SHORT_LABELS[k], 'full': labels.get(k, SHORT_LABELS[k]),
                      'max': _max_for(k)} for k in parts]
        groups.append({'key': key, 'label': label, 'parts': part_info,
                       'has_total': len(parts) > 1,
                       'max': sum(p['max'] for p in part_info)})
    return groups


def _clear_incomplete_cache():
    """The app caches 'incomplete assessments'; a new/changed mark can change it."""
    try:
        for backend in (current_app.extensions.get('cache') or {}).values():
            backend.delete('incomplete_assessments')
    except Exception:  # cache is best-effort, never block a save
        current_app.logger.debug('Could not clear incomplete_assessments cache', exc_info=True)


def _no_store(response):
    response.headers['Cache-Control'] = 'no-store'
    response.headers['Pragma'] = 'no-cache'
    return response


def _setting():
    return Setting.query.first()


def _period_from_args(setting):
    term = (request.args.get('term') or '').strip() or (setting.current_term if setting else '')
    year = ((request.args.get('academic_year') or '').strip()
            or (setting.current_academic_year if setting else ''))
    return term, year


def _period_options(setting):
    terms = {r[0] for r in db.session.query(Assessment.term)
             .filter(Assessment.term.isnot(None)).distinct()}
    years = {r[0] for r in db.session.query(Assessment.academic_year)
             .filter(Assessment.academic_year.isnot(None)).distinct()}
    if setting:
        terms.add(setting.current_term)
        years.add(setting.current_academic_year)
    return sorted(t for t in terms if t), sorted((y for y in years if y), reverse=True)


def _filter_options():
    classes = sorted(r[0] for r in db.session.query(Student.class_name)
                     .filter(Student.class_name.isnot(None)).distinct() if r[0])
    areas = sorted(r[0] for r in db.session.query(Student.study_area)
                   .filter(Student.study_area.isnot(None)).distinct() if r[0])
    return classes, [(a, a.replace('_', ' ').title()) for a in areas]


def _roster_query(class_name, study_area, text):
    query = Student.query
    if class_name:
        query = query.filter(Student.class_name == class_name)
    if study_area:
        query = query.filter(Student.study_area == study_area)
    if text:
        like = f'%{text}%'
        query = query.filter(or_(
            Student.first_name.ilike(like), Student.last_name.ilike(like),
            Student.middle_name.ilike(like), Student.student_number.ilike(like),
            Student.reference_number.ilike(like), Student.student_id_code.ilike(like),
        ))
    return query.order_by(Student.last_name, Student.first_name)


def _clean(text):
    """Keep audit-log fields parseable: no semicolons or line breaks."""
    return re.sub(r'\s+', ' ', str(text or '').replace(';', ',')).strip()


def _parse_log(details):
    head, _, reason = (details or '').partition('; reason=')
    fields = {}
    for part in head.split('; '):
        key, _, value = part.partition('=')
        fields[key.strip()] = value.strip()
    fields['reason'] = reason.strip()
    return fields


def _history_entry(log, labels):
    f = _parse_log(log.details)
    ts = log.timestamp
    return {
        'when': ts.strftime('%d %b %Y, %H:%M') if ts else '',
        'by': log.user.username if log.user else 'admin',
        'subject': f.get('subject', '').replace('_', ' ').title(),
        'category': labels.get(f.get('category', ''), f.get('category', '')),
        'old': f.get('old', ''),
        'new': f.get('new', ''),
        'reason': f.get('reason', ''),
        '_key': (f.get('subject', ''), f.get('category', '')),
        '_term': f.get('term', ''),
        '_year': f.get('year', ''),
    }


# ── building a student's sheet ───────────────────────────────────────────────

def _period_records(student, term, year):
    """All live (non-archived) assessments for a student in one term/year, newest first."""
    return _records_for([student.id], term, year).get(student.id, [])


def _records_for(student_ids, term, year):
    """{student_id: [assessments, newest first]} for a group of students in one query."""
    by_student = defaultdict(list)
    if not student_ids:
        return by_student
    query = Assessment.query.filter(Assessment.student_id.in_(list(student_ids)), _not_archived())
    if term:
        query = query.filter(Assessment.term == term)
    if year:
        query = query.filter(Assessment.academic_year == year)
    for a in query.order_by(Assessment.date_recorded.desc(), Assessment.id.desc()).all():
        by_student[a.student_id].append(a)
    return by_student


def _template_result(assessments):
    """
    The official result for one subject, straight from the app's own formula
    chain (template_updater): {'final': 65.0, 'grade': 'B3', 'class_total': 310.0, 'class_pct': 77.5}, or None.
    """
    raw = scores_from_assessments(assessments)
    if not raw:
        return None
    result = calculate_scores_from_template(raw)
    return {
        'final': float(result['final_score']),
        'grade': result['grade'],
        'class_total': float(result['total_class_score']),
        'class_pct': float(result['pct_100']),
        'ica_total': float(result['ica_total']),
        'gp_total': float(result['gp_total']),
    }


def _grade_tone(grade):
    """CSS tone for a grade pill."""
    g = (grade or '')[:1]
    if grade in ('A1', 'B2', 'B3'):
        return 'good'
    if g == 'C':
        return 'fair'
    if g in ('D', 'E'):
        return 'weak'
    if g == 'F':
        return 'fail'
    return ''


@raw_scores_bp.app_template_filter('grade_tone')
def grade_tone_filter(grade):
    return _grade_tone(grade)


def _rows_from_records(records):
    """
    Turns a student's assessments into subject rows:
      {'subject', 'display', 'cells': {category: {id, score, max, count}},
       'calc': {'ica': {score, n}, 'gp': {...}},
       'total': 310.0 (class score /400), 'class_pct': 77.5, 'entered': 7,
       'pct100': 82.0 (final), 'grade': 'A1'}
    Only subjects with at least one displayed mark appear. When several
    records exist for the same mark (teacher + admin), the BEST score is shown,
    exactly as the app's grading does, and the record count is reported.
    """
    per_subject = {}
    for a in records:                       # newest first; strict '>' keeps the newest on ties
        bucket = per_subject.setdefault(a.subject, {'all': [], 'best': {}, 'count': {}, 'first': a})
        bucket['all'].append(a)
        count_key = (a.category, a.session or '')
        bucket['count'][count_key] = bucket['count'].get(count_key, 0) + 1
        current = bucket['best'].get(a.category)
        if current is None or float(a.score or 0) > float(current.score or 0):
            bucket['best'][a.category] = a

    rows = []
    for subject, bucket in per_subject.items():
        cells = {}
        for cat in RAW_SCORE_CATEGORIES:
            a = bucket['best'].get(cat)
            if a is not None:
                cells[cat] = {'id': a.id, 'score': float(a.score or 0),
                              'max': a.max_score or _max_for(cat),
                              'count': bucket['count'][(cat, a.session or '')],
                              'session': a.session}
        if not cells:
            continue

        result = _template_result(bucket['all'])
        calc = {}
        for key, result_key, parts in (
                ('ica', 'ica_total', ('ica1', 'ica2')),
                ('gp', 'gp_total', ('gp1', 'gp2'))):
            present_count = sum(part in cells for part in parts)
            calc[key] = {
                'score': result[result_key] if present_count and result else None,
                'n': present_count,
            }
        rows.append({
            'subject': subject, 'display': bucket['first'].get_subject_display(),
            'cells': cells, 'calc': calc, 'session': bucket['first'].session,
            'total': result['class_total'] if result else None, 'total_max': CLASS_TOTAL_MAX,
            'class_pct': result['class_pct'] if result else None,
            'entered': len(cells),
            'pct100': result['final'] if result else None,
            'grade': result['grade'] if result else None,
        })
    return sorted(rows, key=lambda r: r['display'].lower())


def build_sheet(student, term, year):
    return _rows_from_records(_period_records(student, term, year))


def sheet_summary(rows):
    """Totals across all of one student's subjects."""
    totals = [r['total'] for r in rows if r['total'] is not None]
    class_pcts = [r['class_pct'] for r in rows if r['class_pct'] is not None]
    pcts = [r['pct100'] for r in rows if r['pct100'] is not None]
    mean = lambda v: round(sum(v) / len(v), 2) if v else None
    return {
        'subjects': len(rows),
        'total': round(sum(totals), 2),
        'max': round(CLASS_TOTAL_MAX * len(totals), 2),
        'avg_class': mean(class_pcts),
        'avg100': mean(pcts),
    }


# ── class-wide views ─────────────────────────────────────────────────────────

def _subject_options(class_name, study_area, term, year):
    """Subjects that have live marks for this class / study area / period."""
    query = (db.session.query(Assessment.subject)
             .join(Student, Student.id == Assessment.student_id)
             .filter(_not_archived()))
    if class_name:
        query = query.filter(Student.class_name == class_name)
    if study_area:
        query = query.filter(Student.study_area == study_area)
    if term:
        query = query.filter(Assessment.term == term)
    if year:
        query = query.filter(Assessment.academic_year == year)
    names = {r[0] for r in query.distinct() if r[0]}
    options = [(n, n.replace('_', ' ').title()) for n in names]
    return sorted(options, key=lambda o: o[1].lower())


def _subject_sheet(students, by_student, subject):
    """Every student's raw marks for ONE subject, plus class statistics."""
    entries, without_marks = [], 0
    for st in students:
        rows = _rows_from_records([a for a in by_student.get(st.id, []) if a.subject == subject])
        if rows:
            entries.append({'student': st, 'row': rows[0]})
        else:
            without_marks += 1
    pcts = [e['row']['pct100'] for e in entries if e['row']['pct100'] is not None]
    stats = {
        'count': len(entries), 'without_marks': without_marks,
        'average': round(sum(pcts) / len(pcts), 2) if pcts else None,
        'highest': max(pcts) if pcts else None,
        'lowest': min(pcts) if pcts else None,
    }
    return entries, stats


def _overview(students, by_student):
    """Every student x every subject: the 100% mark and grade."""
    entries = []
    for st in students:
        rows = {r['subject']: r for r in _rows_from_records(by_student.get(st.id, []))}
        pcts = [r['pct100'] for r in rows.values() if r['pct100'] is not None]
        entries.append({'student': st, 'rows': rows, 'count': len(rows),
                        'average': round(sum(pcts) / len(pcts), 2) if pcts else None})
    return entries


def _adjustment_history(student, term, year, labels, limit=8):
    logs = (ActivityLog.query
            .filter(ActivityLog.action == ADJUST_ACTION,
                    ActivityLog.details.like(f'student_id={student.id};%'))
            .order_by(ActivityLog.timestamp.desc()).limit(200).all())
    entries = [_history_entry(l, labels) for l in logs]
    entries = [e for e in entries
               if (not term or e['_term'] == term) and (not year or e['_year'] == year)]
    adjusted = {e['_key'] for e in entries}
    return entries[:limit], adjusted


# ── dashboard ────────────────────────────────────────────────────────────────

@raw_scores_bp.get('/')
def index():
    setting = _setting()
    term, year = _period_from_args(setting)
    class_name = (request.args.get('class_name') or '').strip()
    study_area = (request.args.get('study_area') or '').strip()
    subject = (request.args.get('subject') or '').strip()
    text = (request.args.get('q') or '').strip()
    student_id = request.args.get('student_id', type=int)

    classes, areas = _filter_options()
    terms, years = _period_options(setting)
    labels = current_app.config.get('CATEGORY_LABELS', {})
    has_cohort_filter = bool(class_name or study_area or text)

    ctx = dict(mode='start', student=None, sheet=[], summary=None, history=[], adjusted=set(),
               entries=[], stats=None, overview=[], subject_options=[], subject_label='',
               truncated=False, roster_limit=ROSTER_LIMIT, cohort_size=0)

    student = db.session.get(Student, student_id) if student_id else None
    if student:
        ctx['mode'] = 'student'
        ctx['student'] = student
        ctx['sheet'] = build_sheet(student, term, year)
        ctx['summary'] = sheet_summary(ctx['sheet'])
        ctx['history'], ctx['adjusted'] = _adjustment_history(student, term, year, labels)
        if class_name or study_area:
            ctx['subject_options'] = _subject_options(class_name, study_area, term, year)
    elif has_cohort_filter:
        students = _roster_query(class_name, study_area, text).limit(ROSTER_LIMIT + 1).all()
        ctx['truncated'] = len(students) > ROSTER_LIMIT
        students = students[:ROSTER_LIMIT]
        ctx['cohort_size'] = len(students)
        ctx['subject_options'] = _subject_options(class_name, study_area, term, year)
        valid = {k for k, _ in ctx['subject_options']}
        by_student = _records_for([s.id for s in students], term, year)
        if subject and subject in valid:
            ctx['mode'] = 'subject'
            ctx['subject_label'] = subject.replace('_', ' ').title()
            ctx['entries'], ctx['stats'] = _subject_sheet(students, by_student, subject)
        else:
            subject = ''
            ctx['mode'] = 'overview'
            ctx['overview'] = _overview(students, by_student)

    filters = {k: v for k, v in {
        'class_name': class_name, 'study_area': study_area, 'subject': subject, 'q': text,
        'term': term, 'academic_year': year}.items() if v}

    return _no_store(current_app.make_response(render_template(
        'admin_raw_scores.html',
        classes=classes, areas=areas, terms=terms, years=years,
        term=term, year=year, class_name=class_name, study_area=study_area,
        subject=subject, q=text, groups=_groups(), grand_max=CLASS_TOTAL_MAX, filters=filters, school=setting,
        **ctx,
    )))


# ── adjust a raw score ───────────────────────────────────────────────────────

def _fail(message, status=400):
    return jsonify(ok=False, error=message), status


@raw_scores_bp.post('/adjust')
def adjust():
    data = request.get_json(silent=True) or {}

    try:
        student_id = int(data.get('student_id'))
    except (TypeError, ValueError):
        return _fail('Choose a student first.')
    subject = str(data.get('subject') or '').strip()
    category = str(data.get('category') or '').strip()
    term = str(data.get('term') or '').strip()
    year = str(data.get('academic_year') or '').strip()
    session_value = str(data.get('session') or '').strip() or None
    reason = re.sub(r'\s+', ' ', str(data.get('reason') or '')).strip()

    if category not in RAW_SCORE_CATEGORIES:
        return _fail('That assessment type cannot be adjusted here.')
    if not subject or not term or not year:
        return _fail('Subject, term and academic year are required.')
    if len(reason) < MIN_REASON_LENGTH:
        return _fail(f'Give a reason of at least {MIN_REASON_LENGTH} characters. '
                     'It is kept in the activity log.')

    try:
        new_score = float(data.get('score'))
    except (TypeError, ValueError):
        return _fail('Enter the score as a number.')
    if not math.isfinite(new_score):
        return _fail('Enter the score as a number.')
    new_score = round(new_score, 2)

    student = db.session.get(Student, student_id)
    if student is None:
        return _fail('That student no longer exists.', 404)

    existing = Assessment.find_active_slot(
        student.id, subject, category, term, year, session_value,
    )

    max_score = float(existing.max_score or _max_for(category)) if existing else _max_for(category)
    if new_score < 0 or new_score > max_score:
        return _fail(f'The score must be between 0 and {max_score:g}.')

    try:
        if existing:
            old_score = float(existing.score or 0)
            if abs(old_score - new_score) < 1e-9:
                return _fail('That is already the recorded score.')
            existing.score = new_score
            target = existing
        else:
            # Only fill blanks for a subject the student already has marks in.
            has_subject = (Assessment.query
                           .filter(Assessment.student_id == student.id,
                                   Assessment.subject == subject,
                                   Assessment.term == term,
                                   Assessment.academic_year == year,
                                   _not_archived())
                           .order_by(Assessment.date_recorded.desc(), Assessment.id.desc())
                           .first())
            if has_subject is None:
                return _fail('This student has no marks in that subject.')
            old_score = None
            target = Assessment(
                student_id=student.id, category=category, subject=subject,
                class_name=student.class_name, score=new_score, max_score=max_score,
                term=term, academic_year=year,
                session=session_value if session_value is not None else has_subject.session,
                assessor=current_user.username, teacher_id=None,
            )
            db.session.add(target)

        details = (f'student_id={student.id}; student={_clean(student.full_name())}; '
                   f'subject={_clean(subject)}; category={category}; term={_clean(term)}; '
                   f'year={_clean(year)}; old={"none" if old_score is None else f"{old_score:g}"}; '
                   f'new={new_score:g}; reason={_clean(reason)}')
        log = ActivityLog(user_id=current_user.id, action=ADJUST_ACTION, details=details,
                          ip_address=request.remote_addr)
        db.session.add(log)
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception('Raw score adjustment failed for student %s', student_id)
        return _fail('The score could not be saved and nothing was changed. Please try again.', 500)

    _clear_incomplete_cache()
    labels = current_app.config.get('CATEGORY_LABELS', {})
    entry = _history_entry(log, labels)
    for private in ('_key', '_term', '_year'):
        entry.pop(private)

    # Recompute the subject's totals and the 100% mark so the page can refresh them.
    rows = build_sheet(student, term, year)
    row = next((r for r in rows if r['subject'] == subject), None)
    row_json = None if row is None else {k: row[k] for k in
                                         ('calc', 'total', 'total_max', 'class_pct', 'entered', 'pct100', 'grade')}
    return jsonify(ok=True, assessment_id=target.id, score=new_score, max=max_score,
                   created=old_score is None, history=entry,
                   row=row_json, summary=sheet_summary(rows))


# ── printing ─────────────────────────────────────────────────────────────────

def _statement(student, term, year):
    rows = build_sheet(student, term, year)
    return {'student': student, 'rows': rows, 'summary': sheet_summary(rows)}


def _render_statements(statements, term, year, scope_label, skipped=0):
    return _no_store(current_app.make_response(render_template(
        'raw_score_statement_print.html',
        statements=statements, groups=_groups(), term=term, year=year,
        school=_setting(), issued_on=_utcnow(), issued_by=current_user.username,
        scope_label=scope_label, skipped=skipped,
    )))


@raw_scores_bp.get('/student/<int:student_id>/print')
def print_student(student_id):
    student = db.session.get(Student, student_id)
    if student is None:
        abort(404)
    term, year = _period_from_args(_setting())
    statement = _statement(student, term, year)
    _log_print(f'student_id={student.id}; student={_clean(student.full_name())}; '
               f'term={_clean(term)}; year={_clean(year)}')
    return _render_statements([statement], term, year, student.full_name())


@raw_scores_bp.get('/class/print')
def print_class():
    class_name = (request.args.get('class_name') or '').strip()
    study_area = (request.args.get('study_area') or '').strip()
    if not class_name:
        abort(400)
    term, year = _period_from_args(_setting())

    students = _roster_query(class_name, study_area, '').limit(CLASS_PRINT_LIMIT).all()
    statements = [s for s in (_statement(st, term, year) for st in students) if s['rows']]
    skipped = len(students) - len(statements)
    scope = class_name + (f" ({study_area.replace('_', ' ').title()})" if study_area else '')
    _log_print(f'class={_clean(class_name)}; study_area={_clean(study_area)}; '
               f'term={_clean(term)}; year={_clean(year)}; printed={len(statements)}; '
               f'no_marks={skipped}')
    return _render_statements(statements, term, year, scope, skipped)


def _log_print(details):
    try:
        db.session.add(ActivityLog(user_id=current_user.id, action=PRINT_ACTION,
                                   details=details, ip_address=request.remote_addr))
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception('Could not log raw score print')
