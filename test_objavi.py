"""All against a local mock server and local git repositories. Nothing here ever contacts Meta."""

import contextlib
import io
import json
import subprocess
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import objavi

TOKEN = "TEST-TOKEN-do-not-print-7f3a"
ACCOUNTS = {"tfs": {"environment": "instagram-tfs", "username": "tfs_test"}}


def jpeg(width=1080, height=1350, fill=b"a"):
    frame = b"\xff\xc0\x00\x0b\x08" + height.to_bytes(2, "big") + width.to_bytes(2, "big") + b"\x01\x01\x11\x00"
    return b"\xff\xd8\xff\xfe\x00\x03" + fill + frame + b"\xff\xd9"


class Meta(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, value, code=200):
        body = json.dumps(value).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.end_headers()

    def do_GET(self):
        state = self.server.state
        path = urllib.parse.urlsplit(self.path).path.strip("/")
        state["seen"].append(("GET", path, self.headers.get("Authorization")))
        if path == "123":
            return self.reply({"id": "123", "username": state["username"]})
        if path.endswith("content_publishing_limit"):
            return self.reply({"data": [{"quota_usage": state["used"], "config": {"quota_total": 100}}]})
        if path == "parent":
            return self.reply({"status_code": state["status"]})
        if path in ("c1", "c2"):
            queue = state["children"].get(path)
            return self.reply({"status_code": queue.pop(0) if queue else "FINISHED"})
        return self.reply({"permalink": "https://www.instagram.com/p/test/"})

    def do_POST(self):
        state = self.server.state
        path = urllib.parse.urlsplit(self.path).path.strip("/")
        body = dict(urllib.parse.parse_qsl(self.rfile.read(int(self.headers["Content-Length"])).decode()))
        state["seen"].append(("POST", path, self.headers.get("Authorization")))
        if path.endswith("media_publish"):
            state["published"] += 1
            if state["publish"] == "drop":
                self.close_connection = True
                return None
            if state["publish"] == "refuse":
                return self.reply({"error": {"message": "no " + TOKEN}}, 400)
            return self.reply({"id": "media1"})
        if body.get("media_type") == "CAROUSEL":
            state["caption"] = body["caption"]
            return self.reply({"id": "parent"})
        state["containers"] += 1
        return self.reply({"id": f"c{state['containers']}"})


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout


class Base(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Meta)
        self.server.state = {
            "seen": [], "username": "tfs_test", "used": 0, "status": "FINISHED",
            "publish": "ok", "published": 0, "containers": 0, "children": {},
        }
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        origin = Path(self.tmp.name) / "origin.git"
        self.root = Path(self.tmp.name) / "work"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "instagram", str(origin)], check=True)
        subprocess.run(["git", "clone", "-q", str(origin), str(self.root)], check=True, capture_output=True)
        git(self.root, "config", "user.name", "t")
        git(self.root, "config", "user.email", "t@example.org")
        (self.root / "nalozi.json").write_text(json.dumps(ACCOUNTS))
        self.push("start")

    def push(self, message):
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "--allow-empty", "-m", message)
        git(self.root, "push", "-q", "origin", "HEAD:instagram")
        return git(self.root, "rev-parse", "HEAD").strip()

    def post(self, post_id="prva", caption="Zdravo #tfs", images=None, **meta):
        folder = self.root / "objave" / post_id
        folder.mkdir(parents=True)
        images = images or [jpeg(), jpeg(fill=b"b")]
        slides = [f"{i:02d}.jpg" for i in range(1, len(images) + 1)]
        for name, data in zip(slides, images):
            (folder / name).write_bytes(data)
        (folder / "opis.txt").write_text(caption, encoding="utf-8")
        sha = objavi.digest("tfs", slides, caption.strip(), images)
        value = {"nalog": "tfs", "slajdovi": slides, "odobrenje": {"poruka": "msg1", "sha256": sha}, **meta}
        (folder / "objava.json").write_text(json.dumps(value))
        return folder

    def publish(self, post_id="prva"):
        return objavi.publish(
            post_id, root=self.root, repo=objavi.Repo(self.root), graph=objavi.Graph(self.url, TOKEN, timeout=5),
            user_id="123", accounts=ACCOUNTS, image_base=self.url, wait=0, attempts=2,
        )

    def saved(self, post_id="prva"):
        git(self.root, "fetch", "-q", "origin")
        return json.loads(git(self.root, "show", f"origin/instagram:objave/{post_id}/rezultat.json"))

    def nothing_created(self):
        self.assertEqual((self.server.state["containers"], self.server.state["published"]), (0, 0))


class PublishTests(Base):
    def test_happy_path(self):
        self.post()
        self.push("objava")
        result = self.publish()
        self.assertEqual(result["stanje"], "objavljeno")
        self.assertEqual(self.saved()["permalink"], "https://www.instagram.com/p/test/")
        self.assertEqual((self.server.state["containers"], self.server.state["published"]), (2, 1))
        self.assertEqual(self.server.state["caption"], "Zdravo #tfs")
        self.assertTrue(all(auth == f"Bearer {TOKEN}" for _, _, auth in self.server.state["seen"]))

    def refused(self, part):
        self.push("objava")
        with self.assertRaisesRegex(objavi.Refused, part):
            self.publish()
        self.nothing_created()

    def test_wrong_username(self):
        self.post()
        self.server.state["username"] = "somebody_else"
        self.refused("ne pripada")

    def test_image_changed_after_approval(self):
        (self.post() / "02.jpg").write_bytes(jpeg(fill=b"z"))
        self.refused("Hash")

    def test_missing_approval(self):
        self.post(odobrenje=None)
        self.refused("odobrenja")

    def test_full_quota(self):
        self.post()
        self.server.state["used"] = 100
        self.refused("limit")

    def test_one_image(self):
        self.post(images=[jpeg()])
        self.refused("od 2 do 10")

    def test_wrong_size_and_not_jpeg(self):
        for number, bad in enumerate([jpeg(1080, 1080), b"\x89PNG not a jpeg"]):
            self.post(f"p{number}", images=[jpeg(), bad])
            self.push("objava")
            with self.assertRaisesRegex(objavi.Refused, "1080x1350"):
                self.publish(f"p{number}")
        self.nothing_created()

    def test_bad_captions(self):
        cases = ["x" * 2201, "#a " * 31, "@a " * 21, "Ovo je UZORAK", "Prijavi se do [datum]"]
        for number, caption in enumerate(cases):
            self.post(f"p{number}", caption=caption)
            self.push("objava")
            with self.assertRaises(objavi.Refused):
                self.publish(f"p{number}")
        self.nothing_created()

    def test_paths_outside_the_post(self):
        self.post(slajdovi=["../01.jpg", "02.jpg"])
        self.refused("01.jpg do 10.jpg")
        with self.assertRaises(objavi.Refused):
            objavi.post_dir(self.root, "../objave")

    def test_container_error(self):
        self.post()
        self.push("objava")
        self.server.state["status"] = "ERROR"
        result = self.publish()
        self.assertEqual((result["stanje"], result["faza"]), ("greska", "cekanje"))
        self.assertEqual(self.server.state["published"], 0)

    def test_parent_is_made_only_after_every_slide_is_finished(self):
        self.post()
        self.push("objava")
        self.server.state["children"] = {"c2": ["IN_PROGRESS"]}
        self.assertEqual(self.publish()["stanje"], "objavljeno")
        calls = [(method, path) for method, path, _ in self.server.state["seen"]]
        polls = [i for i, call in enumerate(calls) if call == ("GET", "c2")]
        parent = [i for i, call in enumerate(calls) if call == ("POST", "123/media")][-1]
        self.assertEqual(len(polls), 2)
        self.assertLess(polls[-1], parent)

    def test_one_slide_in_error(self):
        self.post()
        self.push("objava")
        self.server.state["children"] = {"c2": ["ERROR"]}
        result = self.publish()
        self.assertEqual((result["stanje"], result["faza"]), ("greska", "cekanje"))
        self.assertEqual((self.server.state["containers"], self.server.state["published"]), (2, 0))
        self.assertNotIn("parent", [path for _, path, _ in self.server.state["seen"]])

    def test_drop_during_media_publish_is_unknown_and_never_retried(self):
        self.post()
        self.push("objava")
        self.server.state["publish"] = "drop"
        self.assertEqual(self.publish()["stanje"], "nepoznato")
        self.assertEqual(self.saved()["stanje"], "nepoznato")
        self.assertEqual(self.server.state["published"], 1)

    def test_second_run_of_the_same_post_even_from_the_old_commit(self):
        self.post()
        commit = self.push("objava")
        self.publish()
        git(self.root, "checkout", "-q", "-f", "--detach", commit)  # a re-run checks out the old commit
        with self.assertRaisesRegex(objavi.Refused, "već postoji"):
            self.publish()
        self.assertEqual(self.server.state["published"], 1)


class MainTests(Base):
    def run_main(self, before, commit):
        env = {"IG_ACCESS_TOKEN": TOKEN, "IG_USER_ID": "123", "PRE": before, "COMMIT": commit, "REPO": "o/r"}
        out = io.StringIO()
        with mock.patch.object(objavi, "API", self.url), mock.patch.object(objavi, "RAW", self.url):
            with mock.patch.object(objavi, "check_images"), contextlib.redirect_stdout(out):
                code = objavi.main(["push"], env=env, root=self.root)
        return code, out.getvalue()

    def test_token_never_in_output(self):
        before = self.push("prije")
        self.post()
        commit = self.push("objava")
        self.server.state["publish"] = "refuse"
        code, out = self.run_main(before, commit)
        self.assertEqual(code, 1)
        self.assertNotIn(TOKEN, out)
        self.assertNotIn(TOKEN, json.dumps(self.saved()))
        self.assertIn("***", out)

    def test_published_but_not_recorded_is_said_plainly(self):
        before = self.push("prije")
        self.post()
        commit = self.push("objava")
        real, calls = objavi.Repo.save, []

        def save(repo, post_id, result, first=False):
            if first:
                return real(repo, post_id, result, first=True)
            calls.append(1)
            raise objavi.Refused("git push nije uspeo.")

        with mock.patch.object(objavi.Repo, "save", save), mock.patch.object(objavi.time, "sleep"):
            code, out = self.run_main(before, commit)
        self.assertEqual((code, len(calls), self.server.state["published"]), (1, 4, 1))
        self.assertIn("JESTE izašla", out)
        self.assertIn("media1", out)
        self.assertIn("instagram.com/p/test", out)
        self.assertNotIn("Odbijeno", out)

    def test_two_new_posts_in_one_push_are_refused(self):
        before = self.push("prije")
        self.post("a")
        self.post("b")
        code, out = self.run_main(before, self.push("dve"))
        self.assertEqual(code, 1)
        self.assertIn("samo jedna", out)
        self.nothing_created()

    def test_connection_check_only_reads(self):
        before = self.push("prije")
        (self.root / "provera").mkdir()
        (self.root / "provera" / "tfs.txt").write_text("1")
        code, out = self.run_main(before, self.push("provera"))
        self.assertEqual(code, 0, out)
        self.assertIn("@tfs_test", out)
        self.assertTrue(all(method == "GET" for method, _, _ in self.server.state["seen"]))

    def test_empty_username_refuses(self):
        with self.assertRaisesRegex(objavi.Refused, "korisničko ime"):
            objavi.account_state(objavi.Graph(self.url, TOKEN), "123", {"tfs": {"username": ""}})

    def test_workflow_matches_the_account_file(self):
        here = Path(__file__).parent
        workflow = (here / ".github/workflows/objavi.yml").read_text()
        accounts = json.loads((here / "nalozi.json").read_text())
        self.assertIn(f"environment: {accounts['tfs']['environment']}", workflow)
        self.assertNotIn("pull_request", workflow)


if __name__ == "__main__":
    unittest.main()
