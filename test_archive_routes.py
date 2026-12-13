from io import BytesIO
import os
import sys

import pytest
from openpyxl import load_workbook

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app import app, db
from models import Assessment, Student, User


@pytest.fixture
def client():
    app.config['TESTING'] = True
    app.config['WTF_CSRF_ENABLED'] = False
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'

    with app.app_context():
        ext = app.extensions.get('sqlalchemy')
        if ext and hasattr(ext, '_app_engines'):
            ext._app_engines[app].clear()
            options = {'url': app.config['SQLALCHEMY_DATABASE_URI'], **ext._engine_options}
            ext._app_engines[app][None] = ext._make_engine(None, options, app)
        db.create_all()
        admin = User(username='archive_admin', password_hash='x', role='admin')
        graduate = Student(
            first_name='Ama',
            last_name='Mensah',
            student_number='STU001',
            class_name='Graduated 2027',
            study_area='science_a',
        )
        db.session.add_all([admin, graduate])
        db.session.commit()
        db.session.add(Assessment(
            student_id=graduate.id,
            category='end_term',
            subject='Mathematics',
            class_name='Form 3',
            score=80,
            max_score=100,
            term='term1',
            academic_year='2026-2027',
            archived=True,
        ))
        db.session.commit()
        client = app.test_client()
        with client.session_transaction() as session:
            session['_user_id'] = str(admin.id)
            session['_fresh'] = True
        yield client, graduate
        db.session.remove()
        db.drop_all()
        if ext and hasattr(ext, '_app_engines'):
            ext._app_engines[app].clear()


def test_archive_index_and_roster_render(client):
    test_client, student = client

    index_response = test_client.get('/admin/archive/')
    roster_response = test_client.get('/admin/archive/Graduated%202027')

    assert index_response.status_code == 200
    assert b'2026-2027' in index_response.data
    assert roster_response.status_code == 200
    assert student.student_number.encode() in roster_response.data


def test_archive_is_nested_by_academic_year_semester_and_class(client):
    test_client, student = client

    year_response = test_client.get('/admin/archive/year/2026-2027')
    semester_response = test_client.get('/admin/archive/year/2026-2027/semester/term1')
    class_response = test_client.get(
        '/admin/archive/year/2026-2027/semester/term1/class/Graduated%202027'
    )

    assert year_response.status_code == 200
    assert b'Semester 1' in year_response.data
    assert b'Semester 2' in year_response.data
    assert b'Semester 3' in year_response.data
    assert semester_response.status_code == 200
    assert b'Graduated 2027' in semester_response.data
    assert class_response.status_code == 200
    assert student.student_number.encode() in class_response.data


def test_archived_results_dashboard_and_excel_use_school_template(
        client, tmp_path, monkeypatch):
    test_client, _ = client
    template_dir = tmp_path / 'templates'
    upload_dir = tmp_path / 'uploads'
    monkeypatch.setitem(app.config, 'TEMPLATE_FOLDER', str(template_dir))
    monkeypatch.setitem(
        app.config,
        'REPO_TEMPLATE_FOLDER',
        os.path.join(os.path.dirname(os.path.abspath(__file__)), 'templates_excel'),
    )
    monkeypatch.setitem(app.config, 'UPLOAD_FOLDER', str(upload_dir))

    with app.app_context():
        student = Student(
            first_name='Kofi',
            last_name='Boateng',
            student_number='STU002',
            student_id_code='ADM002',
            reference_number='REF002',
            class_name='Form 2',
            study_area='science_a',
        )
        classmate = Student(
            first_name='Kojo',
            last_name='Doe',
            student_number='STU003',
            student_id_code='ADM003',
            class_name='Form 2',
            study_area='science_a',
        )
        db.session.add(student)
        db.session.add(classmate)
        db.session.commit()
        db.session.add(Assessment(
            student_id=student.id,
            category='end_term',
            subject='Mathematics',
            class_name='Form 2',
            score=76,
            max_score=100,
            term='term3',
            academic_year='2025-2026',
            archived=True,
        ))
        db.session.add(Assessment(
            student_id=classmate.id,
            category='ica1',
            subject='Mathematics',
            class_name='Form 2',
            score=35,
            max_score=50,
            term='term3',
            academic_year='2025-2026',
            archived=True,
        ))
        db.session.add(Assessment(
            student_id=student.id,
            category='end_term',
            subject='Science',
            class_name='Form 2',
            score=85,
            max_score=100,
            term='term3',
            academic_year='2025-2026',
            archived=True,
        ))
        db.session.commit()

    home = test_client.get('/')
    dashboard = test_client.get('/admin/archive/results')
    download = test_client.get(
        '/admin/archive/results.xlsx?academic_year=2025-2026&term=term3'
    )

    assert home.status_code == 200
    assert b'Past Results Excel' in home.data
    assert dashboard.status_code == 200
    assert b'2025-2026' in dashboard.data
    assert b'Semester 3' in dashboard.data
    assert b'Download Excel' in dashboard.data
    assert download.status_code == 200
    assert 'archived_results_2025-2026_term3.xlsx' in download.headers['Content-Disposition']

    workbook = load_workbook(BytesIO(download.data), data_only=False)
    assert set(workbook.sheetnames) == {'Mathematics – Form 2', 'Science – Form 2'}
    math_sheet = workbook['Mathematics – Form 2']
    assert math_sheet['B2'].value == 'Mathematics'
    assert math_sheet['B3'].value == 'Semester 3 2025-2026'
    assert math_sheet['B4'].value == 'Form 2'
    assert math_sheet['B10'].value == 'ADM002'
    assert math_sheet['C10'].value == 'Boateng'
    assert math_sheet['D10'].value == 'Kofi'
    assert math_sheet['F10'].value == 'REF002'
    assert math_sheet['V10'].value == 76
    assert math_sheet['H11'].value == 35
    assert str(math_sheet['X10'].value).startswith('=')
    assert workbook['Science – Form 2']['V10'].value == 85
    workbook.close()
    download.close()
    assert not list(upload_dir.glob('archived_results_*'))


def test_archived_results_download_is_admin_only(client):
    test_client, _ = client
    with app.app_context():
        teacher = User(username='archive_teacher', password_hash='x', role='teacher')
        db.session.add(teacher)
        db.session.commit()
        teacher_id = teacher.id

    with test_client.session_transaction() as session:
        session['_user_id'] = str(teacher_id)
        session['_fresh'] = True

    assert test_client.get('/admin/archive/results').status_code == 403
    assert test_client.get(
        '/admin/archive/results.xlsx?academic_year=2026-2027&term=term1'
    ).status_code == 403