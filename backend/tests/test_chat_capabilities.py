"""What Sutra tells a client about an agent names the model that answers, not one its purpose replaced."""

from app.api.routes import chat


async def test_it_names_the_first_choice(monkeypatch):
    info = {"id": "a", "llm_provider": "ollama", "llm_model": "old", "purpose_id": "p", "enabled_tools": []}
    monkeypatch.setattr(chat.agent_manager, "get_info", lambda i: info if i == "a" else None)

    class Purpose:
        def get_slots(self):
            return [{"provider": "groq", "model": "new"}]

    class Db:
        async def get(self, _model, _id):
            return Purpose()

    told = await chat.chat_capabilities("a", Db())
    assert (told["provider"], told["model"], told["running"]) == ("groq", "new", True)
    assert (await chat.chat_capabilities("b", Db()))["model"] is None
