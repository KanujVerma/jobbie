import pytest
from playwright.sync_api import Error, sync_playwright

URL = "https://job-boards.greenhouse.io/example/jobs/123"
TITLE = "Junior Example Engineer"
SELECT = "multi_value_single_select"
CONTACT = [
    ("First Name", "first_name", "text", "Sample"),
    ("Last Name", "last_name", "text", "Applicant"),
    ("Email", "email", "email", "candidate@example.invalid"),
    ("Phone", "phone", "tel", "2025550101"),
]
CHOICES = [
    ("Are you authorized to work in the U.S.?", "question_1", "Yes"),
    ("Will you now or in the future require sponsorship for employment visa status?", "question_2", "No"),
    ("Can you code in Python?", "question_3", "Yes"),
]
PROFILE = {
    "facts": {"skills": ["Python"]},
    "application": {
        **{field: value for _, field, _, value in CONTACT},
        "us_work_authorized": True, "requires_sponsorship": False,
    },
}


def question(label, key, kind):
    return {"label": label, "fields": [{
        "name": key, "type": kind, "values": [{"label": "Yes"}, {"label": "No"}],
    }]}


QUESTIONS = [
    *[question(label, key, "input_text") for label, key, _, _ in CONTACT],
    *[question(label, key, SELECT) for label, key, _ in CHOICES],
    question("Are you willing to relocate if required?", "question_4", SELECT),
]
PACKET = {"application_url": URL, "title": TITLE, "application_questions": QUESTIONS}


def dropdown(label, key):
    return f"""
    <label for="{key}">{label}</label>
    <div class="select__control">
      <div class="select__placeholder">Select...</div>
      <input id="{key}" role="combobox" aria-expanded="false" onkeydown="menu(event)">
    </div>
    """


def application_form():
    contact = "".join(
        f'<label for="{key}">{label}</label><input id="{key}" type="{kind}">'
        for label, key, kind, _ in CONTACT
    )
    choices = "".join(dropdown(label, key) for label, key, _ in CHOICES)
    return f"""
    <h1>{TITLE}</h1>
    <form id="application-form" action="/example/jobs/123" onsubmit="window.submits++; event.preventDefault()">
      {contact}
      {choices}
      {dropdown("Are you willing to relocate if required?", "question_4")}
      <label for="resume">Resume/CV</label><input id="resume" type="file">
      <button type="submit">Submit application</button>
    </form>
    <script>
      window.submits = 0;
      function menu(event) {{
        const input = event.target;
        const root = input.closest('.select__control');
        const id = 'react-select-' + input.id + '-listbox';
        if (event.key === 'Escape') {{
          document.getElementById(id)?.remove();
          input.setAttribute('aria-expanded', 'false');
        }}
        if (event.key !== 'ArrowDown') return;
        const list = document.createElement('div');
        list.id = id;
        list.setAttribute('role', 'listbox');
        list.setAttribute('aria-multiselectable', 'false');
        input.setAttribute('aria-expanded', 'true');
        input.setAttribute('aria-controls', id);
        for (const choice of ['Yes', 'No']) {{
          const option = document.createElement('div');
          option.setAttribute('role', 'option');
          option.textContent = choice;
          option.onclick = () => {{
            const value = root.querySelector('.select__placeholder');
            value.className = 'select__single-value';
            value.textContent = choice;
            list.remove();
            input.setAttribute('aria-expanded', 'false');
          }};
          list.append(option);
        }}
        root.append(list);
      }}
    </script>
    """


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(headless=True)
        except Error as error:
            if "Executable doesn't exist" not in str(error):
                raise
            pytest.skip("Install Playwright Chromium to run the local form tests.")
        yield browser
        browser.close()


@pytest.fixture
def page(browser):
    # Playwright supplies an owned synthetic document at the official-shaped URL.
    # Every request is intercepted. No live employer page is loaded.
    context = browser.new_context(service_workers="block")
    context.route("**/*", lambda route: route.fulfill(
        content_type="text/html", body=application_form()
    ) if route.request.is_navigation_request() else route.abort())
    page = context.new_page()
    page.goto(URL)
    yield page
    context.close()


@pytest.mark.parametrize("email_type", ["email", "text"], ids=["native-email", "text-autocomplete-email"])
def test_fills_seven_verified_controls_and_leaves_final_review_to_owner(page, email_type):
    from src.application_autofill import fill_greenhouse

    if email_type == "text":
        page.locator("#email").evaluate("""(input) => {
            input.type = 'text';
            input.autocomplete = 'email';
        }""")

    result = fill_greenhouse(page, PACKET, PROFILE)
    assert result == {"filled": 7, "no prepared answer": 1}
    for _, key, _, value in CONTACT:
        assert page.locator("#" + key).input_value() == value
    assert page.locator(".select__single-value").all_text_contents() == [
        answer for _, _, answer in CHOICES
    ]
    assert page.locator("#question_4").get_attribute("aria-expanded") == "false"
    assert page.locator("#resume").input_value() == ""
    assert page.evaluate("window.submits") == 0
    assert page.url == URL


@pytest.mark.parametrize("autocomplete", [None, "username"], ids=["no-hint", "username-hint"])
def test_skips_text_input_without_email_autocomplete(page, autocomplete):
    from src.application_autofill import fill_greenhouse

    page.locator("#email").evaluate("""(input, autocomplete) => {
        input.type = 'text';
        if (autocomplete !== null) input.autocomplete = autocomplete;
    }""", autocomplete)

    result = fill_greenhouse(page, PACKET, PROFILE)
    assert result == {"filled": 6, "unsupported field": 1, "no prepared answer": 1}
    assert page.locator("#email").input_value() == ""
    assert page.evaluate("window.submits") == 0


def test_skips_owner_values_and_ambiguous_or_changed_controls(page):
    from src.application_autofill import fill_greenhouse

    page.locator("#email").fill("manual@example.invalid")
    page.locator("#question_2").press("ArrowDown")
    page.get_by_role("option", name="Yes", exact=True).click()
    page.evaluate("""() => {
        document.querySelector('#phone').type = 'password';
        const copy = document.querySelector('#first_name').cloneNode();
        copy.id = 'duplicate';
        copy.setAttribute('aria-label', 'First Name');
        document.querySelector('#application-form').append(copy);
    }""")
    result = fill_greenhouse(page, PACKET, PROFILE)
    assert result == {
        "filled": 3, "already filled": 2, "field missing or ambiguous": 1,
        "unsupported field": 1, "no prepared answer": 1,
    }
    assert page.locator("#email").input_value() == "manual@example.invalid"
    assert page.locator("#question_2").locator("..").locator(".select__single-value").inner_text() == "Yes"
    assert page.locator("#phone").input_value() == ""
    assert page.locator("#first_name").input_value() == ""
    assert page.evaluate("window.submits") == 0


@pytest.mark.parametrize("target", [
    "https://job-boards.greenhouse.io/example/jobs/1234",
    "https://job-boards.greenhouse.io/other/jobs/123",
    "https://job-boards.greenhouse.io.example.invalid/example/jobs/123",
    "https://my.greenhouse.io/example/jobs/123",
])
def test_refuses_wrong_posting_before_filling(page, target):
    from src.application_autofill import fill_greenhouse

    page.goto(target)
    with pytest.raises(ValueError, match="exact verified Greenhouse posting"):
        fill_greenhouse(page, PACKET, PROFILE)
    assert page.locator("#email").input_value() == ""
    assert page.evaluate("window.submits") == 0


def test_refuses_a_form_pointing_to_another_posting(page):
    from src.application_autofill import fill_greenhouse

    page.locator("form").evaluate("(form) => form.action = '/example/jobs/124'")
    with pytest.raises(ValueError, match="exact verified Greenhouse posting"):
        fill_greenhouse(page, PACKET, PROFILE)
    assert page.locator("#email").input_value() == ""


@pytest.mark.parametrize("decisions, expected_online, expected_fields", [
    (["q"], [True], 0), (["", "q"], [True, False], 7), (["", "", ""], [True, False, True], 7),
])
def test_owner_controls_fill_and_reconnection(
    page, monkeypatch, capsys, decisions, expected_online, expected_fields,
):
    from src.application_autofill import _review_page

    pending = iter(decisions)
    observed = []

    def decide(prompt):
        observed.append(page.evaluate("navigator.onLine"))
        return next(pending)

    monkeypatch.setattr("builtins.input", decide)
    _review_page(page, URL, PACKET, PROFILE)
    assert observed == expected_online
    output = capsys.readouterr().out
    assert ("7 filled" in output) == bool(expected_fields)
    assert all(value not in output for _, _, _, value in CONTACT)
    assert page.evaluate("window.submits") == 0
