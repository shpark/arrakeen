"""Replace likely secrets in text before it leaves the collector.

Best effort: when in doubt a value next to a secret-sounding name is masked.

Every pattern must stay linear on hostile input. Runs are possessive or bounded,
and nothing scans a long run, fails, and starts again inside that same run.
"""

import math
import re
from collections import Counter

MASK = "[masked]"

# --- names that announce a secret -------------------------------------------

_SECRET_NAME = re.compile(
    r"password|passwd|passphrase|passcode|secret(?!ar)|credential|token(?!i[sz])"
    r"|(?:api|private|access|auth|signing|encryption|master|account)[ _.-]?key"
    r"|_pass$|_pwd$|^_auth$|^(?:proxy[_-])?authorization$|^(?:set[_-])?cookie$"
)
# token_count, passwordFile, secret-name, token.py ... describe a secret, they do not hold it.
_ABOUT_NAME = re.compile(
    r"[_.](?:files?|path|dir|counts?|limit|budget|usage|used|url|uri|endpoint|name|type|ttl"
    r"|expiry|expires|expires_(?:in|at)|length|len|size|policy|field|stdin|id"
    r"|py|js|ts|tsx|jsx|go|rs|rb|java|kt|swift|c|h|cpp|cs|php|sh|md|txt|json|ya?ml|toml|html|css)$"
)
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def _name_kind(name):
    """'secret', 'tokens' (plural: usually an LLM token count) or None."""
    snake = _CAMEL.sub("_", name).lower().replace("-", "_")
    if not _SECRET_NAME.search(snake) or _ABOUT_NAME.search(snake):
        return None
    if not _SECRET_NAME.search(snake.replace("tokens", "")):
        return "tokens"
    return "secret"


def _looks_like_key(value):
    """For names like `tokens`: tell "abc123xyz" from "500k" or "input"."""
    return len(value) > 200 or bool(
        re.match(r"(?=\D*\d)(?=[^A-Za-z]*[A-Za-z])\D.{7}", value, re.S)
    )


# --- name=value, name: value, "name":"value", --name value --------------------

_QUOTE = r"""\\{0,3}["'`]"""
_HEAD = re.compile(
    rf"""(?<![\w.-])(?:
        (?P<key>(?:api|secret|private|access|auth)[ ]key(?![\w.-])|[\w.-]++)
        (?:{_QUOTE})?\]?[ \t]*+
        (?: :[ \t]*(?:Optional\[)?str(?:ing)?\]?(?:[ ]?\|[ ]?\w{{1,20}})?[ \t]*=   # name: str = value
          | :=|=>|={{1,3}}|:(?!:)|%3D )
        [ \t]*+
      | (?P<flag>--?[a-z][\w.-]*+)(?:[ \t]++|{_QUOTE},[ \t]*+)(?!-)
    )""",
    re.I | re.X,
)
_QUOTED = re.compile(
    r"""[bfru]{0,2}(?P<q>\\{0,3}(?:\"{3}|'{3}|["'`]))
        (?P<value>(?:(?!(?P=q))(?:\\\\\\["']|\\.|[^\\\n]))*+)""",
    re.I | re.X,
)
# Punctuation ends a bare value only where it cannot be part of the secret.
_BARE = re.compile(
    r"""(?:\[[^\]\n]++\]?|\{[^}\n]++\}?)?
        (?:[^\s"'`,;&)}\]\\]
          |[,;)}\]](?=[^\s"'`,;)}\]\\])
          |["'](?=\w)
          |\\(?!["'`])
          |&(?![\w.-]{0,60}=|[\s&]|$)
        )*+""",
    re.X,
)
_REFERENCE = re.compile(
    r"\$\{\{[^}\n]{0,200}\}\}|\$\{\w{1,100}\}|\$[A-Z_][A-Z0-9_]{0,100}|\$\([^)\n]{0,200}\)"
    r"|(?:process\.env|os\.environ|os\.getenv)\b.{0,100}"
)
# "Authorization: Bearer [masked]": already handled by the header patterns.
_SCHEME_DONE = re.compile(
    r"(?:bearer|basic|token|apikey|negotiate|digest|aws4-hmac-sha256|hawk|oauth)[ \t]{1,10}"
    r"(?:\[masked\]|\$\w{1,100}|\$\{\w{1,100}\})(?![^\s\"'`\\])",
    re.I,
)
_PLAIN_WORDS = frozenset(
    "a an the is are was were be must should can will may this that these it its to for from in on "
    "of with not and or if when we you i no yes none null nil undefined true false str string int "
    "bool bytes required optional missing invalid expired empty flag option value".split()
)


def _find_value(text, pos):
    """(start, end) of the value at pos, or None."""
    quoted = _QUOTED.match(text, pos)
    if quoted:
        return quoted.span("value")
    reference = _REFERENCE.match(text, pos)
    if reference:
        return reference.span()
    return _BARE.match(text, pos).span()


def _mask_named(text):
    out = []
    done = pos = 0
    while head := _HEAD.search(text, pos):
        pos = head.end()
        kind = _name_kind(head["key"] or head["flag"])
        if not kind:
            # A flag's "value" may itself be a name: `-e password=x`.
            continue
        start, end = _find_value(text, pos)
        if start == end:
            continue
        scheme = _SCHEME_DONE.match(text, start)
        if scheme and scheme.end() >= end:
            continue
        # Slices are bounded: only short values can be harmless.
        value = text[start : min(end, start + 300)]
        if value.rstrip(".,:!?").lower() in _PLAIN_WORDS or _REFERENCE.fullmatch(value):
            continue
        if kind == "tokens" and not _looks_like_key(value):
            continue
        out += text[done:start], MASK
        done = pos = end
    out.append(text[done:])
    return "".join(out)


# --- secrets with a recognisable shape ----------------------------------------

_PEM = re.compile(
    r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----.*?"
    r"(?:-----END [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----|\Z)",
    re.S,
)
_AUTH_HEADER = re.compile(
    rf"""(authorization(?:{_QUOTE})?\]?[ \t]*+[:=][ \t]*+(?:{_QUOTE})?)
        (?:((?:bearer|basic|token|apikey|negotiate)[ \t]++)([^\s"'`\\]++)
          |((?:digest|aws4-hmac-sha256|hawk|oauth)[ \t]++)([^\n]++))""",
    re.I | re.X,
)
_BEARER = re.compile(r"\b(bearer[ \t]{1,10})([\w.~+/=-]{8,}+)", re.I | re.A)
_BASIC = re.compile(r"\b(basic[ \t]{1,10})([A-Za-z0-9+/]{8,}+={0,2})", re.I)
_COOKIE = re.compile(
    rf"""(\bcookie(?:{_QUOTE})?[ \t]*+:[ \t]*+(?:{_QUOTE})?)[\w.-]++=[^\n"'`\\]++""", re.I
)
_URL_LOGIN = re.compile(r"""(://[^\s/:@"'`]{0,200}:)([^\s/"'`]{1,500})(?=@)""")
_URL_TOKEN = re.compile(r"""(://)[^\s/:@"'`]{20,500}(?=@)""")
_CURL_USER = re.compile(r"""(?<!\S)((?:-u|--user)[ =]["']?[^\s:"']{1,100}:)(?!\d+\b)[^\s"']++""")
_QUERY = re.compile(
    r"""([?&#;](?:key|sig|signature|x-(?:amz|goog)-signature|auth|jwt|code|sas|otp|session)=)
        [^\s&#"'`<>\\]{6,}+""",
    re.I | re.X,
)

# A key may also follow an escape: "\nsk-..." in raw JSON, "%3Dsk-..." in a URL.
_KEYS = re.compile(
    r"""(?:(?<![A-Za-z0-9])|(?<=\\[nrt])|(?<=%[0-9A-Fa-f]{2}))(?:
        sk-(?:ant|proj|svcacct|admin|or)-[\w-]{8,}+
      | sk-(?=[A-Za-z_-]{0,40}\d)[\w-]{16,}+
      | gh[pousr]_[\w.-]{16,}+ | github_pat_\w{16,}+
      | gl(?:pat|ptt|rt|dt|cbt|soat|ft|imt|agent|oas|ffct)-[\w.-]{16,}+
      | xox[a-z](?:\.xox[a-z])?-[\w.-]{8,}+ | xapp-[\w-]{10,}+
      | (?:AKIA|ASIA|ABIA|ACCA)[A-Z0-9]{16}
      | AIza[\w-]{30,}+ | ya29\.[\w.-]{16,}+ | GOCSPX-[\w-]{16,}+ | 1//0[\w-]{20,}+
      | (?:sk|rk|pk)_(?:live|test)_\w{8,}+ | whsec_[\w+/=]{16,}+
      | npm_[A-Za-z0-9]{20,}+ | hf_[A-Za-z0-9]{20,}+ | pypi-[\w-]{20,}+
      | gsk_\w{20,}+ | xai-\w{20,}+ | shp(?:at|ca|pa|ss)_\w{16,}+ | dop_v1_\w{16,}+
      | lin_api_\w{16,}+ | tskey-[\w-]{16,}+ | AGE-SECRET-KEY-1\w{16,}+
      | SG\.[\w-]{16,64}\.[\w-]{16,}+
      | eyJ[\w-]{10,}+(?:\.[\w-]++){0,4}
    )""",
    re.A | re.X,
)
_WEBHOOK = re.compile(
    r"(hooks\.slack\.com/(?:services|workflows|triggers)/|discord(?:app)?\.com/api/webhooks/)[\w/-]++"
)


def _mask_basic(match):
    # "Basic authentication" is prose, base64 has digits, padding or odd capitals.
    if re.search(r"[0-9=]|[a-z][A-Z]|[A-Z]{2}[a-z]", match[2]):
        return match[1] + MASK
    return match[0]


def _mask_bearer(match):
    if len(match[2]) >= 20 or re.search(r"[0-9]|[a-z][A-Z]", match[2]):
        return match[1] + MASK
    return match[0]


def _mask_auth_header(match):
    value = match[3] or match[5]
    if match[3] and _REFERENCE.fullmatch(value[:300]):
        return match[0]
    return match[1] + (match[2] or match[4]) + MASK


# --- long random strings --------------------------------------------------------

_RUN = re.compile(r"[A-Za-z0-9+/_-]{24,}+={0,2}")
_HEX = re.compile(r"[0-9a-f]+|[0-9A-F]+")
_SEPARATORS = re.compile(r"[-_+/=]+")
# Capital-to-lower is left out, otherwise CamelCase names would look random.
_SWITCH = re.compile(r"(?<=[a-z])[A-Z0-9]|(?<=[A-Z])[0-9]|(?<=[0-9])[A-Za-z]")
# Claude Code ids and lock file checksums are public.
_PUBLIC = re.compile(r"(?:toolu|srvtoolu|msg|req|wf)_|sha(?:1|256|384|512)-")


def _is_random(run):
    # Hex pieces are git SHAs, checksums and UUIDs.
    pieces = [p for p in _SEPARATORS.split(run) if p and not _HEX.fullmatch(p)]
    joined = "".join(pieces)
    if len(joined) < 20:
        return False
    classes = sum(bool(re.search(c, joined)) for c in ("[a-z]", "[A-Z]", "[0-9]"))
    if max(map(len, pieces)) < (12 if classes == 3 else 20):
        return False
    if sum(1 for _ in _SWITCH.finditer(joined)) / len(joined) < 0.28:
        return False
    counts = Counter(joined).values()
    entropy = -sum(n / len(joined) * math.log2(n / len(joined)) for n in counts)
    return entropy >= 3.5


def _mask_run(match):
    run = match[0]
    if _PUBLIC.match(run):
        return run
    if "/" not in run:
        return MASK if _is_random(run) else run
    if not run.startswith("/") and _is_random(run):
        return MASK
    return "/".join(MASK if len(s) >= 24 and _is_random(s) else s for s in run.split("/"))


# --- public functions -------------------------------------------------------------


def mask(text):
    """Return text with likely secrets replaced by "[masked]"."""
    if not text:
        return text
    text = _PEM.sub(MASK, text)
    text = _AUTH_HEADER.sub(_mask_auth_header, text)
    text = _BEARER.sub(_mask_bearer, text)
    text = _BASIC.sub(_mask_basic, text)
    text = _COOKIE.sub(rf"\1{MASK}", text)
    text = _URL_LOGIN.sub(_mask_login, text)
    text = _URL_TOKEN.sub(rf"\1{MASK}", text)
    text = _CURL_USER.sub(rf"\1{MASK}", text)
    # Names go before key shapes, so a value that only starts like a known key is masked whole.
    text = _mask_named(text)
    text = _QUERY.sub(rf"\1{MASK}", text)
    text = _WEBHOOK.sub(rf"\1{MASK}", text)
    text = _KEYS.sub(MASK, text)
    return _RUN.sub(_mask_run, text)


def _mask_login(match):
    return match[0] if _REFERENCE.fullmatch(match[2]) else match[1] + MASK


def mask_deep(obj):
    """Mask all strings in nested dicts and lists, and whole values under secret names."""
    if isinstance(obj, str):
        return mask(obj)
    if isinstance(obj, dict):
        return {
            mask(k) if isinstance(k, str) else k: _mask_entry(k, v) for k, v in obj.items()
        }
    if isinstance(obj, (list, tuple)):
        items = [mask_deep(item) for item in obj]
        # Argument lists: ["--password", "x"].
        for i, item in enumerate(obj[:-1]):
            if (
                isinstance(item, str)
                and re.fullmatch(r"--?[A-Za-z][\w.-]*", item)
                and _name_kind(item) == "secret"
                and isinstance(obj[i + 1], str)
                and not obj[i + 1].startswith("-")
            ):
                items[i + 1] = MASK
        return tuple(items) if isinstance(obj, tuple) else items
    return obj


def _mask_entry(key, value):
    kind = _name_kind(key) if isinstance(key, str) else None
    if kind == "secret" and value not in (None, "", [], {}) and not isinstance(value, bool):
        return MASK
    if kind == "tokens":
        if isinstance(value, str) and _looks_like_key(value):
            return MASK
        if isinstance(value, (list, tuple)):
            return [_mask_entry(key, item) for item in value]
    return mask_deep(value)
