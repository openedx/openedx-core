"""
The competency criteria file format that a course export writes.

The file is JSON text with a top-level ``version``. The import parser planned in openedx-core#696 will
live here too.
"""
import json
from typing import Any

CRITERIA_FILE_VERSION: int = 1
# The name never changes between format versions, because importers find the file by name.
COMPETENCY_CRITERIA_FILE_NAME: str = "competency_criteria.json"


def render_criteria_file(competencies: list[dict[str, Any]]) -> str:
    """Return the criteria file text for ``competencies``, in a stable key order."""
    return json.dumps({"version": CRITERIA_FILE_VERSION, "competencies": competencies}, indent=2, sort_keys=True)
