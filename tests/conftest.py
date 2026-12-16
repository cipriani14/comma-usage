import os
import tempfile

# Keep tests from creating a database file in the working directory.
os.environ.setdefault(
    "DATABASE_URL", "sqlite:///" + os.path.join(tempfile.mkdtemp(), "test.db")
)
