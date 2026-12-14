from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

import raw_score_routes
import app as app_module
from app import app, db, format_semester_label
from models import ActivityLog, Assessment, Student, User
from raw_score_routes import _rows_from_records, term_label
from template_updater import calculate_scores_from_template


def test_raw_score_row_calculations_match_template():
    scores = {
        'ica1': 40,
        'ica2': 45,
        'icp1': 30,
        'icp2': 35,
        'gp1': 20,
        'gp2': 25,
        'practical': 80,
        'mid_term': 90,
        'end_term': 85,
    }
    assessments = [
        SimpleNamespace(
            id=index,
            subject='Mathematics',
            category=category,
            score=score,
            max_score=100,
            session=None,
            get_subject_display=lambda: 'Mathematics',
        )
        for index, (category, score) in enumerate(scores.items(), start=1)
    ]

    row = _rows_from_records(assessments)[0]
    expected = calculate_scores_from_template(scores)

    assert row['calc']['ica']['score'] == expected['ica_total']
    assert row['calc']['gp']['score'] == expected['gp_total']
    assert row['total'] == expected['total_class_score'] == 300
    assert row['class_pct'] == expected['pct_100'] == 75
    assert row['pct100'] == expected['final_score'] == 81
    assert row['grade'] == expected['grade']


def test_missing_group_subtotals_stay_blank():
    assessment = SimpleNamespace(
        id=1,
        subject='Mathematics',
        category='end_term',
        score=85,
        max_score=100,
        session=None,
        get_subject_display=lambda: 'Mathematics',
    )

    row = _rows_from_records([assessment])[0]

    assert row['calc']['ica'] == {'score': None, 'n': 0}
    assert row['calc']['gp'] == {'score': None, 'n': 0}


def test_term_label_uses_semester_wording():
    assert term_label('term1') == 'Semester 1'
    assert term_label('First Term') == 'First Semester'
    assert term_label('TERM 3') == 'Semester 3'


@pytest.mark.parametrize(
    ('value', 'expected'),
    [
        ('term1', 'Semester 1'),
        ('Term 2', 'Semester 2'),
        ('First Term', 'First Semester'),
        ('First Semester', 'First Semester'),
        (None, ''),
    ],
)
def test_app_semester_label_preserves_values_and_formats_display(value, expected):
    assert format_semester_label(value) == expected


def test_teacher_scope_filters_to_assigned_class_and_subject(monkeypatch):
    teacher = SimpleNamespace(
        is_authenticated=True,
        is_admin=lambda: False,
        is_teacher=lambda: True,
        subject='mathematics',
        get_classes_list=lambda: ['Form 1'],
    )
    monkeypatch.setattr(raw_score_routes, 'current_user', teacher)
    with app.app_context():
        engine = create_engine('sqlite:///:memory:')
        db.Model.metadata.create_all(engine)
        session = sessionmaker(bind=engine)()
        try:
            assigned_student = Student(
                student_number='RAW-TEST-1', first_name='Assigned', last_name='Student',
                class_name='Form 1',
            )
            other_class_student = Student(
                student_number='RAW-TEST-2', first_name='Other', last_name='Class',
                class_name='Form 2',
            )
            session.add_all([assigned_student, other_class_student])
            session.flush()
            session.add_all([
                Assessment(student_id=assigned_student.id, category='ica1',
                           subject='Mathematics', score=70, max_score=100),
                Assessment(student_id=assigned_student.id, category='ica1',
                           subject='English Language', score=80, max_score=100),
                Assessment(student_id=other_class_student.id, category='ica1',
                           subject='Mathematics', score=90, max_score=100),
            ])
            session.flush()

            query = (session.query(Assessment)
                     .join(Student, Student.id == Assessment.student_id)
                     .filter(Student.class_name.in_(raw_score_routes._teacher_classes())))
            scoped = raw_score_routes._teacher_subject_filter(query)

            assert scoped.with_entities(Assessment.subject, Student.class_name).all() == [
                ('Mathematics', 'Form 1'),
            ]
        finally:
            session.close()
            engine.dispose()


def test_teacher_roster_only_includes_students_who_offer_assigned_subject(monkeypatch):
    teacher = SimpleNamespace(
        is_authenticated=True,
        is_admin=lambda: False,
        is_teacher=lambda: True,
        subject='music',
        get_classes_list=lambda: ['Form 1'],
    )
    curriculum = {
        'arts_music': {'core': [], 'electives': ['music']},
        'arts_economics': {'core': [], 'electives': ['economics']},
    }

    with app.app_context():
        engine = create_engine('sqlite:///:memory:')
        db.Model.metadata.create_all(engine)
        session = sessionmaker(bind=engine)()
        try:
            music_student = Student(
                student_number='RAW-MUSIC-1', first_name='Music', last_name='Student',
                class_name='Form 1', study_area='arts_music',
            )
            economics_student = Student(
                student_number='RAW-ECONOMICS-1', first_name='Economics', last_name='Student',
                class_name='Form 1', study_area='arts_economics',
            )
            session.add_all([music_student, economics_student])
            session.flush()

            monkeypatch.setattr(Student, 'query', session.query(Student))
            monkeypatch.setattr(app_module, '_get_study_area_subjects_config',
                                lambda: curriculum)
            monkeypatch.setattr(raw_score_routes, 'current_user', teacher)

            with app.test_request_context('/admin/raw-scores/'):
                visible = raw_score_routes._roster_query('Form 1', '', '').all()
                assert [student.id for student in visible] == [music_student.id]
                assert raw_score_routes._teacher_student_allowed(music_student)
                assert not raw_score_routes._teacher_student_allowed(economics_student)
        finally:
            session.close()
            engine.dispose()


def test_teacher_roster_without_curriculum_uses_existing_subject_marks(monkeypatch):
    teacher = SimpleNamespace(
        is_authenticated=True,
        is_admin=lambda: False,
        is_teacher=lambda: True,
        subject='music',
        get_classes_list=lambda: ['Form 1'],
    )

    with app.app_context():
        engine = create_engine('sqlite:///:memory:')
        db.Model.metadata.create_all(engine)
        session = sessionmaker(bind=engine)()
        try:
            music_student = Student(
                student_number='RAW-MUSIC-2', first_name='Music', last_name='Student',
                class_name='Form 1',
            )
            economics_student = Student(
                student_number='RAW-ECONOMICS-2', first_name='Economics', last_name='Student',
                class_name='Form 1',
            )
            session.add_all([music_student, economics_student])
            session.flush()
            session.add_all([
                Assessment(student_id=music_student.id, category='ica1',
                           subject='Music', score=70, max_score=100, archived=False),
                Assessment(student_id=economics_student.id, category='ica1',
                           subject='Economics', score=80, max_score=100, archived=False),
            ])
            session.flush()

            monkeypatch.setattr(Student, 'query', session.query(Student))
            monkeypatch.setattr(raw_score_routes, 'db', SimpleNamespace(session=session))
            monkeypatch.setattr(app_module, '_get_study_area_subjects_config', lambda: {})
            monkeypatch.setattr(raw_score_routes, 'current_user', teacher)

            with app.test_request_context('/admin/raw-scores/'):
                visible = raw_score_routes._roster_query('Form 1', '', '').all()
                assert [student.id for student in visible] == [music_student.id]
        finally:
            session.close()
            engine.dispose()


def test_raw_score_guard_allows_assigned_teacher_and_admin(monkeypatch):
    with app.test_request_context('/admin/raw-scores/'):
        teacher = SimpleNamespace(
            is_authenticated=True,
            is_admin=lambda: False,
            is_teacher=lambda: True,
            subject='mathematics',
            get_classes_list=lambda: ['Form 1'],
        )
        monkeypatch.setattr(raw_score_routes, 'current_user', teacher)
        assert raw_score_routes._admin_or_assigned_teacher() is None

        admin = SimpleNamespace(
            is_authenticated=True,
            is_admin=lambda: True,
            is_teacher=lambda: False,
        )
        monkeypatch.setattr(raw_score_routes, 'current_user', admin)
        assert raw_score_routes._admin_or_assigned_teacher() is None


@pytest.mark.parametrize(
    'user',
    [
        SimpleNamespace(is_authenticated=True, is_admin=lambda: False,
                        is_teacher=lambda: False),
        SimpleNamespace(is_authenticated=True, is_admin=lambda: False,
                        is_teacher=lambda: True, subject='mathematics',
                        get_classes_list=lambda: []),
        SimpleNamespace(is_authenticated=True, is_admin=lambda: False,
                        is_teacher=lambda: True, subject='',
                        get_classes_list=lambda: ['Form 1']),
    ],
)
def test_raw_score_guard_rejects_non_admins_without_teacher_scope(monkeypatch, user):
    from werkzeug.exceptions import Forbidden

    with app.test_request_context('/admin/raw-scores/'):
        monkeypatch.setattr(raw_score_routes, 'current_user', user)
        with pytest.raises(Forbidden):
            raw_score_routes._admin_or_assigned_teacher()


def test_teacher_can_enter_first_mark_for_assigned_subject(monkeypatch):
    with app.app_context():
        engine = create_engine('sqlite:///:memory:')
        db.Model.metadata.create_all(engine)
        session = sessionmaker(bind=engine)()
        try:
            teacher = User(username='raw-score-teacher', password_hash='test', role='teacher',
                           subject='mathematics')
            teacher.set_classes_list(['Form 1'])
            student = Student(student_number='RAW-TEST-3', first_name='New', last_name='Student',
                              class_name='Form 1', study_area='science')
            session.add_all([teacher, student])
            session.commit()

            monkeypatch.setattr(raw_score_routes, 'current_user', teacher)
            monkeypatch.setattr(raw_score_routes, 'db', SimpleNamespace(session=session))
            monkeypatch.setattr(raw_score_routes, '_setting', lambda: None)
            monkeypatch.setattr(Assessment, 'query', session.query(Assessment))
            monkeypatch.setattr(ActivityLog, 'query', session.query(ActivityLog))
            monkeypatch.setattr(Student, 'query', session.query(Student))
            monkeypatch.setattr(app_module, '_get_study_area_subjects_config', lambda: {
                'science': {'core': ['mathematics'], 'electives': []},
            })

            with app.test_request_context(
                '/admin/raw-scores/adjust',
                method='POST',
                json={
                    'student_id': student.id, 'subject': 'mathematics', 'category': 'ica1',
                    'term': 'term1', 'academic_year': '2026', 'score': 45,
                    'reason': 'First subject mark entered',
                },
            ):
                response = raw_score_routes.adjust()

            status = response[1] if isinstance(response, tuple) else 200
            response_body = response[0] if isinstance(response, tuple) else response
            assert response_body.get_json()['ok'] is True, response_body.get_json()
            assert status == 200
            record = session.query(Assessment).one()
            log = session.query(ActivityLog).one()
            assert (record.subject, record.score, record.teacher_id) == (
                'mathematics', 45, teacher.id,
            )
            assert log.user_id == teacher.id
        finally:
            session.close()
            engine.dispose()


def test_raw_score_adjust_returns_conflict_on_duplicate_slot_race(monkeypatch):
    with app.app_context():
        engine = create_engine('sqlite:///:memory:')
        db.Model.metadata.create_all(engine)
        session = sessionmaker(bind=engine)()
        try:
            admin = User(username='raw-score-admin', password_hash='test', role='admin')
            student = Student(student_number='RAW-RACE-1', first_name='Race', last_name='Student',
                              class_name='Form 1')
            session.add_all([admin, student])
            session.flush()
            session.add(Assessment(
                student_id=student.id, category='ica2', subject='Mathematics',
                class_name='Form 1', score=20, max_score=50, term='term1',
                academic_year='2026',
            ))
            session.commit()

            def raise_duplicate_slot():
                raise IntegrityError('insert assessment', {}, Exception('uq_assessments_active_slot'))

            monkeypatch.setattr(raw_score_routes, 'current_user', admin)
            monkeypatch.setattr(raw_score_routes, 'db', SimpleNamespace(session=session))
            monkeypatch.setattr(raw_score_routes, '_setting', lambda: None)
            monkeypatch.setattr(Assessment, 'query', session.query(Assessment))
            monkeypatch.setattr(Student, 'query', session.query(Student))
            monkeypatch.setattr(session, 'commit', raise_duplicate_slot)

            with app.test_request_context(
                '/admin/raw-scores/adjust',
                method='POST',
                json={
                    'student_id': student.id, 'subject': 'Mathematics', 'category': 'ica1',
                    'term': 'term1', 'academic_year': '2026', 'score': 45,
                    'reason': 'Verified marking correction',
                },
            ):
                response, status = raw_score_routes.adjust()

            assert status == 409
            assert response.get_json() == {
                'ok': False,
                'error': 'Someone else has just recorded this mark. '
                         'Reload the page to see it, then adjust it.',
            }
            assert session.query(Assessment).count() == 1
            assert session.query(ActivityLog).count() == 0
        finally:
            session.close()
            engine.dispose()


def test_teacher_sheet_includes_class_students_without_marks(monkeypatch):
    teacher = SimpleNamespace(
        is_authenticated=True,
        is_admin=lambda: False,
        is_teacher=lambda: True,
        subject='mathematics',
        get_classes_list=lambda: ['Form 1'],
    )
    assigned = SimpleNamespace(id=1, full_name=lambda: 'Assigned Student')
    no_marks = SimpleNamespace(id=2, full_name=lambda: 'No Marks Student')
    mark = SimpleNamespace(
        id=1, subject='Mathematics', category='ica1', score=70, max_score=100,
        session=None, get_subject_display=lambda: 'Mathematics',
    )
    monkeypatch.setattr(raw_score_routes, 'current_user', teacher)

    with app.test_request_context('/admin/raw-scores/'):
        entries, stats = raw_score_routes._subject_sheet(
            [assigned, no_marks], {assigned.id: [mark]}, 'mathematics',
        )

    assert [entry['student'].id for entry in entries] == [1, 2]
    assert entries[1]['row']['cells'] == {}
    assert stats['count'] == 1
    assert stats['without_marks'] == 1


@pytest.mark.parametrize(
    ('student_class', 'subject'),
    [('Form 1', 'english_language'), ('Form 2', 'mathematics')],
)
def test_teacher_cannot_adjust_another_subject_or_class(monkeypatch, student_class, subject):
    teacher = SimpleNamespace(
        is_authenticated=True,
        is_admin=lambda: False,
        is_teacher=lambda: True,
        subject='mathematics',
        get_classes_list=lambda: ['Form 1'],
    )
    student = SimpleNamespace(id=9, class_name=student_class)
    monkeypatch.setattr(raw_score_routes, 'current_user', teacher)
    monkeypatch.setattr(
        raw_score_routes, 'db',
        SimpleNamespace(session=SimpleNamespace(get=lambda *_args: student)),
    )

    with app.test_request_context(
        '/admin/raw-scores/adjust',
        method='POST',
        json={
            'student_id': 9, 'subject': subject, 'category': 'ica1',
            'term': 'term1', 'academic_year': '2026', 'score': 75,
            'reason': 'Verified marking correction',
        },
    ):
        response, status = raw_score_routes.adjust()

    assert status == 403
    assert response.get_json()['ok'] is False
