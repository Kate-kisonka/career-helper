import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import engine as e
import youngjunior as y
import originals as o


class YoungJuniorTest(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        tmp = patch.object(e.j, "ROOT", Path(root.name))
        tmp.start()
        self.addCleanup(tmp.stop)
        e.init()
        self.db = e.db()
        self.addCleanup(self.db.close)
        self.cfg = e.config(self.db) | {"exclude": "Example", "minimum": 100000}
        self.path = "/devops/jobs/123"
        self.post = {
            "@type": "JobPosting",
            "title": "Junior DevOps",
            "identifier": {"value": "123"},
            "directApply": False,
            "datePosted": datetime.now(UTC).isoformat(),
            "hiringOrganization": {"name": "Test"},
            "description": "Linux, SQL",
            "jobLocationType": "TELECOMMUTE",
            "applicantLocationRequirements": {"name": "RU"},
        }

    def test_original_urls(self):
        for url in [
            "http://hh.ru/vacancy/12",
            "https://hh.ru.bad/vacancy/12",
            "https://user@hh.ru/vacancy/12",
            "https://evil.com/?url=https://hh.ru/vacancy/1",
            "https://hh.ru/applicant/vacancy_response",
            "https://career.habr.com/vacancies/1/edit",
        ]:
            self.assertIsNone(o.destination(url))
        self.assertEqual(
            o.destination("https://career.habr.com/vacancies/13?campaign=1")[0],
            "habr:13",
        )
        self.assertEqual(
            o.destination("https://geekjob.ru/vacancy/" + "b" * 24)[0],
            "geek:" + "b" * 24,
        )

    def test_filters(self):
        for override in [
            {"hiringOrganization": {"name": "Example LLC"}},
            {"datePosted": (datetime.now(UTC) - timedelta(days=9)).isoformat()},
            {
                "jobLocationType": "onsite",
                "jobLocation": {"address": {"addressLocality": "Тверь"}},
            },
            {"applicantLocationRequirements": {"name": "UK"}},
            {
                "baseSalary": {
                    "currency": "RUB",
                    "value": {"unitText": "MONTH", "maxValue": 20000},
                }
            },
            {"title": "Автоматизация маркетинга"},
        ]:
            self.assertIsNone(y.candidate(self.post | override, self.path, self.cfg))

    def test_search_dedup_and_pause(self):
        class Session:
            def get(inner, url, **kwargs):
                if url == y.BASE + self.path:
                    body = (
                        '<script type="application/ld+json">'
                        + json.dumps(self.post)
                        + "</script>"
                    )
                else:
                    self.assertIn(url, [y.BASE + path for path in y.FEEDS])
                    body = '<a href="/devops/jobs/123"><h3>Junior DevOps</h3></a><a href="https://evil.com/jobs/1">DevOps</a>'
                return SimpleNamespace(
                    status_code=200,
                    content=body.encode(),
                    raise_for_status=lambda: None,
                )

        with patch.object(e.stop, "wait", return_value=False):
            ids = {}
            self.assertIn(
                "после фильтров — 1",
                y.discover(self.db, Session(), self.cfg, e.stop, ids),
            )
            self.assertEqual(ids, {"yj:123": ""})
            self.assertIn(
                "после фильтров — 0",
                y.discover(self.db, Session(), self.cfg, e.stop, {}),
            )
            o.process(self.db, self.cfg, ids)
        self.assertEqual(e.count(self.db), 0)
        self.assertEqual(
            tuple(self.db.execute("select id,status from jobs").fetchone()),
            ("yj:123", "review"),
        )

    def test_skip_duplicate_target_even_when_title_changes(self):
        cfg = self.cfg | {"active": True, "auto": True, "limit": 5}
        self.db.execute("update settings set config=?", (json.dumps(cfg),))
        self.db.commit()
        e.s.store(self.db, y.candidate(self.post, self.path, cfg), 7)
        self.assertTrue(e.reserve(self.db, "yj:123", cfg, "test", "review", "hh:321"))
        self.db.execute(
            "insert into jobs(id,title,company,status,url) values('hh:321','Test','New name','queued','https://hh.ru/vacancy/321')"
        )
        self.db.commit()
        self.assertFalse(e.reserve(self.db, "hh:321", cfg, "test", "queued"))
        self.assertEqual(e.count(self.db), 1)

    def test_public_attribution_only(self):
        self.assertEqual(
            y.publisher("Эту вакансию мы нашли в<!-- --> <span>HH.ru</span>"), "hh"
        )
        self.assertEqual(
            y.publisher("<script>Эту вакансию мы нашли в HH.ru</script>"), ""
        )
        self.assertEqual(
            y.publisher("Эту вакансию мы нашли в <span>Habr Career</span>"), "habr"
        )

    def test_getmatch_search(self):
        import getmatch as gm

        post = self.post | {"title": "Junior DevOps"}
        html = (
            '<script type="application/ld+json">'
            + json.dumps(post)
            + '</script><h1>Junior DevOps</h1><div>Уровень</div><div>Junior</div><section class="b-vacancy-description markdown">Инфраструктура Linux</section>'
        )
        path = "/vacancies/42-junior-devops"
        self.assertEqual(gm.listing(html, path, "42", self.cfg)["id"], "gm:42")
        self.assertIsNone(
            gm.listing(html.replace(">Junior<", ">Senior<"), path, "42", self.cfg)
        )

    def test_source_priority_and_isolation(self):
        from concurrent.futures import Future

        cfg = self.cfg | dict(active=True, auto=False)
        self.db.execute("update settings set config=?", (json.dumps(cfg),))
        post = self.post | {
            "description": "Работа с Linux Windows и настройка групповых политик и сетевого оборудования офиса"
        }
        e.s.store(self.db, y.candidate(post, self.path, cfg), 7)
        calls = []

        def submit(site, fn, s, keys, cfg):
            calls.append(site)
            f = Future()
            f.set_result({k: "matched" for k in keys} if site == "hh" else {})
            return f

        with patch.object(o.h, "submit", side_effect=submit):
            o.process(self.db, cfg, {"yj:123": "habr"})
        self.assertEqual(calls, ["habr", "hh"])
        self.assertEqual(e.count(self.db), 0)
