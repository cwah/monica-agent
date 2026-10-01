"""Comment collection and the answered-thread rule, against a fake client."""

from __future__ import annotations

import pytest

from monica.integrations.notion.feedback import NotionFeedbackRepository
from monica.models.feedback import FeedbackScope

BOT = "bot-monica"
HUMAN = "user-catherine"


class FakeNotion:
    def __init__(self, comments_by_page):
        self._comments = comments_by_page
        self.created: list[dict] = []
        outer = self

        class _DB:
            def retrieve(self, database_id):
                return {"data_sources": [{"id": f"ds-{database_id}"}]}

        class _DS:
            def query(self, data_source_id, page_size=100, start_cursor=None, **kw):
                rows = [
                    {"id": pid, "properties": {"Name": {"type": "title",
                     "title": [{"plain_text": pid.replace("-", " ").title()}]}}}
                    for pid in outer._comments
                ]
                return {"results": rows, "has_more": False, "next_cursor": None}

        class _Comments:
            def list(self, block_id, **kw):
                return {"results": outer._comments.get(block_id, [])}

            def create(self, discussion_id=None, rich_text=None, parent=None, **kw):
                text = "".join(t["text"]["content"] for t in rich_text)
                outer.created.append({"discussion_id": discussion_id, "text": text})
                for comments in outer._comments.values():
                    for c in comments:
                        if c.get("discussion_id") == discussion_id:
                            comments.append({
                                "id": f"reply-{len(outer.created)}",
                                "discussion_id": discussion_id,
                                "created_by": {"id": BOT},
                                "rich_text": [{"plain_text": text}],
                            })
                            return {}
                return {}

        class _Users:
            def me(self):
                return {"id": BOT}

        self.databases, self.data_sources = _DB(), _DS()
        self.comments, self.users = _Comments(), _Users()


def comment(cid, disc, author, text):
    return {"id": cid, "discussion_id": disc, "created_by": {"id": author},
            "rich_text": [{"plain_text": text}]}


@pytest.fixture
def repo_factory():
    def make(comments_by_page):
        client = FakeNotion(comments_by_page)
        return NotionFeedbackRepository(
            client, databases={FeedbackScope.RECIPE: "recipes-db"}
        ), client
    return make


def test_human_comment_is_actionable(repo_factory):
    repo, _ = repo_factory({"japchae": [comment("c1", "d1", HUMAN, "use 1 lb beef")]})
    batch = repo.collect([FeedbackScope.RECIPE])
    assert len(batch.actionable) == 1
    assert batch.actionable[0].text == "use 1 lb beef"
    assert batch.actionable[0].target_name == "Japchae"


def test_monicas_own_comments_are_not_feedback(repo_factory):
    """Monica must not treat her own notes as a to-do list."""
    repo, _ = repo_factory({"japchae": [comment("c1", "d1", BOT, "planned this week")]})
    assert repo.collect([FeedbackScope.RECIPE]).actionable == []


def test_a_thread_monica_replied_in_counts_as_answered(repo_factory):
    repo, _ = repo_factory({
        "japchae": [
            comment("c1", "d1", HUMAN, "use 1 lb beef"),
            comment("c2", "d1", BOT, "picked up"),
        ],
        "ramen": [comment("c3", "d2", HUMAN, "noodles go soggy")],
    })
    batch = repo.collect([FeedbackScope.RECIPE])
    assert {f.text for f in batch.actionable} == {"noodles go soggy"}


def test_replying_marks_the_thread_answered(repo_factory):
    repo, client = repo_factory({"japchae": [comment("c1", "d1", HUMAN, "use 1 lb beef")]})
    assert len(repo.collect([FeedbackScope.RECIPE]).actionable) == 1

    assert repo.reply("d1", "Picked up.")
    assert client.created == [{"discussion_id": "d1", "text": "Picked up."}]
    assert repo.collect([FeedbackScope.RECIPE]).actionable == []


def test_unreadable_page_does_not_stop_the_sweep(repo_factory):
    repo, client = repo_factory({
        "broken": [comment("c1", "d1", HUMAN, "first")],
        "fine": [comment("c2", "d2", HUMAN, "second")],
    })
    original = client.comments.list

    def flaky(block_id, **kw):
        if block_id == "broken":
            raise RuntimeError("notion is having a day")
        return original(block_id=block_id, **kw)

    client.comments.list = flaky
    batch = repo.collect([FeedbackScope.RECIPE])
    assert [f.text for f in batch.actionable] == ["second"]
