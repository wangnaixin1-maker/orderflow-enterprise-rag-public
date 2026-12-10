"""External connector intent origins without fabricating internal AI runs."""
from alembic import op
import sqlalchemy as sa

revision='g46c1e2b4003'
down_revision='f46c1e2b4002'
branch_labels=None
depends_on=None

def upgrade():
    op.add_column('order_report_intents',sa.Column('origin_type',sa.String(24),nullable=False,server_default='AI_RUN'))
    op.add_column('order_report_intents',sa.Column('external_request_key',sa.String(36),nullable=True))
    for name in ['ai_run_id','model_call_count','tool_call_index']:
        op.alter_column('order_report_intents',name,existing_type=sa.Integer(),nullable=True)
    op.create_unique_constraint('uq_report_intents_external','order_report_intents',['requester_id','external_request_key'])

def downgrade():
    connection=op.get_bind()
    count=connection.execute(sa.text("SELECT COUNT(*) FROM order_report_intents WHERE origin_type <> 'AI_RUN' OR ai_run_id IS NULL OR model_call_count IS NULL OR tool_call_index IS NULL")).scalar_one()
    if count:
        raise RuntimeError('Cannot downgrade while external report intents exist; preserve their audit records.')
    op.drop_constraint('uq_report_intents_external','order_report_intents',type_='unique')
    for name in ['ai_run_id','model_call_count','tool_call_index']:
        op.alter_column('order_report_intents',name,existing_type=sa.Integer(),nullable=False)
    op.drop_column('order_report_intents','external_request_key')
    op.drop_column('order_report_intents','origin_type')
