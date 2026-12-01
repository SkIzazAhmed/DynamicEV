"""The shared result shape every tool and core call returns (Core PRD C10)."""


def ok(data, unknown=None):
    return {"ok": True, "data": data, "unknown": list(unknown or []), "error": None}


def fail(error, unknown=None, data=None):
    return {"ok": False, "data": data, "unknown": list(unknown or []), "error": str(error)}
