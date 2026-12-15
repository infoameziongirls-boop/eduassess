import pytest
from openpyxl import Workbook
from sqlalchemy import event

from app import app, db
from models import Assessment, Student, User


@pytest.fixture
def import_context(tmp_path):
    ext = app.extensions['sqlalchemy']
    original_config = {
        key: app.config.get(key)
        for key in ('SQLALCHEMY_DATABASE_URI', 'TESTING', 'WTF_CSRF_ENABLED', 'UPLOAD_FOLDER')
    }
    original_engines = dict(ext._app_engines[app])
    database_path = tmp_path / 'large-import.db'
    app.config.update(
        SQLALCHEMY_DATABASE_URI=f'sqlite:///{database_path}',
        TESTING=True,
        WTF_CSRF_ENABLED=False,
        UPLOAD_FOLDER=str(tmp_path),
    )
    ext._app_engines[app].clear()

    try:
        with app.app_context():
            engine = ext._make_engine(
                None,
                {'url': app.config['SQLALCHEMY_DATABASE_URI'], **ext._engine_options},
                app,
            )
            ext._app_engines[app][None] = engine
            db.create_all()

            admin = User(username='large_import_admin', password_hash='x', role='admin')
            subject = app.config['LEARNING_AREAS'][0][0]
            class_name = app.config['CLASS_LEVELS'][0][0]
            term = app.config['TERMS'][0][0]
            students = [
                Student(
                    student_number=f'LARGE{i:05d}',
                    reference_number=f'REF{i:05d}',
                    first_name='Import',
                    last_name=f'Student{i}',
                    class_name=class_name,
                    study_area='Mathematics',
                )
                for i in range(1000)
            ]
            db.session.add(admin)
            db.session.add_all(students)
            db.session.commit()
            client = app.test_client()
            with client.session_transaction() as session:
                session['_user_id'] = str(admin.id)
                session['_fresh'] = True
            yield client, engine, subject, class_name, term, students
            db.session.remove()
            db.drop_all()
            engine.dispose()
    finally:
        app.config.update(original_config)
        ext._app_engines[app].clear()
        if original_engines:
            ext._app_engines[app].update(original_engines)
        else:
            restored_engine = ext._make_engine(
                None,
                {'url': original_config['SQLALCHEMY_DATABASE_URI'], **ext._engine_options},
                app,
            )
            ext._app_engines[app][None] = restored_engine


def _counted_post(engine, client, endpoint, data):
    query_count = [0]

    def count_query(*_args):
        query_count[0] += 1

    event.listen(engine, 'before_cursor_execute', count_query)
    try:
        response = client.post(endpoint, data=data, content_type='multipart/form-data')
    finally:
        event.remove(engine, 'before_cursor_execute', count_query)
    return response, query_count[0]


def test_large_assessment_imports_use_bounded_database_round_trips(import_context, tmp_path):
    client, engine, subject, class_name, term, students = import_context
    academic_year = '2025-2026'
    session = 'Morning'

    assessment_path = tmp_path / 'assessments.xlsx'
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.append([
        'Student Number', 'Reference Number', 'Category', 'Subject', 'Score',
        'Max Score', 'Term', 'Academic Year', 'Session', 'Assessor', 'Comments',
    ])
    for student in students:
        worksheet.append([
            student.student_number, student.reference_number, 'ica1', subject,
            20, 50, term, academic_year, session, 'Importer', '',
        ])
    workbook.save(assessment_path)
    workbook.close()

    with assessment_path.open('rb') as uploaded:
        response, query_count = _counted_post(
            engine,
            client,
            '/import/excel',
            {'excel_file': (uploaded, 'assessments.xlsx')},
        )
    assert response.status_code == 302
    assert query_count < 40
    with app.app_context():
        assert Assessment.query.count() == 1000

    scoresheet_path = tmp_path / 'class_scoresheet.xlsx'
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.append([
        'Student Number', 'Name of Student', 'Reference Number', 'Study Area',
        'ICA1', 'ICA2', 'ICP1', 'ICP2', 'GP1', 'GP2', 'Practical',
        'Mid-Semester Exam', 'End of Semester Exam', 'System ID',
    ])
    for student in students:
        worksheet.append([
            student.student_number, student.full_name(), student.reference_number,
            student.study_area, 20, 20, 20, 20, 20, 20, 40, 40, 40, student.id,
        ])
    workbook.save(scoresheet_path)
    workbook.close()

    with scoresheet_path.open('rb') as uploaded:
        response, query_count = _counted_post(
            engine,
            client,
            '/import/class-scoresheet',
            {
                'subject': subject,
                'class_name': class_name,
                'term': term,
                'academic_year': academic_year,
                'session': session,
                'excel_file': (uploaded, 'class_scoresheet.xlsx'),
            },
        )
    assert response.status_code == 302
    assert query_count < 50
    with app.app_context():
        assert Assessment.query.count() == 9000
