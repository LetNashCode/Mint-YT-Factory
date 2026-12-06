import everyday_wisdom_shorts as wisdom


def test_stock_search_variants_keep_original_and_simplify_modifiers():
    variants = wisdom._stock_search_variants("hands placing dinner plates close up warm")

    assert variants[0] == "hands placing dinner plates close up warm"
    assert variants[1] == "hands placing dinner plates"
    assert variants[2] == "hands placing dinner plates close up warm vertical"


def test_stock_search_variants_do_not_duplicate_simple_queries():
    variants = wisdom._stock_search_variants("family dinner table")

    assert variants == ["family dinner table", "family dinner table vertical"]


def test_pexels_http_session_retries_rate_limits_and_server_errors():
    retry = wisdom._HTTP_ADAPTER.max_retries

    assert retry.total == 4
    assert retry.connect == 4
    assert retry.read == 4
    assert retry.status == 4
    assert {429, 500, 502, 503, 504}.issubset(set(retry.status_forcelist))
    assert "GET" in retry.allowed_methods


def test_gemini_outage_rotates_models_then_uses_curated_fallback(monkeypatch):
    calls = []

    class FakeModels:
        def generate_content(self, *, model, contents, config):
            calls.append(model)
            raise RuntimeError("503 UNAVAILABLE: model experiencing high demand")

    class FakeClient:
        models = FakeModels()

    fallback = {
        "title": "Offline Wisdom fallback",
        "topic": "A previously reviewed topic",
        "generation_mode": "curated_offline_fallback",
    }

    monkeypatch.setattr(wisdom, "MODEL", "primary")
    monkeypatch.setattr(wisdom, "MODEL_CHAIN", ("primary", "secondary", "tertiary"))
    monkeypatch.setattr(wisdom, "client", lambda: FakeClient())
    monkeypatch.setattr(wisdom.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(wisdom, "load_topic_history", lambda: [])
    monkeypatch.setattr(wisdom, "history_strings", lambda history: [])
    monkeypatch.setattr(wisdom, "load_publish_topic_history", lambda: [])
    monkeypatch.setattr(wisdom, "performance_guidance", lambda: "")
    monkeypatch.setattr(wisdom, "build_outage_fallback_story", lambda history: fallback)

    result = wisdom.generate_story()

    assert result is fallback
    assert len(calls) == 9
    assert calls[:6] == [
        "primary", "secondary", "tertiary",
        "primary", "secondary", "tertiary",
    ]
