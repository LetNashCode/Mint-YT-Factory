"""Production entrypoint for Mint-YT-Factory."""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

from runtime_overrides import patch_continuation, patch_tts_result
from quality_overrides import patch_story_quality
from story_quality_gate import patch_story_generation

MIN_NARRATION_SECONDS = 35.0
MAX_NARRATION_SECONDS = 44.95
MAX_SHORT_TTS_REGEN = 5
COMPLETED_PUBLICATIONS = Path("completed_publications.json")


def _topic_subject_terms(topic):
    """Extract the concrete subject words that must stay visible in stock media."""
    text = re.sub(r"^\s*(why|how)\s+(does|do|did|is|are)\s+", "", str(topic or "").lower())
    text = re.sub(r"^\s*(why|how)\s+", "", text)
    stop = set(
        "a an the and or but with from into under over your you they their make makes made get gets getting got go goes going move moves moving happen happens because really actually will can could should would not no never simply just being used use using action outdoors indoors".split()
    )
    words = [w for w in re.findall(r"[a-z]{3,}", text) if w not in stop]
    return words[:3]


def _patch_topic_retirement_guard():
    """Make the retired onion topic impossible to re-enter through any topic path."""
    import topics

    original = topics._is_everyday_topic
    if getattr(original, "_mint_retirement_guard", False):
        return

    def guarded(value):
        text = str(value or "").lower()
        if re.search(r"\bonions?\b", text):
            return False
        return original(value)

    guarded._mint_retirement_guard = True
    topics._is_everyday_topic = guarded
    topics._RETIRED_TOPIC_KEYS.update(
        {
            "why do onions make you cry",
            "why does onion make you cry",
            "why do onions make your eyes water",
            "why does onion make your eyes water",
            "why do ice cube crack when you pour warm water on them",
            "why do ice cubes crack when you pour warm water on them",
        }
    )
    print("🛡️ Retired-topic guard: onion + unwanted ice-cube continuation topics permanently blocked")


def _patch_script_topic_coherence(main):
    """Reject model topic bleed before narration can reach TTS or captions."""
    original = main.generate_script
    if getattr(original, "_mint_topic_coherence_guard", False):
        return

    def guarded(topic, config, research=None, extra_feedback=""):
        result = original(topic, config, research, extra_feedback=extra_feedback)
        current = str(topic or "").strip()
        current_terms = set(_topic_subject_terms(current))
        retired_terms = {"onion", "onions"}

        narration_parts = []
        for scene in result.get("scene_plan") or []:
            if isinstance(scene, dict):
                narration_parts.append(str(scene.get("narration") or ""))
                for visual in scene.get("visuals") or []:
                    if isinstance(visual, dict):
                        narration_parts.extend(
                            str(visual.get(k) or "")
                            for k in ("spoken_line", "visual_focus", "visual_action", "image_prompt")
                        )
                        narration_parts.extend(str(x) for x in visual.get("must_show") or [])
        blob = " ".join(narration_parts).lower()
        if not any(term in current_terms for term in retired_terms) and re.search(r"\bonions?\b", blob):
            raise RuntimeError(
                f"Topic coherence gate rejected unrelated retired subject in generated Short: {current!r}"
            )
        result["topic"] = current
        return result

    guarded._mint_topic_coherence_guard = True
    main.generate_script = guarded
    print("🛡️ Script topic-coherence gate: ENABLED")


def _patch_stock_media_quality():
    """Hard-lock stock selection to the current topic and correct Vision indexing."""
    import stock_search

    if getattr(stock_search.generate_media, "_mint_topic_media_guard", False):
        return

    original_generate = stock_search.generate_media
    original_direct = stock_search.direct

    def generate_media(script, output_dir, config, gim=None):
        stock_search._mint_active_topic_terms = _topic_subject_terms(script.get("topic", ""))
        stock_search._mint_active_topic = str(script.get("topic", "")).strip()
        try:
            return original_generate(script, output_dir, config, gim=gim)
        finally:
            stock_search._mint_active_topic_terms = []
            stock_search._mint_active_topic = ""

    def direct(scene_no, shot_no, scene, visual, failed_queries=None, round_no=1, story_script=None):
        # Keep this compatibility wrapper signature aligned with stock_search.direct.
        # Recovery rounds now pass story_script so the director can preserve
        # scene-specific story context while generating fresh queries.
        result = original_direct(
            scene_no,
            shot_no,
            scene,
            visual,
            failed_queries=failed_queries,
            round_no=round_no,
            story_script=story_script,
        )
        topic_terms = list(getattr(stock_search, "_mint_active_topic_terms", []))
        if topic_terms:
            result["topic_terms"] = topic_terms
            anchors = list(result.get("anchor_terms") or [])
            for term in reversed(topic_terms):
                if term not in anchors:
                    anchors.insert(0, term)
            result["anchor_terms"] = anchors[:10]
            ladder = []
            topic_phrase = " ".join(topic_terms[:2])
            # Stock libraries index the concrete physical subject better than editorial mechanics.
            physical_subject = "mirror" if any(t in {"mirror", "mirrors"} for t in topic_terms) else topic_phrase

            aliases = {
                "tape": {"tape", "adhesive", "packing", "masking", "duct", "sealing", "taping"},
                "adhesive": {"adhesive", "tape", "taping", "sealing"},
                "car": {"car", "vehicle", "automobile"},
                "phone": {"phone", "smartphone", "mobile", "cellphone"},
                "finger": {"finger", "fingers", "hand", "hands", "fingertip", "fingertips"},
                "fingers": {"finger", "fingers", "hand", "hands", "fingertip", "fingertips"},
                "wrinkle": {"wrinkle", "wrinkles", "wrinkled", "wrinkling", "pruney", "prune", "shrivel", "shriveled", "shrinkage", "skin folds"},
                "wrinkles": {"wrinkle", "wrinkles", "wrinkled", "wrinkling", "pruney", "prune", "shrivel", "shriveled", "shrinkage", "skin folds"},
                "water": {"water", "wet", "liquid", "moisture", "soaking", "submerged", "bath", "bathing"},
                "mirror": {"mirror", "mirrors", "reflection", "reflective", "looking glass"},
                "mirrors": {"mirror", "mirrors", "reflection", "reflective", "looking glass"},
                "flip": {"flip", "flips", "flipped", "reversal", "reverse", "reversed", "left right", "left-right", "sideways"},
                "damp": {"damp", "wet", "moist", "moisture"},
                "towel": {"towel", "towels", "bath towel", "bathroom towel", "cloth", "fabric", "laundry"},
                "towels": {"towel", "towels", "bath towel", "bathroom towel", "cloth", "fabric", "laundry"},
                "smell": {"smell", "smells", "odor", "odour", "scent", "musty"},
                "musty": {"musty", "odor", "odour", "smell", "scent"},
                "skin": {"skin", "body", "face", "hands"},
                "bacteria": {"bacteria", "microbes", "microorganisms", "germs"},
            }
            topic_vocab = set()
            for term in topic_terms:
                term = str(term).strip().lower()
                topic_vocab.add(term)
                topic_vocab.update(aliases.get(term, {term}))

            # Topic lock must mean "same physical subject", not "literal topic words only".
            # Stock libraries routinely use synonyms (wet -> damp, cloth -> towel, odor -> smell),
            # while scene-specific queries may add camera-visible details such as bathroom, laundry,
            # steam, skin, or bacteria. Preserve those queries when they still carry topic evidence.
            topic_vocab_expanded = set(topic_vocab)
            for term in list(topic_vocab):
                topic_vocab_expanded.update(aliases.get(term, {term}))

            anchor_words = set(
                w for w in re.findall(r"[a-z0-9]+", " ".join(str(x) for x in (result.get("anchor_terms") or [])))
                if len(w) >= 3
            )

            def query_has_topic_evidence(query):
                words = set(re.findall(r"[a-z0-9]+", str(query or "").lower()))
                return bool(words & topic_vocab_expanded)

            # Only topic-bearing Gemini queries are allowed to occupy the primary
            # ladder. Anchor-only queries such as "roll packing" are useful hints,
            # but are NOT sufficient evidence for the current physical subject.
            topic_ladder = []
            anchor_ladder = []
            for entry in result.get("search_ladder") or []:
                query = str(entry.get("query") or "").strip().lower()
                if not query:
                    continue
                if query_has_topic_evidence(query):
                    topic_ladder.append(entry)
                elif bool(set(re.findall(r"[a-z0-9]+", query)) & anchor_words):
                    anchor_ladder.append(entry)

            # Deterministic recovery ladder. Never inject unrelated vocabulary such
            # as "cracks/pavement/weeds" into an arbitrary topic; recovery terms come
            # from the actual scene's camera-visible anchors.
            anchors = [
                str(term).strip().lower()
                for term in (result.get("anchor_terms") or [])
                if str(term).strip()
            ]
            recovery_terms = []
            ignored_recovery = {
                "the", "and", "with", "from", "into", "that", "this", "there",
                "not", "no", "never", "simply", "just", "being", "used", "use", "using",
                "has", "have", "had", "being", "used", "real", "life", "show",
                "shows", "scene", "shot", "visual", "focus", "action", "camera",
                "same", "thing", "object", "ordinary", "only", "current",
            }
            for term in anchors:
                term = str(term).strip().lower()
                if (
                    term
                    and term not in topic_vocab_expanded
                    and term not in ignored_recovery
                    and len(term) >= 4
                    and term not in recovery_terms
                ):
                    recovery_terms.append(term)
            recovery_terms = recovery_terms[:6]

            # Start with topic-bearing Gemini queries, then deterministic
            # topic+scene queries. This guarantees that a quota outage cannot
            # replace a valid topic with an anchor-only query.
            ladder = []
            existing = set()

            def add_entry(entry):
                query = " ".join(str(entry.get("query") or "").lower().split())
                if not query or query in existing or not 1 <= len(query.split()) <= 7:
                    return
                ladder.append({"query": query, "strategy": entry.get("strategy", "topic-lock")})
                existing.add(query)

            for entry in topic_ladder:
                add_entry(entry)

            deterministic_queries = [
                topic_phrase,
                f"{topic_phrase} close up",
            ]
            for term in recovery_terms:
                deterministic_queries.extend(
                    [
                        f"{topic_phrase} {term}",
                        f"{topic_phrase} {term} hands",
                    ]
                )

            # Add a few semantic topic variants when they are genuinely part of
            # this topic's vocabulary. Do not use unrelated generic suffixes.
            semantic_suffixes = []
            for term in sorted(topic_vocab_expanded):
                if term in topic_terms:
                    continue
                if term not in semantic_suffixes and len(term.split()) <= 3:
                    semantic_suffixes.append(term)
            for suffix in semantic_suffixes[:4]:
                deterministic_queries.append(f"{topic_phrase} {suffix}")

            # Broaden only within the current physical subject. Stock libraries
            # often index the same concept with different everyday wording.
            # Mirrors are commonly tagged as reflection/looking-glass/left-right
            # demonstrations rather than "flip horizontally", so add bounded
            # semantic combinations before anchor-only fallbacks.
            if any(t in topic_vocab_expanded for t in {"mirror", "mirrors", "reflection"}):
                mirror_queries = (
                    "mirror reflection",
                    "mirror looking glass",
                    "mirror reflection person",
                    "mirror left right",
                    "mirror left right hands",
                    "mirror reversed reflection",
                    "mirror reversal",
                    "person looking in mirror",
                    "person facing mirror",
                    "woman looking in mirror",
                    "man looking in mirror",
                    "person mirror reflection",
                    "bathroom mirror person",
                    "bedroom mirror person",
                    "mirror selfie",
                    "checking reflection mirror",
                    "looking at mirror",
                    "mirror demonstration",
                    "mirror reflection face",
                    "mirror reflection hands",
                )
                deterministic_queries.extend(mirror_queries)

            # Fingers are commonly indexed as "pruney fingers", "wrinkled hands",
            # or "fingers soaking in water" rather than the editorial title.
            if any(t in topic_vocab_expanded for t in {"finger", "fingers", "fingertip", "fingertips"}):
                for body in ("fingers", "hands", "fingertips"):
                    for condition in ("wrinkled", "pruney", "wrinkling", "skin folds", "soaking", "wet", "water"):
                        if condition in topic_vocab_expanded:
                            deterministic_queries.append(f"{body} {condition}")
                            deterministic_queries.append(f"{body} {condition} water")

            for query in deterministic_queries:
                query = " ".join(query.split())
                if 1 <= len(query.split()) <= 7 and query not in existing:
                    ladder.append({"query": query, "strategy": "topic-recovery"})
                    existing.add(query)

            # Build a bounded reserve of topic-locked query families. Recovery
            # rounds must not recycle the same eight queries: a search miss is
            # only useful if the next round explores a genuinely different
            # stock-library vocabulary family.
            contextual_suffixes = (
                "real person", "person", "hands", "face", "close up",
                "demonstration", "experiment", "example", "indoors",
                "bathroom", "home", "everyday", "object", "detail",
                "side view", "front view", "natural", "real life",
                "looking", "standing", "holding", "touching", "using",
                "reflection", "glass", "surface", "visual",
            )
            semantic_bases = []
            for term in sorted(topic_vocab_expanded):
                clean = " ".join(str(term).split())
                if clean and clean not in topic_terms and len(clean.split()) <= 3:
                    semantic_bases.append(clean)
            # Prefer the editorial topic phrase, then semantic physical-subject
            # phrases. Keep this deterministic so retries remain reproducible.
            base_phrases = [physical_subject, topic_phrase]
            for base in semantic_bases[:8]:
                base_phrases.append(f"{base}")
            for base in base_phrases:
                for suffix in contextual_suffixes:
                    query = f"{base} {suffix}".strip()
                    query = " ".join(query.split())
                    if 1 <= len(query.split()) <= 7 and query not in existing:
                        ladder.append({"query": query, "strategy": "topic-recovery-variant"})
                        existing.add(query)

            # Anchor-only Gemini queries are a last resort and must be prefixed
            # with the actual topic so they cannot drift into unrelated searches.
            for entry in anchor_ladder:
                query = " ".join(str(entry.get("query") or "").lower().split())
                if query and query not in existing:
                    prefixed = f"{topic_phrase} {query}"
                    if len(prefixed.split()) <= 7:
                        add_entry({"query": prefixed, "strategy": "scene-variation-locked"})
                if len(ladder) >= 48:
                    break

            # Exclude queries already attempted by earlier rounds, then select a
            # different contiguous family for each recovery round. This prevents
            # the old failure mode where rounds 2-4 returned the exact same ladder
            # and stock_search exhausted four rounds without issuing new searches.
            failed = {
                " ".join(str(q).lower().split())
                for q in (failed_queries or [])
                if str(q).strip()
            }
            available = [entry for entry in ladder if entry["query"] not in failed]
            if round_no > 1:
                # Each recovery round gets a disjoint slice first. Only after the
                # pool is exhausted may it wrap. This makes "fresh recovery"
                # materially different instead of merely reordered.
                block_size = 8
                start = (round_no - 1) * block_size
                if start < len(available):
                    available = available[start:start + block_size]
                else:
                    # Keep the bounded retry useful even for unusually small
                    # topic pools: derive additional combinations from the topic
                    # vocabulary and scene anchors instead of repeating the same
                    # failed ladder.
                    tail = []
                    for base in base_phrases:
                        for suffix in ("person", "hands", "face", "reflection", "demonstration", "experiment", "surface", "glass"):
                            q = " ".join(f"{base} {suffix}".split())
                            if q not in failed and q not in existing and len(q.split()) <= 7:
                                tail.append({"query": q, "strategy": "topic-recovery-expansion"})
                    available = tail[:block_size]
            result["search_ladder"] = available[:8]
        return result

    def deterministic_score(d, item, provider, video, query):
        # Vision can be temporarily unavailable (for example after a Gemini
        # quota response). The metadata fallback must still find semantically
        # relevant stock instead of requiring the exact literal topic word.
        hay = " ".join(
            [
                str(item.get("alt", "")),
                str(item.get("description", "")),
                str(item.get("tags", "")),
                str(item.get("url", "")),
            ]
        ).lower()
        query_text = str(query or "").lower()
        topic_terms = list(getattr(stock_search, "_mint_active_topic_terms", []))
        anchors = list(d.get("anchor_terms") or [])

        # Common stock-library vocabulary can differ from the topic wording.
        # Keep this deliberately narrow so topic lock remains meaningful.
        aliases = {
            "tape": {"tape", "adhesive", "packing", "masking", "duct", "sealing", "taping"},
            "adhesive": {"adhesive", "tape", "taping", "sealing"},
            "car": {"car", "vehicle", "automobile"},
            "phone": {"phone", "smartphone", "mobile", "cellphone"},
            "finger": {"finger", "fingers", "hand", "hands", "fingertip", "fingertips"},
            "fingers": {"finger", "fingers", "hand", "hands", "fingertip", "fingertips"},
            "wrinkle": {"wrinkle", "wrinkles", "wrinkled", "wrinkling", "pruney", "prune", "shrivel", "shriveled", "shrinkage", "skin folds"},
            "wrinkles": {"wrinkle", "wrinkles", "wrinkled", "wrinkling", "pruney", "prune", "shrivel", "shriveled", "shrinkage", "skin folds"},
            "water": {"water", "wet", "liquid", "moisture", "soaking", "submerged", "bath", "bathing"},
            "mirror": {"mirror", "reflection"},
            "sidewalk": {"sidewalk", "pavement", "walkway", "footpath", "concrete", "paving", "street"},
            "crack": {"crack", "cracks", "crevice", "crevices", "fissure"},
            "cracks": {"crack", "cracks", "crevice", "crevices", "fissure"},
            "grow": {"grow", "growing", "growth", "plant", "plants", "weed", "weeds", "grass", "sprout", "sprouts"},
        }

        topic_vocab = set()
        for term in topic_terms:
            term = str(term).strip().lower()
            if not term:
                continue
            topic_vocab.add(term)
            topic_vocab.update(aliases.get(term, {term}))

        def hit(term, text):
            term = str(term or "").strip().lower()
            if not term:
                return False
            return bool(re.search(r"\b" + re.escape(term) + r"s?\b", text))

        topic_hits = sum(1 for term in topic_vocab if hit(term, hay))
        anchor_hits = sum(1 for term in anchors if hit(term, hay))
        query_words = {
            word for word in re.findall(r"[a-z]{3,}", query_text)
            if word not in {"the", "and", "with", "being", "used", "real", "life", "close", "up", "action"}
        }
        query_hits = sum(1 for word in query_words if hit(word, hay))

        # A candidate remains topic-locked when it matches the topic directly
        # or a narrow topic synonym. Query/anchor matches provide additional
        # evidence for practical stock-search vocabulary.
        if topic_terms and topic_hits == 0 and anchor_hits == 0 and query_hits == 0:
            return 0.0

        score = 0.0
        score += min(topic_hits * 4.0, 6.0)
        score += min(anchor_hits * 1.25, 4.0)
        score += min(query_hits * 0.75, 3.0)
        if stock_search._url(item, provider, video):
            score += 0.5
        return score

    def select_without_vision(d, items, provider, video, query):
        ranked = sorted(
            items,
            key=lambda x: deterministic_score(d, x, provider, video, query),
            reverse=True,
        )
        if not ranked:
            return None
        best = ranked[0]
        return best if deterministic_score(d, best, provider, video, query) >= 4.5 else None

    def verify_actual(d, items, provider, video, query, strategy):
        candidates = []
        parts = []
        for item in items[:stock_search.VERIFY_CANDIDATES]:
            preview = stock_search._preview_url(item, provider, video)
            if not preview:
                continue
            try:
                raw = stock_search._download_bytes(preview)
                parts.append(stock_search._image_part(raw))
                candidates.append(item)
            except Exception:
                continue
        if not candidates:
            return None
        payload = stock_search._gemini(
            stock_search._verification_prompt(d, query, strategy, len(candidates)),
            0.05,
            parts,
        )
        try:
            index = int(payload.get("best_index", -1))
            score = float(payload.get("score", 0) or 0)
            subject_match = float(payload.get("subject_match", 0) or 0)
        except Exception:
            return None
        if index < 0 or index >= len(candidates) or score < 7.5 or subject_match < 7.0:
            return None
        return candidates[index]

    generate_media._mint_topic_media_guard = True
    stock_search.generate_media = generate_media
    stock_search.direct = direct
    stock_search._deterministic_score = deterministic_score
    stock_search._select_without_vision = select_without_vision
    stock_search.verify_actual = verify_actual
    stock_search.VERIFY_THRESHOLD = 7.5
    print("🛡️ Stock topic lock: ENABLED | Vision threshold 7.5 | query-independent metadata fallback")


def _patch_script_model_resilience(main):
    original = main.generate_script
    if getattr(original, "_mint_model_resilient", False):
        return
    globals_dict = getattr(original, "__globals__", {})
    primary = os.getenv("MINT_GEMINI_MODEL", "gemini-3.5-flash-lite")
    globals_dict["MODEL_NAME"] = primary

    def resilient(topic, config, research=None, extra_feedback=""):
        globals_dict["MODEL_NAME"] = primary
        print(f"🧠 Script model: {primary}")
        return original(topic, config, research, extra_feedback=extra_feedback)

    resilient._mint_model_resilient = True
    main.generate_script = resilient
    print(f"🛡️ Script Gemini model: {primary}")


def _patch_tts_duration(main):
    from moviepy.editor import AudioFileClip

    original = main.synthesize_script
    if getattr(original, "_mint_duration_guard", False):
        return

    def synthesize(script, config, out_dir):
        current_next = ((script.get("next_short") or {}).get("topic") or "").strip()
        topic = str(script.get("topic", "")).strip()
        for attempt in range(MAX_SHORT_TTS_REGEN + 1):
            audio = original(script, config, out_dir)
            clip = AudioFileClip(audio)
            try:
                duration = float(clip.duration)
            finally:
                clip.close()
            print(f"🎯 TTS duration gate: {duration:.2f}s")
            if MIN_NARRATION_SECONDS <= duration <= MAX_NARRATION_SECONDS:
                return audio
            if attempt >= MAX_SHORT_TTS_REGEN:
                raise RuntimeError(
                    f"Narration duration remained outside production range after {MAX_SHORT_TTS_REGEN} regeneration attempts: {duration:.2f}s "
                    f"(allowed {MIN_NARRATION_SECONDS:.2f}-{MAX_NARRATION_SECONDS:.2f}s)."
                )
            if duration > MAX_NARRATION_SECONDS:
                direction = (
                    f"The previous narration rendered at {duration:.2f} seconds and is TOO LONG. "
                    "Keep the CURRENT TOPIC and payoff but tighten the narration. Target 125-145 total spoken words after the locked continuation bridge."
                )
            else:
                # A fixed 105-120-word target under-shot the duration gate in production.
                # Scale the requested length from the measured audio duration so each
                # retry makes a meaningful correction instead of repeating the same short script.
                target_words = max(155, min(205, round(135 * 40.0 / max(duration, 1.0))))
                direction = (
                    f"The previous narration rendered at {duration:.2f} seconds and is TOO SHORT. "
                    f"Substantially expand the CURRENT TOPIC story toward {target_words}-{min(215, target_words + 15)} "
                    "total spoken words INCLUDING the continuation bridge. Do not solve this with faster speaking. "
                    "Add a concrete opening observation, step-by-step cause and effect, a second everyday example, "
                    "and a satisfying payoff. Every sentence must add new information."
                )
            feedback = (
                f"{direction} CURRENT TOPIC: {topic!r}. The canonical next topic is locked as metadata: {current_next!r}. "
                "Write only the current-topic story. Do not add any continuation sentence; the pipeline appends the preview separately after generation. "
                "For short-duration recovery, materially increase the actual narrated scene text; do not merely change metadata, scene labels, or visual prompts."
            )
            try:
                candidate = main.generate_script(topic, config, None, extra_feedback=feedback)
            except Exception as exc:
                print(f"⚠️ TTS regeneration failed; keeping original script/audio: {exc}")
                return audio
            candidate["topic"] = topic
            candidate["next_short"] = dict(candidate.get("next_short") or {})
            candidate["next_short"]["topic"] = current_next
            candidate, locked_next = main.lock_next_topic(candidate, topic)
            if locked_next != current_next:
                raise RuntimeError(f"TTS regeneration changed locked next topic: {locked_next!r} != {current_next!r}")
            script.clear()
            script.update(candidate)
            workdir = os.path.dirname(os.path.dirname(os.path.abspath(out_dir)))
            try:
                with open(os.path.join(workdir, "script.json"), "w", encoding="utf-8") as handle:
                    json.dump(script, handle, indent=2, ensure_ascii=False)
                if hasattr(main, "write_continuation_manifest"):
                    main.write_continuation_manifest(topic, current_next, "locked", workdir)
            except Exception as exc:
                print(f"⚠️ Could not refresh regenerated script artifact: {exc}")
        return audio

    synthesize._mint_duration_guard = True
    main.synthesize_script = synthesize


def _patch_assemble_video_media():
    import assemble
    if not hasattr(assemble, "make_visual_clip"):
        raise RuntimeError("assemble.py is missing make_visual_clip(); cannot enable stock-video assembly.")
    print("🛡️ Assembly media compatibility: native make_visual_clip() handles stock VIDEO + IMAGE")


def _load_state(workdir):
    path = Path(workdir) / "publish_state.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_state(workdir, state):
    path = Path(workdir) / "publish_state.json"
    state["updated_at"] = int(time.time())
    path.write_text(json.dumps(state, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _state_is_complete(state):
    """Return True only when every enabled publication destination is terminal."""
    enabled_platforms = [
        p for p in ("youtube", "instagram", "facebook")
        if (state.get(p) or {}).get("enabled", True)
    ]
    if not enabled_platforms:
        return False
    return all(
        str((state.get(p) or {}).get("status") or "").lower() in {"published", "skipped"}
        for p in enabled_platforms
    )


def _load_completed_publications():
    try:
        data = json.loads(COMPLETED_PUBLICATIONS.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _is_tombstoned(workdir, state):
    workdir_text = str(workdir).replace("\\", "/")
    youtube_id = str(
        state.get("video_id") or ((state.get("youtube") or {}).get("video_id") or "")
    ).strip()
    for item in _load_completed_publications():
        if not isinstance(item, dict):
            continue
        if str(item.get("workdir") or "").replace("\\", "/") == workdir_text:
            return True
        if youtube_id and str(item.get("video_id") or "").strip() == youtube_id:
            return True
    return False


def _record_completed_publications():
    """Persist terminal publications so an old failed Actions artifact cannot resurrect them."""
    entries = _load_completed_publications()
    by_key = {
        (str(x.get("workdir") or ""), str(x.get("video_id") or ""))
        for x in entries
        if isinstance(x, dict)
    }
    added = 0
    for state_path in Path("output").glob("*/publish_state.json"):
        try:
            state = _normalise_resume_state(
                state_path.parent,
                json.loads(state_path.read_text(encoding="utf-8")),
            )
        except Exception:
            continue
        if not _state_is_complete(state):
            continue
        workdir = str(state_path.parent).replace("\\", "/")
        video_id = str(
            state.get("video_id") or ((state.get("youtube") or {}).get("video_id") or "")
        ).strip()
        key = (workdir, video_id)
        if key in by_key:
            continue
        entries.append(
            {
                "workdir": workdir,
                "video_id": video_id,
                "topic": str(state.get("topic") or ""),
                "completed_at": int(time.time()),
            }
        )
        by_key.add(key)
        added += 1
    if added:
        COMPLETED_PUBLICATIONS.write_text(
            json.dumps(entries[-100:], indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        print(f"🪦 Publication tombstones recorded: {added}")


def _normalise_resume_state(workdir, state):
    """Repair legacy state and promote fully published artifacts to terminal."""
    changed = False
    youtube_id = str(state.get("video_id") or "").strip()
    youtube = state.get("youtube") or {}

    if youtube_id and bool(state.get("uploaded")):
        if (
            str(youtube.get("status") or "").lower() != "published"
            or str(youtube.get("video_id") or "").strip() != youtube_id
        ):
            state["youtube"] = {
                "status": "published",
                "enabled": True,
                "video_id": youtube_id,
            }
            youtube = state["youtube"]
            changed = True

    if _state_is_complete(state) and str(state.get("status") or "").lower() != "uploaded":
        state["status"] = "uploaded"
        state["uploaded"] = True
        changed = True
    elif youtube and str(youtube.get("status") or "").lower() == "published":
        instagram = state.get("instagram") or {}
        facebook = state.get("facebook") or {}
        social_incomplete = (
            str(instagram.get("status") or "").lower() not in {"published", "skipped"}
            or str(facebook.get("status") or "").lower() not in {"published", "skipped"}
        )
        if social_incomplete and str(state.get("status") or "").lower() == "youtube_published":
            state["status"] = "partial"
            changed = True

    if changed:
        _save_state(workdir, state)
    return state


def _patch_publish_resume(main):
    """Resume only genuinely incomplete publication work; never resurrect completed work."""
    original_find = main._find_pending_resume
    if not getattr(original_find, "_mint_cross_run_resume", False):
        def find_pending_resume():
            candidates = sorted(
                Path("output").glob("*/final.mp4"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for video in candidates:
                workdir = video.parent
                manifest = workdir / "publish_state.json"
                script_path = workdir / "script.json"
                if not manifest.exists() or not script_path.exists():
                    continue
                try:
                    raw_state = json.loads(manifest.read_text(encoding="utf-8"))
                    if not isinstance(raw_state, dict):
                        continue
                    state = _normalise_resume_state(workdir, raw_state)
                    if _is_tombstoned(workdir, state):
                        print(f"⏭️ Completed publication tombstone ignored: {workdir}")
                        continue
                    status = str(state.get("status") or "").lower()
                    topic_commit_pending = status == "uploaded" and state.get("topic_committed") is False
                    if _state_is_complete(state) and not topic_commit_pending:
                        print(f"⏭️ Completed publication artifact ignored: {workdir}")
                        continue
                    if status not in {"ready_for_upload", "partial", "uploading"} and not topic_commit_pending:
                        continue
                    script = json.loads(script_path.read_text(encoding="utf-8"))
                    return workdir, video, script, state
                except Exception:
                    continue
            return None

        find_pending_resume._mint_cross_run_resume = True
        main._find_pending_resume = find_pending_resume

    original_upload = main.upload_video
    if getattr(original_upload, "_mint_resume_upload", False):
        return

    def resumable_upload(final_video, title, description, config, *args, **kwargs):
        workdir = Path(final_video).parent
        state = _normalise_resume_state(workdir, _load_state(workdir))
        youtube = state.get("youtube") or {}
        existing_id = str(youtube.get("video_id") or state.get("video_id") or "").strip()
        if str(youtube.get("status") or "").lower() == "published" and existing_id:
            print(f"♻️ YOUTUBE STATUS: PUBLISHED | video_id={existing_id} — skipping duplicate upload")
            state["youtube"] = {"status": "published", "enabled": True, "video_id": existing_id}
            state["status"] = "partial"
            state["uploaded"] = True
            _save_state(workdir, state)
            return existing_id
        state.setdefault("youtube", {"status": "uploading", "enabled": True})
        state["status"] = "uploading"
        _save_state(workdir, state)
        result = original_upload(final_video, title, description, config, *args, **kwargs)
        video_id = str(result or "").strip()
        if not video_id:
            raise RuntimeError("Upload succeeded without a video ID; refusing to mark YouTube complete.")
        state = _load_state(workdir)
        state["youtube"] = {"status": "published", "enabled": True, "video_id": video_id}
        state["status"] = "partial"
        state["uploaded"] = True
        state["video_id"] = video_id
        _save_state(workdir, state)
        print(f"💾 Durable Publish Shorts state: YouTube complete ({video_id})")
        return video_id

    resumable_upload._mint_resume_upload = True
    main.upload_video = resumable_upload


def _patch_publish_tts_lock(main):
    """Make every Publish Shorts render use the same Kokoro voice and provider."""
    provider = "kokoro"
    voice_name = "af_heart"
    lang = "a"

    os.environ["MINT_TTS_PROVIDER"] = provider
    os.environ["MINT_KOKORO_VOICE"] = voice_name
    os.environ["MINT_KOKORO_LANG"] = lang
    os.environ["MINT_EDGE_TTS_FALLBACK"] = "0"

    original_load_config = main.load_config
    if getattr(original_load_config, "_mint_publish_tts_lock", False):
        return

    def load_config_locked(*args, **kwargs):
        config = original_load_config(*args, **kwargs)
        if not isinstance(config, dict):
            raise RuntimeError("Publish TTS lock requires a dictionary production config.")
        voice = dict(config.get("voice") or {})
        voice["provider"] = provider
        voice["voice_name"] = voice_name
        voice["kokoro_lang"] = lang
        voice["edge_voice"] = "en-US-GuyNeural"
        voice["speed"] = 1.0
        config["voice"] = voice
        print(
            f"🔒 Publish TTS config locked: provider={provider} | "
            f"voice={voice_name} | lang={lang} | speed=1.0x | Edge fallback=DISABLED"
        )
        return config

    load_config_locked._mint_publish_tts_lock = True
    main.load_config = load_config_locked


def main_entry():
    import main
    _patch_publish_tts_lock(main)
    _patch_topic_retirement_guard()
    patch_continuation(main)
    patch_tts_result(main)
    patch_story_quality(main)
    patch_story_generation(main)
    _patch_script_model_resilience(main)
    _patch_script_topic_coherence(main)
    _patch_stock_media_quality()
    _patch_tts_duration(main)
    _patch_assemble_video_media()
    _patch_publish_resume(main)
    original_run = main.run
    if not getattr(original_run, "_mint_completion_tombstones", False):
        def run_with_completion_tombstones(*args, **kwargs):
            result = original_run(*args, **kwargs)
            _record_completed_publications()
            return result
        run_with_completion_tombstones._mint_completion_tombstones = True
        main.run = run_with_completion_tombstones
    print("=" * 80)
    print("🚀 MINT-YT-FACTORY STARTED")
    print("=" * 80)
    print("Script: entertainment-first + hard coherence gate + low-jargon contract")
    print("Visual/Search Director: Gemini")
    print("Media pipeline: stock_search.generate_media (authoritative)")
    video_only = os.environ.get("MINT_PUBLISH_VIDEO_ONLY", "0").strip().lower() in {"1", "true", "yes"}
    print("Media priority: Pexels VIDEO → Pixabay VIDEO (VIDEO-ONLY LOCK ACTIVE)" if video_only else "Media priority: Pexels VIDEO → Pixabay VIDEO → Pexels PHOTO → Pixabay PHOTO")
    print("Visual verification: ENABLED — Gemini inspects stock candidates")
    print("Visual verification threshold: 7.5/10")
    print("Fallback: provider fallback only; no unrelated-media fallback")
    print("Continuation: metadata-only successor topic; Publish ends on Scene 6 payoff")
    print("Transient Gemini 503/429 failures: retry without consuming script attempt")
    print("Pexels API key:", "AVAILABLE" if os.environ.get("PEXELS_API_KEY") else "NOT CONFIGURED")
    print("Pixabay API key:", "AVAILABLE" if os.environ.get("PIXABAY_API_KEY") else "NOT CONFIGURED")
    print("Gemini API key:", "AVAILABLE" if os.environ.get("GEMINI_API_KEY") else "NOT CONFIGURED")
    print("Story: TTS-authoritative 35-43.9 seconds (44.95s measured tolerance)")
    print("Captions: Whisper word timing → deterministic fallback if Whisper fails")
    print("TTS duration guard: ENABLED")
    print("Publish Shorts resume: cross-run recovery + terminal-completion tombstones ENABLED")
    print("Topic coherence: current-topic-only narration + topic-locked stock media ENABLED")
    print("=" * 80)
    main.run(dry_run=False)


if __name__ == "__main__":
    main_entry()
