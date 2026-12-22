from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Optional


THEME_SETTINGS_FIELD_TYPES = {"string", "text", "boolean", "number", "color", "color_alpha", "select"}


@dataclass
class ThemeValidationIssue:
    code: str
    message: str
    hint: Optional[str] = None
    field: Optional[str] = None
    line: Optional[int] = None


def parse_theme_metadata(text: str) -> tuple[dict, list[ThemeValidationIssue]]:
    try:
        metadata = json.loads(text)
    except json.JSONDecodeError as exc:
        return {}, [
            ThemeValidationIssue(
                code="invalid_meta",
                field="theme.json",
                message="theme.json is not valid JSON.",
                hint=f"Ensure theme.json contains a valid JSON object. {exc}",
            )
        ]

    if not isinstance(metadata, dict):
        return {}, [
            ThemeValidationIssue(
                code="invalid_meta",
                field="theme.json",
                message="theme.json must contain a JSON object.",
            )
        ]

    if not metadata:
        return {}, [
            ThemeValidationIssue(
                code="empty_meta",
                field="theme.json",
                message="theme.json is empty.",
            )
        ]

    return metadata, []


def theme_metadata_issues(metadata: dict) -> list[ThemeValidationIssue]:
    """Check a parsed theme.json, apart from its slug."""
    errors: list[ThemeValidationIssue] = []
    label = (metadata.get("label") or metadata.get("name")) if metadata else None
    if metadata and not label:
        errors.append(
            ThemeValidationIssue(
                code="missing_label",
                field="label",
                message="theme.json must include a 'label' or 'name'.",
            )
        )

    version = metadata.get("version") if metadata else None
    if version is not None and not isinstance(version, str):
        errors.append(
            ThemeValidationIssue(
                code="invalid_version",
                field="version",
                message="theme.json version must be a string if provided.",
            )
        )

    settings = metadata.get("settings") if metadata else None
    if settings is not None and not isinstance(settings, dict):
        errors.append(
            ThemeValidationIssue(
                code="invalid_settings",
                field="settings",
                message="theme.json settings must be a JSON object if provided.",
            )
        )
    elif isinstance(settings, dict):
        fields = settings.get("fields")
        if fields is not None and not isinstance(fields, dict):
            errors.append(
                ThemeValidationIssue(
                    code="invalid_settings_fields",
                    field="settings.fields",
                    message="theme.json settings.fields must be a JSON object if provided.",
                )
            )
        elif isinstance(fields, dict):
            for field_name, field_def in fields.items():
                if not isinstance(field_def, dict):
                    errors.append(
                        ThemeValidationIssue(
                            code="invalid_settings_field",
                            field=f"settings.fields.{field_name}",
                            message="Theme setting definitions must be JSON objects.",
                        )
                    )
                    continue
                field_type = field_def.get("type", "string")
                if not isinstance(field_type, str) or field_type not in THEME_SETTINGS_FIELD_TYPES:
                    errors.append(
                        ThemeValidationIssue(
                            code="invalid_settings_field",
                            field=f"settings.fields.{field_name}.type",
                            message="Theme setting type is not supported.",
                        )
                    )
                if field_type == "select":
                    choices = field_def.get("choices")
                    if choices is not None and not isinstance(choices, list):
                        errors.append(
                            ThemeValidationIssue(
                                code="invalid_settings_field",
                                field=f"settings.fields.{field_name}.choices",
                                message="Theme setting choices must be a list when provided.",
                            )
                        )

    return errors


