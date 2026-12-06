"""Return only allowlisted provider error identifiers and an explicit HTTP status."""

import re


SYMBOLS = (
    "unsupported_country_region_territory",
    "unsupported_country",
    "unsupported_region",
    "country_not_supported",
    "region_not_supported",
    "LOCATION_NOT_ELIGIBLE",
    "UNSUPPORTED_LOCATION",
    "VALIDATION_REQUIRED",
    "verification_required",
    "permission_error",
    "authentication_error",
    "rate_limit_error",
    "request_forbidden",
)
_SYMBOL_PATTERN = re.compile(r"\b(?:" + "|".join(re.escape(value) for value in SYMBOLS) + r")\b", re.I)
_BY_CASE = {value.casefold(): value for value in SYMBOLS}
_HTTP = re.compile(r"\b(?:HTTP(?:/\d+(?:\.\d+)?)?|unexpected status|status(?:_code)?|API Error)"
                   r"[\s\":=]+([45]\d\d)\b|\b(403)\s+Forbidden\b|^([45]\d\d)\b", re.I)


def error_codes(text):
    codes = []
    http = _HTTP.search(text)
    if http:
        codes.append("HTTP " + next(match for match in http.groups() if match))
    if symbol := _SYMBOL_PATTERN.search(text):
        codes.append(_BY_CASE[symbol.group().casefold()])
    elif re.search(r"\b(?:error[_ -]?id|error[_ -]?code|code)\b[^\r\n]{0,80}\b1008\b", text, re.I):
        codes.append("1008")
    return codes


def validated_error_codes(values):
    if not isinstance(values, list):
        return []
    codes = []
    for value in values[:3]:
        if (isinstance(value, str) and
                (value in SYMBOLS or value == "1008" or re.fullmatch(r"HTTP [45]\d\d", value))):
            if value not in codes:
                codes.append(value)
    return codes
