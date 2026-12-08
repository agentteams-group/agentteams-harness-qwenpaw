from qwenpaw_worker import prompt_origin


def message(**fields):
    return {**{"event_id": "$input", "room_id": "!team:test", "sender_id": "@human:test"}, **fields}


def offer():
    return prompt_origin.offer("!team:test", "$input", "@human:test")


def test_metadata_cannot_create_or_reuse_a_turn_authority():
    assert prompt_origin.activate(message(_prompt_origin_permit="$input")) is None
    permit = offer()
    token = prompt_origin.activate(message(_prompt_origin_permit=permit))
    assert token is not None
    try:
        assert prompt_origin.activate(message(_prompt_origin_permit=permit)) is None
        binding = prompt_origin._active.get()
        prompt_origin.revoke("!different:test")
        assert not binding.revoked.is_set()
        prompt_origin.revoke("!team:test")
        assert binding.revoked.is_set()
    finally:
        prompt_origin.finish(token)


def test_wrong_sender_or_merged_inputs_discard_authority():
    assert prompt_origin.activate(message(_prompt_origin_permit=offer(), sender_id="@other:test")) is None
    merged = message(_prompt_origin_permit=offer(), matrix_input_sources=[{}, {}])
    assert prompt_origin.activate(merged) is None
