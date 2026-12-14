"""
template_export.py  -  previous / archived results in the SCHOOL'S OWN Excel template
══════════════════════════════════════════════════════════════════════════════════════
Fills student_template.xlsx (the same workbook the rest of the app exports) with the
results of any academic year and semester, current OR archived, using the app's own
AssessmentTemplateUpdater. So the download keeps everything the school built into the
template: logo, header cells, formulas, grade table, colours and layout.

One sheet per subject and class, exactly like Admin -> Students -> Export, except that:
  * archived marks are included;
  * the semester and academic year written in the header are the ones you asked for
    (the old export always printed the CURRENT semester);
  * each result is placed in the class it was recorded in, not the student's class today.
Several semesters are delivered as a ZIP with one workbook per semester.
"""

from __future__ import annotations

import io
import os
import re
import shutil
import tempfile
import zipfile

from flask import current_app

import analytics as an

MAX_STUDENTS_PER_SHEET = 100          # the template ships with formula rows 10-110 (101 students)


class TemplateMissing(Exception):
    pass


def template_path():
    """Same lookup as app._get_assessment_template_path: uploaded copy first, then the repo copy."""
    cfg = current_app.config
    filename = cfg.get('ASSESSMENT_TEMPLATE_FILE', 'student_template.xlsx')
    runtime = os.path.join(cfg['TEMPLATE_FOLDER'], filename)
    repo = os.path.join(cfg.get('REPO_TEMPLATE_FOLDER') or '', filename)
    if os.path.exists(runtime):
        return runtime
    if cfg.get('REPO_TEMPLATE_FOLDER') and os.path.exists(repo):
        os.makedirs(os.path.dirname(runtime), exist_ok=True)
        shutil.copy2(repo, runtime)
        return runtime
    raise TemplateMissing('The school template (student_template.xlsx) was not found in templates_excel/. '
                          'Upload it under Admin > Settings first.')


def _student_dict(row, sheet_class):
    s = row['scores']
    d = {
        'student_id': row['student_code'], 'last_name': row['last_name'], 'first_name': row['first_name'],
        'middle_name': row['middle_name'], 'ref_id': row['reference_number'],
        'study_area': an.study_area_label(row['study_area']),
        'sheet_subject': row['subject_key'], 'sheet_class': sheet_class,
    }
    for cat in ('ica1', 'ica2', 'icp1', 'icp2', 'gp1', 'gp2', 'practical', 'mid_term', 'end_term'):
        d[cat] = s.get(cat, 0)                     # blank in the data = 0 in the template, as in the app's own export
    return d


def sheet_groups(rows):
    """[(subject_key, class_label_on_sheet, [row, ...])] in class order, then subject, then surname."""
    buckets = {}
    for r in rows:
        buckets.setdefault((r['class_key'], r['subject_key']), []).append(r)
    out = []
    for (ck, sk), items in sorted(buckets.items(), key=lambda kv: (an.class_order_index(kv[1][0]['class']), kv[0][1])):
        items.sort(key=lambda r: (r['last_name'].lower(), r['first_name'].lower()))
        cls = items[0]['class']
        for part, start in enumerate(range(0, len(items), MAX_STUDENTS_PER_SHEET), start=1):
            chunk = items[start:start + MAX_STUDENTS_PER_SHEET]
            label = cls if part == 1 else f'{cls} (part {part})'
            out.append((sk, label, chunk))
    return out


def term_year_text(term, year):
    """'Semester 3 2025-2026', the same shape the template header gets from the app."""
    return f'{an.term_label(term)} {an.norm_year(year)}'.strip()


def build_template_workbook(rows, term, year, tpl_path=None):
    """One semester's results in the school template. Returns the .xlsx as bytes."""
    from template_updater import AssessmentTemplateUpdater

    tpl = tpl_path or template_path()
    groups = sheet_groups(rows)
    if not groups:
        raise ValueError('There are no results to put in the template.')
    students = [_student_dict(r, label) for _sk, label, chunk in groups for r in chunk]

    fd, out_path = tempfile.mkstemp(suffix='.xlsx')
    os.close(fd)
    try:
        upd = AssessmentTemplateUpdater(tpl)
        upd.load_template()
        upd.update_school_info(term_year=term_year_text(term, year))
        upd.add_students_batch(students, per_sheet=True)
        upd.save_workbook(out_path)
        with open(out_path, 'rb') as fh:
            return fh.read()
    finally:
        try:
            os.remove(out_path)
        except OSError:
            pass


def build_template_download(rows, tpl_path=None):
    """
    (bytes, extension, number_of_semesters).
    One semester -> a single .xlsx. Several semesters -> a .zip with one workbook per semester.
    """
    tpl = tpl_path or template_path()
    by_period = {}
    for r in rows:
        by_period.setdefault((r['year'], r['term']), []).append(r)
    periods = sorted(by_period, key=lambda k: (k[0], an.term_sort_key(k[1])))
    if len(periods) == 1:
        year, term = periods[0]
        return build_template_workbook(by_period[periods[0]], term, year, tpl), 'xlsx', 1

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        for year, term in periods:
            name = f"Results_{an.year_label(year).replace('/', '-')}_{re.sub(r'[^A-Za-z0-9]+', '-', an.term_label(term))}.xlsx"
            zf.writestr(name, build_template_workbook(by_period[(year, term)], term, year, tpl))
    return buf.getvalue(), 'zip', len(periods)
