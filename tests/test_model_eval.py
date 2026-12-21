"""The model evaluation's own arithmetic, checked with a scripted model (no network)."""
from __future__ import annotations

import json

import pytest

from eval import model_eval
from lamplighter.evidence import Bundle


def test_guard_benchmark_blocks_every_fabrication_it_is_built_for():
    guard = model_eval.guard_benchmark(model_eval.load_fixtures())
    for category, row in guard.items():
        if "known limit" in category:
            continue
        assert row["cases"] > 0 and row["correct"] == row["cases"], category
    assert guard["faithful"]["should_keep"] is True


def test_guard_benchmark_reports_its_blind_spot_instead_of_hiding_it():
    limit = model_eval.guard_benchmark(model_eval.load_fixtures())["false claim with no number (known limit)"]
    assert limit["correct"] < limit["cases"]     # if this ever fails the filter got stricter: update the docs


class Scripted:
    def __init__(self, reply: str) -> None:
        self.reply = reply

    def complete(self, system: str, user: str, max_tokens: int = 1500) -> str:
        return self.reply


def test_narrative_run_counts_kept_and_removed_sentences():
    fixture = model_eval.load_fixtures()[0]
    bundle = Bundle.from_dict(fixture["bundle"])
    first = bundle.items[0]
    reply = json.dumps({"narrative": [{"text": first.summary, "evidence": [first.id]},
                                      {"text": "Exactly 7919 customers were affected.", "evidence": [first.id]}],
                        "next_steps": [{"text": "Review the release of checkout.", "evidence": ["E999"]}]})
    seen = []
    row = model_eval.narrative_run(Scripted(reply), fixture, judge=lambda text, context: seen.append(text) or 0.5)
    assert (row["parsed"], row["produced"], row["kept"], row["removed"]) == (True, 3, 1, 2)
    assert row["faithfulness_raw"] == 0.5 and row["faithfulness_kept"] == 0.5
    assert "7919" in seen[0] and "7919" not in seen[1]      # raw text first, filtered text second


def test_narrative_run_survives_a_reply_that_is_not_json():
    row = model_eval.narrative_run(Scripted("I cannot help with that."), model_eval.load_fixtures()[0])
    assert row["parsed"] is False and row["error"]


def test_report_renders_with_and_without_a_model():
    fixtures = model_eval.load_fixtures()
    results = {"date": "2026-01-01", "fixtures": len(fixtures), "guard": model_eval.guard_benchmark(fixtures),
               "model": None}
    assert "Not run." in model_eval.render(results)
    row = model_eval.narrative_run(Scripted('{"narrative": [], "next_steps": []}'), fixtures[0])
    results["model"] = {"name": "m", "provider": "anthropic", "runs": 1, "judge": False, "narratives": [row],
                        "patches": [{"seed": 1, "state": "RESOLVED", "status": "plausible", "reason": None}]}
    text = model_eval.render(results)
    assert "1 plausible" in text and "judge was not run" in text


def test_deepeval_judge_scores_through_the_project_client():
    pytest.importorskip("deepeval")
    # one reply that satisfies each of the metric's steps: truths, claims, verdicts
    reply = json.dumps({"truths": ["checkout failed"], "claims": ["checkout failed", "the moon is green"],
                        "verdicts": [{"verdict": "yes"}, {"verdict": "no", "reason": "not in the evidence"}]})
    judge = model_eval.deepeval_judge(Scripted(reply), "scripted")
    assert judge("checkout failed. the moon is green.", ["checkout failed"]) == 0.5


def test_a_reply_cut_off_mid_sentence_keeps_its_complete_items():
    fixture = model_eval.load_fixtures()[0]
    first = Bundle.from_dict(fixture["bundle"]).items[0]
    whole = json.dumps({"narrative": [{"text": first.summary, "evidence": [first.id]},
                                      {"text": "Exactly 7919 customers were affected.", "evidence": [first.id]}],
                        "next_steps": [{"text": first.summary, "evidence": [first.id]},
                                       {"text": "This one is cut off before it ends", "evidence": [first.id]}]})
    cut = "```json\n" + whole[:whole.rindex("cut off") + 4]
    row = model_eval.narrative_run(Scripted(cut), fixture)
    assert (row["parsed"], row["repaired"], row["kept"], row["removed"]) == (True, True, 2, 1)


def test_the_judge_must_be_a_different_model_unless_self_grading_is_asked_for(monkeypatch):
    from lamplighter.config import ConfigError
    for name in ("LAMPLIGHTER_JUDGE_PROVIDER", "LAMPLIGHTER_JUDGE_MODEL", "LAMPLIGHTER_JUDGE_API_KEY",
                 "LAMPLIGHTER_JUDGE_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    writer = ("anthropic", "writer-model")
    with pytest.raises(ConfigError, match="second model"):
        model_eval.judge_from_env(writer, allow_self=False)
    client, who = model_eval.judge_from_env(writer, allow_self=True)
    assert client is None and who == {"provider": "anthropic", "model": "writer-model", "independent": False}
    monkeypatch.setenv("LAMPLIGHTER_JUDGE_PROVIDER", "anthropic")
    monkeypatch.setenv("LAMPLIGHTER_JUDGE_MODEL", "writer-model")
    monkeypatch.setenv("LAMPLIGHTER_JUDGE_API_KEY", "k" * 30)
    with pytest.raises(ConfigError, match="same model"):
        model_eval.judge_from_env(writer, allow_self=False)
    monkeypatch.setenv("LAMPLIGHTER_JUDGE_MODEL", "judge-model")
    client, who = model_eval.judge_from_env(writer, allow_self=False)
    assert client is not None and who == {"provider": "anthropic", "model": "judge-model", "independent": True}


def test_report_says_who_judged_and_labels_self_graded_scores():
    fixtures = model_eval.load_fixtures()
    row = model_eval.narrative_run(Scripted('{"narrative": [], "next_steps": []}'), fixtures[0])
    base = {"date": "2026-01-01", "fixtures": len(fixtures), "guard": model_eval.guard_benchmark(fixtures)}
    model = {"name": "writer-model", "provider": "anthropic", "runs": 1, "narratives": [row], "patches": []}
    legacy = model_eval.render({**base, "model": {**model, "judge": True}})          # recorded before the split
    assert "self-graded" in legacy and "same model that wrote" in legacy
    independent = model_eval.render({**base, "model": {**model, "judge": {
        "provider": "openai", "model": "judge-model", "independent": True}}})
    assert "`judge-model` (openai), a different model" in independent and "self-graded" not in independent
    assert "Not measured yet" in independent                                          # nominations: no claim without data
    measured = model_eval.render({**base, "model": {**model, "judge": None, "nominations": [
        {"scenario": "release_breaks_dependency", "nomination": "nominated", "experiment": "passed", "correct": True,
         "wrong_actions": 0},
        {"scenario": "external_after_deploy", "nomination": "nominated", "experiment": "refuted", "correct": True,
         "wrong_actions": 0}]}})
    assert "| `release_breaks_dependency` | 1 | 1/1 | 1 passed | 1/1 | 0 |" in measured
    assert "| `external_after_deploy` | 1 | 1/1 | 1 refuted | 1/1 | 0 |" in measured


def test_the_committed_model_report_is_what_the_code_renders_from_the_committed_results():
    results = json.loads((model_eval.ROOT / "eval" / "model_results.json").read_text(encoding="utf-8"))
    assert (model_eval.ROOT / "docs" / "MODEL_EVALUATION.md").read_text(encoding="utf-8") == model_eval.render(results)


def test_a_rejected_key_stops_the_run_before_any_file_is_written(monkeypatch, capsys):
    from lamplighter.llm import LLMError

    class Rejected:
        def complete(self, system, user, max_tokens=1500):
            raise LLMError("model request failed: HTTP 401")

    import demo.run_demo
    monkeypatch.setattr(demo.run_demo, "model_from_env", lambda: Rejected())
    monkeypatch.setenv("LAMPLIGHTER_LLM_MODEL", "m")
    monkeypatch.setenv("LAMPLIGHTER_LLM_PROVIDER", "anthropic")
    before = (model_eval.ROOT / "eval" / "model_results.json").read_bytes()
    assert model_eval.main(["--runs", "1"]) == 2
    assert "API key was rejected" in capsys.readouterr().out
    assert (model_eval.ROOT / "eval" / "model_results.json").read_bytes() == before
