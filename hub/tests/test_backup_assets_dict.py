"""Nightly backup, avatar asset build + login-gated serving, ECDICT import + lookup."""

from __future__ import annotations

import gzip
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from oral_hub import assets
from oral_hub.backup import BackupError, run_backup, snapshot
from oral_hub.config import Settings
from oral_hub.db import Database
from oral_hub.dictionary import Dictionary, import_csv
from oral_hub.rclone import Rclone
from tests.conftest import rclone_calls


# ============================================================================ backup
def _seed_db(settings: Settings) -> None:
    db = Database(settings.db_path)
    db.migrate()
    with db.tx() as c:
        c.execute("INSERT INTO daily_stats(date_local, duration_s, updated_at) VALUES ('2026-12-11', 600, 'x')")
    db.close()


def test_backup_snapshot_upload_and_retention(settings: Settings, rclone_root: Path) -> None:
    _seed_db(settings)
    remote_daily = rclone_root / "gdrive" / "oral-coach" / "hub-backups" / "daily"
    remote_daily.mkdir(parents=True)
    local_daily = settings.backup_dir / "daily"
    local_daily.mkdir(parents=True)
    for i in range(1, 17):  # 16 old copies on both sides
        (remote_daily / f"oral_202611{i:02d}.db.gz").write_bytes(b"old")
        (local_daily / f"oral_202611{i:02d}.db.gz").write_bytes(b"old")
    sunday = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)  # Sunday in Beijing too
    rep = run_backup(settings, rclone=Rclone(settings.rclone_bin), now=sunday)
    daily = Path(rep["daily"])
    assert daily.name == "oral_20261213.db.gz" and rep["weekly"].endswith("oral_2026W50.db.gz")
    raw = gzip.decompress(daily.read_bytes())
    restored = settings.backup_dir / "restored.db"
    restored.write_bytes(raw)
    conn = sqlite3.connect(restored)
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert conn.execute("SELECT duration_s FROM daily_stats").fetchone()[0] == 600
    conn.close()
    assert sorted(p.name for p in local_daily.iterdir())[-1] == daily.name and len(list(local_daily.iterdir())) == 14
    names = sorted(p.name for p in remote_daily.iterdir())
    assert len(names) == 14 and names[-1] == daily.name
    assert (rclone_root / "gdrive" / "oral-coach" / "hub-backups" / "weekly" / "oral_2026W50.db.gz").exists()
    assert all("--drive-use-trash=false" in c for c in rclone_calls(rclone_root) if c[0] == "deletefile")
    assert not list(settings.backup_dir.glob(".snapshot_*"))
    db = Database(settings.db_path)
    assert db.kv_get("last_backup_at")
    db.close()


def test_backup_weekday_no_weekly_and_no_upload(settings: Settings, rclone_root: Path) -> None:
    _seed_db(settings)
    rep = run_backup(settings, upload=False, now=datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc))
    assert rep["weekly"] is None and rep["uploaded"] == []
    assert rclone_calls(rclone_root) == []


def test_backup_refuses_corrupt_db(settings: Settings, tmp_path: Path) -> None:
    bad = tmp_path / "bad.db"
    bad.write_bytes(b"SQLite format 3\x00" + b"\x00" * 200)
    with pytest.raises((BackupError, sqlite3.DatabaseError)):
        snapshot(bad, tmp_path / "out.db")
    with pytest.raises(BackupError):
        run_backup(settings.with_(data_dir=tmp_path / "nowhere"), upload=False)


def test_backup_upload_failure_raises(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    from oral_hub.rclone import RcloneError

    _seed_db(settings)
    monkeypatch.setenv("FAKE_RCLONE_FAIL", "copyto")
    with pytest.raises(RcloneError):
        run_backup(settings, rclone=Rclone(settings.rclone_bin))


# ============================================================================ assets
def _png(path: Path, size: tuple[int, int]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGBA", size, (200, 100, 50, 255)).save(path)


def _make_sources(rclone_root: Path) -> None:
    drive = rclone_root / "gdrive" / "oral-coach"
    pack = drive / "avatars2d" / "maple"
    _png(pack / "base.webp", (4, 4))
    _png(pack / "blink_half.webp", (4, 4))
    _png(pack / "expr_happy.webp", (4, 4))
    (pack / "manifest.json").write_text(json.dumps({
        "version": 1, "id": "maple", "base": "base.webp", "blink": {"half": "blink_half.webp"}, "mouth": {},
        "expressions": {"happy": "expr_happy.webp"}, "canvas": {"width": 4, "height": 4},
        "attribution": {"artist": "Someone", "license": "CC BY-NC-SA 4.0"}}))
    (pack / ".hidden").write_text("x")
    model = drive / "avatars" / "tide_live2d"
    (model / "model.4096").mkdir(parents=True)
    _png(model / "model.4096" / "texture_00.png", (2100, 8))
    (model / "model.moc3").write_bytes(b"MOC3" + b"\x01" * 5000)
    (model / "model.model3.json").write_text(json.dumps(
        {"FileReferences": {"Moc": "model.moc3", "Textures": ["model.4096/texture_00.png"]}}, ensure_ascii=False))
    (drive / "vendor").mkdir(parents=True)
    (drive / "vendor" / "live2dcubismcore.min.js").write_text("var Live2DCubismCore=1;" + "/*pad*/" * 10000)


def test_asset_build_and_gated_serving(settings: Settings, rclone_root: Path, client: TestClient) -> None:
    _make_sources(rclone_root)
    report = assets.sync(settings)
    by = {r["character"]: r for r in report}
    assert by["maple"]["status"] == "ok" and by["tide"]["status"] == "ok" and by["_vendor"]["status"] == "ok"
    assert by["sage"]["status"] == "fetch_failed"  # no source on the fake drive
    ver = by["maple"]["version"]
    # login gate
    assert client.get("/api/avatars/maple/manifest.json").status_code == 401
    assert client.get(f"/api/avatars/maple/{ver}/base.webp").status_code == 401
    assert client.get(f"/api/vendor/{by['_vendor']['version']}/live2dcubismcore.min.js").status_code == 401
    from tests.conftest import login
    login(client)
    m = client.get("/api/avatars/maple/manifest.json")
    assert m.status_code == 200 and m.headers["vary"] == "Cookie"
    man = m.json()
    assert man["version"] == ver and man["sprite2d"]["base"] == f"/api/avatars/maple/{ver}/base.webp"
    assert man["sprite2d"]["expressions"]["happy"] == {"image": f"/api/avatars/maple/{ver}/expr_happy.webp"}
    assert man["credit"] == "立绘：Someone · CC BY-NC-SA 4.0"
    assert not any(f["path"].startswith(".") for f in man["files"])
    f = client.get(man["sprite2d"]["base"])
    assert f.status_code == 200 and f.headers["cache-control"] == "private, max-age=31536000, immutable"
    assert "Cookie" in f.headers["vary"] and f.headers["content-type"] == "image/webp"
    # live2d: br sidecar for moc3, phone textures at 2048
    dm = client.get("/api/avatars/tide/manifest.json").json()
    dver = dm["version"]
    assert dm["live2d"]["mobile_textures"] == "_mobile_2048" and dm["live2d"]["core_url"].startswith("/api/vendor/")
    from urllib.parse import quote
    moc = f"/api/avatars/tide/{dver}/{quote('model.moc3')}"
    r = client.get(moc, headers={"Accept-Encoding": "br"})
    assert r.headers.get("content-encoding") == "br" and r.content == b"MOC3" + b"\x01" * 5000
    r = client.get(moc, headers={"Accept-Encoding": "gzip"})
    assert r.headers.get("content-encoding") == "gzip"
    r = client.get(moc, headers={"Accept-Encoding": "identity"})
    assert "content-encoding" not in r.headers
    tex = client.get(f"/api/avatars/tide/{dver}/_mobile_2048/{quote('model.4096/texture_00.png')}")
    assert tex.status_code == 200
    from io import BytesIO
    assert Image.open(BytesIO(tex.content)).size[0] == 2048
    core = client.get(dm["live2d"]["core_url"], headers={"Accept-Encoding": "br"})
    assert core.status_code == 200 and core.headers["content-encoding"] == "br"
    # not allowed
    for bad in (f"/api/avatars/maple/{ver}/%2e%2e/%2e%2e/current.json", f"/api/avatars/maple/{ver}/hub_manifest.json",
                f"/api/avatars/maple/{ver}/base.webp.br", "/api/avatars/maple/000000000000/base.webp",
                f"/api/avatars/_vendor/{by['_vendor']['version']}/live2dcubismcore.min.js",
                f"/api/vendor/{by['_vendor']['version']}/other.js"):
        assert client.get(bad).status_code == 404, bad
    cat = client.get("/api/catalog").json()
    assert cat["characters"][0]["avatar"] == {"available": True, "version": ver,
                                              "manifest_url": "/api/avatars/maple/manifest.json",
                                              "thumb_url": f"/api/avatars/maple/{ver}/_thumb_128.webp"}
    live = next(c for c in cat["characters"] if c["id"] == "tide")
    assert live["avatar"]["available"] and live["avatar"]["thumb_url"] is None  # Live2D without thumb.png
    th = client.get(f"/api/avatars/maple/{ver}/_thumb_128.webp")
    assert th.status_code == 200 and th.headers["cache-control"] == "private, max-age=31536000, immutable"
    assert Image.open(BytesIO(th.content)).size == (128, 128)
    assert cat["vendor"]["cubism_core_url"] == dm["live2d"]["core_url"]


def test_thumbnail_face_crop_and_upgrade_of_old_build(settings: Settings, rclone_root: Path, client: TestClient) -> None:
    """128 px thumb around face_box; a build from before thumbnails (2016566) gets one on the next sync;
    a hand-made thumb.png wins; the thumb is behind the login like every other avatar file."""
    from io import BytesIO

    _make_sources(rclone_root)
    pack = rclone_root / "gdrive" / "oral-coach" / "avatars2d" / "maple"
    img = Image.new("RGBA", (900, 1600), (0, 0, 0, 0))
    img.paste((255, 0, 0, 255), (310, 445, 600, 670))  # the face box is red, the rest transparent
    img.save(pack / "base.webp")
    raw = json.loads((pack / "manifest.json").read_text())
    raw["face_box"] = {"x": 310, "y": 445, "width": 290, "height": 225}
    (pack / "manifest.json").write_text(json.dumps(raw))
    ver = {r["character"]: r for r in assets.sync(settings)}["maple"]["version"]
    thumb = settings.assets_dir / "build" / "maple" / ver / assets.THUMB_NAME
    with Image.open(thumb) as t:
        px = t.convert("RGBA").getpixel((64, 64))
        assert t.size == (128, 128) and px[0] > 240 and px[1] < 16 and px[3] > 240  # face in the middle
    # an old build without the thumbnail: next sync adds it to the same version
    thumb.unlink()
    store = assets.AvatarStore(settings)
    assert store.thumb_url("maple") is None
    again = {r["character"]: r for r in assets.sync(settings)}["maple"]
    assert again["version"] == ver and again["thumb"] is True and thumb.is_file()
    assert store.thumb_url("maple") == f"/api/avatars/maple/{ver}/_thumb_128.webp"
    assert client.get(store.thumb_url("maple")).status_code == 401
    # hand-made square icon (new content → new version)
    Image.new("RGBA", (300, 200), (0, 0, 255, 255)).save(pack / "thumb.png")
    v2 = {r["character"]: r for r in assets.sync(settings)}["maple"]["version"]
    assert v2 != ver
    with Image.open(settings.assets_dir / "build" / "maple" / v2 / assets.THUMB_NAME) as t:
        px = t.convert("RGBA").getpixel((5, 5))
        assert t.size == (128, 128) and px[2] > 240 and px[0] < 16
    from tests.conftest import login
    login(client)
    r = client.get(f"/api/avatars/maple/{v2}/_thumb_128.webp")
    assert r.status_code == 200 and r.headers["content-type"] == "image/webp"
    assert Image.open(BytesIO(r.content)).size == (128, 128)


def test_asset_new_version_keeps_previous(settings: Settings, rclone_root: Path) -> None:
    _make_sources(rclone_root)
    v1 = {r["character"]: r for r in assets.sync(settings)}["maple"]["version"]
    _png(rclone_root / "gdrive" / "oral-coach" / "avatars2d" / "maple" / "base.webp", (5, 5))
    v2 = {r["character"]: r for r in assets.sync(settings)}["maple"]["version"]
    assert v1 != v2
    store = assets.AvatarStore(settings)
    assert store.resolve("maple", v1, "base.webp") is not None  # cached clients keep working one version
    _png(rclone_root / "gdrive" / "oral-coach" / "avatars2d" / "maple" / "base.webp", (6, 6))
    assets.sync(settings)
    assert store.resolve("maple", v1, "base.webp") is None


# ======================================================================== dictionary
CSV = """word,phonetic,definition,translation,pos,collins,oxford,tag,bnc,frq,exchange,detail,audio
go,gəʊ,"v. move","v. 去\\nn. 尝试",,5,1,zk gk,50,40,p:went/d:gone/i:going/3:goes,,
went,went,,v. go 的过去式,,,,,,,0:go/1:p,,
bottleneck,'bɒtlnek,n. a narrow section,n. 瓶颈；障碍物,,2,,cet6 ielts,9000,12034,s:bottlenecks,,
"look forward to",,,期待,,,,,,,,,
"""


def test_ecdict_import_and_lookup(settings: Settings, tmp_path: Path, client: TestClient) -> None:
    from tests.conftest import login

    login(client)
    assert client.get("/api/dict/go").status_code == 503
    csv_path = tmp_path / "ecdict.csv"
    csv_path.write_text(CSV, encoding="utf-8")
    assert import_csv(csv_path, settings.ecdict_path) == 4
    d = Dictionary(settings.ecdict_path)
    e = d.lookup("Went")
    assert e["word"] == "went" and e["lemma"] == "go"
    assert d.lookup("GO")["zh"] == ["v. 去", "n. 尝试"]
    assert d.lookup("GO")["forms"]["past"] == "went"
    assert d.lookup("bottleneck.")["forms"] == {"plural": "bottlenecks"}
    assert d.lookup("LookForwardTo")["word"] == "look forward to"
    assert d.lookup("zzzz") is None
    with pytest.raises(sqlite3.OperationalError):  # read-only
        d._conn().execute("DELETE FROM stardict")
    client.headers.update({"Origin": "https://oral.example.com", "Sec-Fetch-Site": "same-origin", "X-Requested-With": "oral-hub"})
    r = client.get("/api/dict/bottleneck")
    assert r.status_code == 200 and r.headers["cache-control"] == "private, max-age=86400"
    body = r.json()
    assert body["ipa"] == "/'bɒtlnek/" and body["tags"] == ["cet6", "ielts"] and body["in_vocab"] is False
    v = client.post("/api/vocab", json={"word": "bottleneck"}).json()
    assert v["zh"] == "n. 瓶颈；障碍物" and v["ipa"] == "/'bɒtlnek/"
    assert client.get("/api/dict/bottleneck").json()["in_vocab"] is True
    assert client.get("/api/dict/qwertyuiop").status_code == 404
    assert client.get("/api/me").json()["features"]["dict"] is True


def test_documented_restore_checks_before_swap(tmp_path):
    import shutil
    import subprocess

    if not shutil.which("sqlite3"):
        pytest.skip("sqlite3 CLI required for the deployment example")
    guide = (Path(__file__).parents[2] / "docs/deploy.md").read_text()
    script = guide.split("## 5. 备份与恢复")[1].split("```bash")[1].split("```")[0]
    # Extract only local steps. No service, network, or deployed paths in the test shell.
    prepare = script.split("gzip -dc")[1].split("sudo systemctl stop")[0]
    swap = script.split("sudo systemctl stop oral-hub")[1].split("sudo systemctl start")[0]
    script = 'set -eu\ndata="$PWD"\nwork="$PWD/staging"\ngzip -dc' + prepare + swap
    assert "/var/" not in script and "sudo" not in script and "rclone" not in script
    staging = tmp_path / "staging"
    staging.mkdir()
    backup = staging / "restore.db.gz"
    original = tmp_path / "oral.db"
    original.write_bytes(b"previous")
    backup.write_bytes(gzip.compress(b"invalid database"))
    assert subprocess.run(["bash", "-c", script], cwd=tmp_path).returncode != 0
    assert original.read_bytes() == b"previous"
    source = tmp_path / "fixture.db"
    db = sqlite3.connect(source)
    db.execute("CREATE TABLE auth_sessions(id INTEGER)")
    db.execute("INSERT INTO auth_sessions VALUES(1)")
    db.commit()
    db.close()
    backup.write_bytes(gzip.compress(source.read_bytes()))
    subprocess.run(["bash", "-c", script], cwd=tmp_path, check=True)
    assert (staging / "previous/oral.db").read_bytes() == b"previous"
    db = sqlite3.connect(original)
    assert db.execute("SELECT count(*) FROM auth_sessions").fetchone()[0] == 0
    db.close()
