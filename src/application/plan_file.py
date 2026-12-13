"""Dry run of content routing: which parts of a file would go to Claude, and why.

Costs nothing: no model is called. Use it to check routing on your own documents
before turning it on, and as the input for the routing evaluation.
"""

from __future__ import annotations

from collections.abc import Mapping

from application.ports import DocumentPlanner
from domain.errors import InvalidInputError, UnsupportedFileTypeError
from domain.file_type import detect_file_type
from domain.models import FileType, SourceFile
from domain.routing import DocumentPlan


class PlanFileUseCase:
    def __init__(self, planners: Mapping[FileType, DocumentPlanner]) -> None:
        self._planners = dict(planners)

    def execute(self, source: SourceFile) -> DocumentPlan:
        if not source.filename.strip():
            raise InvalidInputError("A filename is required.")
        if not source.data:
            raise InvalidInputError("The file is empty.")
        file_type = detect_file_type(source.filename, source.data)
        planner = self._planners.get(file_type)
        if planner is None:
            raise UnsupportedFileTypeError(f"No loader is configured for {file_type.value} files.")
        return planner.plan(source)
