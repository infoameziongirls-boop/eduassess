"""
analytics.py  -  Results analytics engine
═════════════════════════════════════════
Replaces the old analytics.py. Everything here follows the same rules as the
school's Excel template so that numbers on the analytics pages always agree
with report cards:

  * the final mark and grade come from template_updater
    (scores_from_assessments / calculate_scores_from_template), never from a
    second, hand-written formula;
  * the grade scale is the one in template_updater._GPA_TABLE
    (A1 80+, B2 70+, B3 60+, C4 55+, C5 50+, C6 45+, D7 40+, E8 35+, F9 below);
  * a record's class is the class it was RECORDED in (Assessment.class_name),
    so results from before a promotion stay in the class they were taken in;
  * archived records (Assessment.archived = True) can be included, so history
    is never lost after promotion/archiving;
  * one database query per request, no per-student loops.

AUDIT: bugs in the previous version that this file fixes
  1. Wrong grade boundaries (B3 65, C4 60, C5 55, C6 50, D7 45, E8 40) that
     disagreed with the template scale, so a 62 was "C4" here and "B3" on the
     report card.
  2. No term / academic-year filter: marks from different semesters and years
     were blended into one average and one distribution.
  3. Archived records were excluded everywhere, so after a promotion the past
     results vanished from analytics.
  4. The class came from Student.class_name (today's class), so last year's
     Form 1 results were counted under Form 2 after promotion.
  5. The average was the mean of raw percentages across every category entry,
     not the official final mark.
  6. Division by max_score with no zero guard (an error on PostgreSQL).
  7. Teachers were scoped by "who typed the mark", not by their subject and
     classes, so marks entered by an admin or the API never showed up for the
     teacher, and the distribution ignored the teacher scope altogether.
  8. One extra database query per student (N+1) to compute grades.
"""

from __future__ import annotations

import re
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from flask import current_app
from sqlalchemy import case, func, or_

from db import db
from models import Assessment, Setting, Student, User

GRADE_ORDER = ['A1', 'B2', 'B3', 'C4', 'C5', 'C6', 'D7', 'E8', 'F9']
BANDS = [('A', ['A1']), ('B', ['B2', 'B3']), ('C', ['C4', 'C5', 'C6']), ('D', ['D7']), ('E', ['E8']), ('F', ['F9'])]
CREDIT_GRADES = frozenset({'A1', 'B2', 'B3', 'C4', 'C5', 'C6'})      # a credit pass is C6 or better
RAW_CATEGORIES = ['mid_term', 'practical', 'ica1', 'ica2', 'gp1', 'gp2', 'end_term']
# The school's Excel template also has ICP1/ICP2 input columns (supplementary, not part of the final grade).
TEMPLATE_CATEGORIES = RAW_CATEGORIES + ['icp1', 'icp2']
SOURCES = ('all', 'current', 'archive')
SOURCE_LABELS = {'all': 'Current and archived', 'current': 'Current records only', 'archive': 'Archive only'}


# ── small helpers ────────────────────────────────────────────────────────────

def norm(text):
    """'Form 1', 'form_1' and ' FORM 1 ' all become 'form_1'."""
    return re.sub(r'[^a-z0-9]+', '_', str(text or '').strip().lower()).strip('_')


def norm_year(year):
    return str(year or '').strip().replace('/', '-').replace(' ', '')


def year_variants(year):
    y = norm_year(year)
    return {y, y.replace('-', '/'), y.replace('-', ' - '), y.replace('-', ' / ')} if y else set()


def year_label(year):
    """2025-2026 -> 2025/2026 (the way the school writes it)."""
    return norm_year(year).replace('-', '/')


def pretty(text):
    return str(text or '').replace('_', ' ').title()


def class_order_index(class_name):
    levels = current_app.config.get('CLASS_LEVELS') or []
    key = norm(class_name)
    for i, (k, label) in enumerate(levels):
        if norm(k) == key or norm(label) == key:
            return (0, i)
    return (1, key)


def class_label(class_name):
    key = norm(class_name)
    for k, label in current_app.config.get('CLASS_LEVELS') or []:
        if norm(k) == key or norm(label) == key:
            return label
    return class_name or 'No class'


def term_order():
    return [k for k, _ in current_app.config.get('TERMS', [])]


def term_label(term):
    return dict(current_app.config.get('TERMS', [])).get(term, pretty(term) if term else 'Unknown')


def term_rank(term):
    order = term_order()
    return order.index(term) if term in order else -1


def term_sort_key(term):
    order = term_order()
    return (0, order.index(term)) if term in order else (1, str(term or ''))


def study_area_label(key):
    """The study area as the school writes it (falls back to a tidy version of the key)."""
    if not key:
        return ''
    try:
        configured = current_app.config.get('STUDY_AREAS') or []
        for item in configured:
            k, label = (item if isinstance(item, (list, tuple)) else (item.get('key') or item.get('value'), item.get('label'))) \
                if not isinstance(item, str) else (item, item)
            if k == key and label:
                return label
    except Exception:
        pass
    return pretty(key)


def grade_for(final):
    """The school's grade for a final mark, straight from template_updater."""
    from template_updater import _grade
    return _grade(final)['grade']


# ── who may see what ─────────────────────────────────────────────────────────

@dataclass
class Scope:
    """Admins see everything. A teacher sees only their own subject, in their own classes."""
    is_admin: bool
    subjects: frozenset | None = None
    classes: frozenset | None = None
    class_names: tuple = ()
    label: str = ''

    def allows(self, subject_key, class_key):
        if self.is_admin:
            return True
        if not self.subjects or subject_key not in self.subjects:
            return False
        return self.classes is None or class_key in self.classes


def scope_for(user):
    if user.is_admin():
        return Scope(True, None, None, (), 'All subjects and teachers')
    subject = norm(getattr(user, 'subject', None))
    classes = [c for c in (user.get_classes_list() or []) if c]
    label = pretty(user.subject) if user.subject else 'No subject assigned'
    if classes:
        label += ' · ' + ', '.join(classes)
    return Scope(False, frozenset([subject]) if subject else frozenset(),
                 frozenset(norm(c) for c in classes) if classes else None, tuple(classes), label)


# ── period handling ──────────────────────────────────────────────────────────

def current_period():
    s = Setting.query.first()
    return (s.current_term if s else None), (norm_year(s.current_academic_year) if s else None)


def _period_filter(query, term, year, source):
    if term:
        first = (term_order() or [None])[0]
        # Same rule as the transcript: an assessment with no term counts as the first semester.
        query = query.filter(or_(Assessment.term == term, Assessment.term.is_(None)) if term == first
                             else Assessment.term == term)
    if year:
        query = query.filter(Assessment.academic_year.in_(year_variants(year)))
    if source == 'current':
        query = query.filter(or_(Assessment.archived.is_(False), Assessment.archived.is_(None)))
    elif source == 'archive':
        query = query.filter(Assessment.archived.is_(True))
    return query


def available_periods(scope=None):
    """Every (academic year, semester) that has results, with how much is archived. Newest first."""
    q = db.session.query(
        Assessment.academic_year, Assessment.term,
        func.count(Assessment.id),
        func.count(func.distinct(Assessment.student_id)),
        func.sum(case((Assessment.archived.is_(True), 1), else_=0)),
    ).group_by(Assessment.academic_year, Assessment.term)
    if scope is not None and not scope.is_admin:
        variants = set()
        for s in scope.subjects or ():
            variants |= {s, s.replace('_', ' '), s.replace('_', ' ').title(), s.title()}
        q = q.filter(func.lower(Assessment.subject).in_({v.lower() for v in variants}) if variants else Assessment.id < 0)
        if scope.class_names:
            q = q.filter(Assessment.class_name.in_(scope.class_names))
    first = (term_order() or [None])[0]
    merged = {}
    for year, term, n, students, archived in q.all():
        key = (norm_year(year) or 'Unknown', term or first or '')
        m = merged.setdefault(key, {'records': 0, 'students': 0, 'archived': 0})
        m['records'] += int(n or 0)
        m['students'] = max(m['students'], int(students or 0))
        m['archived'] += int(archived or 0)
    out = [{'year': y, 'term': t, 'year_label': year_label(y), 'term_label': term_label(t), **v}
           for (y, t), v in merged.items()]
    out.sort(key=lambda p: (p['year'], term_rank(p['term'])), reverse=True)       # newest first
    return out


def class_strength(term, year, source):
    """Students per class in a period, from every subject (not limited by a teacher's scope)."""
    q = db.session.query(Assessment.class_name, func.count(func.distinct(Assessment.student_id)))
    q = _period_filter(q, term, year, source).filter(Assessment.class_name.isnot(None))
    return {norm(name): int(n) for name, n in q.group_by(Assessment.class_name).all()}


def teacher_lookup():
    """[(subject_key, class_keys or None, username)] for the admin's 'Teacher' column."""
    out = []
    for u in User.query.filter(User.role == 'teacher').all():
        if not u.subject:
            continue
        classes = {norm(c) for c in (u.get_classes_list() or []) if c}
        out.append((norm(u.subject), classes or None, u.username))
    return out


# ── loading and grading ──────────────────────────────────────────────────────

@dataclass
class ResultSet:
    rows: list = field(default_factory=list)          # one dict per student x subject x semester
    incomplete: int = 0                               # left out because no end-of-term exam mark yet
    record_count: int = 0                             # assessment records read
    archived_records: int = 0
    registered: dict = field(default_factory=dict)    # (year, term, class_key) -> students with any mark


def fetch_rows(*, term=None, year=None, source='all', scope=None, study_area=None):
    """The only database read: every matching assessment record in ONE query."""
    q = db.session.query(
        Assessment.student_id, Assessment.subject, Assessment.category, Assessment.score,
        Assessment.class_name, Assessment.term, Assessment.academic_year, Assessment.archived,
        Student.first_name, Student.middle_name, Student.last_name, Student.student_number,
        Student.study_area, Student.class_name.label('current_class'),
        Student.student_id_code, Student.reference_number,
    ).join(Student, Student.id == Assessment.student_id)
    q = _period_filter(q, term, year, source).filter(Assessment.category.in_(TEMPLATE_CATEGORIES))
    if study_area:
        q = q.filter(Student.study_area == study_area)
    if scope is not None and not scope.is_admin:
        variants = set()
        for s in scope.subjects or ():
            variants |= {s, s.replace('_', ' ')}
        q = q.filter(func.lower(Assessment.subject).in_(variants) if variants else Assessment.id < 0)
    return q.all()


def load_results(*, term=None, year=None, source='all', scope=None, class_name=None, subject=None,
                 study_area=None, require_exam=True):
    """Fetch, then group and grade."""
    raw = fetch_rows(term=term, year=year, source=source, scope=scope, study_area=study_area)
    return build_results(raw, scope=scope, class_name=class_name, subject=subject, require_exam=require_exam)


def build_results(raw_rows, *, scope=None, class_name=None, subject=None, require_exam=True):
    """Pure grading step (no database): group records per student x subject x semester and grade them."""
    from template_updater import calculate_scores_from_template

    first_term = (term_order() or [''])[0]
    class_filter, subject_filter = norm(class_name), norm(subject)
    groups = {}
    result = ResultSet()
    for r in raw_rows:
        result.record_count += 1
        if r.archived:
            result.archived_records += 1
        subj_key = norm(r.subject)
        key = (r.student_id, subj_key, r.term or first_term, norm_year(r.academic_year) or 'Unknown')
        g = groups.get(key)
        if g is None:
            g = groups[key] = {'scores': {}, 'classes': Counter(), 'archived': False, 'r': r, 'subject': r.subject}
        score = float(r.score) if r.score is not None else 0.0
        if r.category not in g['scores'] or score > g['scores'][r.category]:     # best score wins, as in template_updater
            g['scores'][r.category] = score
        g['classes'][r.class_name or r.current_class or ''] += 1
        g['archived'] = g['archived'] or bool(r.archived)

    for (student_id, subj_key, t, y), g in groups.items():
        r = g['r']
        cls = g['classes'].most_common(1)[0][0]
        cls_key = norm(cls)
        if scope is not None and not scope.allows(subj_key, cls_key):
            continue
        if class_filter and cls_key != class_filter:
            continue
        if subject_filter and subj_key != subject_filter:
            continue
        reg_key = (y, t, cls_key)
        result.registered.setdefault(reg_key, set()).add(student_id)
        s = g['scores']
        if require_exam and 'end_term' not in s:
            result.incomplete += 1
            continue
        calc = calculate_scores_from_template(s)
        ica_total = min(100.0, s.get('ica1', 0) + s.get('ica2', 0)) if ('ica1' in s or 'ica2' in s) else None
        gp_total = min(100.0, s.get('gp1', 0) + s.get('gp2', 0)) if ('gp1' in s or 'gp2' in s) else None
        name = ' '.join(p for p in (r.first_name, r.middle_name, r.last_name) if p)
        result.rows.append({
            'student_id': student_id, 'name': name, 'sort_name': f'{r.last_name}, {r.first_name}',
            'number': r.student_number, 'study_area': r.study_area,
            'student_code': r.student_id_code or '', 'reference_number': r.reference_number or '',
            'first_name': r.first_name or '', 'middle_name': r.middle_name or '', 'last_name': r.last_name or '',
            'scores': dict(s),
            'class': cls, 'class_key': cls_key, 'class_label': class_label(cls),
            'subject': pretty(g['subject']), 'subject_key': subj_key,
            'term': t, 'term_label': term_label(t), 'year': y, 'year_label': year_label(y),
            'archived': g['archived'],
            'raw': {c: s.get(c) for c in RAW_CATEGORIES},
            'ica_total': ica_total, 'gp_total': gp_total,
            'class_total': round(float(calc['total_class_score']), 2),
            'class_pct': round(float(calc['pct_100']), 2),
            'final': round(float(calc['final_score']), 2), 'grade': calc['grade'],
        })
    result.registered = {k: len(v) for k, v in result.registered.items()}
    return result


# ── statistics ───────────────────────────────────────────────────────────────

def _stats(finals):
    if not finals:
        return {'average': None, 'highest': None, 'lowest': None, 'median': None}
    return {'average': round(sum(finals) / len(finals), 2), 'highest': max(finals), 'lowest': min(finals),
            'median': round(statistics.median(finals), 2)}


def _grade_counts(grades):
    counts = Counter(grades)
    return {g: counts.get(g, 0) for g in GRADE_ORDER}


def _bands(grade_counts):
    return {band: sum(grade_counts[g] for g in members) for band, members in BANDS}


def summarize(rows, registered=None, teachers=None, incomplete_by=None):
    """One line per class x subject x semester: students, grade counts, average, highest, lowest."""
    registered = registered or {}
    buckets = defaultdict(list)
    for r in rows:
        buckets[(r['year'], r['term'], r['class_key'], r['subject_key'])].append(r)
    out = []
    for (year, term, cls_key, subj_key), items in buckets.items():
        finals = [i['final'] for i in items]
        grades = _grade_counts(i['grade'] for i in items)
        credit = sum(1 for i in items if i['grade'] in CREDIT_GRADES)
        out.append({
            'year': year, 'year_label': year_label(year), 'term': term, 'term_label': term_label(term),
            'class': items[0]['class'], 'class_key': cls_key, 'class_label': items[0]['class_label'],
            'subject': items[0]['subject'], 'subject_key': subj_key,
            'teachers': sorted({name for subj, classes, name in (teachers or [])
                                if subj == subj_key and (classes is None or cls_key in classes)}),
            'in_class': registered.get((year, term, cls_key), len(items)),
            'analysed': len(items),
            'grades': grades, 'bands': _bands(grades),
            'credit_rate': round(100.0 * credit / len(items), 1),
            'archived': any(i['archived'] for i in items),
            **_stats(finals),
        })
    out.sort(key=lambda s: (s['year'], term_sort_key(s['term']), class_order_index(s['class']), s['subject'].lower()))
    return out


def overview(rows, summary):
    """Headline numbers + chart data for whatever the filters currently select."""
    finals = [r['final'] for r in rows]
    grades = _grade_counts(r['grade'] for r in rows)
    by_subject = defaultdict(list)
    by_class = defaultdict(list)
    for r in rows:
        by_subject[r['subject']].append(r['final'])
        by_class[r['class_label']].append(r['final'])
    credit = sum(1 for r in rows if r['grade'] in CREDIT_GRADES)
    classes = sorted({s['class_key']: s['class_label'] for s in summary}.items(), key=lambda kv: class_order_index(kv[1]))
    subjects = sorted({s['subject_key']: s['subject'] for s in summary}.items(), key=lambda kv: kv[1].lower())
    cells = {f"{s['class_key']}|{s['subject_key']}": s['average'] for s in summary}
    return {
        'students': len({r['student_id'] for r in rows}), 'results': len(rows),
        'credit_rate': round(100.0 * credit / len(rows), 1) if rows else None,
        'grades': grades, 'bands': _bands(grades), **_stats(finals),
        'subject_averages': sorted(({'name': k, 'average': round(sum(v) / len(v), 2), 'n': len(v)} for k, v in by_subject.items()),
                                   key=lambda x: -x['average']),
        'class_averages': sorted(({'name': k, 'average': round(sum(v) / len(v), 2), 'n': len(v)} for k, v in by_class.items()),
                                 key=lambda x: class_order_index(x['name'])),
        'matrix': {'classes': classes, 'subjects': subjects, 'cells': cells},
    }


def rank_students(rows):
    """Ranking inside one class x subject x semester (ties share a position)."""
    ranked = sorted(rows, key=lambda r: (-r['final'], r['sort_name'].lower()))
    out, position, previous = [], 0, None
    for i, r in enumerate(ranked, start=1):
        if r['final'] != previous:
            position, previous = i, r['final']
        out.append({**r, 'position': position})
    return out


# ── compatibility wrappers (the old function names, now correct) ─────────────

def get_class_performance_summary(class_name=None, subject=None, teacher_id=None, study_area=None, term=None, year=None, source='all'):
    """Old API. Uses the current semester unless told otherwise; teacher_id now means 'that teacher's scope'."""
    cur_term, cur_year = current_period()
    scope = None
    if teacher_id:
        teacher = db.session.get(User, teacher_id)
        scope = scope_for(teacher) if teacher else Scope(False, frozenset(), None)
    rs = load_results(term=term or cur_term, year=year or cur_year, source=source, scope=scope,
                      class_name=class_name, subject=subject, study_area=study_area)
    return summarize(rs.rows, rs.registered, teacher_lookup())


def get_grade_distribution(subject=None, class_name=None, teacher_id=None, study_area=None, term=None, year=None, source='all'):
    """Old API: {'A1': n, ... 'F9': n} for the selection."""
    summary = get_class_performance_summary(class_name, subject, teacher_id, study_area, term, year, source)
    total = Counter()
    for s in summary:
        total.update(s['grades'])
    return {g: total.get(g, 0) for g in GRADE_ORDER}
