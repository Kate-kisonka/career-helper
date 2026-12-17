import unittest
from types import SimpleNamespace
from unittest.mock import patch
import requests
from sources import rss_jobs, trud_jobs, run_sources


class SourcesTest(unittest.TestCase):
    def test_rss(self):
        xml = "<rss><channel><item><title>Junior DevOps</title><link>https://career.habr.com/vacancies/123</link><description>Москва, Linux</description></item></channel></rss>"
        j = list(rss_jobs(xml, "https://career.habr.com/vacancies/rss"))[0]
        self.assertEqual(j["id"], "habr:123")

    def test_html_rejected(self):
        with self.assertRaises(ValueError):
            list(rss_jobs("<html/>", "https://career.habr.com"))

    def test_trud(self):
        v = {
            "id": "x",
            "vac_url": "https://trudvsem.ru/vacancy/card/x",
            "job-name": "Системный администратор",
            "company": {"name": "Test"},
            "region": {"name": "Москва"},
            "salary_max": 90000,
        }
        self.assertEqual(
            list(trud_jobs({"results": {"vacancies": [{"vacancy": v}]}}))[0]["salary"][
                "to"
            ],
            90000,
        )

    def test_failover(self):
        a = SimpleNamespace(sources="hh,habr", days=7, pages=1)

        def broken(*args):
            raise requests.ConnectTimeout("test")

        with patch("sources.habr", return_value=1) as other:
            self.assertTrue(run_sources(None, a, broken))
            other.assert_called_once()

    def test_all_fail(self):
        a = SimpleNamespace(sources="hh", days=7, pages=1)

        def broken(*args):
            raise requests.ConnectTimeout("test")

        self.assertFalse(run_sources(None, a, broken))


class HabrCampaign(unittest.TestCase):
    def setUp(self):
        import engine
        import tempfile
        from pathlib import Path

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = patch.object(engine.j, "ROOT", Path(tmp.name))
        root.start()
        self.addCleanup(root.stop)
        self.e = engine
        self.assertTrue(engine.init())
        self.c = engine.db()
        self.addCleanup(self.c.close)

    def test_upgrade_once(self):
        import json

        c = self.c
        cfg = self.e.config(c)
        cfg.update(sources=["hh", "mail"], active=False, auto=True, resume="saved")
        c.execute("delete from migrations")
        c.execute("update settings set config=?", (json.dumps(cfg),))
        c.commit()
        self.assertTrue(self.e.init())
        self.assertEqual(
            self.e.config(c),
            cfg | {"sources": ["hh", "mail", "habr", "geek", "yj", "gm"]},
        )
        c.execute("update settings set config=?", (json.dumps(cfg),))
        c.commit()
        self.assertFalse(self.e.init())
        self.assertEqual(self.e.config(c), cfg)

    def test_habr_search(self):
        cfg = self.e.config(self.c) | dict(
            words="Linux", exclude="ACME", minimum=100000
        )

        def item(
            i, title="Инженер технической поддержки", city="Москва", company="Test"
        ):
            return f"<item><title>Требуется «{title}» ({city})</title><link>https://career.habr.com/vacancies/{i}</link><author>{company}</author><description>Linux</description></item>"

        entries = [
            item(1),
            item(2, city="Омск", company="B"),
            item(3, company="Acme"),
            item(4, city="Москва, до 75 000 ₽", company="C"),
            item(5, title="Редактор поддержки"),
            item(6, title="Junior DevOps", city="Можно удалённо"),
        ]
        xml = "<rss><channel>" + "".join(entries) + "</channel></rss>"
        with (
            patch(
                "sources.fetch", return_value=SimpleNamespace(content=xml.encode())
            ) as fetch,
            patch("sources.time.sleep"),
        ):
            self.assertIn("после фильтров — 2", self.e.scan("habr", cfg))
            self.assertIn("Linux", [x.kwargs.get("q") for x in fetch.call_args_list])
            self.assertIn("после фильтров — 0", self.e.scan("habr", cfg))
        self.assertEqual(
            [
                tuple(r)
                for r in self.c.execute("select id,status from jobs order by id")
            ],
            [("habr:1", "review"), ("habr:6", "review")],
        )
        self.assertFalse(self.e.ready("habr"))

    def test_habr_rate_limit(self):
        err = requests.HTTPError(response=SimpleNamespace(status_code=429))
        with patch("sources.fetch", side_effect=err) as fetch:
            self.assertIn(
                "Ошибок загрузки — 1", self.e.scan("habr", self.e.config(self.c))
            )
            fetch.assert_called_once()

    def test_geek_listing(self):
        import it_boards as it
        from datetime import datetime

        d = datetime.fromisoformat(self.e.now())
        month = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()[
            d.month - 1
        ]
        doc = f"""<li class="collection-item avatar "><div class="info"><a href="/vacancy/{"a" * 24}">Москва, Россия</a></div>
        <p class="vacancy-name"><a href="/vacancy/{"a" * 24}" class="title">IT Support</a></p>
        <p class="company-name"><a>Acme</a></p><time><a>{d.day} {month}</a></time></li>"""
        (item,) = it.geek_jobs(doc)
        self.assertEqual(item["company"], "Acme")
        self.assertEqual(item["title"], "IT Support")
        self.assertFalse(list(it.geek_jobs(doc.replace("Москва", "Самара"))))
