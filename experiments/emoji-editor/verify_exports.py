"""Validate actual editor exports against the original browser fixtures."""
from hashlib import sha256
import json
from pathlib import Path
import sys
from zipfile import ZipFile

from editor.validation import validate


def verify(path, *, count, excluded):
    with ZipFile(path) as archive:
        assert archive.testzip() is None
        manifest = json.loads(archive.read("manifest.json"))
        assert (manifest["schema"], manifest["version"]) == ("7tg.emoji-manifest", 1)
        rows = manifest["items"]
        assert [row["position"] for row in rows] == list(range(1, len(rows) + 1))
        ready = [row for row in rows if row["status"] == "ready"]
        assert len(ready) == count
        assert sum(row["status"] == "excluded" for row in rows) == excluded
        assert archive.namelist() == [row["file"] for row in ready] + ["manifest.json"]
        contents = {}
        for row in ready:
            data = archive.read(row["file"])
            assert sha256(data).hexdigest() == row["sha256"]
            actual = validate(data)
            assert actual["ready"] and actual["format"] == row["media"]["format"], (row["name"], actual)
            assert len(data) == row["media"]["bytes"]
            contents[Path(row["name"]).name] = data
        return ready, contents


def main(root):
    first, original = verify(root / "chromium-first.zip", count=5, excluded=1)
    cached, reused = verify(root / "chromium-cache.zip", count=5, excluded=1)
    assert original == reused
    assert first[0]["name"].endswith("unready.gif")
    assert first[0]["media"]["format"] == "webm"
    assert not first[0]["media"]["unchanged"]
    assert cached[0]["emojis"] == ["🔥"]
    assert all(row["emojis"] == ["👍", "✨"] for row in first)
    assert all(row["media"]["unchanged"] for row in first[1:])
    folder = root / "fixtures/picked-folder"
    assert original["standalone.png"] == (folder / "standalone.png").read_bytes()
    assert original["folder.webp"] == (folder / "sub/folder.webp").read_bytes()
    with ZipFile(root / "fixtures/incoming.zip") as inputs:
        for filename in ("motion.webm", "keep.webp"):
            assert original[filename] == inputs.read("images/" + filename)
    evidence = {"local": {"validated": 5, "byte_identical_to_inputs": 4, "converted": 1,
                          "cache_all_media_bytes_identical": True, "order_and_labels": True}}
    partial = root / "chromium-partial.zip"
    if partial.exists():
        _, media = verify(partial, count=5, excluded=0)
        assert original == media
        with ZipFile(partial) as archive:
            rows = json.loads(archive.read("manifest.json"))["items"]
        failed, = [row for row in rows if row["status"] != "ready"]
        assert failed["name"] == "damaged.png" and failed["reason"] and failed["file"] is None
        evidence["local"]["partial_failure"] = failed["reason"]
    live = root / "7tv-live-sample.zip"
    if live.exists():
        remote, _ = verify(live, count=3, excluded=581)
        assert [row["source"]["kind"] for row in remote] == ["7tv", "7tv", "file"]
        evidence["live"] = {"validated": 3, "remote_converted": 2, "local_unchanged": 1, "excluded": 581,
                            "output_media_bytes": [row["media"]["bytes"] for row in remote]}
    print(json.dumps(evidence, ensure_ascii=True, indent=2))


if __name__ == "__main__":
    main(Path(sys.argv[1]))
