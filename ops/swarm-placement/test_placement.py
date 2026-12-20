"""Run with python3 -B -m unittest discover -s ops/swarm-placement."""
import copy
import unittest
from unittest.mock import patch
import placement as p


def cluster(phase="ready", backup=False):
    return dict(phase=phase, manager="m", worker="w", free=4800, dependencies=True,
                apps={name: dict(backup=backup, pinned=False, status="completed",
                                 on_worker=not backup, on_manager=backup,
                                 healthy=not backup, task=name + "-1", version=1,
                                 service_id="test-" + name)
                      for name in p.APPS})


class PolicyTest(unittest.TestCase):
    def setUp(self):
        self.h = {}
        self.v = cluster()
        self.t = 0

    def tick(self, seconds=15):
        self.t += seconds
        return p.decision(self.v, self.h, self.t)

    def quiet(self, ticks):
        for _ in range(ticks):
            self.assertIsNone(self.tick())

    def start_recovery(self):
        self.v = cluster(backup=True)
        self.quiet(20)
        self.assertEqual(self.tick(), ("pin", "eureka"))
        self.v["apps"]["eureka"]["pinned"] = True

    def test_healthy_baseline_quiet(self):
        self.quiet(50)

    def test_short_or_ambiguous_outage_ignored(self):
        for phase in ("unknown", "disconnected", "maintenance", "down", "ready"):
            self.v["phase"] = phase
            self.quiet(2 if phase == "down" else 25)

    def test_missing_observation_resets_outage(self):
        self.v["phase"] = "down"
        self.quiet(3)
        self.assertIsNone(self.tick(60))
        self.quiet(2)
        self.assertEqual(self.tick(), ("enable", "eureka"))

    def test_sustained_loss_and_one_at_a_time_return(self):
        self.v["phase"] = "down"
        self.quiet(3)
        for name in p.APPS:
            self.assertEqual(self.tick(), ("enable", name))
            self.v["apps"][name].update(backup=True, on_manager=True, on_worker=False)
        self.quiet(4)
        self.v["phase"] = "ready"
        self.quiet(20)
        for name in p.APPS:
            app = self.v["apps"][name]
            self.assertEqual(self.tick(), ("pin", name))
            app.update(pinned=True, status="updating")
            self.quiet(2)
            app.update(on_worker=True, on_manager=False, healthy=True, status="completed")
            self.quiet(3)
            self.assertEqual(self.tick(), ("disable", name))
            app["backup"] = False
            self.assertEqual(self.tick(), ("unpin", name))
            app["pinned"] = False
        self.quiet(30)

    def test_memory_floor_blocks_new_eligibility(self):
        self.v.update(phase="down", free=500)
        self.quiet(3)
        self.assertEqual(self.tick(), ("low-memory", "eureka"))

    def test_repeated_failure_respects_memory_floor(self):
        self.start_recovery()
        self.v.update(phase="down", free=128)
        self.quiet(3)
        for backup in (False, True):
            self.v["apps"]["eureka"].update(backup=backup)
            self.assertEqual(self.tick(), ("low-memory", "eureka"))

    def test_stalled_non_registry_task_keeps_eligibility_without_blocking_others(self):
        for on_worker in (False, True):
            self.v = cluster(backup=True)
            self.h = {}
            self.v["apps"]["eureka"].update(backup=False, on_worker=True, on_manager=False)
            item = self.v["apps"]["mirror-view-backend"]
            item.update(on_worker=on_worker, on_manager=False)
            self.quiet(52)
            with patch("builtins.print") as warning:
                self.assertEqual(self.tick(), ("pin", "forest"))
                warning.assert_called_once()
            self.assertTrue(item["backup"])

    def test_pending_registry_blocks_later_moves(self):
        self.v = cluster(backup=True)
        self.v["apps"]["eureka"].update(on_manager=False)
        with patch("builtins.print") as warning:
            self.quiet(90)
            warning.assert_called_once()

    def test_registry_can_recover_before_all_its_clients(self):
        row = ["task", "w", "running", [{"Addresses": ["192.0.2.1/24"]}]]
        result = {"applications": {"application": [{"instance": [{"status": "UP"}]}]}}
        with patch.object(p, "gateway_get", return_value=result):
            self.assertTrue(p.ready_on_worker("test_", "eureka", row))
        with patch.object(p, "gateway_get", return_value={"applications": {}}):
            self.assertFalse(p.ready_on_worker("test_", "eureka", row))

    def test_temporary_pin_survives_reboot(self):
        self.start_recovery()
        self.h = {}
        self.v.update(phase="down")
        self.quiet(3)
        self.assertEqual(self.tick(), ("unpin", "eureka"))

    def test_primary_fails_again_during_cleanup(self):
        self.start_recovery()
        app = self.v["apps"]["eureka"]
        app.update(backup=False)
        self.v["phase"] = "down"
        self.quiet(3)
        self.assertEqual(self.tick(), ("enable", "eureka"))
        app["backup"] = True
        self.assertEqual(self.tick(), ("unpin", "eureka"))

    def test_failed_start_preserves_secondary(self):
        self.start_recovery()
        self.v["apps"]["eureka"]["status"] = "updating"
        self.quiet(31)
        self.assertEqual(self.tick(), ("rescue", "eureka"))
        app = self.v["apps"]["eureka"]
        self.assertTrue(app["backup"])
        app.update(rescue=True, pinned=False, on_manager=True, status="completed")
        self.assertEqual(self.tick(), ("release", "eureka"))
        app.update(rescue=False)
        self.quiet(10)

    def test_failed_health_after_swarm_completion(self):
        self.start_recovery()
        app = self.v["apps"]["eureka"]
        app.update(on_manager=False, on_worker=True, healthy=False)
        self.quiet(31)
        self.assertEqual(self.tick(), ("rescue", "eureka"))
        app.update(pinned=False, rescue=True, on_manager=True, on_worker=False)
        self.assertEqual(self.tick(), ("release", "eureka"))
        app.update(rescue=False)
        self.quiet(60)
        self.assertEqual(self.tick(), ("pin", "eureka"))

    def test_eureka_requires_new_task_address(self):
        task = ["id", "worker", "running", [{"Addresses": ["192.0.2.1/24"]}]]
        with patch.object(p, "gateway_get", return_value=None) as request:
            self.assertFalse(p.ready_on_worker("test_", "eureka", task))
            request.assert_called_once_with("test_", "http://192.0.2.1:8761/eureka/apps")

    def test_rollback_backoff(self):
        self.start_recovery()
        self.v["apps"]["eureka"].update(status="rollback_completed", pinned=False)
        self.quiet(12)

    def test_active_deploy_blocks_recovery(self):
        self.v = cluster(backup=True)
        self.v["apps"]["storage"]["status"] = "updating"
        self.quiet(25)

    def test_missing_data_service_blocks_recovery(self):
        self.v = cluster(backup=True)
        self.v.update(dependencies=False)
        self.quiet(26)

    def test_worker_flapping(self):
        self.v = cluster(backup=True)
        self.quiet(19)
        self.v.update(phase="down")
        self.quiet(2)
        self.v.update(phase="ready")
        self.quiet(20)
        self.assertEqual(self.tick(), ("pin", "eureka"))

    def test_task_identity_and_health_must_stabilize(self):
        self.start_recovery()
        first = self.v["apps"]["eureka"]
        first.update(on_worker=True, on_manager=False, healthy=True)
        self.quiet(3)
        first["task"] = "replacement"
        self.quiet(3)
        first["healthy"] = False
        self.quiet(3)
        first["healthy"] = True
        self.quiet(3)
        self.assertEqual(self.tick(), ("disable", "eureka"))

    def test_concurrent_spec_change_does_not_write(self):
        self.v = cluster(backup=True)
        newer = copy.deepcopy(self.v["apps"])
        newer["forest"]["version"] = 2
        labels = dict.fromkeys(p.KEYS.values(), "eligible")
        with patch.object(p, "cluster", return_value=("w", "m", labels, "ready")), \
             patch.object(p, "services", return_value=("test_", newer)), \
             patch.object(p, "docker") as cli:
            with self.assertRaises(RuntimeError):
                p.execute(("pin", "eureka"), self.v)
            cli.assert_not_called()

    def test_no_stale_or_duplicate_registration(self):
        row = ["task", "w", "running", [{"Addresses": ["192.0.2.1/24"]}]]
        for ips in [["192.0.2.2"], ["192.0.2.1","192.0.2.2"]]:
            instances = [{"status":"UP","ipAddr":ip} for ip in ips]
            result = {"applications":{"application":[{"name":"test-forest",
                                                       "instance":instances}]}}
            with patch.object(p,"gateway_get",return_value=result):
                self.assertFalse(p.ready_on_worker("test_","forest",row))


if __name__ == "__main__":
    unittest.main()
