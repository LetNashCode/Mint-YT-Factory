"""Mint-YT-Factory production pipeline."""
from __future__ import annotations
import argparse, json, os, re, time, yaml, subprocess
from topics import get_next_topic, save_next_short, commit_topic, validate_topic_for_pipeline, _generate_topic, _read_used, _PENDING_PREFIX, reserve_next_short
from generate_script import generate_script
from tts import synthesize_script
from stock_media_resilient import generate_media
from music import download_music
from sfx import generate_sfx
from assemble import assemble_video
from upload_youtube import upload_video
from pathlib import Path
from social_publish import publish_social_reels
from validate_video import validate_final_video
from learning_context import load_learning_context
from learning_engine import refresh_playbook, get_playbook, score_candidate_topic, select_creative_strategy
from topic_history import record_topic
from publish_short_intelligence import score_hook

CONTINUATION_MANIFEST = "continuation_state.json"
EXPECTED_UPLOAD_BITRATE_MBPS = 100.0
MIN_UPLOAD_BITRATE_MBPS = 80.0
EXPECTED_UPLOAD_RESOLUTION = (2160, 3840)
EXPECTED_UPLOAD_FPS = 60
MAX_SCRIPT_ATTEMPTS = 4
MAX_TRANSIENT_GEMINI_RETRIES = 8


def load_config():
    with open("config.yaml", "r", encoding="utf-8") as handle:
        config = yaml.safe_load(handle)
    if not isinstance(config, dict): raise RuntimeError("config.yaml is invalid.")
    return config

def save_json(data, path):
    directory = os.path.dirname(path)
    if directory: os.makedirs(directory, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle: json.dump(data, handle, indent=2, ensure_ascii=False)

def _probe_video_metadata(video_path):
    """Read actual rendered duration and dimensions for the performance record."""
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "error", "-show_entries",
                "format=duration:stream=codec_type,width,height",
                "-of", "json", str(video_path),
            ],
            check=True, capture_output=True, text=True, timeout=15,
        )
        payload = json.loads(result.stdout or "{}")
        video_stream = next(
            (stream for stream in payload.get("streams", []) if stream.get("codec_type") == "video"),
            {},
        )
        duration = float((payload.get("format") or {}).get("duration") or 0)
        width, height = int(video_stream.get("width") or 0), int(video_stream.get("height") or 0)
        return {
            "actual_duration_seconds": round(duration, 2) if duration else None,
            "video_width": width or None,
            "video_height": height or None,
            "resolution": f"{width}x{height}" if width and height else "",
        }
    except Exception as error:
        print(f"⚠️ Could not record rendered video properties: {type(error).__name__}: {error}")
        return {}

def _normalise_topic_text(value): return re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).strip()
def _word_count(value): return len(re.findall(r"\b[\w'-]+\b", str(value or "")))
def _split_sentences(text): return [p.strip() for p in re.split(r"(?<=[.!?])\s+", str(text or "").strip()) if p.strip()]
_BANNED_BRIDGE_PATTERNS=(r"^(?:and\s+)?next\b",r"^then\s+comes\b",r"^coming\s+next\b",r"^up\s+next\b",r"^stay\s+tuned\b",r"^part\s+2\b",r"^have\s+you\s+ever\s+wondered\b",r"^ever\s+wondered\b",r"^wonder\s+why\b",r"^curious\s+(?:why|how|what)\b")
def _is_canned_bridge(sentence): return any(re.search(pattern,str(sentence or "").strip(),re.I) for pattern in _BANNED_BRIDGE_PATTERNS)
def _content_words(value):
    stop={"why","what","when","where","how","does","do","did","is","are","the","and","that","this","with","from","into","your","about"}
    return {w for w in re.findall(r"[a-z0-9]+",str(value or "").lower()) if len(w)>=4 and w not in stop}
def _bridge_matches_topic(bridge,topic): return bool(_content_words(topic)&_content_words(bridge)) if _content_words(topic) else True

def _generate_natural_bridge(current_topic,next_topic):
    """Create a varied spoken handoff; rotate tease mechanisms using creative memory."""
    current=str(current_topic or "").strip().rstrip(".!?")
    nxt=str(next_topic or "").strip().rstrip(".!?")
    if not nxt: raise RuntimeError("Continuation topic is empty.")
    try:
        from creative_memory import choose_tease_type
        tease_type=choose_tease_type(current,nxt)
    except Exception:
        tease_type="curiosity_connection"
    variants={
        "curiosity_connection": f"And once you know that, there's another everyday mystery hiding in plain sight: {nxt}?",
        "unexpected_consequence": f"But that isn't the only strange consequence. Wait until you see what happens with {nxt}.",
        "pattern_connection": f"And here's where it gets even stranger: the same idea shows up in {nxt}.",
        "challenge": f"Next time you see this, test yourself with one more mystery: {nxt}.",
        "observation_prompt": f"Keep an eye out for this one too—you've probably noticed it without realizing why: {nxt}?",
        "hidden_connection": f"There's a completely different everyday thing hiding the same kind of trick: {nxt}.",
        "unanswered_question": f"Okay, but that leaves one question worth chasing next: {nxt}?",
        "contrast": f"If that surprised you, the opposite happens for a very different reason: {nxt}.",
        "everyday_reveal": f"And there's another ordinary thing with an equally strange explanation: {nxt}.",
        "mystery_escalation": f"One mystery down. The next one gets even harder to explain: {nxt}?",
    }
    return variants.get(tease_type,variants["curiosity_connection"]),tease_type
def _lock_canonical_topic(script,current_topic,locked_topic=None):
    used=[str(current_topic)]; used.extend(x for x in _read_used() if not str(x).startswith(_PENDING_PREFIX))
    candidate=str(locked_topic or (script.get("next_short") or {}).get("topic","")).strip()
    if locked_topic:
        # reserve_next_short() is the authoritative validation point. Once it
        # creates the pending reservation, the successor remains metadata-only;
        # re-running novelty validation here can reject or replace a perfectly
        # valid reserved successor and break deterministic topic chaining.
        candidate=str(locked_topic).strip()
        if not validate_topic_for_pipeline(candidate,used=used,check_duplicate=False):
            raise RuntimeError(f"Reserved continuation topic failed basic pipeline validation: {candidate!r}")
    elif not validate_topic_for_pipeline(candidate,used=used,check_duplicate=True):
        candidate=_generate_topic(used); print("🛠️ Repaired invalid next_short.topic with topic engine: "+candidate)
    if _word_count(candidate)>7: raise RuntimeError("Generated next topic is too long for continuation metadata: "+candidate)
    script.setdefault("next_short",{})["topic"]=candidate; return candidate

def _strip_future_continuations_from_prior_scenes(script, future_topics):
    """Remove any model-authored future-topic handoff from the six spoken scenes."""
    topic_keys = [_normalise_topic_text(x) for x in (future_topics or []) if _normalise_topic_text(x)]
    teaser_patterns = (
        r"^and\s+once\s+you\s+know\s+that\b",
        r"^but\s+(?:that|this)\s+(?:isn't|is not)\s+the\s+only\b",
        r"^there(?:'s|\s+is)\s+another\b",
        r"^there(?:'s|\s+is)\s+a\s+(?:completely\s+different|different|another)\b",
        r"^one\s+mystery\s+down\b",
        r"^next\s+time\s+you\b",
        r"^next\s+(?:comes|up|is|one|mystery|question)\b",
        r"^keep\s+an\s+eye\s+out\s+for\s+this\s+one\b",
        r"^if\s+that\s+surprised\s+you\b",
        r"^okay,?\s+but\s+that\s+leaves\b",
        r"^one\s+more\s+mystery\b",
        r"^another\s+(?:everyday|ordinary)\s+(?:mystery|thing)\b",
        r"^the\s+same\s+(?:idea|trick)\s+(?:shows\s+up|appears)\s+in\b",
        r"^wait\s+until\s+you\s+see\s+what\s+happens\s+with\b",
        r"^up\s+next\b",
        r"^coming\s+next\b",
        r"^stay\s+tuned\b",
        r"^part\s+2\b",
    )
    removed = 0
    for scene in (script.get("scene_plan") or []):
        narration = str(scene.get("narration") or "").strip()
        if not narration:
            continue
        kept = []
        for sentence in _split_sentences(narration):
            normalized = _normalise_topic_text(sentence)
            exact_future_topic = any(key and key in normalized for key in topic_keys)
            sentence_words = _content_words(sentence)
            topic_overlap = any(
                len(sentence_words & _content_words(topic)) >= 2
                for topic in (future_topics or [])
                if _content_words(topic)
            )
            teaser = any(re.search(pattern, sentence, re.I) for pattern in teaser_patterns)
            if exact_future_topic or topic_overlap or teaser:
                removed += 1
                print("🧹 Removed future-topic continuation from six-scene Publish narration: " + sentence)
            else:
                kept.append(sentence)
        scene["narration"] = " ".join(kept).strip()
        scene["subtitle_text"] = scene["narration"]
    if removed:
        print(f"🧹 Removed {removed} future-topic continuation sentence(s) from six-scene story")
    return removed

def lock_next_topic(script,current_topic,locked_topic=None,stale_topics=None):
    """Lock the successor as metadata only; Publish has no spoken continuation scene."""
    previous=str((script.get("next_short") or {}).get("topic") or "").strip()
    stale_topics=[str(x).strip() for x in (stale_topics or []) if str(x).strip()]
    canonical=_lock_canonical_topic(script,current_topic,locked_topic=locked_topic)
    cleanup_topics=list(dict.fromkeys(
        ([previous] if _normalise_topic_text(previous) and _normalise_topic_text(previous) != _normalise_topic_text(current_topic) else [])
        + stale_topics + [canonical]
    ))
    _strip_future_continuations_from_prior_scenes(script, cleanup_topics)
    scenes=script.get("scene_plan") or []
    if len(scenes) != 6:
        raise RuntimeError(f"Publish Short requires exactly 6 scenes, got {len(scenes)}.")
    # The final scene is the complete current-topic payoff. No future topic is
    # spoken and no continuation bridge is inserted.
    script.pop("tease_type", None)
    if isinstance(script.get("next_short"), dict):
        script["next_short"].pop("teaser", None)
    print("🔒 Canonical next topic stored as metadata only: "+canonical)
    return script,canonical



def _find_pending_resume():
    """Compatibility hook for production_entry's cross-run resume patch.

    The current Publish pipeline does not own resume discovery in main.py;
    production_entry installs the authoritative implementation at runtime.
    """
    return None

def refresh_learning_before_generation():
    print("=" * 80)
    print("📊 REFRESHING CHANNEL LEARNING")
    print("=" * 80)
    try:
        playbook = refresh_playbook()
        print(
            f"🧠 Learning playbook refreshed: "
            f"{playbook.get('video_count', 0)} videos | "
            f"learning_ready={playbook.get('learning_ready', False)}"
        )
    except Exception as error:
        print(f"⚠️ Learning refresh unavailable: {type(error).__name__}: {error}")


def _publish_rendered_short(script, topic, next_topic, workdir, final_video, config):
    """Publish a validated render and commit its topic after all destinations finish."""
    if not config.get("upload", {}).get("auto_upload", False):
        print("⚠️ AUTO UPLOAD DISABLED — topic remains uncommitted.")
        return

    print("=" * 80)
    print("🚀 UPLOADING SHORT")
    print("=" * 80)

    title = str(script.get("title") or topic).strip()[:100]
    description = str(
        script.get("description")
        or f"A quick look at {topic} and the everyday mystery behind it."
    ).strip()[:4500]
    tags = script.get("tags", [])
    if not isinstance(tags, list):
        tags = []

    upload_result = upload_video(
        final_video,
        title,
        description,
        config,
    )
    print(f"✅ Upload completed: {upload_result}")

    # Persist the successful YouTube upload before contacting Meta so a failed
    # social publish can be resumed from the existing Publish Shorts artifact.
    youtube_video_id = str(upload_result or "").strip()
    publish_state_path = os.path.join(workdir, "publish_state.json")
    try:
        with open(publish_state_path, "r", encoding="utf-8") as handle:
            publish_state = json.load(handle)
        if not isinstance(publish_state, dict):
            publish_state = {}
    except (OSError, ValueError):
        publish_state = {}
    first_scene = (script.get("scene_plan") or [{}])[0]
    hook_text = str(first_scene.get("narration") or "").strip()
    hook_quality = score_hook(hook_text)
    scene_narration = " ".join(
        str(scene.get("narration") or "").strip()
        for scene in (script.get("scene_plan") or [])
    ).strip()
    performance_metadata = {
        **_probe_video_metadata(final_video),
        "workflow": "publish",
        "hook_text": hook_text,
        "hook_type": str(script.get("hook_type") or ""),
        "hook_score": hook_quality.get("score"),
        "hook_score_components": hook_quality.get("components", {}),
        "script_word_count": _word_count(scene_narration),
        "planned_duration_seconds": sum(int(scene.get("duration_seconds") or 0) for scene in (script.get("scene_plan") or [])) or 38,
        "creative_strategy": str((script.get("learning_experiment") if isinstance(script.get("learning_experiment"), dict) else {}).get("strategy_id") or ""),
        "published_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    publish_state.update({
        "video_id": youtube_video_id,
        "uploaded": True,
        "status": "partial",
        "topic_committed": False,
        "topic": topic,
        "title": title,
        "performance_metadata": performance_metadata,
    })
    publish_state["youtube"] = {
        "status": "published", "enabled": True, "video_id": youtube_video_id,
    }
    # Preserve any already-published Instagram/Facebook statuses when resuming.
    save_json(publish_state, publish_state_path)
    social_result = publish_social_reels(final_video, title, description, config, workdir)
    print("📣 Meta publication summary: " + json.dumps(social_result, ensure_ascii=False))

    print("=" * 80)
    print("🔗 SAVING NEXT SHORT")
    print("=" * 80)

    queued_topic = save_next_short(next_topic)
    if not queued_topic:
        raise RuntimeError("Upload succeeded but next_short could not be saved.")

    if _normalise_topic_text(queued_topic) != _normalise_topic_text(next_topic):
        raise RuntimeError(
            f"CONTINUATION INTEGRITY FAILURE: "
            f"locked={next_topic!r}, queued={queued_topic!r}"
        )

    print(f"✅ Next Short queued: {queued_topic}")

    print("=" * 80)
    print("📌 COMMITTING CURRENT TOPIC")
    print("=" * 80)

    committed = commit_topic(topic)
    if committed is False:
        raise RuntimeError(
            "Upload succeeded but current topic could not be committed."
        )

    # Publication is complete only after the continuation and current topic
    # have both been saved. A failed write remains resumable from the artifact.
    try:
        with open(publish_state_path, "r", encoding="utf-8") as handle:
            publish_state = json.load(handle)
        if not isinstance(publish_state, dict):
            raise ValueError("Invalid publication state")
    except (OSError, ValueError) as error:
        raise RuntimeError("Could not reload publication state after social uploads.") from error
    publish_state["topic_committed"] = True
    save_json(publish_state, publish_state_path)

    try:
        record_topic(
            topic=topic,
            title=title,
            video_id=str(upload_result or ""),
        )
    except Exception as error:
        print(f"⚠️ Topic-history bookkeeping skipped: {type(error).__name__}: {error}")

    print("=" * 80)
    print("🎉 PUBLISH SHORTS COMPLETE")
    print("=" * 80)
    print(f"Published: {topic}")
    print(f"Next run: {next_topic}")


def run(dry_run=False):
    """Authoritative Publish Shorts production entry point.

    production_entry.py installs the quality, topic, media, TTS, resume and
    publication guards around this function before invoking it.
    """
    config = load_config()

    print("=" * 80)
    print("🚀 MINT-YT-FACTORY — PUBLISH SHORTS")
    print("=" * 80)

    if not dry_run:
        pending = _find_pending_resume()
        if pending is not None:
            workdir, final_video, script, state = pending
            if not isinstance(script, dict) or not isinstance(state, dict):
                raise RuntimeError("Pending Publish Short has invalid script or state.")
            workdir, final_video = Path(workdir), Path(final_video)
            if final_video.name != "final.mp4" or final_video.parent.resolve() != workdir.resolve() or not final_video.is_file():
                raise RuntimeError("Pending Publish Short has no valid final.mp4 in its workdir.")
            topic = str(script.get("topic") or "").strip()
            next_topic = str((script.get("next_short") or {}).get("topic") or "").strip()
            if not topic or not next_topic:
                raise RuntimeError("Pending Publish Short is missing its topic or locked successor.")
            state_topic = str(state.get("topic") or "").strip()
            if state_topic and _normalise_topic_text(state_topic) != _normalise_topic_text(topic):
                raise RuntimeError("Pending Publish Short topic disagrees with its publication state.")
            status = str(state.get("status") or "").lower()
            youtube = state.get("youtube") or {}
            youtube_id = str(youtube.get("video_id") or state.get("video_id") or "").strip()
            youtube_published = str(youtube.get("status") or "").lower() == "published" and bool(youtube_id)
            topic_commit_pending = status == "uploaded" and state.get("topic_committed") is False
            if status not in {"ready_for_upload", "partial", "uploading"} and not topic_commit_pending:
                raise RuntimeError(f"Pending Publish Short has unsupported state: {status!r}")
            if youtube_id and not youtube_published:
                raise RuntimeError("Pending Publish Short has an ambiguous YouTube ID; manual reconciliation is required.")
            if status != "ready_for_upload" and not youtube_published:
                raise RuntimeError("Pending Publish Short upload status is ambiguous; manual reconciliation is required.")
            if not config.get("upload", {}).get("auto_upload", False):
                raise RuntimeError("Pending Publish Short cannot resume while auto upload is disabled.")
            if not validate_topic_for_pipeline(next_topic, used=[topic], check_duplicate=False):
                raise RuntimeError("Pending Publish Short has an invalid locked successor.")
            print(f"♻️ Resuming saved Publish Short: {workdir} | YouTube: {youtube_id or 'pending'}")
            validate_final_video(str(final_video))
            _publish_rendered_short(script, topic, next_topic, str(workdir), str(final_video), config)
            return

    refresh_learning_before_generation()

    topic = get_next_topic()
    if not topic:
        raise RuntimeError("No topic available.")

    print(f"🎯 CURRENT TOPIC: {topic}")

    learning_context = ""
    try:
        learning_context = load_learning_context()
        if learning_context:
            print("🧠 Channel learning context loaded.")
    except Exception as error:
        print(f"⚠️ Learning context unavailable: {type(error).__name__}: {error}")
    try:
        from retention_learning import build_retention_guidance
        retention_context = build_retention_guidance("publish")
        learning_context = (learning_context + "\n\n" if learning_context else "") + retention_context
        print("🧠 Retention evidence attached to Publish Shorts prompt.")
    except Exception as error:
        print(f"⚠️ Retention guidance unavailable: {type(error).__name__}: {error}")

    print("=" * 80)
    print("✍️ GENERATING PUBLISH SHORT SCRIPT")
    print("=" * 80)

    script = generate_script(
        topic,
        config,
        None,
        extra_feedback=learning_context,
    )

    script, next_topic = lock_next_topic(script, topic)

    script["topic"] = topic

    workdir = os.path.join("output", str(int(time.time())))
    os.makedirs(workdir, exist_ok=True)
    save_json(script, os.path.join(workdir, "script.json"))

    print(f"💾 Script saved: {workdir}/script.json")
    print(f"🔒 Next topic locked as metadata: {next_topic}")

    if dry_run:
        print("✅ DRY RUN COMPLETE")
        return

    print("=" * 80)
    print("🎙️ GENERATING NARRATION")
    print("=" * 80)
    audio = synthesize_script(
        script,
        config,
        os.path.join(workdir, "audio"),
    )

    print("=" * 80)
    print("🎬 GENERATING STOCK MEDIA")
    print("=" * 80)
    media = generate_media(
        script,
        os.path.join(workdir, "media"),
        config,
    )

    print("=" * 80)
    print("🎵 SELECTING MUSIC")
    print("=" * 80)
    music = download_music(script, workdir)

    print("=" * 80)
    print("💥 GENERATING SFX")
    print("=" * 80)
    sfx = generate_sfx(
        script,
        os.path.join(workdir, "sfx"),
    )

    save_json(script, os.path.join(workdir, "script.json"))

    final_video = os.path.join(workdir, "final.mp4")

    print("=" * 80)
    print("🎬 ASSEMBLING SHORT")
    print("=" * 80)
    assemble_video(
        script,
        audio,
        media,
        music,
        sfx,
        config,
        final_video,
    )

    if not os.path.exists(final_video):
        raise RuntimeError("Final video was not created.")

    print(f"✅ Video created: {final_video}")

    print("=" * 80)
    print("🔍 VALIDATING FINAL VIDEO")
    print("=" * 80)
    validate_final_video(final_video)

    _publish_rendered_short(script, topic, next_topic, workdir, final_video, config)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    run(dry_run=args.dry_run)
