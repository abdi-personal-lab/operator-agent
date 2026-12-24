"""Registries: schema checks on load, versions, and a second product from its registry entry alone."""
import pytest
import yaml

from opagent.registry import RegistryError
from opagent.sim.owner import SimOwner

from conftest import inbound, make_system, qualify, sent_to


def test_entry_that_fails_its_schema_is_never_read(root_copy, tmp_path):
    p = root_copy / "registry" / "products" / "broken.yaml"
    p.write_text(yaml.safe_dump({"id": "broken", "version": "1.0.0", "name": "No price, no evidence"}))
    s = make_system(tmp_path / "st", root=root_copy)
    assert any("broken" in r["file"] for r in s.registry_rejected)
    with pytest.raises(RegistryError):
        s.registry.product("broken")
    assert [p["id"] for p in s.registry.products()] == ["delivery-harness", "repo-health-check"]


def test_same_version_with_new_content_is_refused(sysm):
    body = {k: v for k, v in sysm.registry.product("delivery-harness").items() if not k.startswith("_")}
    body["pricing"]["items"]["pilot"]["amount"] = 999
    with pytest.raises(RegistryError, match="without a new version"):
        sysm.registry.store("product", body, "test")


def test_agent_record_inherits_locked_rules(sysm):
    a = sysm.registry.agent("conversation")
    assert {"R1", "R3", "R7", "R8", "R12"} <= set(a["locked_rules"])
    assert a["instructions"].startswith("You work for")


def test_research_context_has_no_prices(sysm):
    s = sysm
    agent = s.registry.agent("research")
    text, data, parts = s.context.build(agent, {"kind": "research_batch", "team_ids": ["lumen", "quarry"]})
    assert "$" not in text and "1,200" not in text and "pricing" not in str(data["products_no_price"])


def test_second_product_runs_from_its_registry_entry_alone(root_copy, tmp_path):
    """A new product file, no code change: outreach quotes its price and cites its evidence, and a pilot
    order goes through its own delivery channel."""
    entry = yaml.safe_load((root_copy / "registry" / "products" / "repo-health-check.yaml").read_text())
    entry.update({"id": "docs-refresh", "name": "Docs Refresh",
                  "pitch": "We rewrite one product's developer docs from its code and tests, delivered by email.",
                  "pricing": {"currency": "USD", "headline": "One fixed fee.", "items": {"refresh": {"amount": 700, "unit": "per docs set"}}},
                  "evidence": [{"id": "ev-docs-sample", "claim": "A sample docs set shows the before and after pages.", "source": "samples/docs.md"}],
                  "cannot": [{"text": "It does not translate docs.", "patterns": ["translate"]}],
                  "fit_signals": ["docs"],
                  "templates": [{"id": "dr-first-1", "kind": "first", "approved": True, "text": entry["templates"][0]["text"]},
                                {"id": "dr-follow-1", "kind": "follow_up", "approved": True, "text": entry["templates"][1]["text"]}]})
    (root_copy / "registry" / "products" / "docs-refresh.yaml").write_text(yaml.safe_dump(entry))
    s = make_system(tmp_path / "st", root=root_copy)
    assert s.registry_rejected == []
    qualify(s, "noor", product="docs-refresh")
    s.emit("ft", "first_touch", "noor", {})
    s.drain()
    body = sent_to(s, "noor")[0]["body"]
    assert "$700" in body and "[ev-docs-sample]" in body and "1,200" not in body
    inbound(s, "noor", "Let's start the pilot: refresh the API docs. We would like 1 change a day.", key="p")
    s.intake()
    s.drain()
    SimOwner(s, s.root / "market" / "owner_script.yaml").review()
    s.drain()
    orders = s.frontdoor.orders()
    assert len(orders) == 1 and '"channel": "email_report"' in orders[0]["payload"]


def test_repo_health_check_is_sold_in_the_stub_run_too(sysm):
    s = sysm
    qualify(s, "tariq", product="repo-health-check")
    s.emit("ft", "first_touch", "tariq", {})
    s.drain()
    body = sent_to(s, "tariq")[0]["body"]
    assert "$900" in body and "[ev-sample-report]" in body
