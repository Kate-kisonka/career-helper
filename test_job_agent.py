from unittest.mock import patch
import unittest
from job_agent import evaluate


class TestFilter(unittest.TestCase):
    def base(self):
        return {
            "name": "Младший системный администратор",
            "area": {"id": "1"},
            "description": "Windows Active Directory Zabbix",
            "salary": {"from": 100000, "gross": False, "currency": "RUR"},
        }

    def test_good(self):
        self.assertEqual(evaluate(self.base())[0], "sysadmin")

    def test_night(self):
        self.assertIsNone(evaluate(self.base() | {"description": "Ночные смены"}))

    @patch("job_agent.MIN_NET", 90000)
    def test_low_salary(self):
        self.assertIsNone(
            evaluate(
                self.base()
                | {"salary": {"to": 70000, "gross": True, "currency": "RUR"}}
            )
        )

    def test_unknown_salary(self):
        self.assertIn("Уточнить зарплату", evaluate(self.base() | {"salary": None})[2])

    def test_location(self):
        self.assertIsNone(evaluate(self.base() | {"area": {"id": "2"}}))

    def test_remote(self):
        self.assertIsNotNone(
            evaluate(
                self.base() | {"area": {"id": "2"}, "work_format": [{"id": "REMOTE"}]}
            )
        )


if __name__ == "__main__":
    unittest.main()
