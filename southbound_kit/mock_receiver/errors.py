"""The frozen v1 HTTP error envelope."""


def error(code, message, field_path="$", *, retryable=False, details=None):
    return {"error": {"code": code, "message": message, "field_path": field_path,
                      "retryable": retryable, "details": details or {}}}
