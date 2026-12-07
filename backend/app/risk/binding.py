"""Binding of a risk assessment to the exact input it was computed from (TASK-025D0, B-13)."""

import hashlib
import json

from app.risk.models import RiskAssessment, RiskAssessmentInput


def risk_binding_hash(data: RiskAssessmentInput, assessment: RiskAssessment) -> str:
    """SHA-256 over canonical JSON of the input and its assessment.

    Equal input and assessment always give the same digest; any change to either changes it.
    The digest records what was assessed. It is not an authorization.
    """
    document = {
        "input": data.model_dump(mode="json"),
        "assessment": assessment.model_dump(mode="json"),
    }
    canonical = json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()
