import pytest
import sys
import os

# Add the project root to the Python path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from models import Student, Assessment, User, Quiz, Question, QuizAttempt, db
from app import app, bcrypt, canonical_subject_key, build_student_aggregate_metrics
import tempfile


class TestGradeCalculation:
    """Comprehensive unit tests for grade calculation and GPA mapping logic"""

    @pytest.fixture
    def app_context(self):
        """Create a test app context with a temporary SQLite file database"""
        app.config['TESTING'] = True
        temp_db = tempfile.NamedTemporaryFile(suffix='.db', delete=False)
        temp_db.close()
        app.config['SQLALCHEMY_DATABASE_URI'] = f'sqlite:///{temp_db.name}'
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
            db.engine.dispose()
            if ext and hasattr(ext, '_app_engines'):
                ext._app_engines[app].clear()

        try:
            os.unlink(temp_db.name)
        except OSError:
            pass

    @pytest.fixture
    def sample_student(self, app_context):
        """Create a sample student for testing"""
        student = Student(
            first_name="John",
            last_name="Doe",
            student_number="STU001",
            class_name="form1",
            study_area="mathematics"
        )
        db.session.add(student)
        db.session.commit()
        return student

    def create_assessment(self, student, category, score, max_score=100, subject="Mathematics",
                          teacher_id=1, term=None, academic_year=None, session=None):
        """Helper to create assessment records"""
        assessment = Assessment(
            student_id=student.id,
            category=category,
            score=score,
            max_score=max_score,
            subject=subject,
            teacher_id=teacher_id,
            term=term,
            academic_year=academic_year,
            session=session,
        )
        db.session.add(assessment)
        db.session.commit()
        return assessment

    def test_calculate_final_grade_perfect_scores(self, sample_student):
        """Test final grade calculation with perfect scores"""
        # Create perfect scores for all categories
        categories_scores = {
            'ica1': 100, 'ica2': 100, 'icp1': 100, 'icp2': 100,
            'gp1': 100, 'gp2': 100, 'practical': 100, 'mid_term': 100,
            'end_term': 100
        }

        for category, score in categories_scores.items():
            self.create_assessment(sample_student, category, score)

        final_grade = sample_student.calculate_final_grade()
        assert final_grade == 100.0

    def test_calculate_final_grade_zero_scores(self, sample_student):
        """Test final grade calculation with zero scores"""
        # Create zero scores for all categories
        categories_scores = {
            'ica1': 0, 'ica2': 0, 'icp1': 0, 'icp2': 0,
            'gp1': 0, 'gp2': 0, 'practical': 0, 'mid_term': 0,
            'end_term': 0
        }

        for category, score in categories_scores.items():
            self.create_assessment(sample_student, category, score)

        final_grade = sample_student.calculate_final_grade()
        assert final_grade == 0.0

    def test_calculate_final_grade_mixed_scores(self, sample_student):
        """Test final grade calculation with mixed scores"""
        # The template excludes ICP from the class total: ICA 100 + GP 100
        # + practical 50 + mid-term 50 = 300/400.
        # The class component rounds 37.5 up to 38.

        # Exam: 50 raw points
        # Exam score = 25

        # Final grade = 38 + 25 = 63

        class_categories = ['ica1', 'ica2', 'icp1', 'icp2', 'gp1', 'gp2', 'practical', 'mid_term']
        for category in class_categories:
            self.create_assessment(sample_student, category, 50)  # 50 each = 400 total

        self.create_assessment(sample_student, 'end_term', 50)  # 50 for exam

        final_grade = sample_student.calculate_final_grade()
        assert final_grade == 63.0

    def test_calculate_final_grade_class_assessment_cap(self, sample_student):
        """Test that the class component follows the template's 400-point cap."""
        class_categories = ['ica1', 'ica2', 'icp1', 'icp2', 'gp1', 'gp2', 'practical', 'mid_term']
        for category in class_categories:
            self.create_assessment(sample_student, category, 60)

        # Non-template categories are ignored by the grade calculation.
        self.create_assessment(sample_student, 'extra_cat', 30)

        # ICA and GP each cap at 100; ICP does not count: total = 320/400.
        # The class component is 40, and there is no exam mark.

        final_grade = sample_student.calculate_final_grade()
        assert final_grade == 40.0

    def test_calculate_final_grade_exam_score_cap(self, sample_student):
        """Test that exam score is capped at 100 points"""
        # Create high exam score that should be capped at 100
        self.create_assessment(sample_student, 'end_term', 120)  # capped to 100

        final_grade = sample_student.calculate_final_grade()
        assert final_grade == 50.0

    def test_calculate_final_grade_subject_filter(self, sample_student):
        """Test final grade calculation with subject filtering"""
        # Create assessments for different subjects
        self.create_assessment(sample_student, 'ica1', 80, subject="Mathematics")
        self.create_assessment(sample_student, 'ica1', 60, subject="English")  # Should be ignored
        self.create_assessment(sample_student, 'end_term', 80, subject="Mathematics")

        final_grade = sample_student.calculate_final_grade(subject="Mathematics")
        # Class: 80/400 × 100 = 20%, half = 10; exam contributes 40.
        assert final_grade == 50.0

    def test_calculate_final_grade_averages_subject_scores(self, sample_student):
        """Overall final grade should be the average of the subject-level final grades."""
        self.create_assessment(sample_student, 'end_term', 66, subject='Music')
        self.create_assessment(sample_student, 'end_term', 90, subject='Mathematics')
        self.create_assessment(sample_student, 'end_term', 68, subject='ICT')

        final_grade = sample_student.calculate_final_grade()
        assert final_grade == 37.33

    def test_build_student_aggregate_metrics_uses_subject_average(self, sample_student):
        """Aggregate metrics should be based on the average of the subject-level final grades."""
        self.create_assessment(sample_student, 'ica1', 80, subject='Mathematics')
        self.create_assessment(sample_student, 'end_term', 65, subject='Mathematics')
        self.create_assessment(sample_student, 'ica1', 40, subject='English Language')
        self.create_assessment(sample_student, 'end_term', 80, subject='English Language')

        metrics = build_student_aggregate_metrics(sample_student)
        subject_results = sample_student.calculate_subject_final_grades()
        expected_final_percent = round(
            sum(data['final_percent'] for data in subject_results.values()) / len(subject_results),
            2,
        )

        assert metrics['final_percent'] == expected_final_percent
        assert metrics['grade_point'] is not None

    def test_total_grade_points_uses_core_and_best_electives(self, sample_student):
        """Aggregate grade points should sum the best 4 core subjects plus the best 4 electives."""
        def build_subject(subject, final_score):
            if final_score >= 72:
                class_scores = [45, 45, 45, 45, 45, 45, 45, 45]
                self.create_assessment(sample_student, 'ica1', 45, subject=subject)
                self.create_assessment(sample_student, 'ica2', 45, subject=subject)
                self.create_assessment(sample_student, 'icp1', 45, subject=subject)
                self.create_assessment(sample_student, 'icp2', 45, subject=subject)
                self.create_assessment(sample_student, 'gp1', 45, subject=subject)
                self.create_assessment(sample_student, 'gp2', 45, subject=subject)
                self.create_assessment(sample_student, 'practical', 45, subject=subject)
                self.create_assessment(sample_student, 'mid_term', 45, subject=subject)
            elif final_score >= 68:
                self.create_assessment(sample_student, 'ica1', 40, subject=subject)
                self.create_assessment(sample_student, 'ica2', 40, subject=subject)
                self.create_assessment(sample_student, 'icp1', 40, subject=subject)
                self.create_assessment(sample_student, 'icp2', 40, subject=subject)
                self.create_assessment(sample_student, 'gp1', 40, subject=subject)
                self.create_assessment(sample_student, 'gp2', 40, subject=subject)
                self.create_assessment(sample_student, 'practical', 50, subject=subject)
                self.create_assessment(sample_student, 'mid_term', 50, subject=subject)
            else:
                self.create_assessment(sample_student, 'ica1', 30, subject=subject)
                self.create_assessment(sample_student, 'ica2', 30, subject=subject)
                self.create_assessment(sample_student, 'icp1', 30, subject=subject)
                self.create_assessment(sample_student, 'icp2', 30, subject=subject)
                self.create_assessment(sample_student, 'gp1', 30, subject=subject)
                self.create_assessment(sample_student, 'gp2', 30, subject=subject)
                self.create_assessment(sample_student, 'practical', 30, subject=subject)
                self.create_assessment(sample_student, 'mid_term', 30, subject=subject)
            self.create_assessment(sample_student, 'end_term', final_score, subject=subject)

        build_subject('English Language', 72)
        build_subject('Mathematics', 68)
        build_subject('Integrated Science', 60)
        build_subject('Social Studies', 72)
        build_subject('Elective 1', 80)
        build_subject('Elective 2', 72)
        build_subject('Elective 3', 68)
        build_subject('Elective 4', 68)

        from app import calculate_total_grade_points, canonical_subject_key
        total_points = calculate_total_grade_points(sample_student)
        subject_results = sample_student.calculate_subject_final_grades()
        subject_grade_points = {
            canonical_subject_key(subject_result['subject']): subject_result['grade_point']
            for subject_result in subject_results.values()
            if subject_result.get('grade_point') is not None
        }
        core_keys = ['english_language', 'mathematics', 'social_studies', 'general_science']
        core_points = sorted(
            [subject_grade_points[k] for k in core_keys if k in subject_grade_points],
            reverse=False,
        )[:4]
        elective_points = sorted(
            [point for key, point in subject_grade_points.items() if key not in core_keys],
            reverse=False,
        )[:4]
        expected_total = sum(core_points) + sum(elective_points)
        assert total_points == expected_total

    def test_total_grade_points_uses_best_common_core_for_science_students(self, sample_student):
        """Science students should replace the missing integrated science core with the best ICT/PEH core subject."""
        def build_subject(subject, final_score):
            self.create_assessment(sample_student, 'ica1', 45, subject=subject)
            self.create_assessment(sample_student, 'ica2', 45, subject=subject)
            self.create_assessment(sample_student, 'icp1', 45, subject=subject)
            self.create_assessment(sample_student, 'icp2', 45, subject=subject)
            self.create_assessment(sample_student, 'gp1', 45, subject=subject)
            self.create_assessment(sample_student, 'gp2', 45, subject=subject)
            self.create_assessment(sample_student, 'practical', 45, subject=subject)
            self.create_assessment(sample_student, 'mid_term', 45, subject=subject)
            self.create_assessment(sample_student, 'end_term', final_score, subject=subject)

        build_subject('English Language', 72)
        build_subject('Mathematics', 68)
        build_subject('Social Studies', 72)
        build_subject('ICT', 60)
        build_subject('Physics', 80)
        build_subject('Biology', 72)
        build_subject('Chemistry', 68)
        build_subject('Additional Mathematics', 68)

        from app import calculate_total_grade_points, canonical_subject_key
        total_points = calculate_total_grade_points(sample_student)
        subject_results = sample_student.calculate_subject_final_grades()
        subject_grade_points = {
            canonical_subject_key(subject_result['subject']): subject_result['grade_point']
            for subject_result in subject_results.values()
            if subject_result.get('grade_point') is not None
        }
        core_candidates = []
        for key in ['english_language', 'mathematics', 'social_studies']:
            if key in subject_grade_points:
                core_candidates.append((key, subject_grade_points[key]))
        if 'general_science' in subject_grade_points:
            core_candidates.append(('general_science', subject_grade_points['general_science']))
        else:
            replacement_candidates = [
                (key, subject_grade_points[key])
                for key in ('ict', 'physical_education_health')
                if key in subject_grade_points
            ]
            if replacement_candidates:
                replacement_candidates.sort(key=lambda item: item[1], reverse=True)
                core_candidates.append(replacement_candidates[0])
        core_candidates.sort(key=lambda item: item[1], reverse=True)
        selected_core = core_candidates[:4]
        selected_core_points = [point for _, point in selected_core]
        elective_points = sorted(
            [point for key, point in subject_grade_points.items() if key not in {k for k, _ in selected_core}],
            reverse=True,
        )[:4]
        expected_total = sum(selected_core_points) + sum(elective_points)
        assert total_points == expected_total

    def test_calculate_final_grade_teacher_filter(self, sample_student):
        """Test final grade calculation with teacher filtering"""
        # Create assessments from different teachers
        self.create_assessment(sample_student, 'ica1', 80, teacher_id=1)
        self.create_assessment(sample_student, 'ica2', 60, teacher_id=2)  # Should be ignored
        self.create_assessment(sample_student, 'end_term', 80, teacher_id=1)

        final_grade = sample_student.calculate_final_grade(teacher_id=1)
        assert final_grade == 50.0

    def test_calculate_final_grade_rounding(self, sample_student):
        """Test that final grade is rounded to 2 decimal places"""
        self.create_assessment(sample_student, 'ica1', 25)
        self.create_assessment(sample_student, 'end_term', 33)

        final_grade = sample_student.calculate_final_grade()
        assert final_grade == 21.0
        assert isinstance(final_grade, float)

    def test_canonical_subject_key_is_case_insensitive(self):
        assert canonical_subject_key('Mathematics') == 'mathematics'
        assert canonical_subject_key('mathEMatIcs') == 'mathematics'
        assert canonical_subject_key('English Language') == 'english_language'
        assert canonical_subject_key('english_language') == 'english_language'
        assert canonical_subject_key('Integrated Science') == 'general_science'

    def test_get_gpa_and_grade_a1(self, sample_student):
        """Test GPA and grade mapping for A1 (80-100%)"""
        # Create enough class and exam scores to reach A1
        class_categories = ['ica1', 'ica2', 'icp1', 'icp2', 'gp1', 'gp2']
        for category in class_categories:
            self.create_assessment(sample_student, category, 50)
        self.create_assessment(sample_student, 'practical', 100)
        self.create_assessment(sample_student, 'mid_term', 100)
        self.create_assessment(sample_student, 'end_term', 100)

        result = sample_student.get_gpa_and_grade()
        assert result["gpa"] == 4.0
        assert result["grade"] == "A1"

    def test_get_overall_summary_uses_template_formula(self, sample_student):
        """Overall summary should use the same template score formula as filtered results."""
        from template_updater import calculate_scores_from_template, scores_from_assessments

        categories_scores = {
            'ica1': 40, 'ica2': 40, 'icp1': 40, 'icp2': 40,
            'gp1': 40, 'gp2': 40, 'practical': 80, 'mid_term': 80,
            'end_term': 80
        }
        for category, score in categories_scores.items():
            self.create_assessment(sample_student, category, score)

        raw_scores = scores_from_assessments(sample_student.assessments)
        expected = calculate_scores_from_template(raw_scores)
        result = sample_student.get_overall_summary()

        assert result['final_score'] == expected['final_score']
        assert result['percentage'] == expected['percentage']
        assert result['gpa'] == expected['gpa']
        assert result['grade'] == expected['grade']

    def test_get_gpa_and_grade_b2(self, sample_student):
        """Test GPA and grade mapping for B2 (70-79%)"""
        # These template inputs produce a 75 final mark (B2).
        for category in ['ica1', 'ica2', 'icp1', 'icp2', 'gp1', 'gp2']:
            self.create_assessment(sample_student, category, 50)
        self.create_assessment(sample_student, 'end_term', 100)

        result = sample_student.get_gpa_and_grade()
        assert result["gpa"] == 3.5
        assert result["grade"] == "B2"

    def test_get_gpa_and_grade_b3(self, sample_student):
        """Test GPA and grade mapping for B3 (65-69%)"""
        # These template inputs produce a 60 final mark (B3).
        for category in ['ica1', 'ica2', 'icp1', 'icp2', 'gp1', 'gp2']:
            self.create_assessment(sample_student, category, 50)
        self.create_assessment(sample_student, 'end_term', 70)

        result = sample_student.get_gpa_and_grade()
        assert result["gpa"] == 3.0
        assert result["grade"] == "B3"

    def test_get_gpa_and_grade_c4(self, sample_student):
        """Test GPA and grade mapping for C4 (60-64%)"""
        # Create enough raw scores to produce a 62 final grade
        for category in ['ica1', 'ica2', 'icp1', 'icp2']:
            self.create_assessment(sample_student, category, 25)
        self.create_assessment(sample_student, 'end_term', 100)

        result = sample_student.get_gpa_and_grade()
        assert result["gpa"] == 2.5
        assert result["grade"] == "C4"

    def test_total_grade_points_accumulates_subject_grade_points(self, sample_student):
        """Test total grade points as the sum of individual subject grade points."""
        # English Language and Mathematics: 69 final = B3 => grade point 3.
        for category in ['ica1', 'ica2', 'icp1', 'icp2', 'gp1']:
            self.create_assessment(sample_student, category, 50, subject="English Language")
        self.create_assessment(sample_student, 'end_term', 100, subject="English Language")

        for category in ['ica1', 'ica2', 'icp1', 'icp2', 'gp1']:
            self.create_assessment(sample_student, category, 50, subject="Mathematics")
        self.create_assessment(sample_student, 'end_term', 100, subject="Mathematics")

        # Social Studies: 57 final = C4 => grade point 4.
        for category in ['ica1', 'ica2', 'icp1', 'icp2']:
            self.create_assessment(sample_student, category, 25, subject="Social Studies")
        self.create_assessment(sample_student, 'end_term', 100, subject="Social Studies")

        from app import calculate_total_grade_points
        total_points = calculate_total_grade_points(sample_student)
        assert total_points == 10

    def test_get_gpa_and_grade_c5(self, sample_student):
        """Test GPA and grade mapping for C5 (50-54%)."""
        self.create_assessment(sample_student, 'ica1', 50)
        self.create_assessment(sample_student, 'ica2', 50)
        self.create_assessment(sample_student, 'end_term', 80)

        result = sample_student.get_gpa_and_grade()
        assert result["gpa"] == 2.0
        assert result["grade"] == "C5"

    def test_get_gpa_and_grade_c6(self, sample_student):
        """Test GPA and grade mapping for C6 (45-49%)."""
        self.create_assessment(sample_student, 'end_term', 90)

        result = sample_student.get_gpa_and_grade()
        assert result["gpa"] == 1.5
        assert result["grade"] == "C6"

    def test_get_gpa_and_grade_d7(self, sample_student):
        """Test GPA and grade mapping for D7 (45-49%)"""
        self.create_assessment(sample_student, 'end_term', 80)

        result = sample_student.get_gpa_and_grade()
        assert result["gpa"] == 1.0
        assert result["grade"] == "D7"

    def test_get_gpa_and_grade_e8(self, sample_student):
        """Test GPA and grade mapping for E8 (40-44%)"""
        self.create_assessment(sample_student, 'end_term', 70)

        result = sample_student.get_gpa_and_grade()
        assert result["gpa"] == 0.5
        assert result["grade"] == "E8"

    def test_get_gpa_and_grade_f9(self, sample_student):
        """Test GPA and grade mapping for F9 (0-39%)"""
        self.create_assessment(sample_student, 'end_term', 65)

        result = sample_student.get_gpa_and_grade()
        assert result["gpa"] == 0.0
        assert result["grade"] == "F9"

    def test_get_gpa_and_grade_no_assessments(self, sample_student):
        """Test GPA and grade mapping when student has no assessments"""
        result = sample_student.get_gpa_and_grade()
        assert result["gpa"] == "N/A"
        assert result["grade"] == "N/A"

    def test_get_assessment_summary_basic(self, sample_student):
        """Test basic assessment summary functionality"""
        self.create_assessment(sample_student, 'ica1', 85, 100, term='term1',
                               academic_year='2025-2026')
        self.create_assessment(sample_student, 'ica1', 90, 100, term='term2',
                               academic_year='2025-2026')

        summary = sample_student.get_assessment_summary()

        assert 'ica1' in summary
        assert summary['ica1']['count'] == 2
        assert summary['ica1']['total_score'] == 175.0
        assert summary['ica1']['total_max'] == 200.0
        assert summary['ica1']['avg_percent'] == 87.5

    def test_get_assessment_summary_with_filters(self, sample_student):
        """Test assessment summary with subject and teacher filters"""
        self.create_assessment(sample_student, 'ica1', 85, subject="Math", teacher_id=1)
        self.create_assessment(sample_student, 'ica1', 75, subject="English", teacher_id=2)

        # Filter by subject
        summary = sample_student.get_assessment_summary(subject="Math")
        assert 'ica1' in summary
        assert summary['ica1']['count'] == 1
        assert summary['ica1']['total_score'] == 85.0

        # Filter by teacher
        summary = sample_student.get_assessment_summary(teacher_id=2)
        assert 'ica1' in summary
        assert summary['ica1']['count'] == 1
        assert summary['ica1']['total_score'] == 75.0

    def test_calculate_final_grade_edge_cases(self, sample_student):
        """Test edge cases in final grade calculation"""
        # Test with only exam score
        self.create_assessment(sample_student, 'end_term', 100)
        final_grade = sample_student.calculate_final_grade()
        assert final_grade == 50.0  # Exam capped at 50

        # Reset for next test
        db.session.query(Assessment).delete()

        # Test with only class assessments
        class_categories = ['ica1', 'ica2', 'icp1', 'icp2', 'gp1', 'gp2', 'practical', 'mid_term']
        for category in class_categories:
            self.create_assessment(sample_student, category, 100)  # 100 each = 800, capped at 500

        final_grade = sample_student.calculate_final_grade()
        # Class: 500/500 × 100 = 100%, score = min(50, round(100/2)) = 50
        # Exam: 0
        # Final: 50
        assert final_grade == 50.0


class TestStudentLoginAndQuizAttempt:
    @pytest.fixture
    def app_context(self):
        temp_db = tempfile.NamedTemporaryFile(suffix='.db', delete=False)
        temp_db.close()
        app.config['TESTING'] = True
        app.config['SQLALCHEMY_DATABASE_URI'] = f'sqlite:///{temp_db.name}'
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
            db.engine.dispose()
            if ext and hasattr(ext, '_app_engines'):
                ext._app_engines[app].clear()

        try:
            os.unlink(temp_db.name)
        except OSError:
            pass

    @pytest.fixture
    def client(self, app_context):
        app.config['WTF_CSRF_ENABLED'] = False
        return app.test_client()

    def create_student(self, first_name, last_name, student_number, reference_number=None):
        student = Student(
            first_name=first_name,
            last_name=last_name,
            student_number=student_number,
            reference_number=reference_number,
            class_name='form1',
            study_area='science'
        )
        db.session.add(student)
        db.session.commit()
        return student

    def create_admin_user(self):
        user = User(username='admin', password_hash='x', role='admin')
        db.session.add(user)
        db.session.commit()
        return user

    def create_question(self, creator_id, subject='math'):
        question = Question(
            subject=subject,
            question_text='Test question?',
            question_type='mcq',
            options=['A', 'B', 'C', 'D'],
            correct_answer='A',
            marks=1.0,
            created_by=creator_id,
            status='approved'
        )
        db.session.add(question)
        db.session.commit()
        return question

    def create_quiz(self, question_ids, created_by, subject='math'):
        quiz = Quiz(
            title='Sample Quiz',
            subject=subject,
            description='Test quiz',
            questions=question_ids,
            created_by=created_by
        )
        db.session.add(quiz)
        db.session.commit()
        return quiz

    def test_student_login_accepts_trimmed_database_values(self, client):
        student = self.create_student(
            first_name='Jane',
            last_name='Doe',
            student_number=' STU999 ',
            reference_number=' REF999 '
        )
        db.session.add(User(
            username='STU999',
            password_hash=bcrypt.generate_password_hash('student-password-123').decode(),
            role='student',
            credentials_enabled=True,
            must_change_password=False,
        ))
        db.session.commit()

        response = client.post(
            '/student/login',
            data={
                'identifier': 'STU999',
                'password': 'student-password-123',
            },
            follow_redirects=False
        )

        assert response.status_code == 302
        assert '/student/dashboard' in response.headers['Location']

        user = User.query.filter_by(username='STU999').first()
        assert user is not None
        assert user.role == 'student'

    def test_quiz_attempt_started_at_and_time_taken_are_handled_correctly(self, client):
        student = self.create_student(
            first_name='John',
            last_name='Smith',
            student_number='STU888',
            reference_number=' REF888 '
        )
        admin = self.create_admin_user()
        db.session.add(User(
            username=student.student_number,
            password_hash=bcrypt.generate_password_hash('student-password-123').decode(),
            role='student',
            credentials_enabled=True,
            must_change_password=False,
        ))
        db.session.commit()
        question = self.create_question(creator_id=admin.id, subject='math')
        quiz = self.create_quiz([question.id], created_by=admin.id, subject='math')

        login_response = client.post(
            '/student/login',
            data={
                'identifier': 'STU888',
                'password': 'student-password-123',
            },
            follow_redirects=False
        )
        assert login_response.status_code == 302

        get_response = client.get(f'/student/quizzes/{quiz.id}/take')
        assert get_response.status_code == 200

        attempt = QuizAttempt.query.filter_by(
            student_id=student.id,
            quiz_id=quiz.id,
            status='in_progress'
        ).first()
        assert attempt is not None
        assert attempt.started_at is not None

        attempt.started_at = None
        db.session.commit()

        post_response = client.post(
            f'/student/quizzes/{quiz.id}/take',
            data={f'answer_{question.id}': 'A'},
            follow_redirects=False
        )
        assert post_response.status_code == 302
        assert '/quiz/results' in post_response.headers['Location']

        attempt = QuizAttempt.query.filter_by(
            student_id=student.id,
            quiz_id=quiz.id
        ).first()
        assert attempt is not None
        assert attempt.completed_at is not None
        assert attempt.time_taken == 0
        assert attempt.status == 'completed'


if __name__ == '__main__':
    pytest.main([__file__, '-v'])