"""Locators shared by document captures and the citation checker."""
import re

SHEET_CELL = r"(?:[\w.]+|'(?:[^'\r\n]|'')+')![A-Z]{1,3}[1-9]\d*"
PARAGRAPH = r"¶\s*\d+"
DOCUMENT = rf"(?:p\.\s*\d+|slide \d+|sheet \d+ row \d+|{SHEET_CELL})"
BLOCK = re.compile(rf"^\*\*\[({DOCUMENT})\]\*\*(?:[ \t]+(.*))?$")


MODEL_READING = re.compile(
    rf"(?m)^(\*\*\[({DOCUMENT}|{PARAGRAPH})\]\*\*)[ \t]+\(model reading(?:, untraced)?\)(?:[ \t]+.*)?$"
)


def without_model_readings(text, front):
    """Keep document locators available for citations without exposing model text to quote checks."""
    if front.get("method") != "document":
        return text
    if str(front.get("parser")).startswith("model:openai:"):
        return MODEL_READING.sub(r"\1", text)
    readings = front.get("model_readings") or []
    if not readings:
        return text
    # A supplemental slide reading shares its locator with the preceding code block.
    last = {normalize(match[2]): match.start() for match in MODEL_READING.finditer(text)}
    return MODEL_READING.sub(lambda m: m[1] if normalize(m[2]) in readings
                             and m.start() == last[normalize(m[2])] else m[0], text)


def normalize(label):
    if re.fullmatch(PARAGRAPH, label):
        return "¶" + label[1:].strip()
    if re.fullmatch(r"p\.\s*\d+", label):
        return "p. " + label[2:].strip()
    return label


def cell(sheet, coordinate):
    escaped = sheet.replace("'", "''")
    name = sheet if re.fullmatch(r"[\w.]+", sheet) else f"'{escaped}'"
    return f"{name}!{coordinate}"
