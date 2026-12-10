import os
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.schema import CreateSchema, DropSchema

from bitsygrader.core.database.connection import DatabaseManager
from bitsygrader.core.models import Assignment, Cell, Course, Enrollment, Notebook, User
from bitsygrader.core.models.enum import CellType, UserRole


@pytest.fixture
def postgres():
    uri = os.getenv("BITSYGRADER_TEST_POSTGRES_URI")
    if not uri:
        pytest.skip("Set BITSYGRADER_TEST_POSTGRES_URI to run the PostgreSQL integration tests")

    url = make_url(uri)
    assert url.get_backend_name() == "postgresql"
    admin = create_engine(url)
    schema = f"bitsygrader_test_{uuid4().hex}"
    with admin.begin() as conn:
        conn.execute(CreateSchema(schema))
    options = f"{url.query.get('options', '')} -csearch_path={schema}".strip()
    db = DatabaseManager(url.update_query_dict({"options": options}).render_as_string(hide_password=False))
    try:
        db.create_tables()
        yield db
    finally:
        if db.engine is not None:
            db.close()
        with admin.begin() as conn:
            conn.execute(DropSchema(schema, cascade=True))
        admin.dispose()


@pytest.fixture
def assignment(postgres):
    with postgres.get_session() as session:
        course = Course(label="math", title="Mathematics", lti_id="course")
        user = User(id="student", hub_username="student", lms_user_id="lms-student")
        exercise = Assignment(course=course, name="Addition", lti_id="lineitem")
        notebook = Notebook(assignment=exercise, name="exercise.ipynb", idx=0)
        notebook.cells = [
            Cell(id="answer", idx=0, cell_type=CellType.CODE, is_solution=True,
                 source="answer = 4", source_student="answer = None"),
            Cell(id="test", idx=1, cell_type=CellType.CODE, is_grade=True,
                 source="assert answer == 4", source_student="", max_score=5),
        ]
        session.add_all([exercise, Enrollment(user=user, course=course, role=UserRole.STUDENT)])
        session.flush()
        return exercise.id
