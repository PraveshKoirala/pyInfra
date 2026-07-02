import tempfile
try:
    from helpers import temp_folder
except ImportError:
    from tests.helpers import temp_folder
import unittest
from pathlib import Path

from pyInfra import Infra


class EventLogTests(unittest.TestCase):
    def test_eventual_event_flushes_and_recovers(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))
            event_id = infra.event_log.append("order:1", "OrderCreated", {"amount": 49})

            self.assertEqual(infra.flush_status()["dirty_domains"], ["event_log"])
            infra.flush("event_log")
            infra.close()

            recovered = Infra(str(db))
            events = recovered.event_log.read("order:1")
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].id, event_id)
            self.assertEqual(events[0].payload, {"amount": 49})
            recovered.close()

    def test_strict_event_recovers_without_manual_flush(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))
            infra.event_log.append("order:1", "OrderCreated", durability="strict")
            infra.close()

            recovered = Infra(str(db))
            self.assertEqual(len(recovered.event_log.read("order:1")), 1)
            recovered.close()

    def test_read_after_id(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))
            first = infra.event_log.append("order:1", "One")
            second = infra.event_log.append("order:1", "Two")

            events = infra.event_log.read("order:1", after_id=first)

            self.assertEqual([event.id for event in events], [second])
            infra.close()

    def test_strict_block_rolls_back_event(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))

            with self.assertRaises(RuntimeError):
                with infra.strict():
                    infra.event_log.append("order:1", "OrderCreated")
                    raise RuntimeError("stop")

            self.assertEqual(infra.event_log.read("order:1"), [])
            infra.close()

            recovered = Infra(str(db))
            self.assertEqual(recovered.event_log.read("order:1"), [])
            recovered.close()


class PubSubTests(unittest.TestCase):
    def test_publish_calls_subscribers(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))
            seen = []

            def handler(event):
                seen.append((event.topic, event.payload))

            infra.pub_sub.subscribe("user.created", handler)
            count = infra.pub_sub.publish("user.created", {"user_id": 1})

            self.assertEqual(count, 1)
            self.assertEqual(seen, [("user.created", {"user_id": 1})])
            infra.close()

    def test_unsubscribe(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))
            seen = []

            def handler(event):
                seen.append(event.payload)

            infra.pub_sub.subscribe("user.created", handler)
            infra.pub_sub.unsubscribe("user.created", handler)
            count = infra.pub_sub.publish("user.created", {"user_id": 1})

            self.assertEqual(count, 0)
            self.assertEqual(seen, [])
            infra.close()

    def test_handler_errors_are_isolated(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))
            seen = []

            def bad_handler(event):
                raise RuntimeError("boom")

            def good_handler(event):
                seen.append(event.payload)

            infra.pub_sub.subscribe("user.created", bad_handler)
            infra.pub_sub.subscribe("user.created", good_handler)
            count = infra.pub_sub.publish("user.created", {"user_id": 1})

            self.assertEqual(count, 2)
            self.assertEqual(seen, [{"user_id": 1}])
            self.assertEqual(len(infra.pub_sub.handler_errors()), 1)
            infra.close()

    def test_durable_publish_appends_event(self):
        with temp_folder() as folder:
            db = Path(folder) / "app.db"
            infra = Infra(str(db))

            infra.pub_sub.publish("order.created", {"order_id": 1}, durability="strict")
            infra.close()

            recovered = Infra(str(db))
            events = recovered.event_log.read("order.created")
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0].event_type, "order.created")
            self.assertEqual(events[0].payload, {"order_id": 1})
            recovered.close()

    def test_health_lists_topics(self):
        with temp_folder() as folder:
            infra = Infra(str(Path(folder) / "app.db"))
            infra.pub_sub.subscribe("user.created", lambda event: None)

            self.assertEqual(infra.health()["topics"], ["user.created"])
            infra.close()


if __name__ == "__main__":
    unittest.main()


