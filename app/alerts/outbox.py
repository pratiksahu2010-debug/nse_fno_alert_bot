from datetime import datetime,timezone,timedelta
import uuid
from sqlalchemy import select,or_,update,case
from ..database.models import OutboxRow
class Outbox:
    def __init__(self,session):self.s=session
    def lease(self,worker,seconds=60):
        now=datetime.now(timezone.utc)
        row=self.s.scalar(select(OutboxRow).where(or_(OutboxRow.status=="PENDING",(OutboxRow.status=="LEASED")&(OutboxRow.lease_until<now))).order_by(OutboxRow.id).with_for_update(skip_locked=True).limit(1))
        if not row:return None
        row.status="LEASED";row.lease_owner=f"{worker}:{uuid.uuid4().hex}";row.lease_until=now+timedelta(seconds=seconds);row.attempts+=1;self.s.commit();return row
    def renew(self,row_id,worker,seconds=60):
        """Atomically extend a live lease only while this worker owns it."""
        now=datetime.now(timezone.utc)
        result=self.s.execute(
            update(OutboxRow)
            .where(
                OutboxRow.id==row_id,
                OutboxRow.status=="LEASED",
                OutboxRow.lease_owner==worker,
                OutboxRow.lease_until.is_not(None),
                OutboxRow.lease_until>=now,
            )
            .values(lease_until=now+timedelta(seconds=seconds))
        )
        self.s.commit()
        return result.rowcount==1

    def complete(self,row_id,worker):
        """Atomically mark SENT only while this unexpired fencing token is owned."""
        now=datetime.now(timezone.utc)
        result=self.s.execute(
            update(OutboxRow)
            .where(
                OutboxRow.id==row_id,
                OutboxRow.status=="LEASED",
                OutboxRow.lease_owner==worker,
                OutboxRow.lease_until.is_not(None),
                OutboxRow.lease_until>=now,
            )
            .values(status="SENT",lease_until=None)
        )
        if result.rowcount!=1:
            self.s.rollback()
            return False
        self.s.commit()
        return True

    def fail(self,row_id,worker,error,max_attempts=8):
        """Atomically record retry/dead state only for the unexpired lease owner."""
        now=datetime.now(timezone.utc)
        result=self.s.execute(
            update(OutboxRow)
            .where(
                OutboxRow.id==row_id,
                OutboxRow.status=="LEASED",
                OutboxRow.lease_owner==worker,
                OutboxRow.lease_until.is_not(None),
                OutboxRow.lease_until>=now,
            )
            .values(
                status=case((OutboxRow.attempts>=max_attempts,"FAILED"),else_="PENDING"),
                last_error=str(error)[:1000],
                lease_until=None,
            )
        )
        if result.rowcount!=1:
            self.s.rollback()
            return False
        self.s.commit()
        return Trueimport uuid
from sqlalchemy import select,or_,update,case
from ..database.models import OutboxRow
class Outbox:
    def __init__(self,session):self.s=session
    def lease(self,worker,seconds=60):
        now=datetime.now(timezone.utc)
        row=self.s.scalar(select(OutboxRow).where(or_(OutboxRow.status=="PENDING",(OutboxRow.status=="LEASED")&(OutboxRow.lease_until<now))).order_by(OutboxRow.id).with_for_update(skip_locked=True).limit(1))
        if not row:return None
        row.status="LEASED";row.lease_owner=f"{worker}:{uuid.uuid4().hex}";row.lease_until=now+timedelta(seconds=seconds);row.attempts+=1;self.s.commit();return row
    def renew(self,row_id,worker,seconds=60):
        """Extend a live lease only while the caller still owns its fencing token."""
        now=datetime.now(timezone.utc)
        row=self.s.get(OutboxRow,row_id)
        if not row or row.status!="LEASED" or row.lease_owner!=worker:
            return False
        if row.lease_until is None:
            return False
        lease_until = row.lease_until
        if lease_until.tzinfo is None:
            lease_until = lease_until.replace(tzinfo=timezone.utc)
        if lease_until < now:
            return False
        row.lease_until=now+timedelta(seconds=seconds)
        self.s.commit()
        return True

    def complete(self,row_id,worker):
        row=self.s.get(OutboxRow,row_id)
        if row and row.status=="LEASED" and row.lease_owner==worker:
            row.status="SENT";row.lease_until=None;self.s.commit();return True
        return False
    def fail(self,row_id,worker,error,max_attempts=8):
        row=self.s.get(OutboxRow,row_id)
        if not (row and row.status=="LEASED" and row.lease_owner==worker):
            return False
        row.status="FAILED" if row.attempts>=max_attempts else "PENDING"
        row.last_error=str(error)[:1000];row.lease_until=None
        self.s.commit()
        return True
