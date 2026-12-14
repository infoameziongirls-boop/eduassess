import pytest

from app import (
    app,
    db,
    get_student_groups,
    get_teacher_students_query,
    normalize_teacher_class_keys,
)
from models import Assessment, Student, SystemConfig, User


@pytest.fixture
def teacher_access_data(monkeypatch):
    extension = app.extensions.get('sqlalchemy')
    monkeypatch.setitem(app.config, 'TESTING', True)
    monkeypatch.setitem(app.config, 'SQLALCHEMY_DATABASE_URI', 'sqlite:///:memory:')

    if extension and hasattr(extension, '_app_engines'):
        extension._app_engines[app].clear()
        options = {'url': app.config['SQLALCHEMY_DATABASE_URI'], **extension._engine_options}
        extension._app_engines[app][None] = extension._make_engine(None, options, app)

    curriculum = {
        'sciences': {'core': ['mathematics'], 'electives': ['biology', 'chemistry']},
        'arts': {'core': ['english'], 'electives': ['history', 'geography']},
    }

    try:
        with app.app_context():
            db.create_all()
            SystemConfig.set_config('STUDY_AREA_SUBJECTS', curriculum)
            teacher1 = User(
                username='teacher1', password_hash='test', role='teacher',
                subject='mathematics', class_name='form1',
            )
            teacher1.set_classes_list(['form1', 'form2'])
            teacher2 = User(
                username='teacher2', password_hash='test', role='teacher',
                subject='english', class_name='form3',
            )
            teacher2.set_classes_list(['form3'])
            students = [
                Student(student_number='TAC001', first_name='Student1', last_name='Test1',
                        class_name='form1', study_area='sciences'),
                Student(student_number='TAC002', first_name='Student2', last_name='Test2',
                        class_name='form1', study_area='sciences'),
                Student(student_number='TAC003', first_name='Student3', last_name='Test3',
                        class_name='form1', study_area='arts'),
                Student(student_number='TAC004', first_name='Student4', last_name='Test4',
                        class_name='form3', study_area='sciences'),
                Student(student_number='TAC005', first_name='Student5', last_name='Test5',
                        class_name='form3', study_area='arts'),
            ]
            db.session.add_all([teacher1, teacher2, *students])
            db.session.commit()
            try:
                yield {'teacher1': teacher1, 'teacher2': teacher2, 'students': students}
            finally:
                db.session.remove()
                db.drop_all()
    finally:
        if extension and hasattr(extension, '_app_engines'):
            extension._app_engines[app].clear()


def _login(client, user):
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True


def test_teacher_class_and_subject_assignments_limit_students(teacher_access_data):
    teacher1 = teacher_access_data['teacher1']
    teacher2 = teacher_access_data['teacher2']

    assert teacher1.subject == 'mathematics'
    assert teacher2.subject == 'english'
    assert Student.query.filter(Student.class_name.in_(teacher1.get_classes_list())).count() == 3
    assert Student.query.filter(Student.class_name.in_(teacher2.get_classes_list())).count() == 2


def test_teacher_student_query_and_dashboard_groups_apply_class_and_subject_scope(teacher_access_data):
    teacher1 = teacher_access_data['teacher1']
    allowed = get_teacher_students_query(teacher1).all()

    assert {student.student_number for student in allowed} == {'TAC001', 'TAC002'}
    groups, _by_area, _by_class_area = get_student_groups(teacher1, app.config)
    grouped_ids = {student.id for students in groups.values() for student in students}
    assert grouped_ids == {student.id for student in allowed}


def test_normalize_teacher_class_keys_canonicalizes_assignments(teacher_access_data):
    teacher = User(
        username='teacher-normalize-test', password_hash='test', role='teacher',
        subject='mathematics',
    )
    teacher.set_classes_list(['form2', 'FORM1', 'Form 3'])
    db.session.add(teacher)
    db.session.commit()

    normalize_teacher_class_keys()

    teacher = User.query.filter_by(username='teacher-normalize-test').one()
    assert set(teacher.get_classes_list()) == {'Form 1', 'Form 2', 'Form 3'}


def test_teacher_student_routes_enforce_assigned_classes(teacher_access_data):
    client = app.test_client()
    teacher2 = teacher_access_data['teacher2']
    form1_student, form3_student = teacher_access_data['students'][0], teacher_access_data['students'][4]
    _login(client, teacher2)

    assert client.get(f'/students/{form1_student.id}').status_code == 403
    assert client.get(f'/students/{form1_student.id}/detail').status_code == 403
    assert client.get(f'/students/{form3_student.id}').status_code == 200


def test_teacher_search_returns_only_authorized_students(teacher_access_data):
    client = app.test_client()
    teacher1 = teacher_access_data['teacher1']
    _login(client, teacher1)

    response = client.get('/api/search?q=Student')

    assert response.status_code == 200
    assert {item['student_number'] for item in response.get_json()['students']} == {'TAC001', 'TAC002'}


def test_teacher_assessment_access_is_limited_to_owned_records(teacher_access_data):
    teacher1 = teacher_access_data['teacher1']
    student = teacher_access_data['students'][0]
    db.session.add(Assessment(
        student=student, category='ica1', subject='mathematics', class_name='form1',
        score=85, max_score=100, teacher_id=teacher1.id,
    ))
    db.session.commit()

    assert Assessment.query.filter_by(teacher_id=teacher1.id).count() == 1
    assert Assessment.query.filter_by(teacher_id=teacher_access_data['teacher2'].id).count() == 0
