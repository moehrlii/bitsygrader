from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import relationship

from ..utils import utc_now
from .base import Base, new_uuid
from .enum import GradingJobStatus, LTIPassbackStatus


class GradingJob(Base):
    __tablename__ = "grading_jobs"

    id = Column(String(32), primary_key=True, default=new_uuid)
    submission_id = Column(
        String(32),
        ForeignKey("submissions.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    assignment_id = Column(
        String(32),
        ForeignKey("assignments.id", ondelete="CASCADE"),
        nullable=False,
    )

    status = Column(
        Enum(GradingJobStatus),
        default=GradingJobStatus.QUEUED,
        nullable=False,
    )
    attempts = Column(Integer, default=0, nullable=False)
    max_attempts = Column(Integer, default=3, nullable=False)

    locked_by = Column(String(128), nullable=True)
    lease_expires_at = Column(DateTime, nullable=True)
    available_at = Column(DateTime, default=utc_now, nullable=False)

    last_error = Column(Text, nullable=True)

    created_at = Column(DateTime, default=utc_now, nullable=False)
    started_at = Column(DateTime, nullable=True)
    completed_at = Column(DateTime, nullable=True)
    updated_at = Column(DateTime, default=utc_now, onupdate=utc_now, nullable=False)

    submission = relationship("Submission")
    assignment = relationship("Assignment")

    __table_args__ = (
        CheckConstraint("attempts >= 0", name="non_negative_job_attempts"),
        CheckConstraint("max_attempts >= 1", name="positive_job_max_attempts"),
        Index("idx_grading_jobs_status_available", "status", "available_at", "created_at"),
        Index("idx_grading_jobs_status_lease", "status", "lease_expires_at"),
    )

    def __repr__(self) -> str:
        return (
            f"GradingJob(id='{self.id}', submission_id='{self.submission_id}', "
            f"status='{self.status.value}', attempts={self.attempts})"
        )


class LTIGradeOutbox(Base):
    __tablename__ = "lti_grade_outbox"

    id = Column(String(32), primary_key=True, default=new_uuid)
    submission_id = Column(
        String(32),
        ForeignKey("submissions.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )

    lti_course_id = Column(String(256), nullable=False)
    lti_assignment_id = Column(String(512), nullable=False)
    lms_user_id = Column(String(128), nullable=False)

    score_given = Column(Float, nullable=False)
    score_maximum = Column(Float, nullable=True)

    status = Column(
        Enum(LTIPassbackStatus),
        default=LTIPassbackStatus.PENDING,
        nullable=False,
    )
    attempts = Column(Integer, default=0, nullable=False)
    next_attempt_at = Column(DateTime, default=utc_now, nullable=False)
    last_error = Column(Text, nullable=True)

    created_at = Column(DateTime, default=utc_now, nullable=False)
    delivered_at = Column(DateTime, nullable=True)
    updated_at = Column(DateTime, default=utc_now, onupdate=utc_now, nullable=False)

    submission = relationship("Submission")

    __table_args__ = (
        Index("idx_lti_grade_outbox_status_next", "status", "next_attempt_at"),
    )

    def __repr__(self) -> str:
        return (
            f"LTIGradeOutbox(id='{self.id}', submission_id='{self.submission_id}', "
            f"status='{self.status.value}')"
        )


class DistributedLock(Base):
    __tablename__ = "distributed_locks"

    name = Column(String(128), primary_key=True)
    owner_id = Column(String(128), nullable=False)
    expires_at = Column(DateTime, nullable=False, index=True)
    acquired_at = Column(DateTime, default=utc_now, nullable=False)

    def __repr__(self) -> str:
        return f"DistributedLock(name='{self.name}', owner_id='{self.owner_id}')"
