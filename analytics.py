from collections import defaultdict

from sqlalchemy import func

from db import db
from models import Assessment, Setting, Student
from template_updater import (
    CATEGORY_MAX,
    _grade,
    calculate_scores_from_template,
)

GRADE_ORDER = ('A1', 'B2', 'B3', 'C4', 'C5', 'C6', 'D7', 'E8', 'F9')


def _base_assessment_query(teacher, archived):
    query = (
        db.session.query(Assessment)
        .join(Student, Student.id == Assessment.student_id)
        .filter(Assessment.archived.is_(archived))
    )

    if teacher is None:
        return query

    if not teacher.subject:
        return query.filter(False)

    query = query.filter(Assessment.subject == teacher.subject)
    teacher_classes = teacher.get_classes_list()
    if teacher_classes:
        query = query.filter(
            func.coalesce(Assessment.class_name, Student.class_name).in_(teacher_classes)
        )

    from app import _get_study_area_subjects_config, _is_study_area_subjects_configured

    study_area_subjects = _get_study_area_subjects_config()
    assigned_areas = teacher.get_assigned_study_areas()
    if assigned_areas:
        query = query.filter(Student.study_area.in_(assigned_areas))
    elif _is_study_area_subjects_configured(study_area_subjects):
        return query.filter(False)

    if not teacher_classes and not assigned_areas:
        return query.filter(False)

    return query


def _query_options(query):
    class_label = func.coalesce(Assessment.class_name, Student.class_name)
    dimensions = (
        query.with_entities(
            class_label,
            Assessment.subject,
            Assessment.academic_year,
            Assessment.term,
            Student.study_area,
        )
        .distinct()
        .all()
    )
    return {
        'classes': sorted({row[0] for row in dimensions if row[0]}),
        'subjects': sorted({row[1] for row in dimensions if row[1]}),
        'academic_years': sorted(
            {row[2] for row in dimensions if row[2]}, reverse=True
        ),
        'terms': sorted({row[3] for row in dimensions if row[3]}),
        'study_areas': sorted({row[4] for row in dimensions if row[4]}),
    }


def get_analytics_report(
    *,
    teacher=None,
    class_name=None,
    subject=None,
    study_area=None,
    academic_year=None,
    term=None,
    archived=False,
):
    """Build class and subject statistics from one selected results period."""
    scoped_query = _base_assessment_query(teacher, archived)
    options = _query_options(scoped_query)

    cohort_query = scoped_query
    result_query = scoped_query
    class_label = func.coalesce(Assessment.class_name, Student.class_name)
    if class_name:
        cohort_query = cohort_query.filter(class_label == class_name)
        result_query = result_query.filter(class_label == class_name)
    if study_area:
        cohort_query = cohort_query.filter(Student.study_area == study_area)
        result_query = result_query.filter(Student.study_area == study_area)
    if academic_year:
        cohort_query = cohort_query.filter(Assessment.academic_year == academic_year)
        result_query = result_query.filter(Assessment.academic_year == academic_year)
    if term:
        cohort_query = cohort_query.filter(Assessment.term == term)
        result_query = result_query.filter(Assessment.term == term)
    if subject:
        result_query = result_query.filter(Assessment.subject == subject)

    settings = Setting.query.first()
    current_roster = bool(
        not archived
        and settings
        and academic_year == settings.current_academic_year
        and term == settings.current_term
    )
    if current_roster:
        if teacher is None:
            student_query = Student.query
        else:
            from app import get_teacher_students_query

            student_query = get_teacher_students_query(teacher)
        if student_query is None:
            total_students = 0
        else:
            if class_name:
                student_query = student_query.filter(Student.class_name == class_name)
            if study_area:
                student_query = student_query.filter(Student.study_area == study_area)
            total_students = student_query.count()
    else:
        total_students = (
            cohort_query.with_entities(Assessment.student_id).distinct().count()
        )

    if not archived and settings:
        options['academic_years'] = sorted(
            set(options['academic_years']) | {settings.current_academic_year},
            reverse=True,
        )
        options['terms'] = sorted(set(options['terms']) | {settings.current_term})
    class_label = func.coalesce(Assessment.class_name, Student.class_name)
    result_rows = (
        result_query.with_entities(
            Assessment.student_id,
            Assessment.subject,
            class_label.label('class_name'),
            Assessment.category,
            func.max(Assessment.score).label('score'),
            func.count(Assessment.id).label('record_count'),
        )
        .group_by(
            Assessment.student_id,
            Assessment.subject,
            class_label,
            Assessment.category,
        )
        .all()
    )

    by_student_subject = defaultdict(lambda: {'scores': {}, 'record_count': 0})
    for row in result_rows:
        result_class = row.class_name or 'Unspecified class'
        result = by_student_subject[(result_class, row.student_id, row.subject)]
        result['record_count'] += row.record_count
        if row.category in CATEGORY_MAX:
            result['scores'][row.category] = float(row.score or 0)

    subject_results = defaultdict(list)
    student_results = defaultdict(list)
    for (result_class, student_id, result_subject), result in by_student_subject.items():
        raw_scores = result['scores']
        if not raw_scores:
            continue
        final_score = float(calculate_scores_from_template(raw_scores)['final_score'])
        subject_results[(result_class, result_subject)].append(
            (student_id, final_score, result['record_count'])
        )
        student_results[(result_class, student_id)].append(final_score)

    performance_summary = []
    for (result_class, result_subject), results in sorted(subject_results.items()):
        scores = [score for _student_id, score, _record_count in results]
        performance_summary.append({
            'class_name': result_class,
            'subject': result_subject,
            'total_assessments': sum(record_count for _student_id, _score, record_count in results),
            'student_count': len(results),
            'avg_percentage': sum(scores) / len(scores),
            'min_percentage': min(scores),
            'max_percentage': max(scores),
        })

    grade_distribution = {grade: 0 for grade in GRADE_ORDER}
    overall_scores = [
        sum(scores) / len(scores) for scores in student_results.values() if scores
    ]
    for score in overall_scores:
        grade = _grade(score)['grade']
        grade_distribution[grade] += 1

    return {
        'options': options,
        'total_students': total_students,
        'assessment_count': sum(row.record_count for row in result_rows),
        'class_average': sum(overall_scores) / len(overall_scores) if overall_scores else None,
        'grade_distribution': grade_distribution,
        'performance_summary': performance_summary,
        'graded_students': len(overall_scores),
        'current_roster': current_roster,
    }
