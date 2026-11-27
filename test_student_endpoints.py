import os
import sys
import pytest
from flask import g
from sqlalchemy.exc import IntegrityError

# Ensure the application root is on the import path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from app import app, db, canonical_class_key, canonical_study_area_key
from models import Student, User, Assessment, Message


@pytest.fixture(scope="function")
def app_context():
    app.config['TESTING'] = True
    app.config['WTF_CSRF_ENABLED'] = False
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

    with app.app_context():
        ext = app.extensions.get('sqlalchemy')
        if ext and hasattr(ext, '_app_engines'):
            ext._app_engines[app].clear()
            options = {'url': app.config['SQLALCHEMY_DATABASE_URI'], **ext._engine_options}
            engine = ext._make_engine(None, options, app)
            ext._app_engines[app][None] = engine
        db.create_all()
        yield app
        db.session.remove()
        db.drop_all()
        if ext and hasattr(ext, '_app_engines'):
            ext._app_engines[app].clear()


@pytest.fixture(scope="function")
def client(app_context):
    return app.test_client()


def create_student(first_name, last_name, student_number, reference_number):
    student = Student(
        first_name=first_name,
        last_name=last_name,
        student_number=student_number,
        reference_number=reference_number,
        class_name='form1',
        study_area='mathematics'
    )
    db.session.add(student)
    db.session.commit()
    return student


def create_admin_user():
    admin = User(username='admin_test', password_hash='x', role='admin')
    db.session.add(admin)
    db.session.commit()
    return admin


def login_as(client, user):
    g.pop('_login_user', None)
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user.id)
        sess['_fresh'] = True


def test_teacher_can_delete_assessment(client):
    teacher = User(username='teacher_test', password_hash='x', role='teacher', subject='Mathematics')
    db.session.add(teacher)
    student = Student(
        student_number='STU_DEL',
        first_name='Delete',
        last_name='Tester',
        reference_number='REFDEL',
        class_name='Form 1',
        study_area='Mathematics'
    )
    db.session.add(student)
    db.session.commit()

    assessment = Assessment(
        student_id=student.id,
        category='ica1',
        subject='Mathematics',
        class_name='Form 1',
        score=45.0,
        max_score=50.0,
        teacher_id=teacher.id
    )
    db.session.add(assessment)
    db.session.commit()

    login_as(client, teacher)
    response = client.post(
        f'/assessments/{assessment.id}/delete',
        follow_redirects=False
    )

    assert response.status_code == 302
    assert response.headers['Location'].endswith(f'/students/{student.id}')
    assert db.session.get(Assessment, assessment.id) is None


def test_teacher_can_update_owned_mark_without_creating_duplicates(client, monkeypatch):
    class_name = app.config['CLASS_LEVELS'][0][0]
    monkeypatch.setitem(app.config, 'STUDY_AREA_SUBJECTS', {})
    student = Student(
        student_number='STU_SLOT',
        first_name='Slot',
        last_name='Tester',
        class_name=class_name,
        study_area='mathematics',
    )
    teacher = User(
        username='slot_teacher',
        password_hash='x',
        role='teacher',
        subject='mathematics',
        class_name=class_name,
    )
    teacher.set_classes_list([class_name])
    other_teacher = User(
        username='other_slot_teacher',
        password_hash='x',
        role='teacher',
        subject='mathematics',
        class_name=class_name,
    )
    other_teacher.set_classes_list([class_name])
    db.session.add_all([student, teacher, other_teacher])
    db.session.commit()

    assessment = Assessment(
        student_id=student.id,
        category='ica1',
        subject='mathematics',
        class_name=class_name,
        score=20,
        max_score=50,
        term='term1',
        academic_year='2024-2025',
        session='First Term',
        teacher_id=teacher.id,
    )
    db.session.add(assessment)
    db.session.commit()

    form_data = {
        'student_name': student.student_number,
        'category': 'ica1',
        'subject': 'mathematics',
        'class_name': class_name,
        'score': '35',
        'max_score': '50',
        'term': 'term1',
        'academic_year': '2024-2025',
        'session': 'First Term',
        'assessor': teacher.username,
    }

    login_as(client, teacher)
    owner_response = client.post('/assessments/new', data=form_data)
    assert owner_response.status_code == 302
    assert db.session.query(Assessment).filter_by(
        student_id=student.id, subject='mathematics', category='ica1',
        term='term1', academic_year='2024-2025', session='First Term',
        archived=False,
    ).count() == 1
    assert db.session.get(Assessment, assessment.id).score == 35

    form_data['score'] = '40'
    login_as(client, other_teacher)
    assert other_teacher.id != teacher.id
    assert db.session.get(Assessment, assessment.id).teacher_id == teacher.id
    with client.session_transaction() as sess:
        assert sess['_user_id'] == str(other_teacher.id)
    other_response = client.post('/assessments/new', data=form_data)
    assert other_response.status_code == 302
    assert db.session.query(Assessment).filter_by(
        student_id=student.id, subject='mathematics', category='ica1',
        term='term1', academic_year='2024-2025', session='First Term',
        archived=False,
    ).count() == 1
    assert db.session.get(Assessment, assessment.id).score == 35


def test_active_assessment_slot_is_unique_and_archived_slot_can_be_reused(client):
    student = create_student(
        first_name='Unique',
        last_name='Slot',
        student_number='STU_UNIQUE_SLOT',
        reference_number='REF_UNIQUE_SLOT',
    )
    original = Assessment(
        student_id=student.id,
        category='ica1',
        subject='mathematics',
        class_name='Form 1',
        score=20,
        max_score=50,
        term=None,
        academic_year=None,
        session=None,
    )
    db.session.add(original)
    db.session.commit()

    duplicate = Assessment(
        student_id=student.id,
        category='ica1',
        subject='mathematics',
        class_name='Form 1',
        score=25,
        max_score=50,
        term='',
        academic_year='',
        session='',
    )
    db.session.add(duplicate)
    with pytest.raises(IntegrityError):
        db.session.commit()
    db.session.rollback()

    original = db.session.get(Assessment, original.id)
    original.archived = True
    db.session.add(Assessment(
        student_id=student.id,
        category='ica1',
        subject='mathematics',
        class_name='Form 1',
        score=25,
        max_score=50,
    ))
    db.session.commit()
    assert Assessment.query.filter_by(
        student_id=student.id, category='ica1', archived=False,
    ).count() == 1


def test_student_login_get_shows_form(client):
    response = client.get('/student/login')

    assert response.status_code == 200
    assert b'Student Number or Reference Number' in response.data
    assert b'Enter your Student Number or Reference Number' in response.data


def test_student_login_does_not_create_an_account_from_identifier_alone(client):
    create_student(
        first_name='John',
        last_name='Doe',
        student_number=' STU123 ',
        reference_number=' REF123 '
    )

    response = client.post(
        '/student/login',
        data={
            'identifier': 'STU123',
            'password': 'identifier-only-attempt',
        },
        follow_redirects=False
    )

    assert response.status_code == 200
    assert User.query.filter_by(username='STU123').first() is None


def test_student_login_unknown_identifier_shows_error(client):
    create_student(
        first_name='Jane',
        last_name='Smith',
        student_number='STU999',
        reference_number='REF999'
    )

    response = client.post(
        '/student/login',
        data={
            'identifier': 'UNKNOWN123',
            'password': 'not-a-valid-password',
        },
        follow_redirects=True
    )

    assert response.status_code == 200
    assert b'No student record was found' in response.data or b'No student record' in response.data
    assert b'Student Number or Reference Number' in response.data


def test_student_new_normalizes_class_and_study_area(client):
    admin = create_admin_user()
    login_as(client, admin)

    response = client.post(
        '/students/new',
        data={
            'student_number': 'STU_CAN',
            'first_name': 'Canon',
            'last_name': 'Tester',
            'middle_name': 'N',
            'class_name': 'Form 1',
            'study_area': 'science_a'
        },
        follow_redirects=False
    )

    assert response.status_code == 302
    assert response.headers['Location'].endswith('/students')

    student = Student.query.filter_by(student_number='STU_CAN').first()
    assert student is not None
    assert student.class_name == 'Form 1'
    assert student.study_area == 'science_a'


def test_admin_send_prompt_ajax(client):
    admin = create_admin_user()
    teacher = User(username='teacher_prompt', password_hash='x', role='teacher', subject='Mathematics')
    db.session.add(teacher)
    db.session.commit()

    login_as(client, admin)
    response = client.post(
        '/admin/send-prompt',
        json={'teacher_id': teacher.id, 'message': 'Please complete the pending assessments.'}
    )

    assert response.status_code == 200
    data = response.get_json()
    assert data['success'] is True
    assert 'Reminder sent to' in data['message']

    sent_message = Message.query.filter_by(recipient_id=teacher.id).first()
    assert sent_message is not None
    assert sent_message.subject.startswith('📋 Assessment Reminder')


def test_teacher_dashboard_progress_tracker(client):
    teacher = User(username='teacher_progress', password_hash='x', role='teacher', subject='Mathematics')
    teacher.set_classes_list(['Form 1'])
    db.session.add(teacher)
    student = create_student(
        first_name='Alice',
        last_name='Progress',
        student_number='STUPROG',
        reference_number='REFPROG'
    )
    db.session.commit()

    assessment = Assessment(
        student_id=student.id,
        category='ica1',
        subject='Mathematics',
        class_name='Form 1',
        score=42.0,
        max_score=50.0,
        teacher_id=teacher.id
    )
    db.session.add(assessment)
    db.session.commit()

    login_as(client, teacher)
    response = client.get('/', follow_redirects=True)

    assert response.status_code == 200
    assert b'Class Progress Tracker' in response.data
    assert b'Alice Progress' in response.data


def test_student_edit_normalizes_class_and_study_area(client):
    admin = create_admin_user()
    student = Student(
        student_number='STU_EDIT',
        first_name='Edit',
        last_name='Tester',
        reference_number='REFEDIT',
        class_name='form1',
        study_area='science a'
    )
    db.session.add(student)
    db.session.commit()

    login_as(client, admin)

    response = client.post(
        f'/students/{student.id}/edit',
        data={
            'student_number': 'STU_EDIT',
            'first_name': 'Edit',
            'last_name': 'Tester',
            'middle_name': '',
            'class_name': 'Form 1',
            'study_area': 'science_a'
        },
        follow_redirects=False
    )

    assert response.status_code == 302
    assert response.headers['Location'].endswith('/students')

    student = db.session.get(Student, student.id)
    assert student.class_name == 'Form 1'
    assert student.study_area == 'science_a'


def test_student_view_renders_with_na_gpa_for_students_without_assessments(client):
    admin = create_admin_user()
    student = Student(
        student_number='STU_NA',
        first_name='No',
        last_name='Assess',
        reference_number='REFNA',
        class_name='form1',
        study_area='mathematics'
    )
    db.session.add(student)
    db.session.commit()

    login_as(client, admin)
    response = client.get(f'/students/{student.id}', follow_redirects=True)

    assert response.status_code == 200
    assert b'Aggregate Grade Point Card' in response.data
    assert b'Class Division' in response.data
    assert b'N/A' in response.data


def test_canonical_helpers_normalize_inputs():
    assert canonical_class_key('form1') == 'Form 1'
    assert canonical_class_key('Form 2') == 'Form 2'
    assert canonical_class_key('FORM3') == 'Form 3'
    assert canonical_class_key('form 1') == 'Form 1'
    assert canonical_class_key('  form_2  ') == 'Form 2'

    assert canonical_study_area_key('science_a') == 'science_a'
    assert canonical_study_area_key('Science A') == 'science_a'
    assert canonical_study_area_key('home economics b') == 'home_economics_b'
    assert canonical_study_area_key('visual performing arts') == 'visual_performing_arts'
    assert canonical_study_area_key('  business-c  ') == 'business_c'
