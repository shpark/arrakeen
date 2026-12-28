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
    r"|^(?:db|user|smtp|mail|root|admin|my|pg|sql|redis|ftp|ssh|sudo)(?:pass|pwd|pw)$"
    r"|passwor[dt]|kennwort|contraseña|비밀번호|패스워드|パスワード|密码|密碼|пароль"
)
# Short names with other meanings too: "pass: 12", PWD=/work, "salt: a pinch", SORT_KEY=name.
_WEAK_NAME = re.compile(r"(?:^|_)(?:pass|pwd|pw|otp|salt)$")
_KEY_NAME = re.compile(r"(?:^|_)key$")
_PUBLIC_KEY = re.compile(r"public|cache|sort|primary|foreign|partition|group")
# token_count, passwordFile, secret-name, token.py ... describe a secret, they do not hold it.
_ABOUT_NAME = re.compile(
    r"[_.](?:files?|path|dir|counts?|limit|budget|usage|used|url|uri|endpoint|name|type|ttl"
    r"|expiry|expires|expires_(?:in|at)|length|len|size|policy|field|stdin|id"
    r"|py|js|ts|tsx|jsx|go|rs|rb|java|kt|swift|c|h|cpp|cs|php|sh|md|txt|json|ya?ml|toml|html|css)$"
)
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")


def _name_kind(name):
    """'secret', 'tokens' (plural: usually an LLM token count), 'weak', 'key' or None."""
    snake = _CAMEL.sub("_", name).lower().replace("-", "_")
    if not _SECRET_NAME.search(snake):
        if _WEAK_NAME.search(snake):
            return "weak"
        # Lower case `key: ...` is mostly an index, KEY= and --key hold keys.
        if _KEY_NAME.search(snake) and not _PUBLIC_KEY.search(snake):
            return "key" if name.isupper() or name.startswith("--") else None
        return None
    if _ABOUT_NAME.search(snake):
        return None
    if not _SECRET_NAME.search(snake.replace("tokens", "")):
        return "tokens"
    return "secret"


def _looks_like_key(value):
    """For names like `tokens`: tell "abc123xyz" from "500k" or "input"."""
    return bool(re.match(r"(?=\D*\d)(?=[^A-Za-z]*[A-Za-z])\D.{7}", value, re.S))


def _looks_like_password(value):
    """Digits and letters mixed, or capitals inside. Not "12", "97ms", "v1.2", "Fix" or "JWT"."""
    if len(value) < 4 or re.fullmatch(r"v?[\d.,:/]+[a-z%]{0,3}", value, re.I):
        return False
    return bool(re.search(r"\d", value) and re.search(r"[^\W\d_]", value)
                or re.search(r"[a-z][A-Z]", value))


def _looks_random(value):
    """A long hex string, or small letters, capitals and digits mixed."""
    if re.fullmatch(r"[0-9a-fA-F]{16,}", value):
        return bool(re.search(r"\d", value) and re.search(r"[a-fA-F]", value))
    return bool(re.fullmatch(r"[\w+/=-]{16,}", value) and value[0] != "/"
                and all(re.search(c, value) for c in ("[a-z]", "[A-Z]", "[0-9]")))


def _is_harmless(kind, value, sure):
    """`sure`: written as an assignment, a flag or a quoted value, not like prose."""
    if len(value) > 200:  # also keeps `KEY=KEY=KEY=...` linear: a masked value is not searched again
        return False
    if kind == "tokens":
        return not _looks_like_key(value)
    if kind == "key":
        return not _looks_random(value)
    if kind == "weak":
        if value[0] in "/~." or value.isdigit() and len(value) < 6:
            return True
        return not sure and not _looks_like_password(value)
    return False


# --- name=value, name: value, "name":"value", --name value --------------------

_QUOTE = r"""\\{0,3}["'`]"""
_HEAD = re.compile(
    rf"""(?<![\w.-])(?:
        (?P<key>(?:api|secret|private|access|auth)[ ]key(?![\w.-])|[\w.-]++)
        (?:\[\w{{0,40}}\])?(?:{_QUOTE})?\]?[ \t]*+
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


# The value of `password:` on the following lines. Only where the name starts its line: in
# `if token:` the next line is code.
_BLOCK_START = re.compile(r"(?P<marker>[|>][+\-\d]{0,2})?[ \t]*+(?:\#[^\n]*+)?\n")
_BLOCK_NAME = re.compile(r"""[ \t]*+(?:-[ \t]++)?["']?""")
_BLOCK_LINE = re.compile(r"([ \t]*+)([^\n]*+)\n?")
_MAPPING = re.compile(r"""["']?[\w.$-]{1,100}["']?[ \t]*+:(?:\s|$)""")


def _find_block(text, head):
    """(start, end) of an indented YAML value below its name, or None."""
    if not head[0].rstrip(" \t").endswith(":"):
        return None
    opened = _BLOCK_START.match(text, head.end())
    if not opened:
        return None
    before = text[text.rfind("\n", 0, head.start()) + 1 : head.start()]
    if not _BLOCK_NAME.fullmatch(before):
        return None
    indent = len(before) - len(before.lstrip(" \t"))
    start = end = None
    pos = opened.end()
    while pos < len(text):
        line = _BLOCK_LINE.match(text, pos)
        if line[2].strip():
            if len(line[1]) <= indent:
                break
            if start is None:
                if not opened["marker"] and _MAPPING.match(line[2]):
                    return None  # names of their own, each is looked at
                start = line.start(2)
            end = line.end(2)
        pos = line.end()
    return start and (start, end)


def _mask_named(text):
    out = []
    done = pos = 0
    while head := _HEAD.search(text, pos):
        pos = head.end()
        kind = _name_kind(head["key"] or head["flag"])
        if not kind:
            # A flag's "value" may itself be a name: `-e password=x`.
            continue
        block = _find_block(text, head) if kind == "secret" else None
        start, end = block or _find_value(text, pos)
        if start == end:
            continue
        scheme = _SCHEME_DONE.match(text, start)
        if scheme and scheme.end() >= end:
            continue
        # Slices are bounded: only short values can be harmless.
        value = text[start : min(end, start + 300)]
        if value.rstrip(".,:!?").lower() in _PLAIN_WORDS or _REFERENCE.fullmatch(value):
            continue
        sure = head["flag"] or "=" in head[0] or text[start - 1] in "\"'`"
        if _is_harmless(kind, value, sure):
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
# Outside of http a password may hold a slash; "host:8080/path@x" is no login.
_URL_LOGIN_SLASH = re.compile(
    r"""((?<!http)(?<!https)://[^\s/:@"'`]{0,200}:)(?!\d{1,5}/)([^\s"'`]{1,500})(?=@)"""
)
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


# --- commands whose flags take a password -------------------------------------------

# One shell word, or what is left of it.
_WORD = r"""(?:"(?:[^"\\\n]|\\.){0,300}+"|'[^'\n]{0,300}+'|[^\s"'|;&<>]++)"""
_COMMAND = re.compile(
    r"""\b(?:(?P<sshpass>sshpass)
          |(?P<mysql>(?:mysql|mariadb)(?:-?(?:dump|admin|import|show|check|slap|sh))?)
          |(?P<login>(?:docker|podman|nerdctl|buildah|skopeo|oras|helm[ ]registry|az)[ ]login)
          |(?P<mongo>mongo(?:sh|dump|restore|export|import|stat|top)?)
          |(?P<redis>redis-cli) | (?P<smb>smbclient) | (?P<keygen>ssh-keygen) | (?P<curl>curl)
        )(?=[ \t])
        (?P<rest>(?:[^\n;|&"'\\]|\\[^\n]|\\\n|"(?:[^"\\]|\\.){0,300}+"|'[^']{0,300}+'|["'\\])++)""",
    re.X | re.S,
)


def _quoted_or_bare(flag, first):
    """Patterns for: flag "first rest", flag 'first rest' and flag first+rest."""
    return [re.compile(rf"(?<!\S)({flag}[ \t=]*+{q}{first.format(no=no)})([^{no}]++)")
            for q, no in (('"', r'"\n'), ("'", r"'\n"), ("", r"\s\"'"))]


_COMMAND_FLAGS = {
    "sshpass": [re.compile(rf"(?<!\S)(-p[ \t]*+)({_WORD})")],
    "mysql": [re.compile(rf"(?<!\S)(-p)(?!\d+:\d)({_WORD})")],  # not `docker run --name mysql -p80:80`
    "login": [re.compile(rf"(?<!\S)(-p[ \t]*+)({_WORD})")],
    "mongo": [re.compile(rf"(?<!\S)(-p[ \t]*+)({_WORD})")],
    "redis": [re.compile(rf"(?<!\S)(-a[ \t]*+)({_WORD})")],
    "smb": [re.compile(r"""(?<!\S)((?:-U|--user)[ \t=]*+["']?[^\s"'%]{1,100}%)([^\s"']++)""")],
    "keygen": [re.compile(rf"(?<!\S)(-[NP][ \t]*+)({_WORD})")],
    "curl": [
        *_quoted_or_bare("(?:-[a-zA-Z]{0,8}[uU]|--(?:proxy-)?user)", "[^:{no}]{{0,100}}+:"),
        *_quoted_or_bare("(?:-[a-zA-Z]{0,8}b|--cookie)", r"[\w.-]{{1,100}}+="),
    ],
}
_HTPASSWD = re.compile(
    rf"""(\bhtpasswd(?=[^\n;|]{{0,60}}[ ]-[a-zA-Z]{{0,8}}b)(?:[ \t]++{_WORD}){{2,8}}[ \t]++)({_WORD})"""
)
# echo VALUE | sudo -S
_PIPED = re.compile(
    r"""(\b(?:echo|printf)[ \t]++(?:-\w++[ \t]++)?)([^\s|][^\n|]{0,300}+)
        (?=\|[ \t]*+(?:sudo\b[^\n|;]{0,60}[ ]-[a-zA-Z]{0,8}S\b
                     |[^\n|;]{0,100}(?:--password-stdin|--stdin|chpasswd)\b))""",
    re.X,
)


def _mask_value(match):
    """Keep the first group, mask the second, but not `""` or a variable."""
    value = match[2]
    bare = value.strip(" \t\"'")
    if not bare or _REFERENCE.fullmatch(bare):
        return match[0]
    quote = value[0] if value[0] in "\"'" and value.rstrip()[-1] == value[0] else ""
    return match[1] + quote + MASK + quote + " " * (len(value) - len(value.rstrip()))


def _mask_command(match):
    rest = match["rest"]
    kind = next(k for k in _COMMAND_FLAGS if match[k])
    for pattern in _COMMAND_FLAGS[kind]:
        rest = pattern.sub(_mask_value, rest)
    return match[0][: match.start("rest") - match.start()] + rest


# --- a name and its value without = or : between them -------------------------------

_NAME = r"[\w.-]{1,100}+"
_LOOSE = [re.compile(pattern, re.X | flags) for pattern, flags in (
    # set -gx NAME value, setenv NAME value, aws configure set name value
    (rf"""\b(?:set(?:[ \t]++-{{1,2}}[\w-]{{1,20}}+){{1,4}}|setenv|setx|(?:configure|config)[ ]set)
          [ \t]++(?P<name>{_NAME})[ \t]++(?=[^\s(=])""", 0),
    # <password>value</password>
    (rf"""<(?P<name>{_NAME})(?:[ ][^<>\n]{{0,200}}+)?>(?=[^<>]{{1,500}}+</)""", 0),
    # {"name": "DB_PASSWORD", "value": "..."}, also as YAML and XML
    (rf"""\b(?:name|key)(?:{_QUOTE})?\s{{0,9}}+[:=]\s{{0,9}}+(?:{_QUOTE})?(?P<name>{_NAME})(?:{_QUOTE})?
          [\s,]{{1,40}}+(?:{_QUOTE})?value(?:{_QUOTE})?\s{{0,9}}+[:=][ \t]{{0,9}}+""", re.I),
    # .netrc
    (r"""(?:\bmachine\s{1,9}+\S{1,200}+|\bdefault)\s{1,9}+login\s{1,9}+\S{1,200}+\s{1,9}+password\s{1,9}+""", 0),
    # SQL
    (r"""\b(?:password|identified\s{1,9}+(?:with\s{1,9}+\S{1,60}+\s{1,9}+)?(?:by|as))[\s(]{1,9}+(?=')""", re.I),
    # auth=("user", "value")
    (rf"""(?:\bauth[ ]?=[ ]?|BasicAuth)\([ ]?{_QUOTE}[^"'`\n\\]{{0,100}}+{_QUOTE}[ ]?,[ ]?(?=\\{{0,3}}["'])""", 0),
)]
_PROSE = re.compile(
    rf"""\b(?:(?:password|passwd|passphrase|passcode|pwd|pw|secret|token|api[ _-]?key)[ ](?:is|was)(?:[ ]now)?
          |비밀번호[는은가]?|passwort[ ](?:ist|lautet))[ ]{{1,3}}+(?=(?P<quote>["'`])?)""",
    re.I | re.X,
)


def _mask_loose(text):
    for pattern in (*_LOOSE, _PROSE):
        out, done = [], 0
        for head in pattern.finditer(text):
            if head.start() < done:
                continue
            name = head.groupdict().get("name")
            if name and _name_kind(name) != "secret":
                continue
            if name and head[0][0] == "<":
                start, end = head.end(), text.index("<", head.end())
            else:
                start, end = _find_value(text, head.end())
            value = text[start : min(end, start + 300)]
            word = value.rstrip(".,:!?")
            if (not value.strip() or word.lower() in _PLAIN_WORDS or _REFERENCE.fullmatch(value)
                    or pattern is _PROSE and not head["quote"] and not _looks_like_password(word)):
                continue
            if pattern is _PROSE and end - start < 300:
                end = start + len(word)
            out += text[done:start], MASK
            done = end
        text = "".join(out) + text[done:]
    return text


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
    # Several digits mixed in are rare in names, so less switching is enough then.
    digits = sum(c.isdigit() for c in joined)
    least = 0.2 if classes == 3 and digits >= 4 else 0.28
    if sum(1 for _ in _SWITCH.finditer(joined)) / len(joined) < least:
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
    text = _URL_LOGIN_SLASH.sub(_mask_login, text)
    text = _URL_LOGIN.sub(_mask_login, text)
    text = _URL_TOKEN.sub(rf"\1{MASK}", text)
    text = _COMMAND.sub(_mask_command, text)
    text = _HTPASSWD.sub(_mask_value, text)
    text = _PIPED.sub(_mask_value, text)
    text = _CURL_USER.sub(rf"\1{MASK}", text)
    text = _mask_loose(text)
    # Names go before key shapes, so a value that only starts like a known key is masked whole.
    text = _mask_named(text)
    text = _QUERY.sub(rf"\1{MASK}", text)
    text = _WEBHOOK.sub(rf"\1{MASK}", text)
    text = _KEYS.sub(MASK, text)
    return _RUN.sub(_mask_run, text)


def _mask_login(match):
    return match[0] if _REFERENCE.fullmatch(match[2]) else match[1] + MASK
