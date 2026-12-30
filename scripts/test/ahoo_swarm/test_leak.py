import sys; sys.dont_write_bytecode = True
import base64
import json
import os
import subprocess
import unittest

from _support import ROOT, TempCase, clean_env, environment

from ahoo_swarm import leak


def part(value):
    return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")


def pem(kind="RSA ", body="MIIEpAIBAAKCAQEA1c7aGqN2bVtXyWz5r8Kp3LmQ"):
    return "-----BEG" + "IN %sPRIV" % kind + "ATE KEY-----\n" + body + "\n"


HEX = "9f8e7d6c5b4a39281706f5e4d3c2b1a098765432"
MIXED = "aZ3kP9qL2mX7vB5nR8tY1wC4dF6gH0jK" + "sW2eU5iO"  # 40
JWT = ".".join((part({"alg": "HS256", "typ": "JWT"}), part({"sub": "42", "name": "somebody"}), "Zx9_kQ3mV7bN2pL5rT8w"))
# One real looking value for each rule, in pieces, so that no scanner takes this file for a leak.
REAL = {
    "aws_access_key_id": "id = " + "AK" + "IAQ3EG7RZT2WXY5BNM",
    "aws_secret_key": "aws_" + "secret_access_key = " + MIXED,
    "github_token": "token: gh" + "p_" + MIXED[:36],
    "gitlab_token": "gl" + "pat-" + MIXED[:20],
    "gitea_token": "GITEA_" + "TOKEN=" + HEX,
    "anthropic_key": "sk-" + "ant-api03-" + MIXED + "_x",
    "openai_key": "sk-" + "proj-" + MIXED + "9",
    "stripe_key": "sk" + "_live_" + MIXED[:24],
    "slack_token": "xo" + "xb-" + "2847561930-" + MIXED[:12],
    "jwt": "Bearer " + JWT,
    "url_credentials": "postgres" + "://app:" + MIXED[:12] + "@db.corp.internal/x",
    "maven_password": "<pass" + "word>" + MIXED[:12] + "</password>",
    "npm_auth": "//registry/:_auth" + "Token=" + MIXED[:30],
    "pem_private_key": pem(),
}


def rules_of(text, path="a.txt"):
    return sorted({hit.rule for hit in leak.scan_text(path, text.encode())})


class Rules(unittest.TestCase):
    def test_each_rule_finds_what_it_is_for(self):
        for rule, text in REAL.items():
            self.assertIn(rule, rules_of("first line\n" + text + "\n"), rule)
        self.assertEqual(set(REAL) | {"gradle_credential"}, {rule[0] for rule in leak.RULES} | {"pem_private_key"})

    def test_a_property_counts_only_in_a_file_of_properties(self):
        text = "nexus" + "Password=" + MIXED[:14]
        self.assertEqual(rules_of(text, "gradle.properties"), ["gradle_credential"])
        self.assertEqual(rules_of(text, "notes.md"), [])

    def test_a_service_account_of_google(self):
        key = "-----BEG" + "IN PRIV" + "ATE KEY-----\\n" + MIXED + MIXED
        text = json.dumps({"type": "service" + "_account"})[:-1] + ',\n"private_key": "' + key + '"}'
        self.assertIn("gcp_service_account", rules_of(text, "sa.json"))
        self.assertNotIn("gcp_service_account", rules_of(text.replace(MIXED + MIXED, "EXAMPLE"), "sa.json"))

    def test_the_line_and_the_kinds_of_line_ends(self):
        text = "a\r\nb\rc\n" + REAL["github_token"] + "\r\n"
        self.assertEqual([hit.line for hit in leak.scan_text("a", text.encode())], [3])
        self.assertEqual(leak.scan_text("a", b"\xff\xfe\0"), [])

    def test_what_stands_for_a_secret_is_none(self):
        for value in (
            "gh" + "p_" + "x" * 36, "gh" + "p_" + "your_" + MIXED[:31], "gh" + "p_" + "0" * 36, "AK" + "IAIOSFODNN7EXAMPLE",
            "sk-" + "ant-api03-" + "redacted-" + MIXED, "https" + "://user:${PASSWORD}@git.corp.internal/", "https" + "://user:<password>@git.corp.internal/",
            "https" + "://user:" + MIXED[:9] + "@example.com/", "postgres" + "://a:" + MIXED[:9] + "@localhost/x", "<pass" + "word>${env.PASS}</password>",
            "<pass" + "word>changeme</password>", "https" + "://user:password@git.corp.internal/", "_auth" + "Token=${NPM_TOKEN}",
            pem(body="..."), pem(body="EXAMPLE" * 8), "aws_" + "secret_access_key = wJalrXUtnFEMI/K7MDENG/bPxRfiCY" + "EXAMPLEKEY",
        ):
            self.assertEqual(rules_of(value), [], value)

    def test_the_sample_of_the_documentation_of_jwt_and_what_only_looks_like_one(self):
        sample = ".".join((part({"alg": "HS256"}), part({"sub": "1234567890", "name": "J"}), "Zx9_kQ3mV7bN2pL5rT8w"))
        self.assertEqual(rules_of(sample), [])
        self.assertEqual(rules_of(".".join((part({"nothing": "HS256"}), part({"sub": "42", "n": "1"}), "Zx9_kQ3mV7bN2pL5rT8w"))), [])

    def test_a_public_key_is_no_secret(self):
        self.assertEqual(rules_of("-----BEG" + "IN PUBLIC KEY-----\n" + MIXED * 2 + "\n"), [])

    def test_a_word_next_to_a_real_secret_excuses_nothing(self):
        self.assertEqual(rules_of("# example, a test dummy: " + REAL["github_token"]), ["github_token"])

    def test_names(self):
        for path in (".env", "app/.env.production", "id_" + "rsa", "x/key.p12", "a/.aws/credentials", "credentials.json", ".netrc", "server.pem"):
            self.assertEqual([hit.rule for hit in leak.scan_name(path)], ["sensitive_filename"], path)
        for path in (".env.example", "tests/id_" + "rsa", "docs/server.pem", "a/credentials", "env.py", "pem.txt"):
            self.assertEqual(leak.scan_name(path), [], path)
        self.assertEqual(leak.scan_name("ca.pem", b"-----BEG" + b"IN CERTIFICATE-----\nx\n"), [])
        self.assertEqual(len(leak.scan_name("ca.pem", pem().encode())), 1)


class Scan(TempCase):
    def test_a_name_may_hold_a_secret_and_is_not_shown_then(self):
        token = "gh" + "p_" + MIXED[:36]
        hits = leak.scan([("a.txt", token.encode())], ["dir-" + token + "/b.txt", "id_" + "rsa"])
        self.assertEqual([(hit.rule, hit.line) for hit in hits], [("github_token", 1), ("github_token", 0), ("sensitive_filename", 0)])
        shown = "\n".join(hit.shown({hit.value for hit in hits}) for hit in hits)
        self.assertNotIn(token, shown)
        self.assertNotIn(token[4:12], shown)
        self.assertIn("a.txt:1 value=ghp_...(40) fingerprint=", shown)

    def test_the_start_of_a_password_is_not_shown(self):
        hit = leak.scan_text("a", REAL["url_credentials"].encode())[0]
        self.assertIn("value=...(12)", hit.shown())

    def test_the_allowlist(self):
        files = [("a.txt", REAL["github_token"].encode()), ("b.txt", REAL["stripe_key"].encode())]
        first, second = leak.scan(files)
        self.put(os.path.join(self.config, "leak-allowlist.txt"), "# seen\n%s  # a.txt\nzz\n" % first.fingerprint.upper())
        self.assertEqual(leak.scan(files), [second])

    def test_a_config_directory_of_another_place_stands_alone(self):
        # The home is that of the account and not $HOME, so the file is only named here.
        with environment(AHOO_SWARM_CONFIG_DIR=None):
            seen = []
            real = os.path.isfile
            os.path.isfile = lambda path: seen.append(path)
            try:
                leak.allowlist()
            finally:
                os.path.isfile = real
        self.assertEqual([path.rsplit("/", 3)[1:] for path in seen], [[".config", "ahoo-swarm", "leak-allowlist.txt"], [".gemini", "config", "leak-allowlist.txt"]])

    def test_this_repository_holds_no_secret(self):
        listed = subprocess.run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=ROOT, check=True, stdout=subprocess.PIPE, env=clean_env())
        files = []
        for name in filter(None, listed.stdout.decode().split("\0")):
            path = os.path.join(ROOT, name)
            if os.path.isfile(path) and not os.path.islink(path):
                with open(path, "rb") as handle:
                    files.append((name, handle.read()))
        self.assertGreater(len(files), 100)
        self.assertEqual([hit.shown() for hit in leak.scan(files)], [])


class Patterns(TempCase):
    def test_they_are_read_as_posix_does(self):
        self.assertIs(leak.ere_match(["[[:digit:]]+"], b"abc 7"), True)
        self.assertIs(leak.ere_match(["[[:digit:]]+"], b"digit:"), False)
        self.assertIs(leak.ere_match(["ACME (corp|inc)"], b"\0 acme INC"), True)
        self.assertIs(leak.ere_match([], b"x"), False)

    def test_one_that_is_not_valid_is_told(self):
        self.assertIsNone(leak.ere_match(["x", "a("], b"x"))
        self.assertIsNone(leak.ere_match(["a\0b"], b"x"))

    def test_an_option_is_no_option(self):
        self.assertIs(leak.ere_match(["-v"], b"x"), False)

    def test_the_grep_is_never_one_of_the_place_where_we_stand(self):
        """One that is planted there would say that nothing was found."""
        self.put("grep", "#!/bin/sh\ntouch %s/planted\nexit 1\n" % self.tmp, 0o755)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.tmp)
        with environment(PATH=".:" + os.environ["PATH"]):
            self.assertIs(leak.ere_match(["x"], b"x"), True)
        with environment(PATH=".:" + self.home):
            self.assertRaisesCode("backend_missing", leak.ere_match, ["x"], b"x")
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "planted")))


if __name__ == "__main__":
    unittest.main()
