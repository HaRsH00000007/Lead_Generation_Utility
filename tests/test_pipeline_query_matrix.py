"""Query-matrix generator: parameters -> SerpFeeder query dicts, no network."""

from __future__ import annotations


def test_generate_is_cartesian_and_deduped():
    from pipeline.query_matrix import generate
    terms = ["cpa firms", "tax advisors"]
    places = ["Austin TX", "Miami FL"]
    mods = ["", "near me"]
    qs = list(generate(terms, places, mods, "accounting"))
    # 2 terms x 2 places x 2 modifiers = 8 distinct (no collision here)
    assert len(qs) == 8
    assert all(set(q) == {"term", "location", "industry"} for q in qs)
    assert {"term": "cpa firms near me", "location": "Austin TX",
            "industry": "accounting"} in qs
    # every query is unique on (term, location)
    keys = {(q["term"], q["location"]) for q in qs}
    assert len(keys) == len(qs)


def test_blank_modifier_does_not_duplicate_a_real_one():
    from pipeline.query_matrix import generate
    # "" and a duplicate "" must not produce two identical (term, place) rows
    qs = list(generate(["cpa firms"], ["Austin TX"], ["", ""], "accounting"))
    assert len(qs) == 1


def test_limit_caps_output():
    from pipeline.query_matrix import generate
    qs = list(generate(["a", "b", "c"], ["X", "Y"], [""], "acc", limit=4))
    assert len(qs) == 4


def test_build_spec_targets_the_serp_feeder():
    from pipeline.query_matrix import build_spec
    spec = build_spec(["cpa firms"], ["Austin TX"], [""], "accounting")
    assert spec["feeders"] == [{"name": "serp"}]
    assert spec["queries"][0]["term"] == "cpa firms"
