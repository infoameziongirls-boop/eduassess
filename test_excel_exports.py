import hashlib
import os
import tempfile
from types import SimpleNamespace
from zipfile import ZipFile
from lxml import etree
from openpyxl import Workbook, load_workbook
from flask_login import login_user

from app import app, db, export_csv, export_student_csv, export_student_excel, download_template, _get_assessment_template_path
from excel_utils import (ExcelBulkImporter, ClassScoreSheetImporter,
                         StudentBulkImporter, create_class_scoresheet_template,
                         create_student_import_template)
from models import User, Student, Assessment, Setting
from template_updater import AssessmentTemplateUpdater, calculate_scores_from_template


def _create_minimal_school_template(path):
    wb = Workbook()
    ws = wb.active
    row = 10
    formulas = {
        'J': '=MIN(100,(SUM(H10:I10)))',
        'M': '=MIN(100,(SUM(K10:L10)))',
        'P': '=MIN(100,(SUM(N10:O10)))',
        'S': '=MIN(500,(SUM(J10,M10,P10,Q10,R10)))',
        'T': '=S10/500*100',
        'U': '=MIN(50,(ROUNDUP(T10/2,0)))',
        'W': '=MIN(50,(ROUNDUP(V10/2,0)))',
        'X': '=MIN(100,(SUM(U10,W10)))',
        'Y': '=X10/100',
        'Z': '=IF(X10>=80,"4.0",IF(X10>=70,"3.5",IF(X10>=65,"2.5",IF(X10>=60,"2.0",IF(X10>=55,"1.5",IF(X10>=50,"1.0",IF(X10>=45,"0.5","0.0")))))))',
        'AA': '=IF(X10>=80,"A1",IF(X10>=70,"B2",IF(X10>=65,"B3",IF(X10>=60,"C4",IF(X10>=55,"C5",IF(X10>=50,"C6",IF(X10>=45,"D7",IF(X10>=40,"E8","F9"))))))))',
    }
    for col, formula in formulas.items():
        ws[f'{col}{row}'] = formula
    wb.save(path)


def test_calculate_scores_from_template_returns_expected_results():
    raw_scores = {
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

    result = calculate_scores_from_template(raw_scores)

    assert result['ica_total'] == 85.0
    assert result['icp_total'] == 65.0
    assert result['gp_total'] == 45.0
    assert result['total_class_score'] == 300.0
    assert result['avg_class_score'] == 38.0
    assert result['avg_exam_score'] == 43.0
    assert result['final_score'] == 81.0
    assert result['gpa'] == 4.0
    assert result['grade'] == 'A1'


def test_assessment_template_updater_copies_row_formulas(tmp_path):
    template_path = tmp_path / 'student_template.xlsx'
    output_path = tmp_path / 'exported.xlsx'
    _create_minimal_school_template(str(template_path))

    updater = AssessmentTemplateUpdater(str(template_path))
    updater.load_template()
    updater.add_student(11, {
        'name': 'Test Student',
        'ref_id': 'REF001',
        'study_area': 'Mathematics',
        'ica1': 20,
        'ica2': 25,
        'icp1': 15,
        'icp2': 10,
        'gp1': 5,
        'gp2': 10,
        'practical': 30,
        'mid_term': 40,
        'end_term': 50,
    })
    updater.save_workbook(str(output_path))

    workbook = load_workbook(str(output_path), data_only=False)
    ws = workbook.active

    assert ws['H11'].value == 20.0
    assert ws['I11'].value == 25.0
    assert ws['J11'].value == '=MIN(100,(SUM(H11:I11)))'
    assert ws['P11'].value == '=MIN(100,(SUM(N11:O11)))'
    assert ws['S11'].value == '=MIN(500,(SUM(J11,M11,P11,Q11,R11)))'
    assert ws['X11'].value == '=MIN(100,(SUM(U11,W11)))'


def test_raw_assessment_export_removes_desktop_excel_revision_metadata(tmp_path):
    template_path = tmp_path / 'student_template.xlsx'
    output_path = tmp_path / 'assessment_export.xlsx'
    _create_minimal_school_template(str(template_path))

    updater = AssessmentTemplateUpdater(str(template_path))
    updater.load_template()
    updater.export_assessments_raw([], str(output_path))

    with ZipFile(output_path) as archive:
        workbook_xml = etree.fromstring(archive.read('xl/workbook.xml'))
        assert not workbook_xml.xpath(
            './*[local-name()="AlternateContent" or local-name()="revisionPtr"]'
        )

    workbook = load_workbook(output_path, read_only=True)
    assert workbook.sheetnames
    workbook.close()


def test_student_import_template_includes_editable_admission_id(tmp_path):
    template_path = tmp_path / 'student_import.xlsx'
    create_student_import_template(str(template_path))

    workbook = load_workbook(template_path, data_only=True)
    worksheet = workbook.active
    assert worksheet.cell(row=1, column=1).value == 'Student ID (Admission Number)'
    assert worksheet.cell(row=2, column=1).value == 'ZGS/HE26/001'
    workbook.close()

    imported = StudentBulkImporter(str(template_path)).import_students()
    assert imported[0]['student_id_code'] == 'ZGS/HE26/001'
    assert imported[0]['student_number'] == 'STU001'


def test_assessment_export_includes_admission_id(tmp_path):
    template_path = tmp_path / 'student_template.xlsx'
    output_path = tmp_path / 'assessment_export.xlsx'
    _create_minimal_school_template(str(template_path))
    student = SimpleNamespace(
        id=1, student_id_code='ZGS/SC26/001', student_number='STU001',
        last_name='Doe', first_name='Jane', middle_name='',
        reference_number='REF001', study_area='science',
    )
    assessment = SimpleNamespace(
        student_id=1, student=student, subject='biology', class_name='Form 1',
        category='ica1', score=40, max_score=50,
    )

    updater = AssessmentTemplateUpdater(str(template_path))
    updater.export_assessments_raw([assessment], str(output_path))
    workbook = load_workbook(output_path, read_only=True, data_only=False)
    assert workbook.active['B10'].value == 'ZGS/SC26/001'
    workbook.close()


def test_excel_bulk_importer_accepts_reference_number_header(tmp_path):
    path = tmp_path / 'assessment_import.xlsx'
    wb = Workbook()
    ws = wb.active
    for _ in range(8):
        ws.append([None] * 10)
    ws.append([
        'Student Number', 'Name of Students', 'Reference Number', 'Learning Area',
        'category', 'subject', 'score', 'max_score', 'term', 'session',
        'assessor', 'comments'
    ])
    ws.append([
        'STU001', 'Jane Doe', 'REF001', 'Mathematics',
        'ica1', 'Mathematics', 40, 50, 'First Term', '2024/2025',
        'Teacher A', 'Good effort'
    ])
    wb.save(str(path))

    imported = ExcelBulkImporter(str(path)).import_assessments()
    assert len(imported) == 1
    assert imported[0]['student_number'] == 'STU001'
    assert imported[0]['reference_number'] == 'REF001'
    assert imported[0]['category'] == 'ica1'
    assert imported[0]['score'] == 40


def test_class_scoresheet_importer_accepts_app_category_labels(tmp_path):
    path = tmp_path / 'class_scoresheet.xlsx'
    students = [
        {
            'id': 1,
            'student_number': 'STU001',
            'name': 'John Doe',
            'reference_number': 'REF001',
            'study_area': 'Mathematics',
        }
    ]
    create_class_scoresheet_template(
        str(path),
        students=students,
        subject_label='Mathematics',
        class_label='Form 1',
        category_labels=app.config['CATEGORY_LABELS'],
    )

    workbook = load_workbook(str(path))
    worksheet = workbook.active
    assert worksheet.protection.sheet is False
    assert worksheet.protection.password is None
    worksheet.cell(row=5, column=5, value=32)
    worksheet.cell(row=5, column=6, value=24)
    workbook.save(str(path))
    workbook.close()

    imported = ClassScoreSheetImporter(str(path)).import_scoresheet()
    assert len(imported) == 1
    assert imported[0]['system_id'] == 1
    assert imported[0]['scores']['ica1'] == 32.0
    assert imported[0]['scores']['ica2'] == 24.0


def test_result_importers_handle_streaming_workbooks_without_dimensions(tmp_path):
    assessment_path = tmp_path / 'streamed_assessments.xlsx'
    workbook = Workbook(write_only=True)
    worksheet = workbook.create_sheet()
    worksheet.append(['Student Number', 'Category', 'Subject', 'Score', 'Max Score'])
    worksheet.append(['STU001', 'ica1', 'Mathematics', 32, 50])
    workbook.save(assessment_path)
    workbook.close()

    imported_assessments = ExcelBulkImporter(str(assessment_path)).import_assessments()
    assert len(imported_assessments) == 1
    assert imported_assessments[0]['score'] == 32

    scoresheet_path = tmp_path / 'streamed_scoresheet.xlsx'
    workbook = Workbook(write_only=True)
    worksheet = workbook.create_sheet()
    worksheet.append(['Student Number', 'ICA1', 'System ID'])
    worksheet.append(['STU001', 32, 1])
    workbook.save(scoresheet_path)
    workbook.close()

    imported_scores = ClassScoreSheetImporter(str(scoresheet_path)).import_scoresheet()
    assert len(imported_scores) == 1
    assert imported_scores[0]['system_id'] == 1
    assert imported_scores[0]['scores']['ica1'] == 32


def _setup_db_with_template(app, tmp_path):
    temp_db = tmp_path / 'test.db'
    app.config['TESTING'] = True
    app.config['SQLALCHEMY_DATABASE_URI'] = f'sqlite:///{temp_db}'
    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
    app.config['TEMPLATE_FOLDER'] = str(tmp_path)
    app.config['UPLOAD_FOLDER'] = str(tmp_path)
    os.makedirs(app.config['TEMPLATE_FOLDER'], exist_ok=True)
    os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)

    with app.app_context():
        ext = app.extensions.get('sqlalchemy')
        if ext and hasattr(ext, '_app_engines'):
            ext._app_engines[app].clear()
            options = {'url': app.config['SQLALCHEMY_DATABASE_URI'], **ext._engine_options}
            engine = ext._make_engine(None, options, app)
            ext._app_engines[app][None] = engine
        db.create_all()
        setting = Setting(current_term='First Term', current_academic_year='2024-2025')
        db.session.add(setting)
        db.session.commit()

    return temp_db


def test_export_student_excel_route_creates_file(tmp_path):
    template_path = tmp_path / 'student_template.xlsx'
    _create_minimal_school_template(str(template_path))

    _setup_db_with_template(app, tmp_path)

    with app.app_context():
        admin_user = User(username='admin_test', password_hash='x', role='admin')
        db.session.add(admin_user)
        db.session.commit()

        student = Student(
            first_name='Jane',
            last_name='Doe',
            student_number='STU100',
            class_name='form1',
            study_area='mathematics'
        )
        db.session.add(student)
        db.session.commit()

        assessment = Assessment(
            student_id=student.id,
            category='ica1',
            subject='mathematics',
            class_name='form1',
            score=40.0,
            max_score=50.0,
            teacher_id=admin_user.id,
        )
        db.session.add(assessment)
        db.session.commit()

        with app.test_request_context():
            login_user(admin_user)
            response = export_student_excel(student.id)

        assert response.status_code == 200
        assert 'attachment' in response.headers.get('Content-Disposition', '')


def test_export_csv_route_redirects_to_excel(tmp_path):
    template_path = tmp_path / 'student_template.xlsx'
    _create_minimal_school_template(str(template_path))

    _setup_db_with_template(app, tmp_path)

    with app.app_context():
        admin_user = User(username='admin_test', password_hash='x', role='admin')
        db.session.add(admin_user)
        db.session.commit()

        with app.test_request_context():
            login_user(admin_user)
            response = export_csv()

        assert response.status_code == 302
        assert response.headers.get('Location', '').endswith('/export/assessments/excel')


def test_export_student_csv_route_redirects_to_excel(tmp_path):
    template_path = tmp_path / 'student_template.xlsx'
    _create_minimal_school_template(str(template_path))

    _setup_db_with_template(app, tmp_path)

    with app.app_context():
        admin_user = User(username='admin_test2', password_hash='x', role='admin')
        db.session.add(admin_user)
        db.session.commit()

        student = Student(
            first_name='Jane',
            last_name='Doe',
            student_number='STU101',
            class_name='form1',
            study_area='mathematics'
        )
        db.session.add(student)
        db.session.commit()

        with app.test_request_context():
            login_user(admin_user)
            response = export_student_csv(student.id)

        assert response.status_code == 302
        assert response.headers.get('Location', '').endswith(f'/export/excel/student/{student.id}')


def test_download_template_student_route_serves_template(tmp_path):
    template_path = tmp_path / 'student_template.xlsx'
    _create_minimal_school_template(str(template_path))

    _setup_db_with_template(app, tmp_path)

    with app.app_context():
        admin_user = User(username='admin_download', password_hash='x', role='admin')
        db.session.add(admin_user)
        db.session.commit()

        with app.test_request_context():
            login_user(admin_user)
            response = download_template('student')

        assert response.status_code == 200
        assert 'attachment' in response.headers.get('Content-Disposition', '')


def test_get_assessment_template_path_prefers_runtime_template_over_repo(tmp_path):
    repo_template_dir = tmp_path / 'repo_templates_excel'
    runtime_template_dir = tmp_path / 'runtime_templates_excel'
    upload_dir = tmp_path / 'uploads'
    repo_template_dir.mkdir()
    runtime_template_dir.mkdir()
    upload_dir.mkdir()

    repo_template_path = repo_template_dir / 'student_template.xlsx'
    runtime_template_path = runtime_template_dir / 'student_template.xlsx'

    _create_minimal_school_template(str(repo_template_path))
    _create_minimal_school_template(str(runtime_template_path))

    # Inject a custom runtime workbook value to prove the runtime copy is kept.
    runtime_wb = load_workbook(str(runtime_template_path), data_only=False)
    runtime_ws = runtime_wb.active
    runtime_ws['B2'] = 'Runtime Custom School'
    runtime_wb.save(str(runtime_template_path))

    app.config['REPO_TEMPLATE_FOLDER'] = str(repo_template_dir)
    app.config['TEMPLATE_FOLDER'] = str(runtime_template_dir)
    app.config['UPLOAD_FOLDER'] = str(upload_dir)
    app.config['TESTING'] = True

    copied_path = _get_assessment_template_path('student_template.xlsx')
    assert copied_path == str(runtime_template_path)

    runtime_wb_after = load_workbook(str(runtime_template_path), data_only=False)
    assert runtime_wb_after.active['B2'].value == 'Runtime Custom School'


def test_get_assessment_template_path_copies_repo_template_and_exports(tmp_path):
    repo_template_dir = tmp_path / 'repo_templates_excel'
    runtime_template_dir = tmp_path / 'runtime_templates_excel'
    upload_dir = tmp_path / 'uploads'
    repo_template_dir.mkdir()
    runtime_template_dir.mkdir()
    upload_dir.mkdir()

    # Create the authoritative repo template copy
    repo_template_path = repo_template_dir / 'student_template.xlsx'
    _create_minimal_school_template(str(repo_template_path))

    # Ensure runtime storage starts empty
    runtime_template_path = runtime_template_dir / 'student_template.xlsx'
    if runtime_template_path.exists():
        runtime_template_path.unlink()

    app.config['REPO_TEMPLATE_FOLDER'] = str(repo_template_dir)
    app.config['TEMPLATE_FOLDER'] = str(runtime_template_dir)
    app.config['UPLOAD_FOLDER'] = str(upload_dir)
    app.config['TESTING'] = True

    copied_path = _get_assessment_template_path('student_template.xlsx')
    assert copied_path == str(runtime_template_path)
    assert runtime_template_path.exists()
    assert hashlib.sha256(runtime_template_path.read_bytes()).hexdigest() == \
           hashlib.sha256(repo_template_path.read_bytes()).hexdigest()

    _setup_db_with_template(app, tmp_path)
    with app.app_context():
        admin_user = User(username='admin_copy', password_hash='x', role='admin')
        db.session.add(admin_user)
        db.session.commit()

        student = Student(
            first_name='Jane',
            last_name='Doe',
            student_number='STU_TEST',
            class_name='form1',
            study_area='mathematics'
        )
        db.session.add(student)
        db.session.commit()

        assessment = Assessment(
            student_id=student.id,
            category='ica1',
            subject='mathematics',
            class_name='form1',
            score=40.0,
            max_score=50.0,
            teacher_id=admin_user.id,
        )
        db.session.add(assessment)
        db.session.commit()

        with app.test_request_context():
            login_user(admin_user)
            response = export_student_excel(student.id)

        assert response.status_code == 200
        assert 'attachment' in response.headers.get('Content-Disposition', '')
