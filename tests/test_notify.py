import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import notify  # noqa: E402


class NotifyTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="mc-notify-")
        os.makedirs(os.path.join(self.dir, "data"))
        with open(os.path.join(self.dir, ".env"), "w") as f:
            f.write("ANTHROPIC_API_KEY=x\nTELNYX_API_KEY=KEYabc\n")
        with open(os.path.join(self.dir, "data", "telnyx.json"), "w") as f:
            json.dump({"phone_number": "+15870000000", "messaging_profile_id": "prof"}, f)
        con = sqlite3.connect(os.path.join(self.dir, "data", "assistant.db"))
        con.execute("CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT)")
        con.execute("INSERT INTO settings VALUES ('owner_phone', ?)", (json.dumps("+14030000000"),))
        con.commit()
        con.close()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_reads_assistant_config_and_decodes_json_phone(self):
        cfg = notify.load_config(self.dir)
        self.assertEqual(cfg, {"api_key": "KEYabc", "from": "+15870000000", "profile": "prof", "to": "+14030000000"})

    def test_send_posts_to_telnyx(self):
        seen = {}

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b'{"data": {"id": "msg1"}}'

        def opener(req, timeout):
            seen["body"] = json.loads(req.data)
            seen["auth"] = req.get_header("Authorization")
            return Resp()
        self.assertEqual(notify.send_text("hi", self.dir, opener=opener), "msg1")
        self.assertEqual(seen["body"]["to"], "+14030000000")
        self.assertEqual(seen["auth"], "Bearer KEYabc")


if __name__ == "__main__":
    unittest.main()
