from types import SimpleNamespace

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
