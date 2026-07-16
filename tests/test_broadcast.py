"""Tests for the broadcast hub (fan-out, backlog, dead-viewer eviction)."""
import asyncio

from whisperlivekit.broadcast import BroadcastHub, parse_languages


def test_parse_languages():
    assert parse_languages("zh-TW, ja ,en") == ["zh-TW", "ja", "en"]
    assert parse_languages("en,en,ja") == ["en", "ja"]  # de-duped, order preserved
    assert parse_languages("") == []
    assert parse_languages(None) == []


class FakeViewer:
    def __init__(self, fail=False):
        self.sent = []
        self.fail = fail

    async def send_json(self, msg):
        if self.fail:
            raise RuntimeError("connection dropped")
        self.sent.append(msg)


def test_hub_backlog_and_fanout():
    async def scenario():
        hub = BroadcastHub(["zh-TW", "ja", "en"])
        # published before any viewer -> kept in backlog (store=True by default)
        await hub.publish({"type": "line", "id": "1", "original": "hi"})
        await hub.publish({"type": "preview", "original": "typing"}, store=False)

        v = FakeViewer()
        backlog = await hub.add_viewer(v)
        assert [m.get("id") for m in backlog] == ["1"]  # preview isn't stored

        await hub.publish({"type": "line", "id": "2", "original": "there"})
        assert v.sent[-1]["id"] == "2"
        assert hub.viewer_count == 1

        # a viewer whose send fails is evicted during publish
        dead = FakeViewer(fail=True)
        await hub.add_viewer(dead)
        await hub.publish({"type": "line", "id": "3"})
        assert hub.viewer_count == 1

        await hub.remove_viewer(v)
        assert hub.viewer_count == 0

    asyncio.run(scenario())


def test_hub_history_is_bounded():
    async def scenario():
        hub = BroadcastHub(["en"], history_limit=5)
        for i in range(20):
            await hub.publish({"type": "line", "id": str(i)})
        v = FakeViewer()
        backlog = await hub.add_viewer(v)
        assert len(backlog) == 5
        assert [m["id"] for m in backlog] == ["15", "16", "17", "18", "19"]

    asyncio.run(scenario())
