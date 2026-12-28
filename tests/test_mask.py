import json
import random
import string
import time
import unittest

from arrakeen_app.mask import MASK, mask, mask_deep

# Fake secrets are generated here so that no secret-shaped text is stored in the repo.
_rng = random.Random(7)
B62 = string.ascii_letters + string.digits


def rnd(n, alphabet=B62):
    return "".join(_rng.choice(alphabet) for _ in range(n))


def hexa(n):
    return rnd(n, "0123456789abcdef")


class KeyShapes(unittest.TestCase):
    def test_known_key_formats(self):
        upper = string.ascii_uppercase + string.digits
        keys = {
            "anthropic": "sk-" + "ant-api03-" + rnd(40),
            "openai": "sk-" + rnd(20) + "1" + rnd(20),
            "openai project": "sk-" + "proj-" + rnd(40),
            "github": "gh" + "p_" + rnd(36),
            "github fine": "github" + "_pat_" + rnd(50),
            "gitlab": "gl" + "pat-" + rnd(20),
            "slack": "xo" + "xb-" + rnd(12, string.digits) + "-" + rnd(24),
            "aws": "AK" + "IA" + rnd(16, upper),
            "google": "AI" + "za" + rnd(35),
            "google oauth": "ya" + "29." + rnd(40),
            "stripe": "sk" + "_live_" + rnd(24),
            "stripe hook": "wh" + "sec_" + rnd(32),
            "npm": "np" + "m_" + rnd(36),
            "huggingface": "h" + "f_" + rnd(34),
            "sendgrid": "S" + "G." + rnd(22) + "." + rnd(43),
            "jwt": "ey" + "J" + rnd(20) + "." + "ey" + "J" + rnd(30) + "." + rnd(43),
            "cut jwt": "ey" + "J" + rnd(20) + "." + rnd(5),
        }
        for name, key in keys.items():
            for before, after in (("use ", " now"), ("(", ")"), ('"', '"'), ("\\n", "\n")):
                with self.subTest(name, before=before):
                    self.assertEqual(mask(before + key + after), before + MASK + after)

    def test_pem(self):
        for kind in ("", "RSA ", "OPENSSH ", "ENCRYPTED "):
            begin = "-----BEGIN " + kind + "PRIVATE" + " KEY-----"
            end = "-----END " + kind + "PRIVATE" + " KEY-----"
            body = "\n".join(rnd(64) for _ in range(3)) + "\nabcd"
            with self.subTest(kind):
                self.assertEqual(mask(f"a\n{begin}\n{body}\n{end}\nb"), f"a\n{MASK}\nb")
                self.assertEqual(mask(f"a\n{begin}\n{body}"), f"a\n{MASK}")
        public = "-----BEGIN PUBLIC" + " KEY-----"
        self.assertEqual(mask(public), public)

    def test_random_strings(self):
        for n in (32, 40, 64, 200):
            for _ in range(20):
                value = rnd(n)
                self.assertEqual(mask(f"got {value} back"), f"got {MASK} back")
        value = "/".join(rnd(18) for _ in range(3)) + "=="
        self.assertEqual(mask(value), MASK)

    def test_webhook(self):
        url = "https://hooks.slack" + ".com/services/T0/B0/" + rnd(8)
        self.assertEqual(mask(url), "https://hooks.slack" + ".com/services/" + MASK)


class NamedSecrets(unittest.TestCase):
    def check(self, template, secret="hunt" + "er2"):
        with self.subTest(template):
            self.assertEqual(mask(template.replace("@@", secret)), template.replace("@@", MASK))

    def test_assignments(self):
        for template in (
            "password=@@",
            "passwd: @@",
            "Password : @@ ok",
            "FOO_API_KEY=@@",
            "export DB_PASSWORD='@@' && run",
            "DB_PASS=@@",
            "client_secret => '@@'",
            "clientSecret: \"@@\",",
            "api key: @@",
            "x-api-key: @@",
            "aws_secret_access_key = @@",
            "credential=@@",
            'password: str = "@@"',
            'os.environ["MY_TOKEN"] = "@@"',
            "connect(user=bob, password=@@, port=1)",
            "a=password=@@",
            "foo: token=@@",
            "docker run -e DB_PASSWORD=@@ img",
        ):
            self.check(template)

    def test_json(self):
        for template in (
            '{"password":"@@","user":"bob"}',
            '{"apiKey" : "@@"}',
            '{\\"token\\":\\"@@\\",\\"a\\":1}',
            "{'secret': '@@'}",
        ):
            self.check(template)
        inner = {"password": 'a"b c', "x": 1}
        for text in (json.dumps(inner), json.dumps(json.dumps(inner))):
            self.assertNotIn("b c", mask(text))
        self.assertNotIn("abc", mask('{"passwords": ["abc", "abcd"]}'))

    def test_quoted_values_are_masked_whole(self):
        self.check('password="@@" x', "two words, and; more")
        self.check("password=@@ x", "a,b;c)d&e'f")

    def test_flags(self):
        for template in (
            "tool --password @@ --user bob",
            "tool --api-key=@@",
            "tool --token '@@'",
            '["tool", "--password", "@@"]',
            "curl -u bob:@@ https://example.com",
        ):
            self.check(template)

    def test_headers(self):
        for template in (
            "Authorization: Bearer @@",
            "curl -H 'Authorization: Basic @@' https://example.com",
            '{"Authorization": "Bearer @@"}',
            "authorization: token @@",
            "Authorization: @@",
            'Authorization: Digest @@',
        ):
            self.check(template)
        self.check("send Bearer @@ please", "abc123def456")
        self.check("send Basic @@ please", "Ym9iOmh1bnRlcg==")
        self.assertNotIn("abc", mask("Cookie: sid=abc; other=abc"))

    def test_urls(self):
        self.check("postgres://bob:@@@db.example.com/x")
        self.check("redis://:@@@localhost:6379")
        self.check("postgres://bob:@@@db/x", "p@ss")
        for template in (
            "https://example.com/?a=1&access_token=@@&b=2",
            "http://localhost:80/#token=@@",
            "https://example.com/#a=1&id_token=@@",
            "https://example.com/?key=@@",
            "https://example.com/?X-Amz-Signature=@@&x=1",
            "https://example.com/?next=%2F%3Ftoken%3D@@",
        ):
            self.check(template)

    def test_masking_twice_changes_nothing(self):
        for text in (
            "password=abc x",
            '{"token":"abc"}',
            "Authorization: Bearer abcdef123",
            "https://bob:pw@example.com/?token=abc&x=1",
            "tool --secret abc",
            "DB_SECRET=postgres://bob:pw@db/x",
        ):
            once = mask(text)
            self.assertIn(MASK, once)
            self.assertEqual(mask(once), once)


class Harmless(unittest.TestCase):
    def test_unchanged(self):
        sha, digest = hexa(40), hexa(64)
        uuid = "-".join(hexa(n) for n in (8, 4, 4, 4, 12))
        for text in (
            "",
            "the token count is 500",
            "token count: 500, tokens: 12.5k, max_tokens=4096",
            '{"input_tokens": 500, "outputTokens60m": 1200, "token_count": 7}',
            "The password is required and the secret must be rotated.",
            "Password: must be long",
            "Basic authentication and basic understanding, bearer certificates",
            "secretary: Ann, tokenizer: fast",
            "commit " + sha,
            "sha256:" + digest,
            "branch-name-" + sha,
            "session " + uuid,
            "id=" + uuid.upper(),
            f"/srv/demo/projects/-srv-demo-My-App2/{uuid}/subagents/agent-a{hexa(16)}.jsonl",
            "src/components/DashboardViewController2/useSessionSnapshotHook.test.tsx",
            "tests/test_token.py:12: error",
            "--token-file /run/secrets/token.txt",
            "https://github.com/example-org/example-repo/pull/1234",
            f"https://github.com/example-org/example-repo/commit/{sha}#diff-{digest}",
            "http://localhost:3000/@scope/pkg",
            "AbstractSingletonProxyFactoryBeanConfigurationTest",
            "2026-01-02-fix-issue-1234-in-the-session-view-v2",
            "TOKEN=$OTHER_TOKEN password=${DB_PASS} token: ${{ secrets.DEPLOY }}",
            "Authorization: Bearer $TOKEN",
            "scikit task-force-of-very-long-names sk-learn-like-package-name",
            "toolu_" + rnd(24),
            "password:\nnext line",
            "토큰 사용량은 500입니다",
        ):
            with self.subTest(text):
                self.assertEqual(mask(text), text)


class Deep(unittest.TestCase):
    def test_nested(self):
        source = {
            "name": "demo",
            "password": "x y",
            "pin_secret": 1234,
            "credentials": {"user": "bob"},
            "contextTokens": 500,
            "tokens": {"input": 5},
            "refresh_tokens": ["abc123xyz"],
            "apiKey": None,
            "list": [{"token": "abc"}, "password=abc", 5, None, True],
            "argv": ["tool", "--password", "abc", "--verbose"],
            3: ("a", "secret=b"),
        }
        before = repr(source)
        self.assertEqual(
            mask_deep(source),
            {
                "name": "demo",
                "password": MASK,
                "pin_secret": MASK,
                "credentials": MASK,
                "contextTokens": 500,
                "tokens": {"input": 5},
                "refresh_tokens": [MASK],
                "apiKey": None,
                "list": [{"token": MASK}, "password=" + MASK, 5, None, True],
                "argv": ["tool", "--password", MASK, "--verbose"],
                3: ("a", "secret=" + MASK),
            },
        )
        self.assertEqual(repr(source), before)


class Speed(unittest.TestCase):
    def test_hostile_input(self):
        pieces = [
            "a", "A1b", "-", "_", ".", "/", "\\", '"', " ", "\t", "=", ":", "&", "[", "{", "$(",
            "password", "password=", "password:", "password ", "tokens=", "tokens:", 'tokens="',
            "token=$(", "token=${", "token=[", "token={", "token=&", 'token="\\', "--password ",
            "--a", "-token-", "://", "://a:", "://a:b", "a:b@", "bearer ", "Bearer a", "basic ",
            "authorization:", "authorization: digest", "cookie:a", "cookie: ", "-u a:", "sk-",
            "-sk-a", "eyJ", "-eyJa", "SG.", "-SG.aaaaaaaaaaaaaaaaaaaaa", "-ghp_", "?key=",
            "-----BEGIN ", "-----BEGIN PRIVATE" + " KEY-----", "-----END ", "api key", "\n", "é",
            "token: str", "password: str |", "os.environ", "token=os.environ", "token=process.env ",
        ]
        for piece in pieces:
            for prefix, size in (("", 1_000_000), ("password=", 200_000), ('tokens="', 200_000)):
                text = prefix + (piece * (size // len(piece) + 1))[:size]
                start = time.process_time()
                mask(text)
                spent = time.process_time() - start
                with self.subTest(piece, prefix=prefix):
                    self.assertLess(spent, 4)


if __name__ == "__main__":
    unittest.main()
