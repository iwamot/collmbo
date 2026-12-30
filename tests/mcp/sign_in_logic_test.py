from itertools import product

from app.mcp.sign_in_logic import SignInPrompt, prompt_to_show, prompts_of


def test_a_person_is_shown_all_of_their_own_sign_ins_and_nobody_elses():
    # One ID starts with the other, and both sign in to servers of one name.
    keys = list(product(["U1", "U12"], ["Mail", "日本"]))
    # One that waits for its link, one that has it, and one that is over.
    kinds = [SignInPrompt("processing"), SignInPrompt("https://a.example", "c1"), None]
    for picked in product(kinds, repeat=len(keys)):
        prompts = dict(zip(keys, picked, strict=True))
        given = dict(prompts)
        shown = {
            (user_id, server_name): prompt
            for user_id in ("U1", "U12", "U2")
            for server_name, prompt in prompts_of(prompts, user_id).items()
        }
        assert shown == {key: p for key, p in given.items() if p is not None}
        assert prompts == given


def test_a_sign_in_shows_its_prompt_until_it_is_over():
    for prompt in (SignInPrompt("processing"), SignInPrompt("https://a.example", "c")):
        assert prompt_to_show(prompt, over=False) == prompt
        assert prompt_to_show(prompt, over=True) is None
