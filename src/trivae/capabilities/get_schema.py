from __future__ import annotations

from trivae.capabilities.contracts import CapabilityContractError, CapabilityMetadata, ExecutionScope, GetSchemaInput
from trivae.retrieval.sql import SchemaResult, StructuredSQLRepository


class GetSchemaCapability:
    metadata = CapabilityMetadata(
        name="get_schema",
        description=(
            "Inspect the exposed physical SQLite schema before writing structured SQL. "
            "It returns canonical tables, public columns, and relationships; it does not return rows."
        ),
        bounded=True,
        input_fields=(),
    )

    def __init__(self, repository: StructuredSQLRepository) -> None:
        self.repository = repository

    def execute(self, request: GetSchemaInput, scope: ExecutionScope) -> SchemaResult:
        if not isinstance(request, GetSchemaInput):
            raise CapabilityContractError("get_schema received an invalid request type")
        if not isinstance(scope, ExecutionScope):
            raise CapabilityContractError("get_schema requires ExecutionScope")
        return self.repository.read_schema()
