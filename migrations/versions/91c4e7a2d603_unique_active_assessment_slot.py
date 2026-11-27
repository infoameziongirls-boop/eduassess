"""enforce one active assessment per student/category slot

Revision ID: 91c4e7a2d603
Revises: 8f2d4a6c1b90
Create Date: 2026-11-27

"""
from alembic import op


revision = '91c4e7a2d603'
down_revision = '8f2d4a6c1b90'
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        WITH ranked AS (
            SELECT id,
                   ROW_NUMBER() OVER (
                       PARTITION BY student_id, subject, category,
                                    COALESCE(term, ''),
                                    COALESCE(academic_year, ''),
                                    COALESCE(session, '')
                       ORDER BY CASE WHEN date_recorded IS NULL THEN 1 ELSE 0 END,
                                date_recorded DESC,
                                id DESC
                   ) AS slot_rank
            FROM assessments
            WHERE archived IS NOT TRUE
        )
        UPDATE assessments
        SET archived = TRUE
        WHERE id IN (SELECT id FROM ranked WHERE slot_rank > 1)
    """)
    op.execute("""
        CREATE UNIQUE INDEX uq_assessments_active_slot
        ON assessments (
            student_id,
            subject,
            category,
            COALESCE(term, ''),
            COALESCE(academic_year, ''),
            COALESCE(session, '')
        )
        WHERE archived IS NOT TRUE
    """)


def downgrade():
    op.drop_index('uq_assessments_active_slot', table_name='assessments')
