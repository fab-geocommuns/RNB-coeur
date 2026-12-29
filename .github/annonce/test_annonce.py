import io
import json
import os
import sys
import unittest
import urllib.error
from contextlib import redirect_stderr
from unittest.mock import patch

import annonce

SHA = "abc123"
REPOSITORY = "fab-geocommuns/RNB-site"
SETTINGS = {
    "GITHUB_TOKEN": "github-secret",
    "LLM_BASE_URL": "https://llm.test/v1/",
    "LLM_MODEL": "small-model",
    "LLM_API_KEY": "llm-secret",
    "TCHAP_HOMESERVER_URL": "https://tchap.test",
    "TCHAP_ACCESS_TOKEN": "tchap-secret",
    "TCHAP_ANNONCES_ROOM_ID": "!annonces:tchap.test",
    "TCHAP_TECH_ROOM_ID": "!tech:tchap.test",
}
VALID_ANSWER = "🔧 Corrigé : la carte <b>\nElle s'affiche de nouveau."


def pull(**changes):
    return {
        "number": 12,
        "title": "fix(carte) : réaffiche la carte",
        "body": "La carte restait blanche.",
        "merged_at": "2026-12-28T10:00:00Z",
        "merge_commit_sha": SHA,
        "user": {"type": "User"},
        **changes,
    }


def http_error(code):
    return urllib.error.HTTPError(
        "https://any.test", code, "secret reason", None, io.BytesIO()
    )


class FakeApis:
    """Stand for GitHub, the LLM and Tchap behind urlopen, and record the calls."""

    def __init__(self, *, pulls=(), answers=(), announced=()):
        self.pulls = list(pulls)
        self.answers = list(answers)
        self.announced = list(announced)
        self.llm_reply = None
        self.llm_payloads = []
        self.sent = []

    def __call__(self, request, timeout):
        url = request.full_url
        payload = json.loads(request.data) if request.data else None
        if url.startswith("https://api.github.com/"):
            return self.reply(self.pulls)
        if url == "https://llm.test/v1/chat/completions":
            self.llm_payloads.append(payload)
            answer = self.answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return self.reply(
                self.llm_reply or {"choices": [{"message": {"content": answer}}]}
            )
        if "/messages?" in url:
            contents = [{annonce.PULL_REQUEST_FIELD: ref} for ref in self.announced]
            return self.reply({"chunk": [{"content": c} for c in [{}, *contents]]})
        self.sent.append((url, payload))
        return self.reply({"event_id": "$1"})

    @staticmethod
    def reply(value):
        return io.BytesIO(json.dumps(value).encode())


class AnnouncementTest(unittest.TestCase):
    def setUp(self):
        for patcher in (
            patch.dict(os.environ, SETTINGS),
            patch("annonce.time.sleep"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def announce(self, apis, **options):
        with patch("urllib.request.urlopen", apis):
            return annonce.announce(repository=REPOSITORY, sha=SHA, **options)

    def run_main(self, apis):
        """Return what a run that must fail writes in the logs."""
        stderr = io.StringIO()
        with (
            patch("urllib.request.urlopen", apis),
            patch.object(sys, "argv", ["annonce.py", REPOSITORY, SHA]),
            redirect_stderr(stderr),
            self.assertRaises(SystemExit) as raised,
        ):
            annonce.main()
        return f"{stderr.getvalue()}{raised.exception.code}"

    def test_sends_the_announcement(self):
        """Valid answer with a blank line: one message, HTML escaped, marked with the PR."""
        apis = FakeApis(pulls=[pull()], answers=[VALID_ANSWER.replace("\n", "\n\n")])

        self.announce(apis)

        [(url, message)] = apis.sent
        self.assertIn("/rooms/%21annonces%3Atchap.test/send/m.room.message/", url)
        self.assertEqual(message["body"], VALID_ANSWER.replace("\n", "\n\n"))
        self.assertEqual(
            message["formatted_body"],
            "<b>🔧 Corrigé : la carte &lt;b&gt;</b><br><br>Elle s&#x27;affiche de nouveau.",
        )
        self.assertEqual(message[annonce.PULL_REQUEST_FIELD], f"{REPOSITORY}#12")

    def test_llm_receives_the_pull_request(self):
        """10,000 character description: title sent, description cut, common fields only."""
        apis = FakeApis(pulls=[pull(body="é" * 10_000)], answers=[VALID_ANSWER])

        self.announce(apis)

        [payload] = apis.llm_payloads
        self.assertEqual(set(payload), {"model", "max_tokens", "messages"})
        text = payload["messages"][1]["content"]
        self.assertIn("Titre : fix(carte) : réaffiche la carte", text)
        self.assertTrue(text.endswith("\n" + "é" * 6000))

    def test_pull_request_without_description(self):
        """Null description, as GitHub returns when it is empty: still announced."""
        apis = FakeApis(pulls=[pull(body=None)], answers=[VALID_ANSWER])

        self.announce(apis)

        self.assertEqual(len(apis.sent), 1)

    def test_nothing_to_announce(self):
        """No PR, unmerged PR, PR of another commit, bot, PR already announced: no LLM call."""
        cases = {
            "no pull request": FakeApis(),
            "not merged": FakeApis(pulls=[pull(merged_at=None)]),
            "other commit": FakeApis(pulls=[pull(merge_commit_sha="def456")]),
            "bot": FakeApis(pulls=[pull(user={"type": "Bot"})]),
            "announced": FakeApis(pulls=[pull()], announced=[f"{REPOSITORY}#12"]),
        }
        for name, apis in cases.items():
            with self.subTest(name):
                self.announce(apis)
                self.assertEqual(apis.llm_payloads, [])
                self.assertEqual(apis.sent, [])

    def test_same_number_in_the_other_repository(self):
        """RNB-coeur#12 already announced: RNB-site#12 is announced."""
        apis = FakeApis(
            pulls=[pull()],
            answers=[VALID_ANSWER],
            announced=["fab-geocommuns/RNB-coeur#12"],
        )

        self.announce(apis)

        self.assertEqual(len(apis.sent), 1)

    def test_technical_pull_request(self):
        """Answer IGNORER: no message."""
        apis = FakeApis(pulls=[pull()], answers=["IGNORER\n"])

        self.announce(apis)

        self.assertEqual(apis.sent, [])

    def test_dry_run(self):
        """Dry run without any Tchap setting: text returned, nothing sent."""
        apis = FakeApis(pulls=[pull()], answers=[VALID_ANSWER])
        for name in SETTINGS:
            if name.startswith("TCHAP_"):
                del os.environ[name]

        self.assertEqual(self.announce(apis, dry_run=True), VALID_ANSWER)
        self.assertEqual(apis.sent, [])

    def test_rewrites_a_technical_text(self):
        """Text with rnb_id, then a clean one: the LLM is told the word, the clean one is sent."""
        apis = FakeApis(
            pulls=[pull()],
            answers=["🔧 Corrigé : la carte\nLe rnb_id est lu.", VALID_ANSWER],
        )

        self.announce(apis)

        self.assertIn("rnb_id", apis.llm_payloads[1]["messages"][-1]["content"])
        self.assertIn("Elle s'affiche de nouveau.", apis.sent[0][1]["body"])

    def test_keeps_the_names_shown_to_users(self):
        """Names read on the site, a date, a web address: sent as written, no rewrite asked."""
        for text in (
            'La page "Mes clés d\'API" permet de créer une clé.',
            'Le bouton "Importer une liste de cas (CSV)" fonctionne.',
            'La page "Erreur 404" est en français.',
            "Obligatoire le 15/01/2027 pour créer et/ou modifier un bâtiment.",
            "Le fichier est sur https://www.data.gouv.fr/datasets/rnb.",
        ):
            with self.subTest(text):
                answer = f"📈 Amélioré : le site\n{text}"
                apis = FakeApis(pulls=[pull()], answers=[answer])

                self.announce(apis)

                self.assertIn(text, apis.sent[0][1]["body"])

    def test_refuses_code_notation(self):
        """Column name, API path, even stuck to a colon: named in the problem."""
        for name in ("ban_id", "_id", "/buildings/closest"):
            with self.subTest(name):
                problem = annonce.find_problem(
                    f"🔧 Corrigé : l'API\nCe nom:{name} répond."
                )

                self.assertEqual(problem, f"Ces noms viennent du code : {name}.")

    def test_two_wrong_answers(self):
        """Empty then unlabelled answer: no announcement, failure titled RNB with a link in the tech room."""
        apis = FakeApis(pulls=[pull()], answers=[None, "La carte est réparée."])

        self.run_main(apis)

        [(url, message)] = apis.sent
        self.assertIn("/rooms/%21tech%3Atchap.test/", url)
        self.assertIn(f"https://github.com/{REPOSITORY}/commit/{SHA}", message["body"])
        title = "🟠 RNB · Annonce de livraison non envoyée"
        self.assertTrue(message["body"].startswith(f"{title}\n"))
        self.assertTrue(message["formatted_body"].startswith(f"<b>{title}</b>"))

    def test_llm_overloaded_then_available(self):
        """429, timeout, then an answer: the announcement is sent."""
        apis = FakeApis(
            pulls=[pull()], answers=[http_error(429), TimeoutError(), VALID_ANSWER]
        )

        self.announce(apis)

        self.assertEqual(len(apis.sent), 1)

    def test_refused_key(self):
        """401 from the LLM: one attempt, failure told without any secret or room id."""
        apis = FakeApis(pulls=[pull()], answers=[http_error(401)])

        logs = self.run_main(apis)

        [(_, message)] = apis.sent
        self.assertIn("llm.test répond 401", message["body"])
        for text in (logs, json.dumps(message)):
            self.assertNotIn("secret", text)
            self.assertNotIn("!annonces", text)

    def test_unexpected_failure(self):
        """LLM answer without choices, LLM address without https://: tech room told, type only."""
        cases = {
            "KeyError": {},
            "ValueError": {"LLM_BASE_URL": "llm.test/v1"},
        }
        for error_type, settings in cases.items():
            with self.subTest(error_type), patch.dict(os.environ, settings):
                apis = FakeApis(pulls=[pull()], answers=[VALID_ANSWER])
                apis.llm_reply = {"error": "overloaded"}

                self.run_main(apis)

                [(url, message)] = apis.sent
                self.assertIn("/rooms/%21tech%3Atchap.test/", url)
                self.assertIn(f"erreur inattendue ({error_type})", message["body"])

    def test_unexpected_failure_hides_the_room_id(self):
        """Tchap address without https://: the logs show the error type, no room id."""
        os.environ["TCHAP_HOMESERVER_URL"] = "tchap.test"
        apis = FakeApis(pulls=[pull()])

        logs = self.run_main(apis)

        self.assertIn("L'équipe tech n'a pas été prévenue", logs)
        self.assertNotIn("annonces%3Atchap", logs)
        self.assertNotIn("tech%3Atchap", logs)

    def test_missing_setting(self):
        """Empty LLM_API_KEY, as GitHub gives for a missing secret: the setting is named."""
        os.environ["LLM_API_KEY"] = ""
        apis = FakeApis(pulls=[pull()])

        self.assertIn("LLM_API_KEY", self.run_main(apis))


if __name__ == "__main__":
    unittest.main()
