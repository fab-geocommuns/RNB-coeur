"""
Announce a delivered pull request to non-developers in a Tchap room.

Usage: python3 annonce.py [--dry-run] <owner/repository> <commit sha>

Run by GitHub Actions once a commit is live, for RNB-coeur and RNB-site. A small LLM
writes the message from the title and description of the pull request, following
prompt.txt. It is called through the OpenAI Chat Completions format, so changing of LLM
only means changing LLM_BASE_URL, LLM_MODEL and LLM_API_KEY.
"""

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from html import escape
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

PROMPT = Path(__file__).with_name("prompt.txt")
IGNORED = "IGNORER"
DESCRIPTION_MAX_LENGTH = 6000
# Some models think before answering, and the thinking counts as output.
ANSWER_MAX_TOKENS = 4000

RETRY_DELAYS_IN_SECONDS = (5, 20)
TIMEOUT_IN_SECONDS = 90

# Custom field of each message, to recognise a pull request that is already announced.
PULL_REQUEST_FIELD = "fr.gouv.rnb.pull_request"
MESSAGES_TO_SEARCH = 100

TITLE = re.compile(r"(🆕 Nouveau|📈 Amélioré|🔧 Corrigé) : \S.*")
TECHNICAL_WORDS = re.compile(
    r"\w*_\w*|\w*/\w+"
    r"|\b(?:endpoints?|routes?|tokens?|captcha|casse|champs?|clés?|paramètres?|null|CSV"
    r"|SMTP|WebGL|requêtes?|serveurs?|pagination|canonique|filiation|about ID"
    r"|(?:erreur|code|HTTP) \d{3})\b",
    re.IGNORECASE,
)


class AnnouncementError(Exception):
    """Failure whose text can be shown in the public logs: no secret, no room id."""


@dataclass(frozen=True, kw_only=True)
class PullRequest:
    repository: str
    number: int
    title: str
    description: str
    is_from_bot: bool

    @property
    def reference(self) -> str:
        return f"{self.repository}#{self.number}"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="print, send nothing")
    parser.add_argument("repository")
    parser.add_argument("sha")
    args = parser.parse_args()

    try:
        print(announce(repository=args.repository, sha=args.sha, dry_run=args.dry_run))
    except Exception as error:
        reason = public_reason(error)
        if not args.dry_run:
            notify_failure(repository=args.repository, sha=args.sha, reason=reason)
        sys.exit(f"Annonce non envoyée : {reason}")


def public_reason(error: Exception) -> str:
    """Say what failed; an unexpected error is not quoted, its text can hold a room id."""
    if isinstance(error, AnnouncementError):
        return str(error)
    return f"erreur inattendue ({type(error).__name__})"


def announce(*, repository: str, sha: str, dry_run: bool = False) -> str:
    """Announce the pull request of a commit and return what was done."""
    pull_request = find_pull_request(repository=repository, sha=sha)
    if pull_request is None:
        return "Aucune PR pour ce commit, rien à annoncer."
    if pull_request.is_from_bot:
        return f"{pull_request.reference} vient d'un robot, rien à annoncer."
    if not dry_run and is_already_announced(pull_request):
        return f"{pull_request.reference} est déjà annoncée."

    announcement = write_announcement(pull_request)
    if announcement is None:
        return f"{pull_request.reference} ne change rien pour les utilisateurs."
    if dry_run:
        return announcement

    title, text = announcement.split("\n")
    send_to_tchap(
        room_id=setting("TCHAP_ANNONCES_ROOM_ID"),
        transaction_id=f"annonce-{pull_request.reference}",
        content={
            "body": announcement,
            "formatted_body": f"<b>{escape(title)}</b><br>{escape(text)}",
            PULL_REQUEST_FIELD: pull_request.reference,
        },
    )
    return f"{pull_request.reference} est annoncée."


def find_pull_request(*, repository: str, sha: str) -> PullRequest | None:
    """Return the pull request whose merge created the commit."""
    pulls = call_json(
        url=f"https://api.github.com/repos/{repository}/commits/{sha}/pulls",
        token=setting("GITHUB_TOKEN"),
    )
    for pull in pulls:
        if pull["merged_at"] and pull["merge_commit_sha"] == sha:
            return PullRequest(
                repository=repository,
                number=pull["number"],
                title=pull["title"],
                description=pull["body"] or "",
                is_from_bot=pull["user"]["type"] == "Bot",
            )
    return None


def is_already_announced(pull_request: PullRequest) -> bool:
    """A redeployment or a job run again must not announce twice."""
    room = room_url(setting("TCHAP_ANNONCES_ROOM_ID"))
    page = call_json(
        url=f"{room}/messages?dir=b&limit={MESSAGES_TO_SEARCH}",
        token=setting("TCHAP_ACCESS_TOKEN"),
    )
    return any(
        event["content"].get(PULL_REQUEST_FIELD) == pull_request.reference
        for event in page["chunk"]
    )


def write_announcement(pull_request: PullRequest) -> str | None:
    """Return a title line and a text line, or None when there is nothing to tell."""
    messages = [
        {"role": "system", "content": PROMPT.read_text(encoding="utf-8")},
        {
            "role": "user",
            "content": f"Dépôt : {pull_request.repository.split('/')[-1]}\n"
            f"Titre : {pull_request.title}\n\n"
            f"Description :\n{pull_request.description[:DESCRIPTION_MAX_LENGTH]}",
        },
    ]
    answer = ask_llm(messages)
    problem = find_problem(answer)
    if problem:
        messages += [
            {"role": "assistant", "content": answer or "(vide)"},
            {
                "role": "user",
                "content": f"{problem} Réécris l'annonce sans ajouter de fait, "
                "ou réponds IGNORER.",
            },
        ]
        answer = ask_llm(messages)
        problem = find_problem(answer)
    if problem:
        raise AnnouncementError(f"le texte proposé ne convient pas. {problem}")
    return None if answer == IGNORED else answer


def ask_llm(messages: list[dict[str, str]]) -> str:
    """Return the answer of the LLM without its blank lines."""
    response = call_json(
        url=f"{setting('LLM_BASE_URL').rstrip('/')}/chat/completions",
        token=setting("LLM_API_KEY"),
        payload={
            "model": setting("LLM_MODEL"),
            "max_tokens": ANSWER_MAX_TOKENS,
            "messages": messages,
        },
    )
    answer = response["choices"][0]["message"]["content"] or ""
    return "\n".join(line.strip() for line in answer.splitlines() if line.strip())


def find_problem(answer: str) -> str | None:
    """Say in French, for the LLM and the tech team, what is wrong with an answer."""
    if answer == IGNORED:
        return None
    lines = answer.split("\n")
    if len(lines) != 2 or not TITLE.fullmatch(lines[0]):
        return "Il faut une ligne d'étiquette et de titre, puis une ligne de texte."
    words = sorted(set(TECHNICAL_WORDS.findall(answer)))
    if words:
        return f"Ces mots sont trop techniques : {', '.join(words)}."
    return None


def notify_failure(*, repository: str, sha: str, reason: str) -> None:
    """Tell the tech team, otherwise an expired key would silence the announcements."""
    link = f"https://github.com/{repository}/commit/{sha}"
    title = "🟠 RNB · Annonce de livraison non envoyée"
    try:
        send_to_tchap(
            room_id=setting("TCHAP_TECH_ROOM_ID"),
            transaction_id=str(uuid.uuid4()),
            content={
                "body": f"{title}\nLivraison : {link}\nRaison : {reason}",
                "formatted_body": f"<b>{title}</b><br>Livraison : {escape(link)}"
                f"<br>Raison : {escape(reason)}",
            },
        )
    except Exception as error:
        print(
            f"L'équipe tech n'a pas été prévenue : {public_reason(error)}",
            file=sys.stderr,
        )


def send_to_tchap(
    *, room_id: str, transaction_id: str, content: dict[str, str]
) -> None:
    """Tchap ignores a second message with the same transaction id."""
    call_json(
        url=f"{room_url(room_id)}/send/m.room.message/{quote(transaction_id, safe='')}",
        token=setting("TCHAP_ACCESS_TOKEN"),
        method="PUT",
        payload={
            "msgtype": "m.text",
            "format": "org.matrix.custom.html",
            **content,
        },
    )


def room_url(room_id: str) -> str:
    homeserver = setting("TCHAP_HOMESERVER_URL").rstrip("/")
    return f"{homeserver}/_matrix/client/v3/rooms/{quote(room_id, safe='')}"


def call_json(
    *,
    url: str,
    token: str,
    payload: dict[str, Any] | None = None,
    method: str | None = None,
) -> Any:
    """Call a JSON API, again after a wait when it is overloaded or unreachable."""
    request = urllib.request.Request(
        url,
        data=None if payload is None else json.dumps(payload).encode(),
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    host = urlsplit(url).hostname
    for delay in (*RETRY_DELAYS_IN_SECONDS, None):
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT_IN_SECONDS) as reply:
                return json.load(reply)
        except urllib.error.HTTPError as error:
            failure = f"{host} répond {error.code}"
            can_retry = error.code == 429 or error.code >= 500
        except (OSError, ValueError) as error:
            failure = f"{host} ne répond pas correctement ({type(error).__name__})"
            can_retry = True
        if delay is None or not can_retry:
            raise AnnouncementError(failure)
        time.sleep(delay)


def setting(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise AnnouncementError(f"le réglage {name} est absent")
    return value


if __name__ == "__main__":
    main()
