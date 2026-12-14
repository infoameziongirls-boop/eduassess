"""
raw_score_routes.py  -  Admin and Teacher Raw Score Dashboard
═════════════════════════════════════════════════
Lets the administrator look up any student's RAW assessment scores (the marks
exactly as recorded), correct a mark when needed, and print a Raw Score
Statement for the student - one student at a time, or a whole class in one go.

Three views:
    Overview        every student in a class x every subject (100% mark + grade)
    Subject sheet   every student in a class for ONE subject, all raw marks
    Student         one student, every subject (printable statement)

Columns, per subject (the same chain as the school's Excel template):
    Mid Sem | Practical Portfolio | Individual Assessments (ICA 1 + ICA 2)
    | Group Project / Research (GP 1 + GP 2)
    | Total Class Score (out of 400) | Class Score 100%
    | End of Semester Exam | Final 100% Mark | Grade

None of the totals are calculated here: Total Class Score, Class Score 100%,
the Final 100% Mark and the Grade all come from the app's own
template_updater.calculate_scores_from_template, so they
always agrees with the student dashboard, class lists and Order of Merit. Like
that function, a cell showing several records for the same mark shows the BEST
one (scores_from_assessments keeps the highest).

Admins can view all subjects and students. Teachers are restricted to their
assigned classes, subject, and eligible student study areas on every view,
print, and adjustment request.

INSTALLATION (3 steps)
──────────────────────
  1. app.py, next to the other blueprint imports:
         from raw_score_routes import raw_scores_bp

  2. app.py, after  app.register_blueprint(promotion_bp):
         app.register_blueprint(raw_scores_bp)

  3. Copy into templates/:
         admin_raw_scores.html
         raw_score_statement_print.html
         base.html            (same file as yours + one admin sidebar link)

No database migration is needed. Adjustments are written to the existing
activity_logs table (action = 'adjust_raw_score').

How raw scores are adjusted
───────────────────────────
  * The new mark must be between 0 and the category maximum
    (CATEGORY_MAX_SCORES in app.py), and a reason is required.
  * One raw score per student / subject / category / term / year. If a teacher
    and an admin both entered the same cell, an adjustment updates every
    duplicate so the grade calculation cannot pick up a stale one.
  * Admins can fill blanks only for subjects the student already has marks in;
    teachers can enter the first mark for their assigned subject and class.
    New teacher-entered records are attributed to that teacher.
  * Old value, new value, reason, actor name and IP are logged.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from datetime import datetime, timezone
from functools import wraps

from flask import (Blueprint, abort, current_app, jsonify, render_template,
                   has_request_context, request)
from flask_login import current_user
from sqlalchemy import false, func, or_
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from db import db
from models import ActivityLog, Assessment, Setting, Student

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
def _admin_or_assigned_teacher():
    if not current_user.is_authenticated:
        return current_app.login_manager.unauthorized()
    is_admin = getattr(current_user, 'is_admin', None)
    if callable(is_admin) and is_admin():
        return
    is_teacher = getattr(current_user, 'is_teacher', None)
    if (not callable(is_teacher) or not is_teacher()
            or not _teacher_subject_key() or not _teacher_classes()):
        abort(403)


def _normalize_subject(value):
    return re.sub(r'[\s-]+', '_', str(value or '').strip().lower())


def _teacher_subject_key():
    return _canonical_subject_key(getattr(current_user, 'subject', ''))


def _canonical_subject_key(value):
    subject = _normalize_subject(value)
    if not subject:
        return ''
    for key, label in current_app.config.get('LEARNING_AREAS', []) or []:
        if subject in (_normalize_subject(key), _normalize_subject(label)):
            return _normalize_subject(key)
    return {'integrated_science': 'general_science'}.get(subject, subject)


def _teacher_subject_label():
    subject_key = _teacher_subject_key()
    for key, label in current_app.config.get('LEARNING_AREAS', []) or []:
        if _normalize_subject(key) == subject_key:
            return label
    return subject_key.replace('_', ' ').title()


def _teacher_classes():
    classes = getattr(current_user, 'get_classes_list', lambda: [])()
    return [name.strip() for name in classes if isinstance(name, str) and name.strip()]


def _teacher_subject_filter(query):
    if not current_user.is_authenticated or not current_user.is_teacher():
        return query
    subject_key = _teacher_subject_key()
    subject_names = {subject_key.replace('_', ' ')}
    for key, label in current_app.config.get('LEARNING_AREAS', []) or []:
        if _normalize_subject(key) == subject_key:
            subject_names.add(_normalize_subject(label).replace('_', ' '))
    if subject_key == 'general_science':
        subject_names.add('integrated science')
    expression = func.lower(func.trim(func.replace(
        func.replace(Assessment.subject, '_', ' '), '-', ' ')))
    return query.filter(expression.in_(subject_names))


def _teacher_student_allowed(student):
    return (student is not None
            and student.class_name in _teacher_classes()
            and _teacher_roster_query().filter(Student.id == student.id).first() is not None)


def _teacher_roster_query():
    """Students this teacher may assess in the assigned subject."""
    from app import (
        _get_study_area_subjects_config,
        _is_study_area_subjects_configured,
        get_teacher_students_query,
    )

    query = get_teacher_students_query(current_user)
    if query is None:
        return Student.query.filter(false())

    if not _is_study_area_subjects_configured(_get_study_area_subjects_config()):
        subject_student_ids = db.session.query(Assessment.student_id).filter(_not_archived())
        subject_student_ids = _teacher_subject_filter(subject_student_ids)
        query = query.filter(Student.id.in_(subject_student_ids))

    return query


def _is_teacher_request():
    return (has_request_context() and current_user.is_authenticated
            and current_user.is_teacher())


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
    terms_query = db.session.query(Assessment.term).filter(Assessment.term.isnot(None))
    years_query = db.session.query(Assessment.academic_year).filter(Assessment.academic_year.isnot(None))
    if current_user.is_authenticated and current_user.is_teacher():
        classes = _teacher_classes()
        if not classes:
            return [], []
        terms_query = terms_query.join(Student, Student.id == Assessment.student_id).filter(
            Student.class_name.in_(classes))
        years_query = years_query.join(Student, Student.id == Assessment.student_id).filter(
            Student.class_name.in_(classes))
        terms_query = _teacher_subject_filter(terms_query)
        years_query = _teacher_subject_filter(years_query)
    terms = {r[0] for r in terms_query.distinct()}
    years = {r[0] for r in years_query.distinct()}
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
    query = _teacher_roster_query() if _is_teacher_request() else Student.query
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
    query = _teacher_subject_filter(query)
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
    try:
        from template_updater import calculate_scores_from_template, scores_from_assessments
        raw = scores_from_assessments(assessments)
        if not raw:
            return None
        result = calculate_scores_from_template(raw)
        return {'final': round(float(result['final_score']), 2), 'grade': result.get('grade'),
                'class_total': round(float(result['total_class_score']), 2),
                'class_pct': round(float(result['pct_100']), 2)}
    except Exception:
        current_app.logger.exception('Could not compute the 100 percent mark')
        return None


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
        subject_key = _canonical_subject_key(a.subject) if _is_teacher_request() else a.subject
        bucket = per_subject.setdefault(subject_key, {'all': [], 'best': {}, 'count': {}, 'first': a})
        bucket['all'].append(a)
        bucket['count'][a.category] = bucket['count'].get(a.category, 0) + 1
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
                              'max': a.max_score or _max_for(cat), 'count': bucket['count'][cat]}
        if not cells:
            continue

        calc = {}
        for key, _label, parts in GROUP_DEFS:
            if len(parts) < 2:
                continue
            present = [cells[p] for p in parts if p in cells]
            calc[key] = ({'score': round(min(100.0, sum(c['score'] for c in present)), 2),
                          'n': len(present)} if present else {'score': None, 'n': 0})

        result = _template_result(bucket['all'])
        rows.append({
            'subject': subject, 'display': bucket['first'].get_subject_display(),
            'cells': cells, 'calc': calc,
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
    query = _teacher_subject_filter(query)
    if current_user.is_authenticated and current_user.is_teacher():
        classes = _teacher_classes()
        if not classes:
            return []
        query = query.filter(Student.class_name.in_(classes))
    if class_name:
        query = query.filter(Student.class_name == class_name)
    if study_area:
        query = query.filter(Student.study_area == study_area)
    if term:
        query = query.filter(Assessment.term == term)
    if year:
        query = query.filter(Assessment.academic_year == year)
    names = {r[0] for r in query.distinct() if r[0]}
    if current_user.is_authenticated and current_user.is_teacher():
        subject = _teacher_subject_key()
        return [(subject, _teacher_subject_label())] if subject else []
    options = [(n, n.replace('_', ' ').title()) for n in names]
    return sorted(options, key=lambda o: o[1].lower())


def _subject_sheet(students, by_student, subject):
    """Every student's raw marks for ONE subject, plus class statistics."""
    entries, without_marks = [], 0
    for st in students:
        rows = _rows_from_records([
            a for a in by_student.get(st.id, [])
            if (_canonical_subject_key(a.subject) == _canonical_subject_key(subject)
                if _is_teacher_request() else a.subject == subject)
        ])
        if rows:
            entries.append({'student': st, 'row': rows[0]})
        else:
            without_marks += 1
            if _is_teacher_request():
                entries.append({'student': st, 'row': {
                    'subject': _teacher_subject_key(),
                    'display': _teacher_subject_label(),
                    'cells': {},
                    'calc': {
                        'ica': {'score': None, 'n': 0},
                        'gp': {'score': None, 'n': 0},
                    },
                    'total': None, 'total_max': CLASS_TOTAL_MAX,
                    'class_pct': None, 'entered': 0, 'pct100': None, 'grade': None,
                }})
    pcts = [e['row']['pct100'] for e in entries if e['row']['pct100'] is not None]
    stats = {
        'count': len(entries) - without_marks, 'without_marks': without_marks,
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
    if current_user.is_authenticated and current_user.is_teacher():
        subject_key = _teacher_subject_key()
        entries = [e for e in entries if _canonical_subject_key(e['subject']) == subject_key]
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
    is_teacher = current_user.is_teacher()
    if is_teacher:
        teacher_classes = _teacher_classes()
        if class_name and class_name not in teacher_classes:
            abort(403)
        classes = sorted(teacher_classes)
        areas = []
        study_area = ''
        subject = _teacher_subject_key()
    labels = current_app.config.get('CATEGORY_LABELS', {})
    has_cohort_filter = is_teacher or bool(class_name or study_area or text)

    ctx = dict(mode='start', student=None, sheet=[], summary=None, history=[], adjusted=set(),
               entries=[], stats=None, overview=[], subject_options=[], subject_label='',
               truncated=False, roster_limit=ROSTER_LIMIT, cohort_size=0)

    student = db.session.get(Student, student_id) if student_id else None
    if student:
        if is_teacher and not _teacher_student_allowed(student):
            abort(404)
        ctx['mode'] = 'student'
        ctx['student'] = student
        ctx['sheet'] = build_sheet(student, term, year)
        ctx['summary'] = sheet_summary(ctx['sheet'])
        ctx['history'], ctx['adjusted'] = _adjustment_history(student, term, year, labels)
        if class_name or study_area:
            ctx['subject_options'] = _subject_options(class_name, study_area, term, year)
    elif has_cohort_filter:
        roster = _roster_query(class_name, study_area, text)
        if is_teacher:
            roster = roster.filter(Student.class_name.in_(_teacher_classes()))
        students = roster.limit(ROSTER_LIMIT + 1).all()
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
    reason = re.sub(r'\s+', ' ', str(data.get('reason') or '')).strip()

    if category not in RAW_SCORE_CATEGORIES:
        return _fail('That assessment type cannot be adjusted here.')
    if not subject or not term or not year:
        return _fail('Subject, semester and academic year are required.')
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
    if current_user.is_teacher():
        if _canonical_subject_key(subject) != _teacher_subject_key():
            return _fail('You may only adjust scores for your assigned subject.', 403)
        if not _teacher_student_allowed(student):
            return _fail('You may only adjust scores for students in your assigned classes.', 403)

    existing_query = Assessment.query.filter(
        Assessment.student_id == student.id,
        Assessment.category == category,
        Assessment.term == term,
        Assessment.academic_year == year,
        _not_archived(),
    )
    existing_query = (_teacher_subject_filter(existing_query) if current_user.is_teacher()
                      else existing_query.filter(Assessment.subject == subject))
    existing = (existing_query.order_by(Assessment.date_recorded.desc(), Assessment.id.desc())
                .all())

    max_score = float(existing[0].max_score or _max_for(category)) if existing else _max_for(category)
    if new_score < 0 or new_score > max_score:
        return _fail(f'The score must be between 0 and {max_score:g}.')

    try:
        if existing:
            old_score = max(float(a.score or 0) for a in existing)   # the value shown on screen
            if abs(old_score - new_score) < 1e-9 and all(
                    abs(a.score - new_score) < 1e-9 for a in existing):
                return _fail('That is already the recorded score.')
            for a in existing:
                a.score = new_score
            target = existing[0]
        else:
            # Admins can only fill an existing subject; teachers may initialize
            # their assigned subject for a student in one of their classes.
            subject_query = Assessment.query.filter(
                Assessment.student_id == student.id, _not_archived())
            subject_query = (_teacher_subject_filter(subject_query) if current_user.is_teacher()
                             else subject_query.filter(Assessment.subject == subject))
            has_subject = subject_query.first()
            if has_subject is None and not current_user.is_teacher():
                return _fail('This student has no marks in that subject.')
            old_score = None
            setting = _setting()
            target_subject = _teacher_subject_key() if current_user.is_teacher() else subject
            target = Assessment(
                student_id=student.id, category=category, subject=target_subject,
                class_name=student.class_name, score=new_score, max_score=max_score,
                term=term, academic_year=year,
                session=((has_subject.session if has_subject else None)
                         or (setting.current_session if setting else None)),
                assessor=current_user.username,
                teacher_id=current_user.id if current_user.is_teacher() else None,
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
    except IntegrityError:
        db.session.rollback()
        return _fail(
            'Someone else has just recorded this mark. Reload the page to see it, then adjust it.',
            409,
        )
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
    row = next((r for r in rows if
                (_canonical_subject_key(r['subject']) == _teacher_subject_key()
                 if current_user.is_teacher() else r['subject'] == subject)), None)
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
    if current_user.is_teacher() and not _teacher_student_allowed(student):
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
    if current_user.is_teacher() and class_name not in _teacher_classes():
        abort(404)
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
