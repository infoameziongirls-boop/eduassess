import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from analytics import get_analytics_report
from app import app, db
from models import Assessment, Setting, Student, SystemConfig, User


@pytest.fixture
def analytics_client():
    app.config['TESTING'] = True
    app.config['WTF_CSRF_ENABLED'] = False
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'

    ext = app.extensions.get('sqlalchemy')
    if ext and hasattr(ext, '_app_engines'):
        ext._app_engines[app].clear()
        options = {'url': app.config['SQLALCHEMY_DATABASE_URI'], **ext._engine_options}
        ext._app_engines[app][None] = ext._make_engine(None, options, app)

    with app.app_context():
        db.create_all()
        SystemConfig.set_config('STUDY_AREA_SUBJECTS', {})
        admin = User(username='analytics_admin', password_hash='x', role='admin')
        teacher = User(username='analytics_teacher', password_hash='x', role='teacher', subject='Mathematics')
        teacher.set_classes_list(['Form 1'])
        settings = Setting(current_term='term1', current_academic_year='2025-2026')
        students = [
            Student(first_name='Ama', last_name='One', student_number='AN001', class_name='Form 1'),
            Student(first_name='Esi', last_name='Two', student_number='AN002', class_name='Form 1'),
            Student(first_name='Abena', last_name='Three', student_number='AN003', class_name='Form 2'),
            Student(first_name='Akua', last_name='Four', student_number='AN004', class_name='Form 1'),
        ]
        db.session.add_all([admin, teacher, settings, *students])
        db.session.commit()

        def add_result(student, subject, score, *, year='2025-2026', term='term1', archived=False, class_name=None):
            for category in ('ica1', 'ica2', 'gp1', 'gp2', 'practical', 'mid_term', 'end_term'):
                db.session.add(Assessment(
                    student_id=student.id,
                    subject=subject,
                    category=category,
                    class_name=class_name or student.class_name,
                    score=score,
                    max_score=100,
                    term=term,
                    academic_year=year,
                    archived=archived,
                    teacher_id=teacher.id,
                ))

        add_result(students[0], 'Mathematics', 100)
        add_result(students[1], 'Mathematics', 0)
        add_result(students[0], 'English Language', 100)
        add_result(students[2], 'Mathematics', 100)
        add_result(students[0], 'Mathematics', 0, year='2024-2025', archived=True)
        db.session.commit()

        client = app.test_client()
        yield client, admin, teacher
        db.session.remove()
        db.drop_all()
        if ext and hasattr(ext, '_app_engines'):
            ext._app_engines[app].clear()


def _login(client, user):
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True


def test_admin_analytics_filters_by_class_subject_year_and_semester(analytics_client):
    client, admin, _teacher = analytics_client
    _login(client, admin)

    response = client.get(
        '/analytics?class=Form+1&subject=Mathematics&year=2025-2026&term=term1'
    )

    assert response.status_code == 200
    assert b'Students enrolled in class' in response.data
    assert b'Print / Save PDF' in response.data
    assert b'Form 1' in response.data
    assert b'Mathematics' in response.data
    assert b'<td class="fw-semibold">English Language</td>' not in response.data
    assert b'Archived results' in response.data
    assert b'2' in response.data


def test_report_counts_grades_and_averages_per_student(analytics_client):
    with app.app_context():
        report = get_analytics_report(
            class_name='Form 1',
            subject='Mathematics',
            academic_year='2025-2026',
            term='term1',
        )

    assert report['total_students'] == 3
    assert report['assessment_count'] == 14
    assert report['grade_distribution']['A1'] == 1
    assert report['grade_distribution']['F9'] == 1
    assert report['class_average'] == 50
    assert report['performance_summary'][0]['avg_percentage'] == 50


def test_teacher_analytics_is_limited_to_assigned_subject_and_class(analytics_client):
    client, _admin, teacher = analytics_client
    _login(client, teacher)

    response = client.get('/analytics?subject=English+Language&class=Form+1')

    assert response.status_code == 200
    assert b'English Language' not in response.data
    assert b'Form 2' not in response.data
    assert b'Mathematics' in response.data
    assert b'Form 1' in response.data


def test_archived_analytics_uses_only_archived_period_records(analytics_client):
    client, admin, _teacher = analytics_client
    _login(client, admin)

    response = client.get('/analytics?archived=1&year=2024-2025&term=term1&subject=Mathematics')

    assert response.status_code == 200
    assert b'Viewing archived assessment records' in response.data
    assert b'2024-2025' in response.data
    assert b'2025-2026' not in response.data


def test_non_staff_cannot_view_analytics(analytics_client):
    client, _admin, _teacher = analytics_client
    with app.app_context():
        parent_user = User(username='analytics_parent', password_hash='x', role='parent')
        db.session.add(parent_user)
        db.session.commit()
        _login(client, parent_user)

    assert client.get('/analytics').status_code == 403
