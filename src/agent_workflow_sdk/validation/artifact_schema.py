from __future__ import annotations

from agent_workflow_sdk.core.artifact_schemas import default_artifact_schemas
from agent_workflow_sdk.core.errors import ArtifactSchemaError as BaseArtifactSchemaError
from agent_workflow_sdk.core.models import Artifact, ArtifactSchema


class ArtifactSchemaError(BaseArtifactSchemaError, ValueError):
    pass


class ArtifactSchemaNotFound(ArtifactSchemaError):
    pass


class ArtifactSchemaValidationError(ArtifactSchemaError):
    pass


class ArtifactSchemaRegistry:
    def __init__(self) -> None:
        self._by_ref: dict[str, ArtifactSchema] = {}
        self._by_name: dict[str, ArtifactSchema] = {}

    def register(self, schema: ArtifactSchema) -> None:
        if not schema.schema_name:
            raise ArtifactSchemaError("schema_name is required")
        ref = self._ref(schema.schema_name, schema.version)
        self._by_ref[ref] = schema
        self._by_name[schema.schema_name] = schema

    def get(self, schema_ref: str) -> ArtifactSchema:
        if ":" in schema_ref:
            try:
                return self._by_ref[schema_ref]
            except KeyError as exc:
                raise ArtifactSchemaNotFound(
                    f"artifact schema {schema_ref!r} is not registered"
                ) from exc
        try:
            return self._by_name[schema_ref]
        except KeyError as exc:
            raise ArtifactSchemaNotFound(
                f"artifact schema {schema_ref!r} is not registered"
            ) from exc

    def validate_artifact(self, artifact: Artifact, strict: bool = True) -> Artifact:
        if not artifact.task_id:
            raise ArtifactSchemaValidationError("artifact task_id is required")
        if not artifact.schema:
            if strict:
                raise ArtifactSchemaValidationError("artifact schema is required")
            return artifact

        schema = self.get(artifact.schema)
        declared_schema = artifact.content.get("schema")
        if declared_schema is not None and declared_schema != artifact.schema:
            raise ArtifactSchemaValidationError(
                f"artifact {artifact.artifact_id!r} content schema "
                f"{declared_schema!r} does not match artifact schema "
                f"{artifact.schema!r}"
            )
        missing = [
            field
            for field in schema.required_content_fields
            if field not in artifact.content
        ]
        if missing:
            raise ArtifactSchemaValidationError(
                f"artifact {artifact.artifact_id!r} missing required content "
                f"fields for schema {artifact.schema!r}: {', '.join(missing)}"
            )
        return artifact

    @classmethod
    def with_defaults(cls) -> "ArtifactSchemaRegistry":
        registry = cls()
        for schema in default_artifact_schemas().values():
            registry.register(schema)
        return registry

    @staticmethod
    def _ref(schema_name: str, version: str) -> str:
        return f"{schema_name}:{version}"


def default_artifact_schema_registry() -> ArtifactSchemaRegistry:
    return ArtifactSchemaRegistry.with_defaults()
