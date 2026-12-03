"""Prepare private, reviewable answers for verified public application questions."""
import re

from src.screening_providers import REASONING_MODEL

_TEXT_FIELDS = {
    "first name": "first_name", "last name": "last_name", "preferred first name": "preferred_first_name",
    "email": "email", "phone": "phone",
}
_YES_NO_FIELDS = {
    "are you authorized to work in the u.s.?": "us_work_authorized",
    "are you legally authorized to work in the united states?": "us_work_authorized",
    "will you now or in the future require sponsorship for employment visa status?": "requires_sponsorship",
}
_FIELDS = set(_TEXT_FIELDS.values()) | set(_YES_NO_FIELDS.values()) | {"statements"}


def validate_application_profile(value):
    if not isinstance(value, dict) or set(value) - _FIELDS:
        raise ValueError("Unsupported application profile field.")
    for key, item in value.items():
        if key in _YES_NO_FIELDS.values():
            valid = type(item) is bool
        elif key == "statements":
            valid = (isinstance(item, list) and len(item) <= 32
                     and all(isinstance(s, str) and s.strip() and len(s) <= 500 for s in item))
        else:
            valid = isinstance(item, str) and item.strip() and len(item) <= 300
        if not valid:
            raise ValueError(f"Invalid application profile field: {key}.")


def prepare_answers(questions, profile, *, draft=None):
    application = profile.get("application", {})
    skills = profile["facts"].get("skills", [])
    skills = {s.strip().casefold() for s in skills} if isinstance(skills, list) else set()
    answers, open_questions = [], {}
    for i, question in enumerate(questions):
        label = question["label"]
        fields = question["fields"]
        row = {"question": label, "required": question.get("required"), "status": "needs_owner"}
        answers.append(row)
        if len(fields) != 1:
            continue
        field = fields[0]
        kind = field.get("type")
        key = " ".join(label.casefold().split())
        if kind == "input_text" and key in _TEXT_FIELDS:
            source = _TEXT_FIELDS[key]
            if source in application:
                row.update(status="prepared", answer=application[source], source="application." + source)
        elif kind == "multi_value_single_select":
            source = _YES_NO_FIELDS.get(key)
            value = application.get(source)
            skill = re.fullmatch(r"can you (?:code|program) in ([a-z0-9+#. -]+)\?", key)
            if skill and skill[1] in skills:
                source, value = "skills", True
            if type(value) is bool:
                target = "yes" if value else "no"
                choices = field.get("values")
                if not isinstance(choices, list):
                    continue
                options = [v.get("label") for v in choices if isinstance(v, dict)]
                matching = [s for s in options if isinstance(s, str) and s.strip().casefold() == target]
                if len(matching) == 1:
                    row.update(status="prepared", answer=matching[0],
                               source="skills" if source == "skills" else "application." + source)
        elif kind == "textarea" and len(label) <= 800 and re.search(
                r"\b(project|projects|experience|accomplishments|skills|goals)\b", key):
            open_questions[str(i)] = label

    statements = application.get("statements", [])
    if draft and open_questions and statements:
        selections = draft(open_questions, statements)
        if not isinstance(selections, dict) or set(selections) - set(open_questions):
            raise ValueError("Invalid model question selection.")
        for question_id, indexes in selections.items():
            if (not isinstance(indexes, list) or len(indexes) > 4
                    or any(type(i) is not int or not 0 <= i < len(statements) for i in indexes)
                    or len(set(indexes)) != len(indexes)):
                raise ValueError("Invalid model evidence selection.")
            if indexes:
                answers[int(question_id)].update(status="draft_for_review", answer=" ".join(statements[i] for i in indexes),
                                                 sources=[f"application.statements[{i}]" for i in indexes],
                                                 model=REASONING_MODEL)
    return answers
