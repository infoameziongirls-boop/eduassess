from io import BytesIO
import os
import shutil
import sys

import pytest
from openpyxl import load_workbook

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from analytics import load_results, scope_for, summarize, teacher_lookup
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
        add_result(students[2], 'English Language', 85, year='2024-2025', archived=True)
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
        '/analytics?class=Form+1&subject=Mathematics&year=2025-2026&term=term1',
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert b'Results Analytics' in response.data
    assert b'Form 1' in response.data
    assert b'Mathematics' in response.data
    assert b'<td class="fw-semibold">English Language</td>' not in response.data
    assert b'Class and subject analysis' in response.data


def test_report_counts_grades_and_averages_per_student(analytics_client):
    _client, admin, _teacher = analytics_client
    with app.app_context():
        results = load_results(
            scope=scope_for(admin),
            source='current',
            term='term1',
            year='2025-2026',
            class_name='Form 1',
            subject='Mathematics',
        )
        report = summarize(results.rows, results.registered, teacher_lookup())

    assert results.record_count == 28
    assert report[0]['analysed'] == 2
    assert report[0]['grades']['A1'] == 1
    assert report[0]['grades']['F9'] == 1
    assert report[0]['average'] == 50


def test_teacher_analytics_is_limited_to_assigned_subject_and_class(analytics_client):
    client, _admin, teacher = analytics_client
    _login(client, teacher)

    response = client.get(
        '/analytics?subject=English+Language&class=Form+1',
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert b'English Language' not in response.data
    assert b'Form 2' not in response.data
    assert b'Mathematics' in response.data
    assert b'Form 1' in response.data
    assert b'Download results' not in response.data
    assert b'/analytics/downloads' not in response.data


def test_archived_analytics_uses_only_archived_period_records(analytics_client):
    client, admin, _teacher = analytics_client
    _login(client, admin)

    response = client.get(
        '/analytics?archived=1&year=2024-2025&term=term1&subject=Mathematics',
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert b'Past semester.' in response.data
    assert b'2024/2025' in response.data
    with app.app_context():
        archived = load_results(
            scope=scope_for(admin),
            source='archive',
            term='term1',
            year='2024-2025',
            subject='Mathematics',
        )
    assert archived.record_count > 0
    assert archived.archived_records == archived.record_count
    assert {row['year'] for row in archived.rows} == {'2024-2025'}


def test_non_staff_cannot_view_analytics(analytics_client):
    client, _admin, _teacher = analytics_client
    with app.app_context():
        parent_user = User(username='analytics_parent', password_hash='x', role='parent')
        db.session.add(parent_user)
        db.session.commit()
        _login(client, parent_user)

    assert client.get('/analytics', follow_redirects=True).status_code == 403


def test_admin_dashboard_has_results_archive_quick_action(analytics_client):
    client, admin, _teacher = analytics_client
    _login(client, admin)

    response = client.get('/')

    assert response.status_code == 200
    assert b'href="/analytics/downloads"' in response.data
    assert b'Results Archive &amp; Downloads' in response.data


def test_results_downloads_and_exports_are_admin_only(analytics_client):
    client, _admin, teacher = analytics_client
    _login(client, teacher)

    assert client.get('/analytics/downloads').status_code == 403
    assert client.get('/analytics/download?format=csv&year=2025-2026&term=term1').status_code == 403

    analytics_page = client.get('/analytics/')
    assert analytics_page.status_code == 200
    assert b'Results Downloads' not in analytics_page.data


def test_results_downloads_include_archived_periods_and_school_template(analytics_client, tmp_path, monkeypatch):
    client, admin, _teacher = analytics_client
    _login(client, admin)

    repo_templates = tmp_path / 'repo_templates'
    runtime_templates = tmp_path / 'runtime_templates'
    repo_templates.mkdir()
    runtime_templates.mkdir()
    source_template = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), 'templates_excel', 'student_template.xlsx'
    )
    shutil.copy2(source_template, repo_templates / 'student_template.xlsx')
    runtime_template = runtime_templates / 'student_template.xlsx'
    shutil.copy2(source_template, runtime_template)
    uploaded_workbook = load_workbook(runtime_template)
    uploaded_workbook.active['B1'] = 'Uploaded template marker'
    uploaded_workbook.save(runtime_template)
    monkeypatch.setitem(app.config, 'REPO_TEMPLATE_FOLDER', str(repo_templates))
    monkeypatch.setitem(app.config, 'TEMPLATE_FOLDER', str(runtime_templates))

    page = client.get('/analytics/downloads')
    template_response = client.get(
        '/analytics/download?format=xlsx&year=2024-2025&term=term1&source=archive'
    )
    analysis_response = client.get(
        '/analytics/download?format=xlsx&layout=analysis&year=2024-2025&term=term1&source=archive'
    )

    assert page.status_code == 200
    assert b'2024/2025' in page.data
    assert b'Print / Save as PDF' in page.data
    assert b'window.print()' in page.data
    assert b'an-period-actions' in page.data
    assert template_response.status_code == 200
    assert 'attachment' in template_response.headers.get('Content-Disposition', '')

    template_workbook = load_workbook(BytesIO(template_response.data), read_only=True, data_only=False)
    assert any('Mathematics' in sheet_name for sheet_name in template_workbook.sheetnames), \
        template_workbook.sheetnames
    template_sheet = next(
        template_workbook[sheet_name]
        for sheet_name in template_workbook.sheetnames
        if 'Mathematics' in sheet_name
    )
    assert template_sheet['B1'].value == 'Uploaded template marker'
    assert template_sheet['B2'].value == 'Mathematics'
    assert template_sheet['B3'].value == 'Semester 1 2024-2025'
    assert template_sheet['B4'].value == 'Form 1'
    assert template_sheet['C10'].value == 'One'
    assert template_sheet['D10'].value == 'Ama'
    assert template_sheet['H10'].value == 0
    assert template_sheet['J10'].data_type == 'f'
    english_sheet = next(
        template_workbook[sheet_name]
        for sheet_name in template_workbook.sheetnames
        if 'English Language' in sheet_name
    )
    assert english_sheet['B2'].value == 'English Language'
    assert english_sheet['B4'].value == 'Form 2'
    assert english_sheet['C10'].value == 'Three'
    assert english_sheet['D10'].value == 'Abena'
    assert english_sheet['H10'].value == 85
    template_workbook.close()

    analysis_workbook = load_workbook(BytesIO(analysis_response.data), read_only=True, data_only=True)
    assert {'Summary', 'Analysis', 'Results'}.issubset(analysis_workbook.sheetnames)
    results_sheet = analysis_workbook['Results']
    rows = list(results_sheet.values)
    assert any('Archived' in row for row in rows)
    analysis_workbook.close()
