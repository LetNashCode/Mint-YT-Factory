"""Publish resume guards must never generate or upload a duplicate Short."""
import json
from pathlib import Path

import pytest

import main
import production_entry
import social_publish


def _pending_artifact(status, youtube_id=""):
    workdir = Path("output/123")
    workdir.mkdir(parents=True)
    final_video = workdir / "final.mp4"
    final_video.write_bytes(b"saved render")
    script = {
        "topic": "Why do mirrors reverse left and right",
        "title": "Why mirrors seem to reverse us",
        "description": "A short explanation.",
        "next_short": {"topic": "Why do towels absorb water"},
        "scene_plan": [{"narration": "A mirror changes what you see."}],
    }
    state = {
        "status": status,
        "topic": script["topic"],
        "uploaded": bool(youtube_id),
        "video_id": youtube_id,
        "youtube": {
            "status": "published" if youtube_id else "uploading",
            "enabled": True,
            "video_id": youtube_id,
        },
        "instagram": {"status": "failed"},
        "facebook": {"status": "published"},
    }
    (workdir / "script.json").write_text(json.dumps(script), encoding="utf-8")
    (workdir / "publish_state.json").write_text(json.dumps(state), encoding="utf-8")
    return workdir, final_video


def _forbidden(*args, **kwargs):
    raise AssertionError("A resumed Short must not generate or upload another video")


def test_partial_publication_resumes_saved_video_without_duplicate_youtube_upload(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    workdir, final_video = _pending_artifact("partial", "youtube-existing-id")
    monkeypatch.setattr(main, "load_config", lambda: {"upload": {"auto_upload": True}})
    monkeypatch.setattr(main, "get_next_topic", _forbidden)
    monkeypatch.setattr(main, "generate_script", _forbidden)
    monkeypatch.setattr(main, "refresh_learning_before_generation", _forbidden)
    monkeypatch.setattr(main, "upload_video", _forbidden)
    production_entry._patch_publish_resume(main)

    monkeypatch.setattr(main, "lock_next_topic", lambda script, topic, locked_topic=None: (script, locked_topic))
    validated = []
    social_calls = []
    recorded = []
    monkeypatch.setattr(main, "validate_final_video", lambda path: validated.append(path))
    monkeypatch.setattr(main, "_probe_video_metadata", lambda path: {})
    monkeypatch.setattr(main, "score_hook", lambda text: {"score": 1, "components": {}})
    monkeypatch.setattr(main, "publish_social_reels", lambda video, title, description, config, out: social_calls.append(video) or {})
    monkeypatch.setattr(main, "save_next_short", lambda topic: topic)
    monkeypatch.setattr(main, "commit_topic", lambda topic: True)
    monkeypatch.setattr(main, "record_topic", lambda **kwargs: recorded.append(kwargs))

    main.run(dry_run=False)

    assert validated == [str(final_video)]
    assert social_calls == [str(final_video)]
    assert recorded == [{
        "topic": "Why do mirrors reverse left and right",
        "title": "Why mirrors seem to reverse us",
        "video_id": "youtube-existing-id",
    }]
    saved = json.loads((workdir / "publish_state.json").read_text(encoding="utf-8"))
    assert saved["youtube"]["video_id"] == "youtube-existing-id"


def test_ambiguous_uploading_state_blocks_new_generation_and_upload(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _pending_artifact("uploading")
    monkeypatch.setattr(main, "load_config", lambda: {"upload": {"auto_upload": True}})
    monkeypatch.setattr(main, "get_next_topic", _forbidden)
    monkeypatch.setattr(main, "generate_script", _forbidden)
    monkeypatch.setattr(main, "upload_video", _forbidden)
    production_entry._patch_publish_resume(main)

    with pytest.raises(RuntimeError, match="manual reconciliation"):
        main.run(dry_run=False)


def test_topic_bookkeeping_retry_uses_completed_uploads(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    workdir, _ = _pending_artifact("partial", "youtube-existing-id")
    state_path = workdir / "publish_state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["topic_committed"] = False
    state_path.write_text(json.dumps(state), encoding="utf-8")

    for key in ("INSTAGRAM_USER_ID", "INSTAGRAM_ACCESS_TOKEN",
                "FACEBOOK_PAGE_ID", "FACEBOOK_PAGE_ACCESS_TOKEN"):
        monkeypatch.setenv(key, "test-credential")
    monkeypatch.setenv("SOCIAL_PUBLISH_STRICT", "true")
    monkeypatch.setattr(main, "load_config", lambda: {"upload": {"auto_upload": True}})
    monkeypatch.setattr(main, "get_next_topic", _forbidden)
    monkeypatch.setattr(main, "generate_script", _forbidden)
    monkeypatch.setattr(main, "refresh_learning_before_generation", _forbidden)
    monkeypatch.setattr(main, "upload_video", _forbidden)
    production_entry._patch_publish_resume(main)
    monkeypatch.setattr(main, "validate_topic_for_pipeline", lambda *args, **kwargs: True)
    monkeypatch.setattr(main, "validate_final_video", lambda path: None)
    monkeypatch.setattr(main, "_probe_video_metadata", lambda path: {})
    monkeypatch.setattr(main, "score_hook", lambda text: {"score": 1, "components": {}})
    monkeypatch.setattr(main, "publish_social_reels", social_publish.publish_social_reels)
    monkeypatch.setattr(social_publish, "prepare_social_video", lambda video, out, **kwargs: video)
    instagram_calls = []
    monkeypatch.setattr(social_publish, "_upload_instagram",
                        lambda *args: instagram_calls.append(1) or {"status": "published", "video_id": "ig-existing-id"})
    monkeypatch.setattr(social_publish, "_upload_facebook", _forbidden)
    monkeypatch.setattr(main, "save_next_short", lambda topic: topic)
    commit_calls = []
    def commit_once_then_succeed(topic):
        commit_calls.append(topic)
        if len(commit_calls) == 1:
            raise RuntimeError("topic write failed")
        return True
    monkeypatch.setattr(main, "commit_topic", commit_once_then_succeed)
    monkeypatch.setattr(main, "record_topic", lambda **kwargs: None)

    with pytest.raises(RuntimeError, match="topic write failed"):
        main.run(dry_run=False)
    incomplete = json.loads(state_path.read_text(encoding="utf-8"))
    assert incomplete["status"] == "uploaded"
    assert incomplete["topic_committed"] is False
    assert incomplete["instagram"]["status"] == "published"
    assert incomplete["facebook"]["status"] == "published"
    assert main._find_pending_resume() is not None

    main.run(dry_run=False)
    completed = json.loads(state_path.read_text(encoding="utf-8"))
    assert completed["topic_committed"] is True
    assert completed["instagram"]["status"] == "published"
    assert completed["facebook"]["status"] == "published"
    assert instagram_calls == [1]
    assert len(commit_calls) == 2
    assert main._find_pending_resume() is None


def test_legacy_completed_artifact_is_not_resumed(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    workdir, _ = _pending_artifact("uploaded", "youtube-existing-id")
    state_path = workdir / "publish_state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["instagram"] = {"status": "published", "video_id": "ig-existing-id"}
    state_path.write_text(json.dumps(state), encoding="utf-8")
    production_entry._patch_publish_resume(main)
    assert main._find_pending_resume() is None
