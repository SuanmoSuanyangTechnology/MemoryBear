"""API-compatible scene summary configuration errors (module paths are service-local)."""

from __future__ import annotations

from typing import Any
from uuid import UUID


class ConfigurationError(Exception):
    """Base exception for configuration-related errors.

    This exception includes context information to help with debugging
    and provides detailed error messages for different failure scenarios.
    """

    def __init__(
        self,
        message: str,
        config_id: UUID | None = None,
        workspace_id: UUID | None = None,
        context: dict[str, Any] | None = None,
    ):
        """Initialize configuration error with context.

        Args:
            message: Error message describing the failure
            config_id: Optional configuration ID for context
            workspace_id: Optional workspace ID for context
            context: Optional additional context information
        """
        self.config_id = config_id
        self.workspace_id = workspace_id
        self.context = context or {}
        self.err_message = message

        # Build detailed error message with context
        detailed_message = message
        if config_id is not None:
            detailed_message = f"Configuration {config_id}: {message}"
        if workspace_id is not None:
            detailed_message = f"{detailed_message} (workspace: {workspace_id})"

        # Add context information if available
        if self.context:
            context_str = ", ".join(f"{k}={v}" for k, v in self.context.items())
            detailed_message = f"{detailed_message} [Context: {context_str}]"

        super().__init__(detailed_message)


class ModelNotFoundError(ConfigurationError):
    """Raised when a required model does not exist."""

    def __init__(
        self,
        model_id: str | UUID,
        model_type: str,
        config_id: UUID | None = None,
        workspace_id: UUID | None = None,
        message: str | None = None,
    ):
        if message is None:
            message = f"{model_type.title()} model {model_id} not found in database"

        context = {
            "model_id": str(model_id),
            "model_type": model_type,
            "failure_type": "not_found",
        }
        super().__init__(message, config_id=config_id, workspace_id=workspace_id, context=context)


class ModelInactiveError(ConfigurationError):
    """Raised when a required model exists but is inactive."""

    def __init__(
        self,
        model_id: str | UUID,
        model_name: str,
        model_type: str,
        config_id: UUID | None = None,
        workspace_id: UUID | None = None,
        message: str | None = None,
    ):
        if message is None:
            message = f"{model_type.title()} model {model_id} ({model_name}) is inactive"

        context = {
            "model_id": str(model_id),
            "model_name": model_name,
            "model_type": model_type,
            "failure_type": "inactive",
        }
        super().__init__(message, config_id=config_id, workspace_id=workspace_id, context=context)


class InvalidConfigError(ConfigurationError):
    """Raised when configuration validation fails."""

    def __init__(
        self,
        message: str,
        field_name: str | None = None,
        invalid_value: Any | None = None,
        config_id: UUID | None = None,
        workspace_id: UUID | None = None,
    ):
        context = {}
        if field_name is not None:
            context["field_name"] = field_name
        if invalid_value is not None:
            context["invalid_value"] = str(invalid_value)
            context["invalid_value_type"] = type(invalid_value).__name__

        super().__init__(message, config_id=config_id, workspace_id=workspace_id, context=context)
