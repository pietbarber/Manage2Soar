from utils.templatetags.plain_text import plain_text


def test_plain_text_decodes_entities_and_preserves_literal_ampersands():
    assert (
        plain_text(
            "<p>AT&T and R&D. R&copywriter; &amp;lt; Wind &amp; lift&nbsp; "
            "didn&rsquo;t cooperate.</p>"
        )
        == "AT&T and R&D. R&copywriter; &lt; Wind & lift  didn’t cooperate."
    )


def test_plain_text_offsets_follow_only_newline_characters():
    for separator in ("\r", "\u2028"):
        source = f"<p>R&copywriter;{separator}content\n&amp;</p>"
        expected = f"R&copywriter;{separator}content\n&"
        assert plain_text(source) == expected


def test_plain_text_preserves_unknown_semicolon_terminated_entity_names():
    assert plain_text("<p>R&copywriter;</p>") == "R&copywriter;"
