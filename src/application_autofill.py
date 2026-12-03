"""Owner-invoked assistance for Greenhouse-hosted guest applications."""
from collections import Counter
import re
import sys
from urllib.parse import urljoin, urlsplit

from playwright.sync_api import Error, sync_playwright

from src.adapters.public_board import public_https_url
from src.application_answers import prepare_answers


_HOST = "job-boards.greenhouse.io"
_POST_PATH = re.compile(r"/[A-Za-z0-9_-]+/jobs/[1-9][0-9]*/?")
_CONTACT_TYPES = {
    "first_name": "text", "last_name": "text", "preferred_name": "text",
    "email": "email", "phone": "tel",
}
_WRONG_POST = "Open the exact verified Greenhouse posting in the review window."


def _guest_url(value):
    verified = public_https_url(value, {_HOST})
    if not verified or not _POST_PATH.fullmatch(urlsplit(verified).path):
        raise ValueError("Form assistance requires a direct Greenhouse guest posting.")
    return f"https://{_HOST}{urlsplit(verified).path.rstrip('/')}"


def _check_posting(page, url, title):
    form = page.locator("form#application-form")
    if (len(page.context.pages) != 1 or page.url.split("#", 1)[0] != url
            or page.get_by_role("heading", level=1, name=title, exact=True).count() != 1
            or form.count() != 1 or urljoin(url, form.get_attribute("action") or "") != url):
        raise ValueError(_WRONG_POST)


def _fill_control(page, question, field, answer, check_posting):
    field_id, kind = field.get("name"), field.get("type")
    text_type = _CONTACT_TYPES.get(field_id) if kind == "input_text" else None
    is_choice = (kind == "multi_value_single_select"
                 and re.fullmatch(r"question_[0-9]+", field_id or ""))
    if not (text_type or is_choice):
        return "unsupported field"

    check_posting()
    form = page.locator("form#application-form")
    role = "combobox" if is_choice else "textbox"
    matches = form.get_by_role(role, name=question["label"], exact=True, include_hidden=True)
    field_locator = form.locator(f"input#{field_id}")
    if field_locator.count() != 1 or matches.count() > 1:
        return "field missing or ambiguous"
    control = field_locator.element_handle()
    if not control.evaluate("""(input, type) => {
        const isEmailTextInput = type === 'email'
            && input.getAttribute('type') === 'text'
            && input.getAttribute('autocomplete') === 'email';
        return input.form?.id === 'application-form' && (input.type === type || isEmailTextInput);
    }""", text_type or "text"):
        return "unsupported field"
    if matches.count() != 1 or matches.get_attribute("id") != field_id:
        return "field missing or ambiguous"
    if not (control.is_visible() and control.is_editable()):
        return "field unavailable"
    if control.input_value():
        return "already filled"

    if text_type:
        limit = control.get_attribute("maxlength")
        if any(ord(char) < 32 for char in answer) or (
            limit and limit.isdecimal() and len(answer.encode("utf-16-le")) // 2 > int(limit)
        ):
            return "unsupported answer"
        check_posting()
        control.fill(answer)
        return "filled" if control.input_value() == answer else "check changed value"

    if control.get_attribute("aria-expanded") != "false":
        return "field unavailable"
    state = control.evaluate("""(input) => {
        const widget = input.closest('.select__control');
        if (widget?.querySelector('.select__single-value')) return 'already filled';
        return widget?.querySelectorAll('.select__placeholder').length === 1
            ? 'empty' : 'unsupported field';
    }""")
    if state != "empty":
        return state

    check_posting()
    control.press("ArrowDown")
    check_posting()
    # Greenhouse mounts a single-choice listbox tied to this particular input.
    list_id = f"react-select-{field_id}-listbox"
    menu = form.locator(f'div[role="listbox"][aria-multiselectable="false"]#{list_id}')
    options = menu.get_by_role("option", name=answer, exact=True)
    if control.get_attribute("aria-controls") != list_id or options.count() != 1:
        control.press("Escape")
        return "choice missing or ambiguous"
    option = options.element_handle()
    if not option.evaluate("""(option) => option.tagName === 'DIV'
        && option.getAttribute('aria-disabled') !== 'true' && !option.childElementCount"""):
        control.press("Escape")
        return "unsupported choice"
    check_posting()
    option.click()
    selected = control.evaluate(
        "(input) => input.closest('.select__control')?.querySelector('.select__single-value')?.textContent"
    )
    return "filled" if selected and selected.strip() == answer else "check changed value"


def fill_greenhouse(page, packet, profile):
    """Fill only exact, empty controls while the review window is offline."""
    url = _guest_url(packet["application_url"])

    def check_posting():
        _check_posting(page, url, packet["title"])

    check_posting()
    questions = packet["application_questions"]
    labels = Counter(" ".join(q["label"].casefold().split()) for q in questions)
    ids = Counter(name for q in questions for f in q["fields"]
                  if isinstance(name := f.get("name"), str))
    answers = prepare_answers(questions, profile)
    page.context.set_offline(True)
    results = Counter(filled=0)
    for question, row in zip(questions, answers, strict=True):
        if row["status"] != "prepared":
            results["no prepared answer"] += 1
            continue
        field, = question["fields"]
        field_id = field.get("name")
        if not isinstance(field_id, str):
            results["unsupported field"] += 1
            continue
        if (labels[" ".join(question["label"].casefold().split())] != 1
                or ids[field_id] != 1):
            results["question ambiguous"] += 1
            continue
        results[_fill_control(page, question, field, row["answer"], check_posting)] += 1
    check_posting()
    return dict(results)


def _review_page(page, url, packet, profile):
    print(url)
    if input("Review this guest application in the browser. Press Enter to fill empty fields or type q to stop. "):
        return
    results = fill_greenhouse(page, packet, profile)
    print(", ".join(f"{count} {reason}" for reason, count in results.items()))
    if input("Review the answers in the browser. Press Enter to reconnect for manual completion or type q to discard. "):
        return
    _check_posting(page, url, packet["title"])
    page.context.set_offline(False)
    input("Complete the application yourself. Press Enter when ready to close this window. ")


def review_greenhouse(packet, profile):
    """Keep the browser open until the owner finishes or discards the review."""
    url = _guest_url(packet["application_url"])
    if not packet.get("application_questions"):
        raise ValueError("Form assistance requires questions verified for this exact posting.")
    if not sys.stdin.isatty():
        raise ValueError("Form assistance requires an interactive terminal.")
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=False)
            context = browser.new_context(accept_downloads=False, service_workers="block")
            page = context.new_page()
            page.set_default_timeout(2500)
            page.goto(url, wait_until="domcontentloaded", timeout=15000)
            _review_page(page, url, packet, profile)
    except (EOFError, KeyboardInterrupt):
        print("\nApplication review ended.")
    except Error:
        raise ValueError(
            "The Chromium review window could not continue. Install Playwright Chromium if needed, "
            "or reopen the verified link to fill it manually."
        ) from None
