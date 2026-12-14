"""Generated traversal guidance must preserve the project-scoping contract."""

from __future__ import annotations

import unittest

from prebrief import Store, compose, end, heartbeat, make_decision, open_plan, project_events, register
from prebrief.cli import _assess_stats
from prebrief.brief import full_brief


class BriefGuidanceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = Store(":memory:")
        self.add_build("Initial build")

    def tearDown(self) -> None:
        self.store.close()

    def add_build(self, title: str) -> None:
        event = open_plan(
            self.store, "lead", "planning", title, project="alpha",
        )
        self.assertGreater(event, 0)
        counts = project_events(self.store)
        self.assertEqual(counts["errors"], 0, counts)

    def test_first_contact_uses_scoped_guidance(self) -> None:
        payload = compose(self.store, "alpha:reviewer", "session", project="alpha")
        self.assertIn("Initial build", payload)
        self.assertIn("-- HOW TO GO DEEPER", payload)
        self.assertIn("project=", payload)
        self.assertNotIn("SELECT", payload)
        self.assertNotIn("project=None", payload)

    def test_new_build_does_not_inject_unscoped_query(self) -> None:
        compose(self.store, "alpha:reviewer", "session", project="alpha")
        self.add_build("Follow-up build")
        payload = compose(self.store, "alpha:reviewer", "session", project="alpha")
        self.assertIn("NEW BUILD", payload)
        self.assertIn("Follow-up build", payload)
        self.assertNotIn("SELECT", payload)

    def test_idle_agents_do_not_crowd_out_live_work(self) -> None:
        for agent, project in (("running", "alpha"), ("stale", "alpha"), ("other", "beta")):
            register(self.store, agent, "s", "builder", "review", project)
        for i in range(8):
            register(self.store, f"ended-{i}", "s", "builder", "review", "alpha")
            end(self.store, f"ended-{i}", "s", "alpha")
        project_events(self.store)
        self.store.execute_strict("UPDATE awareness SET updated_at=0 WHERE agent_id='stale'")

        payload = compose(self.store, "viewer", "s", project="alpha", preview=True)
        self.assertIn("LIVE AGENTS (1)", payload)
        self.assertIn("running [builder/active]", payload)
        self.assertNotIn("ended-", payload)
        self.assertNotIn("stale [", payload)
        self.assertNotIn("other [", payload)
        self.assertIn("LIVE AGENTS (2)", full_brief(self.store)[0])
        self.assertEqual(_assess_stats(self.store)["live_agents"], [(2,)])
        heartbeat(self.store, "stale", [])
        self.assertIn("LIVE AGENTS (2)", full_brief(self.store, "alpha")[0])
        self.assertEqual(_assess_stats(self.store)["live_agents"], [(3,)])

    def test_live_agent_limit_shows_scope_total_not_fleet_total(self) -> None:
        for i in range(10):
            register(self.store, f"worker-{i}", "s", "builder", "review", "alpha")
        register(self.store, "other", "s", "builder", "review", "beta")
        brief, _ = full_brief(self.store, "alpha")
        self.assertIn("LIVE AGENTS (8 of 10)", brief)
        self.assertEqual(brief.count("[builder/active]"), 8)
        self.assertEqual(_assess_stats(self.store)["live_agents"], [(11,)])

    def test_capped_sections_count_only_visible_goals_and_standing_decisions(self) -> None:
        for i in range(4):
            self.add_build(f"Build {i}")
        for i in range(6):
            make_decision(self.store, "lead", "s", f"Rule {i}", "yes", project="alpha")
        for shared, label in ((0, "Private"), (1, "Shared")):
            root = open_plan(self.store, "lead", "s", label, project="beta", shared=shared)
            make_decision(self.store, "lead", "s", label, "yes", project="beta", shared=shared)
        for i in range(3):
            open_plan(self.store, "lead", "s", f"Child {i}", kind="step",
                      root_id=root, project="beta", shared=1)
        open_plan(self.store, "lead", "s", "Closed", status="done", project="alpha")
        project_events(self.store)

        brief = compose(self.store, "reader", "s", project="alpha", preview=True)
        self.assertIn("ACTIVE BUILDS (5 of 6)", brief)
        self.assertIn("STANDING DECISIONS (newest 5 of 7)", brief)
        self.assertEqual(brief.count("Shared"), 2)
        for omitted in ("Private", "Closed", "Initial build", "Rule 0", "Rule 1"):
            self.assertNotIn(omitted, brief)
        fleet, _ = full_brief(self.store)
        self.assertIn("ACTIVE BUILDS (5 of 7)", fleet)
        self.assertIn("STANDING DECISIONS (newest 5 of 8)", fleet)

    def test_operator_view_names_its_scope(self) -> None:
        make_decision(
            self.store, "other", "session", "beta setting", "visible to operator",
            project="beta",
        )
        project_events(self.store)
        payload, _ = full_brief(self.store, project=None)
        self.assertIn("project=None is intentionally all-project", payload)
        self.assertIn("visible to operator", payload)


if __name__ == "__main__":
    unittest.main()
