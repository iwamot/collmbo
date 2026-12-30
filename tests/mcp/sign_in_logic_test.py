import pytest

from app.mcp.sign_in_logic import SignInPrompt, prompt_to_show, prompts_of

WAITING = SignInPrompt("processing")
LINK = SignInPrompt("https://a.example", "c1")


@pytest.mark.parametrize(
    ("prompts", "expected"),
    [
        (
            {("U1", "Mail"): WAITING, ("U1", "日本"): LINK},
            {"Mail": WAITING, "日本": LINK},
        ),
        # One that is over is not shown.
        ({("U1", "Mail"): None, ("U1", "日本"): LINK}, {"日本": LINK}),
        ({("U1", "Mail"): None}, {}),
        # Nor is another person's, though one ID starts with the other.
        ({("U12", "Mail"): LINK, ("U1", "Mail"): WAITING}, {"Mail": WAITING}),
        ({("U1", "Mail"): WAITING, ("U12", "Mail"): LINK}, {"Mail": WAITING}),
        ({("U12", "Mail"): LINK}, {}),
        ({}, {}),
    ],
)
def test_prompts_of(
    prompts: dict[tuple[str, str], SignInPrompt | None],
    expected: dict[str, SignInPrompt],
):
    assert prompts_of(prompts, "U1") == expected


@pytest.mark.parametrize(
    ("prompt", "over", "expected"),
    [
        (WAITING, False, WAITING),
        (LINK, False, LINK),
        (WAITING, True, None),
        (LINK, True, None),
    ],
)
def test_prompt_to_show(
    prompt: SignInPrompt, over: bool, expected: SignInPrompt | None
):
    assert prompt_to_show(prompt, over=over) == expected
