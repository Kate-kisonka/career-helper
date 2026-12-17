from pathlib import Path
import unittest, json, tempfile, requests
from unittest.mock import Mock, patch
import engine as e
from inbox import links


class Campaign(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = patch.object(e.j, "ROOT", Path(tmp.name))
        root.start()
        self.addCleanup(root.stop)
        e.init()
        self.c = c = e.db()
        self.addCleanup(c.close)
        self.cfg = e.defaults | dict(
            active=True,
            auto=True,
            limit=1,
            letter="{title} / {skills}",
            skills="Windows, Linux",
        )
        c.execute("update settings set config=?", (json.dumps(self.cfg),))
        self.v = dict(
            id="1",
            area={"id": "1"},
            employer={"name": "Acme"},
            name="IT Support",
            relations=[],
            description="Windows " + ("helpdesk " * 10),
        )
        for src in ["hh", "sj"]:
            c.execute(
                "insert into jobs values(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    src + ":1",
                    "Acme",
                    "IT Support",
                    "",
                    "",
                    0,
                    "",
                    "queued",
                    "",
                    "",
                    "",
                    "",
                    src,
                ),
            )
        c.commit()
        self.a = Mock()
        self.a.get.return_value.status_code = 200
        self.a.get.return_value.json.return_value = self.v
        self.v.update(
            town={"title": "Москва"},
            profession="IT Support",
            firm_name="Acme",
            already_sent_on_vacancy=False,
            candidat=self.v["description"],
        )
        self.a.post.return_value.status_code = 200
        self.a.post.return_value.json.return_value = {"result": True}

    def go(self, src="sj"):
        r = self.c.execute("select * from jobs where id=?", (src + ":1",)).fetchone()
        e.deliver(self.c, self.a, r, self.cfg)
        return self.c.execute(
            "select status from jobs where id=?", (src + ":1",)
        ).fetchone()[0]

    def test_sent_once(self):
        self.assertEqual(self.go(), "sent")
        self.go()
        self.a.post.assert_called_once()
        self.assertEqual(
            self.c.execute("select message from attempts").fetchone()[0],
            "IT Support / Windows",
        )

    def test_timeout(self):
        self.a.post.side_effect = requests.Timeout()
        with self.assertRaises(requests.Timeout):
            self.go()
        self.assertEqual(self.go(), "uncertain")
        self.a.post.assert_called_once()

    def test_history(self):
        self.v["already_sent_on_vacancy"] = True
        self.assertEqual(self.go(), "existing")
        self.a.post.assert_not_called()

    def test_quota(self):
        self.c.execute("insert into attempts values(?,?,?)", ("test", e.now(), ""))
        self.c.commit()
        self.assertEqual(self.go(), "queued")
        self.a.post.assert_not_called()

    def test_429(self):
        self.a.post.return_value.status_code = 429
        with self.assertRaises(RuntimeError):
            self.go()
        self.assertEqual(self.go(), "blocked")

    def test_form(self):
        self.v["candidat"] += " заполните анкету"
        self.assertEqual(self.go(), "review")
        self.a.post.assert_not_called()

    def test_sj(self):
        self.v.update(
            town={"title": "Москва"},
            profession="IT Support",
            firm_name="Acme",
            already_sent_on_vacancy=False,
            candidat=self.v["description"],
        )
        self.a.post.return_value.status_code = 200
        self.a.post.return_value.json.return_value = {"result": True}
        self.assertEqual(self.go("sj"), "sent")

    def test_links(self):
        self.assertEqual(
            len(
                list(
                    links(
                        "https://linkedin.com/jobs/view/12?x=1 https://fakelinkedin.com/jobs/view/13"
                    )
                )
            ),
            1,
        )
