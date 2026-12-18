"""Offline check of the retired inbox function without app startup or network."""

import ast
from pathlib import Path
import unittest


class RetiredInboxTest(unittest.TestCase):
    def test_response_is_cache_disabled_and_identical_for_all_addresses(self):
        source = (Path(__file__).resolve().parents[1] / "duck_webui.py").read_text()
        tree = ast.parse(source)
        route = next(node for node in tree.body
                     if isinstance(node, ast.FunctionDef) and node.name == "api_inbox")
        route.decorator_list = []
        # The only dependency supplied is the response constructor. DB or
        # provider access would fail the test instead of contacting a service.
        scope = {"JSONResponse": lambda **kwargs: kwargs}
        exec(compile(ast.Module(body=[route], type_ignores=[]), "<retired-inbox>", "exec"), scope)

        observed = scope["api_inbox"]("known-looking@example.test")
        self.assertEqual(observed, scope["api_inbox"]("missing-looking@example.test"))
        self.assertEqual(observed["status_code"], 410)
        self.assertEqual(observed["headers"]["Cache-Control"], "no-store")
        self.assertEqual(set(observed["content"]), {"ok", "error_code", "detail"})
        self.assertFalse(observed["content"]["ok"])
        self.assertEqual(observed["content"]["error_code"], "inbox_disabled")


if __name__ == "__main__":
    unittest.main()
