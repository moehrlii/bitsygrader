from datetime import timedelta

import pytest

from bitsygrader.autograde.queue import DatabaseJobQueue
from bitsygrader.core.models import Grade, GradingJob, LTIGradeOutbox, Notebook, NotebookSubmission, Submission
from bitsygrader.core.models.enum import GradingJobStatus, LTIPassbackStatus, SubmissionStatus
from bitsygrader.core.utils import utc_now

pytestmark = [pytest.mark.asyncio, pytest.mark.integration, pytest.mark.database]


@pytest.fixture
def submission_id(postgres, assignment):
    with postgres.get_session() as session:
        notebook = session.query(Notebook).filter_by(assignment_id=assignment).one()
        submission = Submission(user_id="student", assignment_id=assignment)
        session.add(NotebookSubmission(submission=submission, notebook=notebook))
        session.flush()
        return submission.id


async def test_only_the_current_claim_can_publish_a_grade(postgres, assignment, submission_id):
    first_queue = DatabaseJobQueue(postgres)
    replacement_queue = DatabaseJobQueue(postgres)
    job_id = await first_queue.enqueue_submission(submission_id, assignment)
    first = await first_queue.claim_next_job("worker-0")
    assert await first_queue.renew_lease(job_id, first.claim_token)
    notebook_id = first.submission.notebook_submissions[0].id
    first.get_or_create_grade(notebook_id, "test").auto_score = 0

    # Expire the lease deterministically and reuse the worker name as on a restart.
    with postgres.get_session() as session:
        session.get(GradingJob, job_id).lease_expires_at = utc_now() - timedelta(seconds=1)
    assert not await first_queue.renew_lease(job_id, first.claim_token)
    replacement = await replacement_queue.claim_next_job("worker-0")
    assert replacement.id == job_id
    assert replacement.claim_token != first.claim_token
    assert not await first_queue.renew_lease(job_id, first.claim_token)
    assert await first_queue.fail_job(job_id, first.claim_token, "late error") is None
    assert await first_queue.complete_job(first) is None

    with postgres.get_session() as session:
        assert session.get(GradingJob, job_id).locked_by == replacement.claim_token
        assert session.get(Submission, submission_id).status == SubmissionStatus.SUBMITTED
        assert session.query(Grade).count() == session.query(LTIGradeOutbox).count() == 0

    replacement.get_or_create_grade(notebook_id, "test").auto_score = 5
    outbox_id = await replacement_queue.complete_job(replacement)
    assert outbox_id
    with postgres.get_session() as session:
        session.get(LTIGradeOutbox, outbox_id).status = LTIPassbackStatus.DELIVERED

    assert await first_queue.complete_job(first) is None
    assert await first_queue.fail_job(job_id, first.claim_token, "late error") is None
    with postgres.get_session() as session:
        job = session.get(GradingJob, job_id)
        assert (job.status, job.attempts) == (GradingJobStatus.COMPLETED, 2)
        assert session.get(Submission, submission_id).status == SubmissionStatus.GRADED
        assert session.query(Grade).one().final_score == 5
        entry = session.query(LTIGradeOutbox).one()
        assert (entry.id, entry.score_given, entry.status) == (outbox_id, 5, LTIPassbackStatus.DELIVERED)


async def test_archived_submission_cannot_be_graded(postgres, assignment, submission_id):
    queue = DatabaseJobQueue(postgres)
    job_id = await queue.enqueue_submission(submission_id, assignment)
    job = await queue.claim_next_job("worker-0")
    with postgres.get_session() as session:
        session.get(Submission, submission_id).status = SubmissionStatus.ARCHIVED

    assert await queue.complete_job(job) is None
    with postgres.get_session() as session:
        assert session.get(GradingJob, job_id).status == GradingJobStatus.CANCELLED
        assert session.get(Submission, submission_id).status == SubmissionStatus.ARCHIVED
        assert session.query(Grade).count() == session.query(LTIGradeOutbox).count() == 0


async def test_current_claim_can_retry_and_exhaust_attempts(postgres, assignment, submission_id):
    queue = DatabaseJobQueue(postgres, max_attempts=2)
    job_id = await queue.enqueue_submission(submission_id, assignment)
    first = await queue.claim_next_job("worker")
    assert await queue.fail_job(job_id, first.claim_token, "retry") == GradingJobStatus.QUEUED
    with postgres.get_session() as session:
        session.get(GradingJob, job_id).available_at = utc_now() - timedelta(seconds=1)
    last = await queue.claim_next_job("worker")
    assert await queue.fail_job(job_id, last.claim_token, "final") == GradingJobStatus.FAILED
    assert await queue.complete_job(first) is None
    with postgres.get_session() as session:
        job = session.get(GradingJob, job_id)
        assert (job.status, job.attempts, job.last_error) == (GradingJobStatus.FAILED, 2, "final")
        assert session.query(Grade).count() == session.query(LTIGradeOutbox).count() == 0
