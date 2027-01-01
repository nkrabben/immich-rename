#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["fastapi>=0.115", "httpx>=0.27", "psycopg[binary]>=3.2", "uvicorn>=0.30", "pytest>=8"]
# ///
"""Tests with synthetic data: a real, throwaway PostgreSQL and a stand-in Immich."""

import json
import subprocess
import sys
import uuid
from pathlib import Path

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient

import immich_rename as ir

ME, OTHER = str(uuid.uuid4()), str(uuid.uuid4())
PAGE = {"x-rename": "1"}


@pytest.fixture(scope="session")
def server(tmp_path_factory):
    bins = sorted(Path("/usr/lib/postgresql").glob("*/bin"))[-1]
    data, sock = tmp_path_factory.mktemp("pg"), tmp_path_factory.mktemp("s")
    subprocess.run([bins / "initdb", "-D", data, "-U", "postgres", "-A", "trust"], check=True, capture_output=True)
    subprocess.run([bins / "pg_ctl", "-D", data, "-w", "-l", data / "log", "-o", f"-k {sock} -c listen_addresses=''", "start"],
                   check=True, capture_output=True)
    with psycopg.connect(f"host={sock} user=postgres", autocommit=True) as db:
        # As in Immich: the trigger changes columns our login may not write itself.
        db.execute("""CREATE TABLE asset (id uuid PRIMARY KEY, "ownerId" uuid, "originalFileName" varchar NOT NULL,
                        "originalPath" varchar, "updatedAt" timestamptz DEFAULT 'epoch');
                      CREATE FUNCTION updated_at() RETURNS trigger LANGUAGE plpgsql AS
                        $$ BEGIN new."updatedAt" = clock_timestamp(); RETURN new; END $$;
                      CREATE TRIGGER t BEFORE UPDATE ON asset FOR EACH ROW EXECUTE FUNCTION updated_at();""")
        db.execute(Path(__file__).with_name("setup.sql").read_text())
    yield str(sock)
    subprocess.run([bins / "pg_ctl", "-D", data, "-m", "immediate", "stop"], check=True, capture_output=True)


class FakeImmich:
    """Names live in the database; a refresh moves the file, like Immich's storage template."""

    def __init__(self, db):
        self.db, self.assets, self.refresh_fails = db, {}, False

    def add(self, name, folder="/data/library/me/2024", disk=None, **kw):
        i = str(uuid.uuid4())
        self.assets[i] = {"id": i, "ownerId": ME, "checksum": "c2hh", "type": "IMAGE", "visibility": "timeline",
                          "localDateTime": "2024-01-02T00:00:00Z", "originalPath": f"{folder}/{disk or name}", **kw}
        self.db.execute('INSERT INTO asset VALUES (%s, %s, %s)', (i, self.assets[i]["ownerId"], name))
        return i

    def name(self, i):
        return self.db.execute('SELECT "originalFileName" FROM asset WHERE id = %s', (i,)).fetchone()[0]

    def get(self, i):
        return {**self.assets[i], "originalFileName": self.name(i)}

    def __call__(self, r):
        path, body = r.url.path.removeprefix("/api"), json.loads(r.content or "{}")
        if path == "/users/me":
            return httpx.Response(200, json={"id": ME})
        if path == "/search/metadata":
            found = [self.get(i) for i in self.assets]
            for k in ("originalFileName", "originalPath"):
                found = [a for a in found if body.get(k, "").lower() in a[k].lower()]
            return httpx.Response(200, json={"assets": {"items": found}})
        if path == "/assets/jobs":
            if self.refresh_fails:
                return httpx.Response(403, json={"message": "Missing required permission: job.create"})
            a = self.get(body["assetIds"][0])
            p = Path(a["originalPath"])
            self.assets[a["id"]]["originalPath"] = str(p.with_name(ir.on_disk(Path(a["originalFileName"]).stem) + p.suffix))
            return httpx.Response(204)
        i = path.split("/")[2]
        return httpx.Response(200, json=self.get(i)) if i in self.assets else httpx.Response(400, json={"message": "Not found"})


@pytest.fixture
def fake(server, monkeypatch):
    for k, v in {"PGHOST": server, "PGDATABASE": "postgres", "PGUSER": "immich_rename"}.items():
        monkeypatch.setenv(k, v)
    with psycopg.connect(f"host={server} user=postgres", autocommit=True) as db:
        db.execute("TRUNCATE asset")
        yield FakeImmich(db)


@pytest.fixture
def web(fake, tmp_path):
    app = ir.create_app(ir.Immich("http://immich", "k", httpx.MockTransport(fake)), "pw", tmp_path)
    client = TestClient(app, headers=PAGE)
    client.auth = ("x", "pw")
    return client


def log(tmp_path):
    return [json.loads(x) for x in (tmp_path / "renames.jsonl").read_text().splitlines()]


def rename(web, i, stem, old):
    return web.post(f"/api/assets/{i}/rename", json={"stem": stem, "old": old})


def test_search_check_and_rename(fake, web, tmp_path):
    i = fake.add("IMG_1.jpg")
    fake.add("IMG_2.jpg", ownerId=OTHER)
    assert [a["name"] for a in web.get("/api/search?q=img").json()["items"]] == ["IMG_1.jpg"]
    assert web.post(f"/api/assets/{i}/check", json={"stem": "Lake"}).json()["ok"]
    assert fake.name(i) == "IMG_1.jpg"  # checking changes nothing
    r = rename(web, i, "Lake e\u0301te\u0301", "IMG_1.jpg")
    assert r.status_code == 200 and fake.name(i) == "Lake été.jpg"  # accents in their usual form
    assert web.get(f"/api/assets/{i}").json()["path"] == "/data/library/me/2024/Lake été.jpg"
    entry = log(tmp_path)[0]
    assert (entry["old"], entry["new"], entry["old_path"]) == ("IMG_1.jpg", "Lake été.jpg", "/data/library/me/2024/IMG_1.jpg")


@pytest.mark.parametrize("stem", ["", "  ", "a/b", "a:b", "a\tb", " a", "a ", ".a", "a.", "CON", "x.jpg", "x" * 300, "é" * 125])
def test_bad_names_are_refused(fake, web, stem):
    i = fake.add("IMG_1.jpg")
    assert web.post(f"/api/assets/{i}/check", json={"stem": stem}).json()["problems"]
    assert rename(web, i, stem, "IMG_1.jpg").status_code == 409 and fake.name(i) == "IMG_1.jpg"


@pytest.mark.parametrize("kw", [{"libraryId": "x"}, {"isTrashed": True}, {"isOffline": True}, {"visibility": "hidden"}, {"ownerId": OTHER}])
def test_files_that_cannot_be_renamed(fake, web, kw):
    i = fake.add("IMG_1.jpg", **kw)
    assert rename(web, i, "Lake", "IMG_1.jpg").status_code == 409 and fake.name(i) == "IMG_1.jpg"


def test_name_taken_in_the_folder_or_elsewhere(fake, web):
    i = fake.add("IMG_1.jpg")
    fake.add("Lake.jpg", folder="/data/library/me/2023")
    r = web.post(f"/api/assets/{i}/check", json={"stem": "Lake"}).json()
    assert r["ok"] and "1 other file" in r["notes"][0]
    fake.add("other.jpg", disk="LAKE.jpg")
    assert "already has" in web.post(f"/api/assets/{i}/check", json={"stem": "Lake"}).json()["problems"][0]


def test_escaped_characters_and_numbered_duplicates(fake, web):
    i = fake.add("IMG_1.jpg", disk="IMG_1+2.jpg")
    r = web.post(f"/api/assets/{i}/check", json={"stem": "Tom & Ann's"}).json()
    assert r["ok"] and "Tom &amp; Ann&#x27;s.jpg" in r["notes"][0]


def test_without_a_storage_template_only_the_name_changes(fake, web):
    i = fake.add("IMG_1.jpg", folder="/data/upload/u/ab/cd", disk="0f3c.jpg")
    fake.refresh_fails = True  # it isn't asked to
    r = rename(web, i, "Lake", "IMG_1.jpg")
    assert r.status_code == 200 and not r.json()["moves"] and fake.name(i) == "Lake.jpg"


def test_the_old_name_comes_back_if_immich_refuses(fake, web, tmp_path):
    i = fake.add("IMG_1.jpg")
    fake.refresh_fails = True
    r = rename(web, i, "Lake", "IMG_1.jpg")
    assert r.status_code == 502 and "job.create" in r.json()["detail"] and fake.name(i) == "IMG_1.jpg"
    assert [e["event"] for e in log(tmp_path)] == ["rename", "undone"]


def test_a_change_from_elsewhere_is_not_overwritten(fake, web):
    i = fake.add("IMG_1.jpg")
    assert rename(web, i, "Lake", "older.jpg").status_code == 409
    with pytest.raises(ir.HTTPException):
        ir.set_name(i, ME, "older.jpg", "Lake.jpg")
    assert fake.name(i) == "IMG_1.jpg"


def test_login_is_needed(web):
    assert web.get("/", auth=("x", "no")).status_code == 401
    assert web.get("/").status_code == 200
    i = uuid.uuid4()
    assert web.post(f"/api/assets/{i}/rename", json={"stem": "a"}, headers={"x-rename": ""}).status_code == 403


def test_the_database_login_can_do_nothing_else(fake, server):
    i = fake.add("IMG_1.jpg")
    with psycopg.connect(f"host={server} user=immich_rename dbname=postgres", autocommit=True) as db:
        for sql in ('UPDATE asset SET "originalPath" = \'x\'', "DELETE FROM asset", "SELECT * FROM asset"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                db.execute(sql)
    assert fake.name(i) == "IMG_1.jpg"


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q", "-p", "no:cacheprovider", *sys.argv[1:]]))
