from whisperradar.plan2 import webroute as W


class FakeTransport:
    def __init__(self):
        self.calls = []

    def ask(self, site, prompt, files=(), new_chat=True, ready=None):
        self.calls.append((site, new_chat, ready))
        return '```json\n{"scenes": []}\n```'


def test_web_ask_uses_a_new_chat_and_a_json_ready_check():
    t = FakeTransport()
    reply = W.WebAsk(t, "gemini", log=lambda m: None)("chunk_01", "prompt text")
    assert "scenes" in reply
    site, new_chat, ready = t.calls[0]
    assert site == "gemini" and new_chat is True and ready is W.json_ready


def test_ready_check_waits_for_valid_json():
    assert W.json_ready('Here:\n```json\n{"prompts": []}\n```')
    assert not W.json_ready('{"prompts": [{"id": "S01_01", "prom')
    assert not W.json_ready("")
    assert W.json_ready.ready_wait > 0


def test_choices_end_with_copy_paste_and_copy_paste_needs_a_folder(tmp_path):
    assert W.route_choices(["a", "b"]) == ["a", "b", "copy-paste"]
    try:
        with W.open_ask("copy-paste"):
            pass
        raise AssertionError("expected ValueError")
    except ValueError:
        pass
    with W.open_ask("copy-paste", folder=tmp_path) as ask:
        assert ask.__class__.__name__ == "FileAsk"
