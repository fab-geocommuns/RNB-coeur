"""
Announce a delivered pull request to non-developers in a Tchap room.

Usage: python3 annonce.py [--dry-run] <owner/repository> <commit sha>

Run by GitHub Actions once a commit is live, for RNB-coeur and RNB-site. A small LLM
writes the message from the title and description of the pull request, following
prompt.txt. It is called through the OpenAI Chat Completions format, so changing of LLM
only means changing LLM_BASE_URL, LLM_MODEL and LLM_API_KEY.

The images and videos of the description follow in the thread of the message. The LLM
chooses them from the text around them, following prompt_images.txt: it does not see them.
"""

import argparse
import json
import mimetypes
import os
import re
import struct
import sys
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from html import escape
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

PROMPT = Path(__file__).with_name("prompt.txt")
IMAGES_PROMPT = Path(__file__).with_name("prompt_images.txt")
IGNORED = "IGNORER"
NO_IMAGE = "AUCUNE"
DESCRIPTION_MAX_LENGTH = 6000
# Some models think before answering, and the thinking counts as output.
ANSWER_MAX_TOKENS = 4000

RETRY_DELAYS_IN_SECONDS = (5, 20)
TIMEOUT_IN_SECONDS = 90

# Custom field of each message, to recognise a pull request that is already announced.
PULL_REQUEST_FIELD = "fr.gouv.rnb.pull_request"
MESSAGES_TO_SEARCH = 100

TITLE = re.compile(r"(🆕 Nouveau|📈 Amélioré|🔧 Corrigé) : \S.*")
# Only what is never shown to a user: rnb_id, /buildings/. Whether a word is too technical
# depends on what the site displays ("Mes clés d'API"), so prompt.txt decides it.
CODE_NOTATION = re.compile(r"\w*_\w*|(?<![\w/])/\w[\w/]*")

# A delivery visible on the site is often split between these two repositories.
TWIN_REPOSITORIES = {
    "fab-geocommuns/RNB-coeur": "fab-geocommuns/RNB-site",
    "fab-geocommuns/RNB-site": "fab-geocommuns/RNB-coeur",
}

# Only files hosted by GitHub: nothing else is downloaded from a description.
MEDIA_ADDRESS = (
    r"https://(?:github\.com/user-attachments/assets|[\w-]+\.githubusercontent\.com)"
    r"/[^\s\"'<>()]+"
)
# GitHub shows a video when its address is alone on a line.
MEDIA = re.compile(
    rf"<img\b[^>]*\bsrc=\"(?P<html_image>{MEDIA_ADDRESS})\"[^>]*>"
    rf"|!\[(?P<alt>[^\]]*)\]\((?P<image>{MEDIA_ADDRESS})[^)]*\)"
    rf"|^(?P<video>{MEDIA_ADDRESS})[ \t\r]*$",
    re.MULTILINE,
)
HTML_ALT = re.compile(r"\balt=\"([^\"]*)\"")
CHOSEN_MEDIA = re.compile(r"(\d+) : (\S.*)")
MEDIA_MAX_COUNT = 4
# Tchap answers 413 above this size.
MEDIA_MAX_SIZE_IN_BYTES = 20 * 1024 * 1024
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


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


@dataclass(frozen=True, kw_only=True)
class Media:
    address: str
    caption: str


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
    references = [pull_request.reference, *find_twins(pull_request)]
    if dry_run:
        images = [f"{m.caption} : {m.address}" for m in choose_media(pull_request)]
        return "\n".join([announcement, *map(link_to, references), *images])

    title, text = announcement.split("\n")
    html_links = ", ".join(
        f'<a href="{link_to(reference)}">{reference.split("/")[-1]}</a>'
        for reference in references
    )
    announcement_id = send_to_tchap(
        room_id=setting("TCHAP_ANNONCES_ROOM_ID"),
        transaction_id=f"annonce-{pull_request.reference}",
        content={
            **html_message(
                body=f"{title}\n\n{text}\n\n"
                f"Détails techniques : {', '.join(map(link_to, references))}",
                html=f"<b>{escape(title)}</b><br><br>{escape(text)}<br><br>"
                f"Détails techniques : {html_links}",
            ),
            PULL_REQUEST_FIELD: pull_request.reference,
        },
    )
    outcome = send_media(pull_request=pull_request, announcement_id=announcement_id)
    return f"{pull_request.reference} est annoncée, {outcome}."


def link_to(reference: str) -> str:
    return f"https://github.com/{reference.replace('#', '/pull/')}"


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


def find_twins(pull_request: PullRequest) -> list[str]:
    """Return the pull requests of the other repository that make the same delivery.

    Both must mention each other: a single mention is often only there for context.
    """
    other = TWIN_REPOSITORIES.get(pull_request.repository)
    if other is None:
        return []
    twins = []
    for number in mentions(text=pull_request.description, repository=other):
        try:
            # An issue and a pull request are written the same way: owner/RNB-coeur#12.
            mentioned = call_json(
                url=f"https://api.github.com/repos/{other}/issues/{number}",
                token=setting("GITHUB_TOKEN"),
            )
        except AnnouncementError as error:
            print(f"{other}#{number} n'a pas pu être lue : {error}", file=sys.stderr)
            continue
        mentions_back = pull_request.number in mentions(
            text=mentioned["body"] or "", repository=pull_request.repository
        )
        if "pull_request" in mentioned and mentions_back:
            twins.append(f"{other}#{number}")
    return twins


def mentions(*, text: str, repository: str) -> list[int]:
    """Return the numbers written as owner/repository#12 or owner/repository/pull/12."""
    pattern = rf"(?<![\w-]){re.escape(repository)}(?:#|/pull/)(\d+)"
    return sorted({int(number) for number in re.findall(pattern, text)})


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
    names = sorted(set(CODE_NOTATION.findall(answer)))
    if names:
        return f"Ces noms viennent du code : {', '.join(names)}."
    return None


def send_media(*, pull_request: PullRequest, announcement_id: str) -> str:
    """Send the chosen images in the thread of the announcement and say what was sent.

    The announcement is already out: a failure is told in the logs, without an alert.
    """
    sent = 0
    try:
        # Everything is uploaded first, so that an unreadable file stops the whole thread.
        uploaded = [media_messages(media) for media in choose_media(pull_request)]
        for messages in uploaded:
            for message in messages:
                send_to_tchap(
                    room_id=setting("TCHAP_ANNONCES_ROOM_ID"),
                    transaction_id=f"annonce-{pull_request.reference}-{sent}-{message['msgtype']}",
                    content={
                        **message,
                        "m.relates_to": {
                            "rel_type": "m.thread",
                            "event_id": announcement_id,
                            # Shown as a reply by the applications that have no threads.
                            "is_falling_back": True,
                            "m.in_reply_to": {"event_id": announcement_id},
                        },
                    },
                )
            sent += 1
    except Exception as error:
        return f"images envoyées : {sent}, puis {public_reason(error)}"
    return f"images envoyées : {sent}"


def choose_media(pull_request: PullRequest) -> list[Media]:
    """Ask the LLM which images of the description are worth showing."""
    description, addresses = number_media(pull_request.description)
    if not addresses:
        return []
    answer = ask_llm(
        [
            {"role": "system", "content": IMAGES_PROMPT.read_text(encoding="utf-8")},
            {
                "role": "user",
                "content": f"Titre : {pull_request.title}\n\n"
                f"Description :\n{description}",
            },
        ]
    )
    if answer == NO_IMAGE:
        return []
    chosen = []
    for line in answer.split("\n"):
        match = CHOSEN_MEDIA.fullmatch(line)
        if not match or not 1 <= int(match[1]) <= len(addresses):
            raise AnnouncementError("le choix des images ne convient pas")
        chosen.append(Media(address=addresses[int(match[1]) - 1], caption=match[2]))
    return chosen[:MEDIA_MAX_COUNT]


def number_media(description: str) -> tuple[str, list[str]]:
    """Replace each image by [IMAGE 1 : its alternative text] and return the addresses."""
    addresses: list[str] = []

    def replace(match: re.Match[str]) -> str:
        addresses.append(match["html_image"] or match["image"] or match["video"])
        kind = "VIDEO" if match["video"] else "IMAGE"
        html_alt = HTML_ALT.search(match[0])
        alt = match["alt"] or (html_alt[1] if html_alt else "")
        return f"[{kind} {len(addresses)} : {alt or 'sans légende'}]"

    return MEDIA.sub(replace, description), addresses


def media_messages(media: Media) -> list[dict[str, Any]]:
    """Copy a file from GitHub to Tchap and return its caption and the file as messages.

    A file too large for Tchap is replaced by its link. Two messages, because the older Android application of Tchap does not show the
    caption that an image can carry.
    """
    data, media_type = call(
        request=urllib.request.Request(media.address),
        read=lambda reply: (reply.read(), reply.headers.get_content_type()),
    )
    kind = media_type.split("/")[0]
    if kind not in ("image", "video"):
        raise AnnouncementError(f"un fichier est de type {media_type}")
    if len(data) > MEDIA_MAX_SIZE_IN_BYTES:
        label = "Ouvrir la vidéo" if kind == "video" else "Ouvrir l'image"
        return [
            html_message(
                body=f"{media.caption}\n{media.address}",
                html=f"<b>{escape(media.caption)}</b><br>"
                f'<a href="{escape(media.address)}">{label}</a>',
            )
        ]
    upload = call(
        request=urllib.request.Request(
            f"{homeserver_url()}/_matrix/media/v3/upload",
            data=data,
            headers={
                "Authorization": f"Bearer {setting('TCHAP_ACCESS_TOKEN')}",
                "Content-Type": media_type,
            },
        ),
        read=json.load,
    )
    return [
        html_message(body=media.caption, html=f"<b>{escape(media.caption)}</b>"),
        {
            "msgtype": f"m.{kind}",
            "body": f"{kind}{mimetypes.guess_extension(media_type) or ''}",
            "url": upload["content_uri"],
            "info": {"mimetype": media_type, "size": len(data), **png_size(data)},
        },
    ]


def png_size(data: bytes) -> dict[str, int]:
    """Return the width and height of a PNG, and nothing for another format.

    Without them, the mobile application of Tchap crops the preview to 4:3. Nearly all
    the images of our pull requests are PNG files.
    """
    if not data.startswith(PNG_SIGNATURE):
        return {}
    width, height = struct.unpack(">II", data[16:24])
    return {"w": width, "h": height}


def notify_failure(*, repository: str, sha: str, reason: str) -> None:
    """Tell the tech team, otherwise an expired key would silence the announcements."""
    link = f"https://github.com/{repository}/commit/{sha}"
    title = "🟠 RNB · Annonce de livraison non envoyée"
    try:
        send_to_tchap(
            room_id=setting("TCHAP_TECH_ROOM_ID"),
            transaction_id=str(uuid.uuid4()),
            content=html_message(
                body=f"{title}\nLivraison : {link}\nRaison : {reason}",
                html=f"<b>{title}</b><br>Livraison : {escape(link)}"
                f"<br>Raison : {escape(reason)}",
            ),
        )
    except Exception as error:
        print(
            f"L'équipe tech n'a pas été prévenue : {public_reason(error)}",
            file=sys.stderr,
        )


def html_message(*, body: str, html: str) -> dict[str, str]:
    return {
        "msgtype": "m.text",
        "format": "org.matrix.custom.html",
        "body": body,
        "formatted_body": html,
    }


def send_to_tchap(*, room_id: str, transaction_id: str, content: dict[str, Any]) -> str:
    """Send a message and return its id; Tchap ignores a transaction id already used."""
    return call_json(
        url=f"{room_url(room_id)}/send/m.room.message/{quote(transaction_id, safe='')}",
        token=setting("TCHAP_ACCESS_TOKEN"),
        method="PUT",
        payload=content,
    )["event_id"]


def room_url(room_id: str) -> str:
    return f"{homeserver_url()}/_matrix/client/v3/rooms/{quote(room_id, safe='')}"


def homeserver_url() -> str:
    return setting("TCHAP_HOMESERVER_URL").rstrip("/")


def call_json(
    *,
    url: str,
    token: str,
    payload: dict[str, Any] | None = None,
    method: str | None = None,
) -> Any:
    request = urllib.request.Request(
        url,
        data=None if payload is None else json.dumps(payload).encode(),
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    return call(request=request, read=json.load)


def call(*, request: urllib.request.Request, read: Callable[[Any], Any]) -> Any:
    """Call a server, again after a wait when it is overloaded or unreachable."""
    host = urlsplit(request.full_url).hostname
    for delay in (*RETRY_DELAYS_IN_SECONDS, None):
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT_IN_SECONDS) as reply:
                return read(reply)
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
