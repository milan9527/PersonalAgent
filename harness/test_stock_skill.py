import builtins
import dis
import json
import subprocess
import sys
import types
import unittest

from harness import stock_skill


class StockInterfaces(unittest.TestCase):
    def test_every_advertised_function_has_its_helpers_and_no_examples_run(self):
        catalog, program, _ = stock_skill.packaged_interfaces()
        scope = {"__name__": "stock_test"}
        exec(program, scope)
        self.assertTrue({"sina_financial_report", "cninfo_announcements", "fund_flow_backup",
                         "board_fund_flow", "cls_telegraph", "etf_shares", "trading_calendar"} <= catalog.keys())
        self.assertFalse({"em_get", "download_pdf", "_load_northbound_history", "tdx_client"} & catalog.keys())
        self.assertFalse({"reports", "news", "near", "quotes"} & scope.keys())

        def globals_used(code):
            for instruction in dis.get_instructions(code):
                if instruction.opname == "LOAD_GLOBAL":
                    yield instruction.argval
            for constant in code.co_consts:
                if isinstance(constant, types.CodeType):
                    yield from globals_used(constant)
        for name, fn in scope.items():
            if isinstance(fn, types.FunctionType) and fn.__globals__ is scope:
                self.assertFalse(set(globals_used(fn.__code__)) - scope.keys() - vars(builtins).keys(), name)

    def test_worker_refuses_unknown_functions_and_urls(self):
        for args in ({"endpoint": "em_get", "params": {"url": "https://example.org"}},
                     {"endpoint": "sina_financial_report", "params": {"code": "https://example.org"}},
                     {"endpoint": "sina_financial_report", "params": {"date": "2026-06-30"}}):
            proc = subprocess.run([sys.executable, "-I", stock_skill.__file__, json.dumps(args)],
                                  check=True, capture_output=True)
            self.assertEqual(json.loads(proc.stdout)["status"], "error")

    def test_paging_preserves_row_columns_and_identifies_empty_sources(self):
        self.assertEqual(stock_skill.data_result([[1, 2], [3, 4]], 1, 1)["data"], [[3, 4]])
        self.assertEqual(stock_skill.data_result({"rows": [], "date": "2026-06-01"}, 0, 5)["status"], "no_results")
        result = stock_skill.data_result([{"date": n} for n in range(4)], 1, 2)
        self.assertEqual((result["next_offset"], result["total"]), (3, 4))
