import io
import json
import os
import struct
import sys
import unittest
import urllib.error
from contextlib import redirect_stderr
from email.message import Message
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
PULL_REQUEST_LINK = f"https://github.com/{REPOSITORY}/pull/12"
IMAGE = "https://github.com/user-attachments/assets/before"
OTHER_IMAGE = "https://gist.githubusercontent.com/someone/1/raw/2/after.png"
VIDEO = "https://github.com/user-attachments/assets/video"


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

    def __init__(self, *, pulls=(), answers=(), announced=(), issues=None, files=None):
        self.pulls = list(pulls)
        self.issues = issues or {}
        self.files = files or {}
        self.answers = list(answers)
        self.refused_files = []
        self.file_content = b"content"
        self.announced = list(announced)
        self.llm_reply = None
        self.llm_payloads = []
        self.sent = []
        self.uploaded = []

    def __call__(self, request, timeout):
        url = request.full_url
        if url in self.files:
            assert not request.headers, "no token may be sent with a download"
            return self.reply_file(self.files[url])
        if url == "https://tchap.test/_matrix/media/v3/upload":
            self.uploaded.append((request.headers["Content-type"], request.data))
            return self.reply({"content_uri": f"mxc://tchap.test/{len(self.uploaded)}"})
        payload = json.loads(request.data) if request.data else None
        if "/issues/" in url:
            issue = self.issues[url.removeprefix("https://api.github.com/repos/")]
            if isinstance(issue, Exception):
                raise issue
            return self.reply(issue)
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
        if payload.get("url") in self.refused_files:
            raise http_error(403)
        self.sent.append((url, payload))
        return self.reply({"event_id": f"${len(self.sent)}"})

    def reply_file(self, media_type):
        file = io.BytesIO(self.file_content)
        file.headers = Message()
        file.headers["Content-Type"] = media_type
        return file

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
        self.assertEqual(
            message["body"],
            VALID_ANSWER.replace("\n", "\n\n")
            + f"\n\nDétails techniques : {PULL_REQUEST_LINK}",
        )
        self.assertEqual(
            message["formatted_body"],
            "<b>🔧 Corrigé : la carte &lt;b&gt;</b><br><br>Elle s&#x27;affiche de nouveau."
            f'<br><br>Détails techniques : <a href="{PULL_REQUEST_LINK}">RNB-site#12</a>',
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
        """Dry run without any Tchap setting: text, link and image returned, nothing sent."""
        apis = FakeApis(
            pulls=[pull(body=f"![La carte]({OTHER_IMAGE})")],
            answers=[VALID_ANSWER, "1 : La carte"],
        )
        for name in SETTINGS:
            if name.startswith("TCHAP_"):
                del os.environ[name]

        self.assertEqual(
            self.announce(apis, dry_run=True),
            f"{VALID_ANSWER}\n{PULL_REQUEST_LINK}\nLa carte : {OTHER_IMAGE}",
        )
        self.assertEqual(apis.sent, [])

    def test_links_the_twin_pull_request(self):
        """5 mentions, one is a PR of RNB-coeur that mentions RNB-site#12 back: only that one is linked."""
        coeur = "fab-geocommuns/RNB-coeur"
        body = f"API : https://github.com/{coeur}/pull/7. Voir {coeur}#8, #9, {coeur}#10, {coeur}#11."
        fork = "https://github.com/someone"
        body += f" Copie : {fork}/RNB-coeur/pull/12."
        apis = FakeApis(
            pulls=[pull(body=body)],
            answers=[VALID_ANSWER],
            issues={
                f"{coeur}/issues/7": {"body": PULL_REQUEST_LINK, "pull_request": {}},
                f"{coeur}/issues/8": {"body": PULL_REQUEST_LINK},
                f"{coeur}/issues/10": {
                    "body": f"{PULL_REQUEST_LINK}3 et {fork}/RNB-site/pull/12",
                    "pull_request": {},
                },
                f"{coeur}/issues/11": {"body": None, "pull_request": {}},
                f"{coeur}/issues/12": {"body": PULL_REQUEST_LINK, "pull_request": {}},
            },
        )

        self.announce(apis)

        [(_, message)] = apis.sent
        self.assertTrue(
            message["body"].endswith(
                f" : {PULL_REQUEST_LINK}, https://github.com/{coeur}/pull/7"
            )
        )

    def test_twin_not_readable(self):
        """404 on the first of 2 mentioned PRs: told in the logs, the second one is linked."""
        coeur = "fab-geocommuns/RNB-coeur"
        apis = FakeApis(
            pulls=[pull(body=f"Voir {coeur}#6 et {coeur}#7")],
            answers=[VALID_ANSWER],
            issues={
                f"{coeur}/issues/6": http_error(404),
                f"{coeur}/issues/7": {"body": PULL_REQUEST_LINK, "pull_request": {}},
            },
        )

        with redirect_stderr(io.StringIO()) as logs:
            self.announce(apis)

        self.assertIn("api.github.com répond 404", logs.getvalue())
        self.assertTrue(apis.sent[0][1]["body"].endswith(f"{coeur}/pull/7"))

    def test_sends_the_images_in_the_thread(self):
        """Table with 2 images: captions and files sent in order in the thread of the announcement."""
        apis = FakeApis(
            pulls=[
                pull(
                    body="| Avant | Après |\n|---|---|\n"
                    f'| <img width="4" alt="Page blanche" src="{IMAGE}" /> | ![]({OTHER_IMAGE}) |'
                )
            ],
            answers=[VALID_ANSWER, "1 : Avant : page <blanche>\n2 : Après : la carte"],
            files={IMAGE: "image/png", OTHER_IMAGE: "image/jpeg"},
        )

        self.announce(apis)

        request = apis.llm_payloads[1]["messages"][1]["content"]
        self.assertIn(
            "| [IMAGE 1 : Page blanche] | [IMAGE 2 : sans légende] |", request
        )
        self.assertEqual(
            apis.uploaded, [("image/png", b"content"), ("image/jpeg", b"content")]
        )
        thread = [message for _, message in apis.sent[1:]]
        self.assertEqual(
            [(m["msgtype"], m.get("url", m["body"])) for m in thread],
            [
                ("m.text", "Avant : page <blanche>"),
                ("m.image", "mxc://tchap.test/1"),
                ("m.text", "Après : la carte"),
                ("m.image", "mxc://tchap.test/2"),
            ],
        )
        self.assertEqual(
            thread[0]["formatted_body"], "<b>Avant : page &lt;blanche&gt;</b>"
        )
        for message in thread:
            self.assertEqual(message["m.relates_to"]["rel_type"], "m.thread")
            self.assertEqual(message["m.relates_to"]["event_id"], "$1")
        self.assertEqual(len({url for url, _ in apis.sent}), 5)

    def test_sends_a_video(self):
        """Video address alone on a line, with Windows line endings: sent as a video."""
        apis = FakeApis(
            pulls=[pull(body=f"Démonstration :\r\n\r\n{VIDEO}\r\n")],
            answers=[VALID_ANSWER, "1 : La carte se déplace"],
            files={VIDEO: "video/mp4"},
        )

        self.announce(apis)

        self.assertEqual(apis.sent[2][1]["msgtype"], "m.video")
        self.assertEqual(
            apis.sent[2][1]["info"], {"mimetype": "video/mp4", "size": len(b"content")}
        )

    def test_sends_the_size_of_a_png(self):
        """PNG of 300 by 477: both numbers sent, otherwise the mobile application crops the image."""
        apis = FakeApis(
            pulls=[pull(body=f"![]({IMAGE})")],
            answers=[VALID_ANSWER, "1 : La carte"],
            files={IMAGE: "image/png"},
        )
        apis.file_content = (
            b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR" + struct.pack(">II", 300, 477) + b"..."
        )

        self.announce(apis)

        info = apis.sent[2][1]["info"]
        self.assertEqual((info.get("w"), info.get("h")), (300, 477))

    def test_file_too_large_for_tchap(self):
        """Video of 20 MB and 1 byte: not uploaded, its caption and its link in the thread instead."""
        apis = FakeApis(
            pulls=[pull(body=VIDEO)],
            answers=[VALID_ANSWER, "1 : La carte se déplace"],
            files={VIDEO: "video/mp4"},
        )
        apis.file_content = bytes(20 * 1024 * 1024 + 1)

        result = self.announce(apis)

        self.assertEqual(apis.uploaded, [])
        [_, (_, message)] = apis.sent
        self.assertEqual(message["body"], f"La carte se déplace\n{VIDEO}")
        self.assertIn(
            f'<a href="{VIDEO}">Ouvrir la vidéo</a>', message["formatted_body"]
        )
        self.assertEqual(message["m.relates_to"]["event_id"], "$1")
        self.assertIn("images envoyées : 1.", result)

    def test_no_image_to_send(self):
        """Image hosted elsewhere, or answer AUCUNE: the announcement alone."""
        cases = {
            "https://img.shields.io/badge.png": [VALID_ANSWER],
            OTHER_IMAGE: [VALID_ANSWER, "AUCUNE"],
        }
        for address, answers in cases.items():
            with self.subTest(address):
                apis = FakeApis(pulls=[pull(body=f"![]({address})")], answers=answers)

                self.announce(apis)

                self.assertEqual(len(apis.sent), 1)
                self.assertEqual(apis.answers, [])

    def test_failure_on_an_image(self):
        """Unknown image number, or a file that is not an image: announcement kept, nothing in the thread."""
        cases = {
            "2 : La carte": "le choix des images ne convient pas",
            "1 : La carte": "un fichier est de type text/html",
        }
        for answer, reason in cases.items():
            with self.subTest(answer):
                apis = FakeApis(
                    pulls=[pull(body=f"![]({IMAGE})")],
                    answers=[VALID_ANSWER, answer],
                    files={IMAGE: "text/html"},
                )

                result = self.announce(apis)

                self.assertIn(
                    f"est annoncée, images envoyées : 0, puis {reason}", result
                )
                self.assertEqual(len(apis.sent), 1)

    def test_failure_after_the_first_image(self):
        """Second of 2 images refused by Tchap: the result says that one image was sent."""
        apis = FakeApis(
            pulls=[pull(body=f"![]({IMAGE}) ![]({OTHER_IMAGE})")],
            answers=[VALID_ANSWER, "1 : L'accueil\n2 : La carte"],
            files={IMAGE: "image/png", OTHER_IMAGE: "image/png"},
        )
        apis.refused_files = ["mxc://tchap.test/2"]

        result = self.announce(apis)

        self.assertIn("images envoyées : 1, puis tchap.test répond 403", result)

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
