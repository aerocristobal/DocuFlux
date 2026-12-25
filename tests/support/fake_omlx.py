"""An in-memory oMLX server for the native engine tests."""
import json
import urllib.error
from unittest.mock import MagicMock


class FakeOmlx:
    """Stands in for urlopen; records requests and answers like oMLX."""

    def __init__(self, loaded=False, text="Le café de Zürich", models=("m",), fail=None):
        self.loaded, self.text, self.models, self.fail = loaded, text, models, fail or {}
        self.calls = []

    def __call__(self, req, timeout=None):
        path = req.full_url.split("8000", 1)[1]
        self.calls.append((req.get_method(), path))
        assert req.get_header("Authorization") == "Bearer k"
        for part, code in self.fail.items():
            if part in path:
                if isinstance(code, Exception):
                    raise code
                raise urllib.error.HTTPError(req.full_url, code, "x", {}, None)
        body = {}
        if path.endswith("/status"):
            body = {"models": [{"id": m, "loaded": self.loaded} for m in self.models]}
        elif path.endswith("/load"):
            self.loaded = True
        elif path.endswith("/unload"):
            self.loaded = False
        elif path.endswith("/completions"):
            body = {"choices": [{"message": {"content": self.text}}]} if self.text is not None else {}
        return io_response(body)


def io_response(body):
    resp = MagicMock()
    resp.status = 200
    resp.read.return_value = json.dumps(body).encode()
    resp.__enter__.return_value = resp
    return resp
