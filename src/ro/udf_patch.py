"""Case-local UDF patching shared by the solver and validation."""

import re


def replace_define_real(text, macro_name, new_value):
    """Replace a real/float #define value in a C source string.

    Matches one decimal or scientific literal after `#define NAME`.
    Raises if the macro is missing or appears more than once.
    """
    formatted = format(float(new_value), ".10g")
    pattern = (
        rf"(^\s*#define\s+{re.escape(macro_name)}\s+)"
        rf"([-+]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][-+]?\d+)?)"
        rf"(.*$)"
    )
    replacement = rf"\g<1>{formatted}\g<3>"

    found = list(re.finditer(pattern, text, flags=re.MULTILINE))
    if len(found) != 1:
        raise ValueError(
            f'Could not find exactly one real macro definition for "{macro_name}".'
        )

    new_text, count = re.subn(
        pattern,
        replacement,
        text,
        count=1,
        flags=re.MULTILINE,
    )
    if count != 1:
        raise ValueError(
            f'Could not find exactly one real macro definition for "{macro_name}".'
        )

    return new_text


def replace_define_int(text, macro_name, new_value):
    """Replace an integer #define value in a C source string."""
    pattern = rf"(^\s*#define\s+{re.escape(macro_name)}\s+)([-+]?\d+)(.*$)"
    replacement = rf"\g<1>{int(new_value)}\g<3>"

    new_text, count = re.subn(
        pattern,
        replacement,
        text,
        count=1,
        flags=re.MULTILINE,
    )

    if count != 1:
        raise ValueError(
            f'Could not find exactly one integer macro definition for "{macro_name}".'
        )

    return new_text


def patch_case_udf(source: bytes, salt_yi_index: int, velocity: float) -> bytes:
    """Reproduce the solver's UTF-8 text read and LF-only write in memory."""
    text = source.decode("utf-8", errors="ignore").replace("\r\n", "\n").replace("\r", "\n")
    text = replace_define_int(text, "SALT_YI_INDEX", salt_yi_index)
    return replace_define_real(text, "U_TARGET", velocity).encode("utf-8")
