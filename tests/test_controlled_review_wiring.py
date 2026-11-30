from topicwatch.controlled_eval import ControlledProvider


async def test_controlled_provider_delegates_review_to_configured_model():
    class Model:
        async def review_note(self, note):
            assert note == {"synthetic": "note"}
            return {"synthetic": "review"}

    provider = ControlledProvider(Model())
    reviewer = getattr(provider, "review_note", None)
    assert reviewer is not None
    assert await reviewer({"synthetic": "note"}) == {"synthetic": "review"}
