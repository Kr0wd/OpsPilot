"""record protection: PostgreSQL triggers keep the audit trail append-only and proposals tamper-evident

Revision ID: 0007
Revises: 0006

Enforced for any SQL on PostgreSQL (SQLite, used only by the unit tests, relies on the ORM guards in app.models).
The status compare-and-set, results and timestamps stay writable; identity fields and the decision are not.
"""
from alembic import op


revision = '0007'
down_revision = '0006'
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute("""
        CREATE FUNCTION opspilot_audit_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'audit_log is append-only' USING ERRCODE = 'integrity_constraint_violation';
        END $$;
    """)
    op.execute("""
        CREATE TRIGGER audit_log_append_only BEFORE UPDATE OR DELETE ON audit_log
        FOR EACH ROW EXECUTE FUNCTION opspilot_audit_append_only();
    """)
    op.execute("""
        CREATE FUNCTION opspilot_proposal_guard() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'action_proposal records cannot be deleted' USING ERRCODE = 'integrity_constraint_violation';
            END IF;
            IF NEW.investigation_id IS DISTINCT FROM OLD.investigation_id
               OR NEW.root_cause_id IS DISTINCT FROM OLD.root_cause_id
               OR NEW.action_type IS DISTINCT FROM OLD.action_type
               OR NEW.target IS DISTINCT FROM OLD.target
               OR NEW.rationale IS DISTINCT FROM OLD.rationale
               OR NEW.risk IS DISTINCT FROM OLD.risk
               OR NEW.evidence_ids::text IS DISTINCT FROM OLD.evidence_ids::text THEN
                RAISE EXCEPTION 'action_proposal identity fields cannot change' USING ERRCODE = 'integrity_constraint_violation';
            END IF;
            IF (OLD.decided_by IS NOT NULL AND NEW.decided_by IS DISTINCT FROM OLD.decided_by)
               OR (OLD.decided_at IS NOT NULL AND NEW.decided_at IS DISTINCT FROM OLD.decided_at) THEN
                RAISE EXCEPTION 'action_proposal decision is write-once' USING ERRCODE = 'integrity_constraint_violation';
            END IF;
            RETURN NEW;
        END $$;
    """)
    op.execute("""
        CREATE TRIGGER action_proposal_guard BEFORE UPDATE OR DELETE ON action_proposal
        FOR EACH ROW EXECUTE FUNCTION opspilot_proposal_guard();
    """)


def downgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute("DROP TRIGGER IF EXISTS action_proposal_guard ON action_proposal")
    op.execute("DROP FUNCTION IF EXISTS opspilot_proposal_guard()")
    op.execute("DROP TRIGGER IF EXISTS audit_log_append_only ON audit_log")
    op.execute("DROP FUNCTION IF EXISTS opspilot_audit_append_only()")
