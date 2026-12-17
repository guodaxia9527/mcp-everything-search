"""Local-only regression tests; no Everything process or index is required."""
import ctypes
import json
import logging
from pathlib import Path
import runpy
import sys
import unittest
from unittest.mock import Mock, patch


def load_server():
    # The production entry point configures Windows stdio and a disk log.
    # Tests avoid that setup, and never load or talk to the real SDK.
    with patch.object(sys, "platform", "test"), patch.object(logging, "basicConfig"), \
            patch.object(ctypes, "WinDLL", side_effect=OSError("Mocked SDK"), create=True), \
            patch.object(logging, "error"):
        return runpy.run_path(str(Path(__file__).with_name("server.py")))


server = load_server()


class FakeSdk:
    def __init__(self, rows=(), total=None, error=None):
        self.rows = rows
        self.total = len(rows) if total is None else total
        self.error = error
        self.calls = []
        self.lib = self

    def ensure_engine(self, paths):
        return True

    def get_version(self):
        return (1, 4)

    def query_raw(self, query, **kwargs):
        self.calls.append((query, kwargs))
        if self.error is not None:
            raise server["EverythingQueryError"](self.error)
        return min(len(self.rows), kwargs.get("max_results", len(self.rows))), self.total

    def Everything_GetResultFullPathNameW(self, index, buf, capacity):
        path = self.rows[index][0]
        buf.value = path
        return len(path)

    def Everything_GetResultSize(self, index, out):
        size = self.rows[index][1]
        if size is None:
            return False
        out._obj.value = size
        return True


class SearchStatsTests(unittest.TestCase):
    def with_sdk(self, function, sdk):
        return patch.dict(server[function].__globals__, {"sdk": sdk})

    def test_sdk_distinguishes_visible_total_and_protocol_failure(self):
        sdk = server["EverythingSDK"].__new__(server["EverythingSDK"])
        sdk.lib = Mock()
        sdk.lib.Everything_QueryW.return_value = True
        sdk.lib.Everything_GetNumResults.return_value = 2
        sdk.lib.Everything_GetTotResults.return_value = 25
        self.assertEqual(sdk.query_raw("ext:mp4", max_results=2), (2, 25))
        sdk.lib.Everything_SetMax.assert_called_once_with(2)
        sdk.lib.Everything_SetOffset.assert_called_once_with(0)
        sdk.lib.Everything_QueryW.return_value = False
        sdk.lib.Everything_GetLastError.return_value = 2
        with self.assertRaises(server["EverythingQueryError"]) as caught:
            sdk.query_raw("ext:mp4", max_results=2)
        self.assertEqual(caught.exception.sdk_error, 2)

    def test_search_caps_rows_but_reports_total(self):
        sdk = FakeSdk([(r"D:\one\a.mp4", 5), (r"D:\two\b.mp4", 10)], total=25)
        with self.with_sdk("search_everything", sdk):
            result = json.loads(server["search_everything"]({"filename": "mp4", "limit": 1}))
        self.assertEqual(result["total_files_found"], 25)
        self.assertEqual(result["results_returned"], 1)
        self.assertTrue(result["truncated"])

    def test_search_no_matches_not_error_and_does_not_broaden(self):
        sdk = FakeSdk()
        with self.with_sdk("search_everything", sdk), patch("os.path.exists", return_value=True):
            result = json.loads(server["search_everything"]({"filename": "a", "path": "D:/one"}))
        self.assertEqual((result["status"], result["total_files_found"]), ("ok", 0))
        self.assertEqual(len(sdk.calls), 1)
        self.assertIn('path:"D:', sdk.calls[0][0])

    def test_mcp_reports_query_failure_as_tool_error(self):
        sdk = FakeSdk(error=2)
        fn=server["handle_request"]
        send = Mock()
        with patch.dict(fn.__globals__, {"sdk": sdk, "send_json": send}):
            for name in ("everything_search", "everything_stats", "get_engine_status"):
                fn({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                    "params": {"name":name, "arguments":{"query": "ext:mp4"}}})
                result=send.call_args[0][0]["result"]
                data=json.loads(result["content"][0]["text"])
                self.assertTrue(result["isError"])
                self.assertEqual(data["code"], "everything_query_failed")
                self.assertEqual(data["sdk_error"], 2)

    def test_stats_caps_sdk_and_labels_partial_rank(self):
        sdk = FakeSdk([(r"D:\root\one\a.mp4", 7), (r"D:\root\two\b.mp4", 4)], total=800)
        fn=server["get_stats"]
        with patch.dict(fn.__globals__, {"sdk": sdk, "STATS_SCAN_LIMIT": 2}):
            result=json.loads(fn("ext:mp4|ext:png", limit=5))
        self.assertEqual(sdk.calls[0][0], "file: <ext:mp4|ext:png>")
        self.assertEqual(sdk.calls[0][1]["max_results"], 2)
        self.assertEqual((result["total_files_found"], result["scanned"]), (800, 2))
        self.assertTrue(result["truncated_scan"])
        self.assertFalse(result["ranking_complete"])
        self.assertFalse(result["results_truncated"])
        self.assertEqual(result["aggregation_scope"], "direct_parent")

    def test_stats_groups_direct_parent_case_insensitively(self):
        sdk=FakeSdk([(r"D:\One\a.mp4", 7), (r"d:\one\b.mp4", 4),
                     (r"D:\One\sub\c.mp4", 9), (r"D:\empty.mp4", None)])
        with self.with_sdk("get_stats", sdk):
            result=json.loads(server["get_stats"]("ext:mp4", sort_by="size"))
        self.assertEqual(len(result["results"]), 3)
        self.assertEqual(result["results"][0]["total_size_bytes"], 11)
        self.assertEqual(result["unknown_file_sizes"], 1)
        self.assertFalse(result["ranking_complete"])
        self.assertEqual(result["results"][-1]["label"], "D:\\")

    def test_stats_no_matches_has_consistent_schema(self):
        with self.with_sdk("get_stats", FakeSdk()):
            result=json.loads(server["get_stats"]("ext:unlikely", group_by="extension"))
        self.assertEqual((result["total_files_found"], result["scanned"], result["results"]), (0, 0, []))
        self.assertTrue(result["ranking_complete"])


if __name__ == "__main__":
    unittest.main()
