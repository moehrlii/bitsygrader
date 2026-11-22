import enum


class UserRole(enum.Enum):
    STUDENT = "student"
    INSTRUCTOR = "instructor"


class CellType(enum.Enum):
    CODE = "code"
    MARKDOWN = "markdown"


class ShowSolutionsOption(enum.Enum):
    NEVER = "never"
    ALWAYS = "always"
    AFTER_DUE = "after_due_date"
    AFTER_SUBMISSION = "after_submission"
    AFTER_COMPLETION = "after_completion"


class SubmissionStatus(enum.Enum):
    SUBMITTED = "submitted"
    GRADED = "graded"
    ARCHIVED = "archived"


class GradingJobStatus(enum.Enum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class LTIPassbackStatus(enum.Enum):
    PENDING = "pending"
    DELIVERED = "delivered"
    FAILED = "failed"
