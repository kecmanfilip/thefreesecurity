"""Publishes one approved carousel to Instagram through Meta's official API. Standard library only.

    python3 objavi.py hes <id>   print the approval hash of objave/<id>
    python3 objavi.py push       used by the workflow: publish the pushed post, or run a connection check
"""

import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

API = "https://graph.facebook.com/v27.0"
RAW = "https://raw.githubusercontent.com"
BRANCH = "instagram"
ACCOUNT = "tfs"  # the workflow's environment belongs to this account only
MAX_IMAGE = 8 * 1024 * 1024
SIZE = (1080, 1350)
ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
SLIDE_RE = re.compile(r"(0[1-9]|10)\.jpg")


class Refused(Exception):
    """The post or the account is not acceptable; nothing was published."""


class NotRecorded(Exception):
    """Published, but the result could not be written to the branch."""


class ApiError(Exception):
    def __init__(self, message, sure=True):
        super().__init__(message)
        self.sure = sure  # False when the request may have been carried out anyway


def post_dir(root, post_id):
    if not ID_RE.fullmatch(post_id):
        raise Refused("Naziv foldera sme da ima samo mala slova, cifre i crticu.")
    folder = Path(root) / "objave" / post_id
    if folder.is_symlink() or not folder.is_dir():
        raise Refused(f"Nema foldera objave/{post_id}.")
    if any(p.is_symlink() or not p.is_file() for p in folder.iterdir()):
        raise Refused("U folderu objave smeju da budu samo obični fajlovi.")
    return folder


def jpeg_size(data):
    """(width, height) from the frame header, or None when this is not a JPEG."""
    if not data.startswith(b"\xff\xd8\xff") or not data.rstrip(b"\x00").endswith(b"\xff\xd9"):
        return None
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            return None
        marker = data[i + 1]
        if marker == 0xFF:
            i += 1
            continue
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            return int.from_bytes(data[i + 7 : i + 9], "big"), int.from_bytes(data[i + 5 : i + 7], "big")
        i += 2 + int.from_bytes(data[i + 2 : i + 4], "big")
    return None


def read_json(path, what):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise Refused(f"{what} ne postoji ili nije ispravan JSON.") from None
    if not isinstance(value, dict):
        raise Refused(f"{what} mora biti JSON objekat.")
    return value


def load(root, post_id):
    folder = post_dir(root, post_id)
    meta = read_json(folder / "objava.json", "objava.json")
    slides = meta.get("slajdovi")
    if not isinstance(slides, list) or not all(isinstance(s, str) and SLIDE_RE.fullmatch(s) for s in slides):
        raise Refused("slajdovi mora biti lista imena od 01.jpg do 10.jpg.")
    if not 2 <= len(slides) <= 10 or len(set(slides)) != len(slides):
        raise Refused("Carousel ima od 2 do 10 različitih slika.")
    extra = {p.name for p in folder.iterdir()} - set(slides) - {"opis.txt", "objava.json", "rezultat.json"}
    if extra:
        raise Refused(f"U folderu su fajlovi koji nisu deo objave: {', '.join(sorted(extra))}")
    try:
        caption = (folder / "opis.txt").read_text(encoding="utf-8").strip()
        images = [(folder / name).read_bytes() for name in slides]
    except (OSError, UnicodeDecodeError):
        raise Refused("Nedostaje slika ili opis.txt, ili opis nije UTF-8.") from None
    return meta, slides, caption, images


def digest(account, slides, caption, images):
    total = hashlib.sha256()
    parts = [str(account).encode(), caption.encode()]
    for name, data in zip(slides, images, strict=True):
        parts += [name.encode(), data]
    for part in parts:
        total.update(len(part).to_bytes(8, "big") + part)
    return total.hexdigest()


def check(meta, slides, caption, images):
    if meta.get("nalog") != ACCOUNT:
        raise Refused(f"nalog mora biti '{ACCOUNT}'.")
    approval = meta.get("odobrenje")
    if not isinstance(approval, dict) or not str(approval.get("poruka", "")).strip():
        raise Refused("Nema odobrenja.")
    if approval.get("sha256") != digest(meta["nalog"], slides, caption, images):
        raise Refused("Hash se ne slaže: objava je menjana posle odobrenja.")
    for name, data in zip(slides, images, strict=True):
        if len(data) > MAX_IMAGE:
            raise Refused(f"{name} je veća od 8 MB.")
        if jpeg_size(data) != SIZE:
            raise Refused(f"{name} mora biti JPEG od 1080x1350.")
    if len(caption) > 2200:
        raise Refused("Opis ima preko 2200 znakova.")
    if len(re.findall(r"#\w+", caption)) > 30:
        raise Refused("Opis ima preko 30 heštegova.")
    if len(re.findall(r"@[\w.]+", caption)) > 20:
        raise Refused("Opis ima preko 20 pominjanja.")
    if "uzorak" in caption.lower() or re.search(r"\[[^\]]*\]", caption):
        raise Refused("U opisu je ostalo UZORAK ili nepopunjeno [ ].")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # the Authorization header must never follow a redirect
        return None


class Graph:
    def __init__(self, base, token, timeout=60):
        self.base, self.token, self.timeout = base, token, timeout
        self.opener = urllib.request.build_opener(_NoRedirect)

    def call(self, method, path, **params):
        query = urllib.parse.urlencode(params)
        url = f"{self.base}/{path}"
        if method == "GET" and query:
            url += "?" + query
        request = urllib.request.Request(url, method=method, data=query.encode() if method == "POST" else None)
        request.add_header("Authorization", f"Bearer {self.token}")
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                value = json.loads(response.read())
        except urllib.error.HTTPError as error:
            try:
                message = json.loads(error.read())["error"]["message"]
            except Exception:
                message = "bez objašnjenja"
            raise ApiError(self.clean(f"HTTP {error.code}: {message}"), sure=400 <= error.code < 500) from None
        except Exception as error:
            raise ApiError(self.clean(f"veza nije uspela ({type(error).__name__})"), sure=False) from None
        if not isinstance(value, dict):
            raise ApiError("neočekivan odgovor", sure=False)
        return value

    def clean(self, text):
        return text.replace(self.token, "***") if self.token else text


def account_state(graph, user_id, accounts):
    """Read only: the token belongs to the expected account and there is room in the quota."""
    expected = accounts[ACCOUNT].get("username", "").strip().lstrip("@").lower()
    if not expected:
        raise Refused("U nalozi.json nije upisano Instagram korisničko ime.")
    if not graph.token or not user_id.isdigit():
        raise Refused("Nisu podešeni IG_ACCESS_TOKEN i IG_USER_ID.")
    me = graph.call("GET", user_id, fields="id,username")
    if str(me.get("id")) != user_id or str(me.get("username", "")).lower() != expected:
        raise Refused(f"Token ne pripada nalogu @{expected}.")
    limit = graph.call("GET", f"{user_id}/content_publishing_limit", fields="quota_usage,config")
    try:
        row = limit["data"][0]
        left = int(row["config"]["quota_total"]) - int(row["quota_usage"])
    except (KeyError, IndexError, TypeError, ValueError):
        raise Refused("Meta nije vratila limit objava.") from None
    if left < 1:
        raise Refused("Dnevni limit objava je potrošen.")
    return expected, left


def check_images(urls, timeout=30):
    for url in urls:
        try:
            request = urllib.request.Request(url, method="HEAD")
            with urllib.request.urlopen(request, timeout=timeout) as response:
                ok = response.status == 200 and response.headers.get_content_type() == "image/jpeg"
        except Exception:
            ok = False
        if not ok:
            raise Refused(f"Slika nije javno dostupna kao JPEG: {url}")


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Repo:
    """The result file lives on the branch head, so a queued or repeated run sees it."""

    def __init__(self, root):
        self.root = Path(root)

    def git(self, *args):
        done = subprocess.run(["git", "-C", str(self.root), *args], capture_output=True, text=True)
        if done.returncode:
            raise Refused(f"git {args[0]} nije uspeo: {done.stderr.strip()[:300]}")
        return done.stdout

    def changed(self, before, commit):
        if not before.strip("0"):
            return self.git("ls-files").splitlines()
        return self.git("diff", "--name-only", "--no-renames", before, commit, "--").splitlines()

    def save(self, post_id, result, first=False):
        """Commits objave/<id>/rezultat.json on top of the branch head. With first=True it must not exist yet."""
        name = f"objave/{post_id}/rezultat.json"
        self.git("fetch", "-q", "origin", BRANCH)
        self.git("checkout", "-q", "-f", "--detach", f"origin/{BRANCH}")
        path = self.root / name
        if first and path.exists():
            raise Refused(f"{name} već postoji: ova objava je već pokretana.")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        self.git("add", "--", name)
        identity = ["-c", "user.name=objavi", "-c", "user.email=actions@users.noreply.github.com"]
        self.git(*identity, "commit", "-q", "-m", f"rezultat: {post_id} ({result['stanje']})")
        self.git("push", "-q", "origin", f"HEAD:{BRANCH}")


def wait_finished(graph, container, wait, attempts):
    for _ in range(attempts):
        status = graph.call("GET", container, fields="status_code").get("status_code")
        if status == "FINISHED":
            return
        if status in ("ERROR", "EXPIRED"):
            raise ApiError(f"container je u stanju {status}")
        time.sleep(wait)
    raise ApiError("container nije završen na vreme")


def save_published(repo, post_id, result, wait, tries=4):
    """The post is out: a failed push must never read as a refusal."""
    for attempt in range(tries):
        try:
            repo.save(post_id, result)
            return
        except Refused as error:
            problem = error
            if attempt + 1 < tries:
                time.sleep(wait)
    raise NotRecorded(
        f"Objava JESTE izašla (media id {result['media_id']}, {result['permalink'] or 'bez linka'}), "
        f"ali rezultat.json nije upisan: {problem} Ne pokrećite objavu ponovo."
    )


def publish(post_id, *, root, repo, graph, user_id, accounts, image_base, wait=5, attempts=60):
    if (post_dir(root, post_id) / "rezultat.json").exists():
        raise Refused("rezultat.json već postoji: ova objava je već pokretana.")
    meta, slides, caption, images = load(root, post_id)
    check(meta, slides, caption, images)
    account_state(graph, user_id, accounts)
    urls = [f"{image_base}/objave/{post_id}/{name}" for name in slides]
    check_images(urls)

    # The claim is pushed before anything is created at Meta: whatever happens next, no second run publishes.
    repo.save(post_id, {"stanje": "u toku", "vreme": now()}, first=True)
    stage = "container"
    try:
        children = [graph.call("POST", f"{user_id}/media", image_url=u, is_carousel_item="true")["id"] for u in urls]
        stage = "cekanje"
        for child in children:
            wait_finished(graph, child, wait, attempts)
        stage = "container"
        parent = graph.call(
            "POST", f"{user_id}/media", media_type="CAROUSEL", children=",".join(children), caption=caption
        )["id"]
        stage = "cekanje"
        wait_finished(graph, parent, wait, attempts)
        stage = "media_publish"
        media_id = graph.call("POST", f"{user_id}/media_publish", creation_id=parent)["id"]
    except (ApiError, KeyError) as error:
        unknown = stage == "media_publish" and not (isinstance(error, ApiError) and error.sure)
        result = {"stanje": "nepoznato" if unknown else "greska", "faza": stage, "greska": str(error), "vreme": now()}
        repo.save(post_id, result)
        return result
    try:
        permalink = graph.call("GET", media_id, fields="permalink").get("permalink")
    except ApiError:
        permalink = None
    result = {"stanje": "objavljeno", "media_id": media_id, "permalink": permalink, "vreme": now()}
    save_published(repo, post_id, result, wait)
    return result


def select(changed, root):
    """("objava", id), ("provera", account) or None for a push that asks for nothing."""
    posts = set()
    for name in changed:
        parts = name.split("/")
        if parts[0] == "objave" and len(parts) > 2 and (Path(root) / "objave" / parts[1]).is_dir():
            posts.add(parts[1])
    fresh = sorted(p for p in posts if not (Path(root) / "objave" / p / "rezultat.json").exists())
    if len(fresh) > 1:
        raise Refused(f"U jednom pushu sme biti samo jedna nova objava, a stiglo ih je {len(fresh)}.")
    if fresh:
        return "objava", fresh[0]
    if posts:
        raise Refused("Ova objava već ima rezultat.json i ne pokreće se ponovo.")
    if f"provera/{ACCOUNT}.txt" in changed:
        return "provera", ACCOUNT
    return None


def main(argv, env=os.environ, root="."):
    root = Path(root)
    if len(argv) == 2 and argv[0] == "hes":
        meta, slides, caption, images = load(root, argv[1])
        print(digest(meta.get("nalog"), slides, caption, images))
        return 0
    if argv != ["push"]:
        print(__doc__)
        return 2
    graph = Graph(API, env.get("IG_ACCESS_TOKEN", "").strip())
    try:
        repo = Repo(root)
        commit = env.get("COMMIT", "")
        task = select(repo.changed(env.get("PRE", ""), commit), root)
        if task is None:
            print("Nema nove objave.")
            return 0
        accounts = read_json(root / "nalozi.json", "nalozi.json")
        user_id = env.get("IG_USER_ID", "").strip()
        if task[0] == "provera":
            name, left = account_state(graph, user_id, accounts)
            print(f"Veza radi: @{name}, preostalo objava danas: {left}.")
            return 0
        if not re.fullmatch(r"[0-9a-f]{40}", commit) or not re.fullmatch(r"[\w.-]+/[\w.-]+", env.get("REPO", "")):
            raise Refused("Nedostaju COMMIT ili REPO.")
        result = publish(
            task[1], root=root, repo=repo, graph=graph, user_id=user_id, accounts=accounts,
            image_base=f"{RAW}/{env['REPO']}/{commit}",
        )
        print(graph.clean(json.dumps(result, ensure_ascii=False)))
        return 0 if result["stanje"] == "objavljeno" else 1
    except NotRecorded as error:
        print(graph.clean(str(error)))
        return 1
    except (Refused, ApiError) as error:
        print(graph.clean(f"Odbijeno: {error}"))
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
