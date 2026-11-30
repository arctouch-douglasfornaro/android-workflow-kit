"""One redactor for text that leaves a run: bug triage drafts and retro notes.

Two levels:

- `redact` (secrets and personal data): emails, JWTs, bearer tokens, `token=`/`password:` values, provider
  keys (GitHub, Slack, AWS, Google, OpenAI-style `sk-`), private key blocks. Bug triage uses it on
  ticket drafts, which must keep file:line and class names.
- `scrub` (retro notes, which describe the workflow, never the app): everything `redact` removes, plus
  URLs, @handles, phone numbers, IP addresses, UUIDs and long ids, long hex strings, ticket keys, file
  paths outside the kit, code identifiers (CamelCase), and the app's own names (`identifiers`).

`leftovers` is the fail-closed check: what still looks like a secret or personal data after scrubbing. A
caller drops the text when it is not empty.
"""
from __future__ import annotations

import re
from typing import Iterable

SECRETS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)"), "<private-key>"),
    (re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "<email>"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"), "<jwt>"),
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{12,}"), r"\1 <token>"),
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"), "<token>"),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b"), "<token>"),
    (re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"), "<token>"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"), "<token>"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"), "<token>"),
    (re.compile(r"(?i)\b((?:access_|refresh_|auth_|api_|session_|client_)?(?:token|key|secret|password|passwd|cookie))"
                r"(\s*[=:]\s*)[\"']?[^\s\"'&,;]{6,}"), r"\1\2<redacted>"),
)

# Only for retro notes: a bug ticket keeps its links, paths and class names.
NOTE_ONLY: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b[a-z][a-z0-9+.-]*://\S+"), "<url>"),
    (re.compile(r"\bwww\.\S+"), "<url>"),
    (re.compile(r"(?<![\w<])@[A-Za-z0-9][A-Za-z0-9_-]{1,38}\b"), "<user>"),
    (re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"), "<id>"),
    (re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b"), "<ip>"),
    (re.compile(r"(?<![\w.])\+?\d{1,3}[ .-]?\(?\d{2,4}\)?[ .-]?\d{3,5}(?:[ .-]?\d{3,5})?\b"), "<number>"),
    (re.compile(r"\b[0-9a-fA-F]{16,}\b"), "<hex>"),
    (re.compile(r"\b\d{5,}\b"), "<id>"),
    (re.compile(r"\b[A-Z][A-Z0-9]{1,9}-\d{1,7}\b"), "<ticket>"),
    (re.compile(r"(?<![\w:]):[A-Za-z][\w-]*(?::[A-Za-z][\w-]*)+"), "<module>"),
)

# Paths a retro note may name: the kit's own files. Anything else with a slash is the app's.
KIT_PATH = re.compile(r"^(?:~/\.ai/)?(?:skills|tools|bin|evals|docs)/[\w./-]+$|^(?:AGENTS|README|CLAUDE)\.md$")
PATH_TOKEN = re.compile(r"(?<![<\w])(?:~?/)?[\w.-]+(?:/[\w.-]+)+/?")
FILE_TOKEN = re.compile(r"\b[\w-]+\.(?:kt|kts|java|xml|gradle|json|yaml|yml|properties|swift|ts|js)\b(?::\d+)?")
KIT_FILE = re.compile(r"^(?:aw-[\w-]+\.md|SKILL\.md|AGENTS\.md|README\.md|case\.json|android-workflow\.json|"
                      r"project-profile\.md|feature-map\.md|[\w-]+\.(?:json|md|jsonl))$")
# A CamelCase name with two or more humps is code: the app's class, screen or function.
SYMBOL = re.compile(r"\b[a-z]*[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]*)+\b|\b[a-z]+[A-Z]\w*\b")
GENERIC_SYMBOLS = frozenset({
    "ViewModel", "LazyColumn", "LazyRow", "LazyVerticalGrid", "NavHost", "NavController", "StateFlow", "SharedFlow",
    "LiveData", "RecyclerView", "ConstraintLayout", "WorkManager", "JobScheduler", "BroadcastReceiver",
    "ContentProvider", "SavedStateHandle", "LaunchedEffect", "DisposableEffect", "SideEffect", "CompositionLocal",
    "MaterialTheme", "AndroidManifest", "GitHub", "GitLab", "JUnit", "JaCoCo", "LeakCanary", "Robolectric",
    "Roborazzi", "Paparazzi", "PreviewParameter", "TextField", "MainActivity", "CircleCI", "TalkBack", "DataStore",
    "SharedPreferences", "MockK", "Mockito", "ProGuard", "KtLint", "OpenAI", "JavaScript", "TypeScript",
    "launchApp", "openLink", "tapOn", "assertVisible", "takeScreenshot", "runFlow", "waitForAnimationToEnd",
    "inputText", "scrollUntilVisible", "pressKey", "stopApp", "clearState", "startRecording", "stopRecording",
    "assertNotVisible", "extendedWaitUntil", "testTag", "contentDescription", "applicationId", "versionCode",
    "minSdk", "targetSdk", "compileSdk", "testDebugUnitTest", "assembleDebug", "installDebug", "lintDebug",
    "detekt", "kotlinter", "logcat", "iOS", "macOS", "iPhone", "iPad", "YouTube", "PowerShell",
})


def redact(text: str) -> tuple[str, int]:
    """Secrets and personal data replaced; (text, how many)."""
    count = 0
    for pattern, replacement in SECRETS:
        text, hits = pattern.subn(replacement, text)
        count += hits
    return text, count


def _identifier_pattern(identifiers: Iterable[str]) -> re.Pattern[str] | None:
    words = sorted({item.strip() for item in identifiers if item and len(item.strip()) >= 3}, key=len, reverse=True)
    if not words:
        return None
    return re.compile(r"(?i)(?<![\w])(?:" + "|".join(re.escape(word) for word in words) + r")(?![\w])")


def scrub(text: str, identifiers: Iterable[str] = ()) -> tuple[str, int]:
    """A retro note made safe to keep and to quote in a kit change: (text, how many replacements)."""
    text, count = redact(text)
    app = _identifier_pattern(identifiers)
    if app:
        text, hits = app.subn("<app>", text)
        count += hits
    for pattern, replacement in NOTE_ONLY:
        text, hits = pattern.subn(replacement, text)
        count += hits

    def path(match: re.Match[str]) -> str:
        nonlocal count
        token = match.group(0)
        last = token.rstrip("/").rsplit("/", 1)[-1]
        if KIT_PATH.match(token.rstrip("/")):
            return token
        if not (token.startswith(("/", "~")) or token.count("/") >= 2 or "." in last):
            return token  # "before/after", "and/or": words, not a path
        count += 1
        return "<path>"

    def file(match: re.Match[str]) -> str:
        nonlocal count
        if KIT_FILE.match(match.group(0)):
            return match.group(0)
        count += 1
        return "<file>"

    def symbol(match: re.Match[str]) -> str:
        nonlocal count
        if match.group(0) in GENERIC_SYMBOLS:
            return match.group(0)
        count += 1
        return "<symbol>"

    text = PATH_TOKEN.sub(path, text)
    text = FILE_TOKEN.sub(file, text)
    text = SYMBOL.sub(symbol, text)
    return text, count


LEFTOVER = (
    re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
    re.compile(r"(?i)\b(?:password|passwd|secret|token|api[_-]?key)\s*[:=]\s*(?!<)\S{4,}"),
    re.compile(r"PRIVATE KEY"),
    re.compile(r"\b(?:gh[pousr]_|github_pat_|xox[abprs]-|AKIA|AIza|sk-)[A-Za-z0-9_-]{8,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\."),
)


def leftovers(text: str, identifiers: Iterable[str] = ()) -> list[str]:
    """What still looks like a secret, personal data or the app's name: kinds only, never the match."""
    found = [f"pattern_{index}" for index, pattern in enumerate(LEFTOVER) if pattern.search(text)]
    app = _identifier_pattern(identifiers)
    if app and app.search(text):
        found.append("app_identifier")
    return found


# Strict detector for files (the kit's own code mentions `key=` and `token:` everywhere): only values that
# look real. Emails of placeholders and bots are fine.
STRICT = (
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("provider_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|xox[abprs]-[A-Za-z0-9-]{10,}"
                                  r"|(?:AKIA|ASIA)[A-Z0-9]{16}|AIza[0-9A-Za-z_-]{35}|sk-[A-Za-z0-9_-]{20,})\b")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")),
    ("bearer", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{24,}")),
    ("quoted_secret", re.compile(r"(?i)\b(?:api[_-]?key|secret|token|password|passwd)\w*[\"']?\s*[:=]\s*[\"'][^\"'\s<{$]{12,}[\"']")),
    ("email", re.compile(r"\b(?!git@)[A-Za-z0-9._%+-]+@(?!(?:example\.(?:com|org|net)|localhost|users\.noreply\.github\.com|anthropic\.com)\b)"
                         r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}\b")),
)


def secret_findings(text: str) -> list[str]:
    """Kinds of real-looking secrets or personal emails in a line of a file (never the match)."""
    return [kind for kind, pattern in STRICT if pattern.search(text)]

