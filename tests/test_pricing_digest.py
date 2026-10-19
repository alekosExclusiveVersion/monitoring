#!/usr/bin/env python3
"""tests/test_pricing_digest.py — сводка 3×/сутки и --collect-only.

Запуск: .venv\\Scripts\\python.exe -m unittest discover -s tests -v
"""

import json
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pricing_alert as pa
import pricing_digest as pd


def make_error(errors=770, total=1000):
    return {"e": errors, "n": total}


def make_runtime(avg, total=1000):
    return {"avg_r": avg, "p95": avg * 2.0, "n": total}


def make_window(*, runtime=None, errors=None):
    return {
        "runtime": dict(runtime or {}),
        "errors": dict(errors or {}),
        "volume": {"n": 1000, "slow": 0, "avg_t": 1.0, "p99": 5.0},
    }


def full_config(**overrides):
    cfg = pa._load_config()
    cfg.update(overrides)
    return cfg


def write_events(path: Path, records: list[dict]) -> None:
    with path.open("w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def event(ts: str, decision: str, **kw) -> dict:
    rec = {"ts": ts, "window": "w", "t_from": 1, "t_to": 2,
           "eligible": {"runtime": 10, "errors": 10},
           "thresholds": {}, "signals": {"runtime": [], "errors": [],
                                         "volume": {"fired": False}},
           "suppressed": {}, "fired": [], "decision": decision}
    rec.update(kw)
    return rec


class CollectOnlyTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="digest-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.sent = []
        self._st = pa.STATE
        self._ev = pa.EVENTS_LOG
        pa.STATE = self.tmp / "pricing_alert_state.json"
        pa.EVENTS_LOG = self.tmp / "pricing_alert_events.jsonl"
        self.addCleanup(setattr, pa, "STATE", self._st)
        self.addCleanup(setattr, pa, "EVENTS_LOG", self._ev)
        n = mock.patch.object(
            pa, "_notify",
            side_effect=lambda text, title: self.sent.append((title, text)))
        n.start()
        self.addCleanup(n.stop)
        p2 = mock.patch.object(pa, "_runs_phase2", return_value=([], 0.0))
        p2.start()
        self.addCleanup(p2.stop)
        at = mock.patch.object(pa, "_attach_trends", return_value=None)
        at.start()
        self.addCleanup(at.stop)

    def run_main(self, cur, base, cfg, argv):
        with (
            mock.patch.object(pa, "_window_cur", return_value=cur),
            mock.patch.object(pa, "_base_for", return_value=base),
            mock.patch.object(pa, "_watchdog_counts",
                              return_value={"n": 1000, "avg_t": 1.0}),
            mock.patch.object(pa, "_refresh_registry_if_due",
                              side_effect=lambda reg, cfg, now_s: reg),
            mock.patch.object(pa, "_load_config", return_value=cfg),
        ):
            try:
                st = json.loads(pa.STATE.read_text(encoding="utf-8"))
                st["last_full_hour"] = ""
                pa.STATE.write_text(json.dumps(st), encoding="utf-8")
            except (OSError, json.JSONDecodeError):
                pass
            return pa.main(argv)

    def test_collect_only_suppresses_single_but_logs(self):
        cfg = full_config()
        cur = make_window(errors={"akparts": make_error(770)})
        base = make_window(errors={"akparts": make_error(244)})
        self.assertEqual(self.run_main(cur, base, cfg, ["--collect-only"]), 0)
        self.assertEqual(self.sent, [])
        decisions = [json.loads(line)["decision"] for line in
                     pa.EVENTS_LOG.read_text(encoding="utf-8").splitlines()]
        self.assertIn("single_provider", decisions)

    def test_collect_only_keeps_global_incident_immediate(self):
        cfg = full_config()
        cur = make_window(errors={n: make_error(500) for n in ("a", "b", "c")})
        base = make_window(errors={n: make_error(20) for n in ("a", "b", "c")})
        self.assertEqual(self.run_main(cur, base, cfg, ["--collect-only"]), 0)
        self.assertEqual(len(self.sent), 1)

    def test_collect_only_suppresses_escalation_and_recovery(self):
        cfg = full_config()
        cur = make_window(errors={n: make_error(500) for n in ("a", "b", "c")})
        base = make_window(errors={n: make_error(20) for n in ("a", "b", "c")})
        # старт инцидента (шлётся даже в collect-only)
        self.assertEqual(self.run_main(cur, base, cfg, ["--collect-only"]), 0)
        self.assertEqual(len(self.sent), 1)
        # второй разбор при active → escalation, в collect-only тихо
        import time as _time
        now_s = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        now_i = int(_time.time())
        state = json.loads(pa.STATE.read_text(encoding="utf-8"))
        with mock.patch.object(pa, "_window_cur",
                               return_value=make_window(
                                   errors={n: make_error(500)
                                           for n in ("a", "b", "c")})), \
             mock.patch.object(pa, "_base_for",
                               return_value=make_window(
                                   errors={n: make_error(20)
                                           for n in ("a", "b", "c")})):
            pa._analyze(now_i - 3600, now_i, cfg, state, now_s,
                        {"providers": {}}, None, None, quiet=True)
        self.assertEqual(len(self.sent), 1)
        # восстановление при active → тихо: нормальное окно при active
        state = json.loads(pa.STATE.read_text(encoding="utf-8"))
        state["active"] = True
        state["active_since"] = now_s
        state["last_notify"] = now_s
        with mock.patch.object(pa, "_window_cur",
                               return_value=make_window()), \
             mock.patch.object(pa, "_base_for",
                               return_value=make_window()):
            pa._analyze(now_i - 3600, now_i, cfg, state, now_s,
                        {"providers": {}}, None, None, quiet=True)
        self.assertEqual(len(self.sent), 1)
        decisions = [json.loads(line)["decision"] for line in
                     pa.EVENTS_LOG.read_text(encoding="utf-8").splitlines()]
        self.assertIn("recovery", decisions[-1])

    def test_normal_mode_still_sends_single(self):
        cfg = full_config()
        cur = make_window(errors={"akparts": make_error(770)})
        base = make_window(errors={"akparts": make_error(244)})
        with mock.patch.object(pa, "_ch_provider_sites", return_value=[]):
            self.assertEqual(self.run_main(cur, base, cfg, []), 0)
        self.assertEqual(len(self.sent), 1)


class DigestAggregateTestCase(unittest.TestCase):
    def test_quiet_period_message(self):
        now = datetime.now()
        start = now - timedelta(hours=6)
        agg = pd._aggregate(
            [event((now - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S"),
                   "normal"),
             event((now - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S"),
                   "watchdog_ok")], start)
        text = pd.build_digest(agg, start, now)
        self.assertIn("тихо", text.lower())
        self.assertIn("viewPanel=25", text)

    def test_incident_and_single_counted(self):
        now = datetime.now()
        start = now - timedelta(hours=6)
        recs = [
            event((now - timedelta(hours=5)).strftime("%Y-%m-%d %H:%M:%S"),
                  "incident",
                  signals={"runtime": [{"provider": "p1", "ratio": 4.0}],
                           "errors": [], "volume": {"fired": False}}),
            event((now - timedelta(hours=4)).strftime("%Y-%m-%d %H:%M:%S"),
                  "single_provider",
                  suppressed={"errors": {"entries": [
                      {"provider": "akparts", "pct": 77.0}]}}),
            event((now - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S"),
                  "single_provider_recovery"),
        ]
        agg = pd._aggregate(recs, start)
        self.assertEqual(agg["incidents"], 1)
        self.assertEqual(agg["single_events"], 1)
        self.assertEqual(agg["single_recoveries"], 1)
        self.assertIn("akparts", agg["single_providers"])
        text = pd.build_digest(agg, start, now)
        self.assertIn("сводка", text.lower())
        self.assertIn("akparts", text)
        self.assertIn("p1", text)

    def test_watchdog_error_shown_without_counts(self):
        now = datetime.now()
        start = now - timedelta(hours=8)
        agg = pd._aggregate(
            [event((now - timedelta(hours=5)).strftime("%Y-%m-%d %H:%M:%S"),
                   "watchdog_ok"),
             event((now - timedelta(hours=1, minutes=14)).strftime(
                 "%Y-%m-%d %H:%M:%S"), "watchdog_error")], start)
        self.assertEqual(agg["watchdog_errors"], 1)
        text = pd.build_digest(agg, start, now)
        self.assertIn("тихо", text.lower())
        self.assertIn("Пропущенных замеров: 1", text)
        self.assertNotIn("разборов журнала", text)
        self.assertNotIn("тихих разборов", text)

    def test_old_events_outside_window_ignored(self):
        now = datetime.now()
        start = now - timedelta(hours=2)
        agg = pd._aggregate(
            [event((now - timedelta(hours=10)).strftime("%Y-%m-%d %H:%M:%S"),
                   "incident")], start)
        self.assertEqual(agg["incidents"], 0)
        self.assertIn("тихо", pd.build_digest(agg, start, now).lower())

    def test_detail_lines_in_tech_language(self):
        now = datetime.now()
        start = now - timedelta(hours=6)
        recs = [
            event((now - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S"),
                  "single_provider",
                  window="w1",
                  suppressed={
                      "runtime": {"entries": [
                          {"provider": "nikei_ru", "cur": 25.6, "base": 0.6,
                           "p95": 50.0, "ratio": 46.2, "n": 174}]},
                      "errors": {"entries": [
                          {"provider": "akparts", "pct": 47.0,
                           "base_pct": 13.4, "n": 581}]}}),
        ]
        agg = pd._aggregate(recs, start)
        text = pd.build_digest(agg, start, now)
        self.assertIn("25.6 с", text)
        self.assertIn("норма 0.6 с", text)
        self.assertIn("p95 50 с", text)
        self.assertIn("**47%**", text)
        self.assertIn("норма 13.4%", text)
        self.assertIn("замеров 581", text)
        self.assertIn("1 эпизод", text)
        self.assertIn("**Хроника**", text)
        self.assertIn("одиночный сбой", text)

    def test_incident_entries_aggregated(self):
        now = datetime.now()
        start = now - timedelta(hours=6)
        recs = [
            event((now - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S"),
                  "incident",
                  signals={"runtime": {
                      "n": 1, "providers": ["p1"],
                      "entries": [{"provider": "p1", "cur": 40.0,
                                   "base": 1.0, "p95": 45.0,
                                   "ratio": 40.0, "n": 100}]},
                      "errors": {"n": 0, "providers": []},
                      "volume": {"fired": False}}),
        ]
        agg = pd._aggregate(recs, start)
        self.assertEqual(agg["incident_providers"].get("p1"), 1)
        text = pd.build_digest(agg, start, now)
        self.assertIn("40 с", text)
        self.assertIn("×40", text)

    def test_volume_drop_detailed(self):
        now = datetime.now()
        start = now - timedelta(hours=6)
        recs = [
            event((now - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S"),
                  "incident",
                  signals={"runtime": [], "errors": [],
                           "volume": {"fired": True, "ratio": 0.5,
                                      "cur": 500, "base": 1000}}),
        ]
        agg = pd._aggregate(recs, start)
        self.assertEqual(agg["volume_drops"], 1)
        self.assertEqual(len(agg["volume_events"]), 1)
        text = pd.build_digest(agg, start, now)
        self.assertIn("Объём запросов", text)
        self.assertIn("×0.5", text)

    def test_split_chunks_short_text_single(self):
        self.assertEqual(pd._split_chunks("abc"), ["abc"])

    def test_summary_keeps_silent_and_recovery_counts(self):
        now = datetime.now()
        start = now - timedelta(hours=12)
        recs = []
        for hours, decision in ((10, "single_provider"),
                                (9, "single_provider_silent"),
                                (8, "single_provider_recovery"),
                                (7, "single_provider")):
            recs.append(event(
                (now - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S"),
                decision,
                suppressed={"errors": {"entries": [
                    {"provider": "pwrs_ru", "pct": 30.0}]}}))
        agg = pd._aggregate(recs, start)
        text = pd.build_digest(agg, start, now, verbose=False)

        self.assertIn("одиночных сбоев **2**", text)
        self.assertIn("тихих 1", text)
        self.assertIn("восстановлений 1", text)
        self.assertIn("поставщиков 1", text)

    def test_summary_counts_are_bold(self):
        now = datetime.now()
        start = now - timedelta(hours=6)
        recs = [event((now - timedelta(hours=2)).strftime(
            "%Y-%m-%d %H:%M:%S"), "incident", recoveries=0,
            signals={"runtime": [], "errors": [],
                     "volume": {"fired": True, "ratio": 0.5,
                                "cur": 500, "base": 1000}})]
        agg = pd._aggregate(recs, start)
        text = pd.build_digest(agg, start, now, verbose=False)

        self.assertIn("инцидентов **1**", text)
        self.assertIn("обвалов объёма **1**", text)

    def test_split_chunks_keep_bold_pairs_balanced(self):
        line = "• **p1** — 25.6 с, норма 0.6 с, p95 50 с, **×40**, 581 замер\n"
        text = line * 200
        chunks = pd._split_chunks(text, limit=1000)
        self.assertGreater(len(chunks), 1)
        for ch in chunks:
            self.assertEqual(ch.count("**") % 2, 0, ch[-80:])
        self.assertEqual("".join(chunks), text)

    def test_digest_has_no_markup_left_after_plain_render(self):
        now = datetime.now()
        start = now - timedelta(hours=6)
        recs = [
            event((now - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S"),
                  "single_provider",
                  suppressed={"errors": {"entries": [
                      {"provider": "akparts", "pct": 47.0,
                       "base_pct": 13.4, "n": 581}]}}),
        ]
        agg = pd._aggregate(recs, start)
        prod = pd.build_digest(agg, start, now, verbose=False)
        plain = pa.render_plain(prod)
        self.assertNotIn("**", plain)
        self.assertNotIn("[[", plain)
        self.assertIn("akparts", plain)

    def test_split_chunks_long_text_split_by_lines(self):
        text = "x" * 3000 + "\n" + "y" * 2000 + "\n"
        chunks = pd._split_chunks(text, limit=3500)
        self.assertEqual(len(chunks), 2)
        self.assertTrue(all(len(c) <= 3500 for c in chunks))
        self.assertEqual("".join(chunks), text)

    def test_digest_dry_run_does_not_send_or_save(self):
        with mock.patch.object(pd, "_load_events", return_value=[]), \
             mock.patch.object(pd, "send_b24") as sb, \
             mock.patch.object(pd, "send_telegram") as st:
            rc = pd.main(["--hours", "6", "--dry-run"])
            self.assertEqual(rc, 0)
            sb.assert_not_called()
            st.assert_not_called()

    def test_prod_variant_hides_diagnostics(self):
        now = datetime.now()
        start = now - timedelta(hours=8)
        agg = pd._aggregate(
            [event((now - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S"),
                   "watchdog_error")], start)
        full = pd.build_digest(agg, start, now, verbose=True)
        prod = pd.build_digest(agg, start, now, verbose=False)
        self.assertIn("Пропущенных замеров", full)
        self.assertNotIn("Пропущенных замеров", prod)
        self.assertIn("тихо", prod.lower())

    def test_prod_variant_keeps_incidents(self):
        now = datetime.now()
        start = now - timedelta(hours=6)
        recs = [event((now - timedelta(hours=2)).strftime(
            "%Y-%m-%d %H:%M:%S"), "incident",
            signals={"runtime": [{"provider": "p1", "ratio": 4.0}],
                     "errors": [], "volume": {"fired": False}})]
        agg = pd._aggregate(recs, start)
        prod = pd.build_digest(agg, start, now, verbose=False)
        self.assertIn("p1", prod)
        self.assertNotIn("пропущенных замеров", prod)

    def test_prod_variant_hides_eligibility_line(self):
        now = datetime.now()
        start = now - timedelta(hours=6)
        recs = [event((now - timedelta(hours=2)).strftime(
            "%Y-%m-%d %H:%M:%S"), "incident",
            eligible={"runtime": 246, "errors": 242},
            signals={"runtime": [{"provider": "p1", "ratio": 4.0}],
                     "errors": [], "volume": {"fired": False}})]
        agg = pd._aggregate(recs, start)
        full = pd.build_digest(agg, start, now, verbose=True)
        prod = pd.build_digest(agg, start, now, verbose=False)
        self.assertIn("Под наблюдением", full)
        self.assertNotIn("Под наблюдением", prod)

    def test_prod_timeline_is_shorter(self):
        now = datetime.now()
        start = now - timedelta(hours=12)
        recs = [event((now - timedelta(hours=h)).strftime("%Y-%m-%d %H:%M:%S"),
                      "single_provider",
                      suppressed={"errors": {"entries": [
                          {"provider": f"p{h}", "pct": 30.0}]}})
                for h in range(10, 0, -1)]
        agg = pd._aggregate(recs, start)
        full = pd.build_digest(agg, start, now, verbose=True)
        prod = pd.build_digest(agg, start, now, verbose=False)
        self.assertIn(f"последние {pd.MAX_TIMELINE} из", full)
        self.assertIn(f"последние {pd.MAX_TIMELINE_PROD} из", prod)
        self.assertLess(prod.count("\n• "), full.count("\n• "))

    def test_digest_bold_markup_present(self):
        now = datetime.now()
        start = now - timedelta(hours=6)
        recs = [event((now - timedelta(hours=2)).strftime(
            "%Y-%m-%d %H:%M:%S"), "incident",
            signals={"runtime": {"n": 1, "providers": ["p1"],
                                 "entries": [{"provider": "p1", "cur": 40.0,
                                              "base": 1.0, "p95": 45.0,
                                              "ratio": 40.0, "n": 100}]},
                     "errors": {"n": 0, "providers": []},
                     "volume": {"fired": False}})]
        agg = pd._aggregate(recs, start)
        text = pd.build_digest(agg, start, now, verbose=False)
        self.assertIn("**Проценка · сводка**", text)
        self.assertIn("**Итог:**", text)
        self.assertIn("**Замедления**", text)
        self.assertIn("• **p1**", text)
        self.assertIn("**×40**", text)
        self.assertEqual(text.count("**") % 2, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
