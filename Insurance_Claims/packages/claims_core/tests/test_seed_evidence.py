import json
from unittest.mock import MagicMock, patch

import pytest
from claims_core import evidence, seed
from claims_core.storage import LocalStore

PNG = b"\x89PNG\r\n\x1a\n" + b"test-image"


def test_import_is_non_overwriting_and_repeatable(tmp_path):
    store = LocalStore(tmp_path)
    records = {"policies": {"P1": {"limit": 20}}}
    assert seed.import_records(records, store) == {"created": 1, "skipped": 0}
    assert seed.import_records({"policies": {"P1": {"limit": 0}}}, store) == {
        "created": 0,
        "skipped": 1,
    }
    assert store.read("policies", "P1")["limit"] == 20


def test_seed_dry_run_never_opens_destination(tmp_path, monkeypatch, capsys):
    (tmp_path / "policies.json").write_text(json.dumps({"P1": {"limit": 20}}))
    monkeypatch.setattr(seed, "get_store", lambda: pytest.fail("Dry-run opened the destination"))
    seed.main(["seed", "--source", str(tmp_path)])
    assert json.loads(capsys.readouterr().out)["mode"] == "dry-run"


def test_import_validates_every_record_before_writing(tmp_path):
    store = LocalStore(tmp_path)
    with pytest.raises(ValueError):
        seed.import_records({"policies": {"P1": {"limit": 20}, "P2": []}}, store)
    assert store.read("policies", "P1") is None


def test_local_evidence_stays_separate_from_records(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAIMS_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("CLAIMS_EVIDENCE_BUCKET", raising=False)
    monkeypatch.delenv("CLAIMS_GCS_BUCKET", raising=False)
    ref = evidence.save_customer_photo("session-1", 0, PNG, "image/png")
    assert evidence.load_photo(ref) == PNG
    with pytest.raises(ValueError):
        evidence.load_photo(str(tmp_path / "private.txt"))
    with pytest.raises(ValueError):
        evidence.save_customer_photo("../outside", 0, PNG, "image/png")


def test_gcs_evidence_does_not_select_a_record_backend(monkeypatch):
    monkeypatch.setenv("CLAIMS_EVIDENCE_BUCKET", "test-evidence")
    monkeypatch.setenv("CLAIMS_EVIDENCE_PREFIX", "dev/")
    client = MagicMock()
    with patch("google.cloud.storage.Client", return_value=client):
        ref = evidence.save_customer_photo("session-1", 0, PNG, "image/png")
        assert ref == "gs://test-evidence/dev/photos/session-1/0.png"
        client.bucket.assert_called_with("test-evidence")
        client.bucket.return_value.blob.return_value.upload_from_string.assert_called_once_with(
            PNG, content_type="image/png"
        )
        with pytest.raises(ValueError):
            evidence.load_photo("gs://unrelated-bucket/dev/photos/session-1/0.png")


def test_seed_rebases_bundled_photos_without_changing_source(tmp_path, monkeypatch):
    source = tmp_path / "seed"
    photo = source / "photos/C1/0.png"
    photo.parent.mkdir(parents=True)
    photo.write_bytes(PNG)
    old_ref = r"C:\old\local_data\photos\C1\0.png"
    records = {"escalations": {"C1": {"evidence": {"photo_refs": [old_ref]}}}}
    monkeypatch.setenv("CLAIMS_DATA_DIR", str(tmp_path / "runtime"))
    monkeypatch.delenv("CLAIMS_EVIDENCE_BUCKET", raising=False)
    monkeypatch.delenv("CLAIMS_GCS_BUCKET", raising=False)
    files = seed.seed_photo_files(records, source)
    updated = seed.copy_seed_photos(records, files)
    new_ref = updated["escalations"]["C1"]["evidence"]["photo_refs"][0]
    assert new_ref != old_ref
    assert evidence.load_photo(new_ref) == PNG
    assert records["escalations"]["C1"]["evidence"]["photo_refs"] == [old_ref]


def test_evidence_seed_dry_run_does_not_copy_or_open_store(tmp_path, monkeypatch):
    (tmp_path / "escalations.json").write_text(json.dumps({"C1": {"evidence": {"photo_refs": []}}}))
    monkeypatch.setattr(
        seed, "copy_seed_photos", lambda *args: pytest.fail("Dry-run copied photos")
    )
    monkeypatch.setattr(seed, "get_store", lambda: pytest.fail("Dry-run opened destination"))
    seed.main(["seed", "--source", str(tmp_path), "--with-evidence"])


@pytest.mark.parametrize(
    ("data", "mime_type"),
    [
        (
            b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
            "image/svg+xml",
        ),
        (b"<html><script>alert(1)</script></html>", "image/png"),  # wrong content for its type
        (b"\xff\xd8\xff\xe0jpeg", "image/png"),  # real JPEG declared as PNG
        (PNG, "text/html"),
        (PNG, "image/gif"),
    ],
)
def test_evidence_rejects_active_content_and_mismatched_types(
    tmp_path, monkeypatch, data, mime_type
):
    monkeypatch.setenv("CLAIMS_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("CLAIMS_EVIDENCE_BUCKET", raising=False)
    monkeypatch.delenv("CLAIMS_GCS_BUCKET", raising=False)
    with pytest.raises(ValueError):
        evidence.save_customer_photo("session-1", 0, data, mime_type)
    assert not (tmp_path / "photos").exists()


@pytest.mark.parametrize(
    ("data", "mime_type", "suffix"),
    [
        (b"\xff\xd8\xff\xe0jpeg", "image/jpeg", ".jpg"),
        (b"RIFF\x00\x00\x00\x00WEBPVP8 ", "image/webp", ".webp"),
        (b"\x00\x00\x00\x18ftypheic\x00\x00", "image/heic", ".heic"),
        (PNG, "IMAGE/PNG; charset=binary", ".png"),
    ],
)
def test_evidence_accepts_real_images(tmp_path, monkeypatch, data, mime_type, suffix):
    monkeypatch.setenv("CLAIMS_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("CLAIMS_EVIDENCE_BUCKET", raising=False)
    monkeypatch.delenv("CLAIMS_GCS_BUCKET", raising=False)
    ref = evidence.save_customer_photo("session-1", 0, data, mime_type)
    assert ref.endswith(suffix)
    assert evidence.media_type_for(ref).startswith("image/")


@pytest.mark.parametrize("name", ["0.jpg", "0.JPEG", "0.jpe", "0.png", "0.webp", "0.heic"])
def test_media_type_recognizes_legacy_extensions(name):
    assert evidence.media_type_for(f"/data/photos/s/{name}").startswith("image/")
    assert evidence.media_type_for(f"/data/photos/s/{name}") != "application/octet-stream"


def test_media_type_never_serves_active_content():
    assert evidence.media_type_for("/x/photos/s/0.svg") == "application/octet-stream"
    assert evidence.media_type_for("gs://b/photos/s/0.html") == "application/octet-stream"
