"""What the owner says to save, read back or forget a note, worked out
without a model. Anything not clearly one of these goes to the model."""
from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class MemoryRequest:
    action: str  # save, steps, ask, forget, forget_steps, or unclear
    text: str = ""  # for unclear: what NOVA says
    or_model: bool = False  # if there is no such note, let the model answer


_SAVE_HELP = "Tell me what to remember in one go, like: remember that I live in Delhi."
_FORGET_HELP = "Nothing was changed. To remove a note, say what it is, like: forget that I live in Delhi."
_FORGET_ALL = "Nothing was changed. I can't clear all my notes by voice. I can forget them one at a time."

_OPENING = re.compile(
    r"^(?:(?:um|uh|so|and|also)[, ]+)*(?:(?:hey |ok |okay )?nova[,:]? +)?(?:please )?"
    r"(?:(?P<asked>(?:can|could|will|would) you )|i(?: want|'d like) you to )?(?:please )?(?:just )?(?:also )?", re.I,
)
_STEPS = re.compile(
    r"remember how (?:you|we) (?:did|do) (?:that|this|it)(?: next time)?"
    r"|remember how to do (?:that|this|it)(?: again| next time)?"
    r"|(?:remember|save|keep) (?:the|those|these) steps", re.I,
)
_ASK = re.compile(
    r"what (?:else )?(?:do|did) you remember(?: about (?P<a>.+))?"
    r"|what do you know about (?P<b>me|myself)"
    r"|(?:tell|remind) me what (?:you (?:remember|(?P<or_model_too>know))|i (?:told you|asked you to remember))(?: about (?P<c>.+))?"
    r"|what (?:did i (?:tell you|ask you to remember)|have i (?:told you|asked you to remember))(?: about (?P<d>.+))?"
    r"|(?P<or_model>(?:do )?you remember)(?: that)? (?P<e>(?!to ).+)", re.I,
)
_NOTHING_SPECIAL = frozenset({"me", "myself", "anything", "everything", "anything about me", "everything about me"})
_QUESTION_WORDS = re.compile(r"(?:what|when|where|who|whose|why|which|how)\b", re.I)
_STATEMENT = re.compile(
    r"\b(?:is|are|was|were|am|has|have|had|likes?|loves?|hates?|prefers?|lives?|works?|needs?|wants?|comes?|goes|leaves?|starts?"
    r"|ends?|opens?|closes?|runs?|takes?|gets?|parked|can't|won't|don't|doesn't|(?:mon|tues|wednes|thurs|fri|satur|sun)day)\b"
    r"|\d|^i\b|\bi'[dm]\b|'re\b", re.I,
)
# "my birthday", "Sam's birthday", "the name of my dentist"
_JUST_A_THING = re.compile(r"(?:my|our|the|his|her|their|\w+'s)(?: [\w']+){1,2}(?: of(?: [\w']+){1,3})?", re.I)
_POINTS_AT_SOMETHING = re.compile(
    r"(?:(?:song|movie|film|show|video|page|website|site|place|restaurant|name|number|address|password|word|date|day|one)\b"
    r"|(?:is|was)\b|(?:for later|please)$)", re.I,
)
_ON_YOUTUBE = re.compile(r"\bon youtube$", re.I)
# A new request straight after "forget that", as speech-to-text leaves out the comma.
_NEXT_REQUEST = re.compile(
    r"(?:and|then|just|now|instead|please|actually|let's|let us|can you|could you|would you|will you|i want|i need you|i'd like)\b"
    r"|(?:what|when|where|who|how|which)(?:'s| (?:is|are|was|were|time|do|does|did|can|will|should|much|many))\b"
    r"|(?!(?:\S+ ){1,2}(?:is|are|was|were|has)\b)"  # "forget that book is due"
    r"(?:open|play|search|launch|close|start|stop|show|go|turn|set|send|call|make|tell|run|type|click|find|pause|lock|google|message"
    r"|switch|put|take|write|create|read|remind|book|check|order|buy|email|text|look|get|give|help|move|copy|delete|remove|add"
    r"|increase|decrease|mute|unmute|resume|skip|minimi[sz]e|maximi[sz]e|save|download|pay|cancel|restart|shut|scroll|press)\b", re.I,
)
# "add a note saying hello in Notepad" is not about NOVA's own notes.
_ELSEWHERE = re.compile(r"\b(?:in|on|to) (?:the |my |a )?(?:notepad|word|excel|onenote|notion|keep|docs|outlook|desktop|calendar|file|document|list)$", re.I)
_FORGET_ALL_WORDS = re.compile(r"(?:about )?(?:everything|all)\b", re.I)


def parse(said: str) -> MemoryRequest | None:
    said = " ".join(said.replace("’", "'").split())
    opening = _OPENING.match(said)
    text = said[opening.end():].rstrip(" .!?,")
    if _STEPS.fullmatch(text):
        return MemoryRequest("steps")
    if found := _ASK.fullmatch(text):
        about = next((found[name] for name in "abcde" if found[name]), "")
        return MemoryRequest("ask", "" if about.casefold() in _NOTHING_SPECIAL else about, or_model=bool(found["or_model"] or found["or_model_too"]))
    if found := re.fullmatch(r"(?:(?:make|take) a )?note to (?:self|myself)[:,]?(?: that)? (.+)|keep in mind that (.+)", text, re.I):
        return MemoryRequest("save", found[1] or found[2])
    if found := re.fullmatch(
        r"(?:(?:make|take|save|add) a note|note)(?: that says| that| saying) (?!(?:down|for later)$)(?P<a>.+)"
        r"|(?:make|take) a note to (?!(?:my|the|our|a|his|her|self|myself)\b)(?P<to>.+)", text, re.I,
    ):
        if _ELSEWHERE.search(text):
            return None
        return MemoryRequest("save", found["a"] or f"Remember to {found['to']}")
    if found := re.fullmatch(r"(?:don't|do not|dont|never) forget(?: (?P<that>that|this)\b)?(?: (?P<rest>.+))?", text, re.I):
        if found["rest"] and _ON_YOUTUBE.search(found["rest"]):
            return None
        if found["rest"] and not found["that"]:
            return MemoryRequest("save", f"Remember {found['rest']}")
        return _remember(found["rest"], said_that=(found["that"] or "").casefold(), asked=False)
    if found := re.fullmatch(r"remember(?:[:,]? (?P<that>that|this)\b(?P<colon>[:,])?)?[:,]?(?: (?P<rest>.+))?", text, re.I):
        said_that = "that" if found["colon"] else (found["that"] or "").casefold()
        return _remember(found["rest"], said_that=said_that, asked=bool(opening["asked"]))
    if found := re.fullmatch(r"(?:delete|remove|erase) (?:the|my|that) (?:note|memory) (?:that|about|saying) (.+)", text, re.I):
        return MemoryRequest("forget", found[1])
    if found := re.fullmatch(r"forget (.+)", text, re.I):
        return _forget(found[1])
    return None


def _remember(rest: str | None, *, said_that: str, asked: bool) -> MemoryRequest | None:
    if not rest:
        return MemoryRequest("unclear", _SAVE_HELP)
    owners_words = re.match(r"(?:i|i'm|i've|my|we|our)\b", rest, re.I)
    if said_that:
        if re.match(r"(?:time|(?:and|then|just))\b", rest, re.I):  # "remember that and open Chrome"
            return None
        thing = _POINTS_AT_SOMETHING.match(rest)
        if thing and (re.match(r"(?:is|was)\b", rest, re.I) or not _STATEMENT.search(rest)):
            return MemoryRequest("unclear", _SAVE_HELP)
        if said_that == "this" and not owners_words and not _STATEMENT.search(rest):  # "remember this page"
            return MemoryRequest("unclear", _SAVE_HELP)
        return MemoryRequest("save", rest)
    if _ON_YOUTUBE.search(rest) and not owners_words:  # Alexa leaves out "play" in "play Remember the Time on YouTube"
        return None
    if _QUESTION_WORDS.match(rest):  # "remember when we ..." is not something to save
        return MemoryRequest("ask", rest) if asked else None
    if re.match(r"to\b", rest, re.I):
        return MemoryRequest("save", f"Remember {rest}")
    if asked and _JUST_A_THING.fullmatch(rest) and not _STATEMENT.search(rest):  # "can you remember my birthday?"
        return MemoryRequest("ask", rest)
    return MemoryRequest("save", rest)


def _forget(rest: str) -> MemoryRequest | None:
    if re.fullmatch(r"(?:(?:about )?(?:it|that|this)(?: all| never mind)?|me|(?:the |that )?(?:whole|last|other) (?:thing|one|note))", rest, re.I):
        return MemoryRequest("unclear", _FORGET_HELP)
    if re.match(r"(?:about )?(?:it\b|(?:that|this)[,;.])", rest, re.I) or _ON_YOUTUBE.search(rest):  # "forget it, just open Chrome"
        return None
    if (what := re.match(r"(?:about )?(?:that|this|what i said) ", rest, re.I)) and _NEXT_REQUEST.match(rest[what.end():]):
        return None
    if _FORGET_ALL_WORDS.match(rest):
        return MemoryRequest("unclear", _FORGET_ALL)
    if found := re.fullmatch(r"(?:how to|how you|the steps (?:for|to)) (.+)", rest, re.I):
        return MemoryRequest("forget_steps", found[1])
    rest = re.sub(r"^(?:that|about|the note (?:that|about)|what i (?:said|told you) about) ", "", rest, flags=re.I)
    return MemoryRequest("forget", rest)


_DIGITS = "zero one two three four five six seven eight nine".split()
_TEENS = "ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()
_TENS = "twenty thirty forty fifty sixty seventy eighty ninety".split()
_NUMBER_WORDS = {word: n for n, word in enumerate(_DIGITS + _TEENS)} | {word: n * 10 for n, word in enumerate(_TENS, 2)} | {"oh": 0}
_NUMBER = re.compile(rf"\b(?:({'|'.join(_TENS)})[ -]({'|'.join(_DIGITS[1:])})|({'|'.join(_NUMBER_WORDS)}))\b", re.I)
_KNOWN_TOKENS = re.compile(
    r"\b(?:sk|pk|rk)[-_][A-Za-z0-9_-]{12,}|\bgh[pousr]_[A-Za-z0-9]{16,}|\bAKIA[A-Z0-9]{12,}|\bxox[a-z]-\S{8,}"
    r"|\beyJ[\w-]{8,}\.[\w-]+|-----BEGIN ",
)
_PHRASE = re.compile(r"\b(?:recovery|seed) phrase\b.*?(?: is|:|=) *\S", re.I)
_CODE = re.compile(
    r"\b(?:pins?|pincode|cvv|cvc|otp|security code|(?:login|log in|verification|one time|access) code|api key|secret key|access key|token)\b(?P<rest>.*)",
    re.I,
)
_CODE_VALUE = re.compile(r"^(?: number| code)?(?: is| are|:) \d|\d(?:[ -]?\d){2}|(?=\S*\d)(?=\S*[A-Za-z])\S{8,}")
_PASSWORD = re.compile(r"\b(?:pass ?(?:word|code|phrase)s?|pwd|passwd)\b", re.I)
# The only things that may follow "password". Everything else could be one.
_MAY_FOLLOW = re.compile(
    r"(?: (?:(?:for|of)(?: (?:the|my|our|his|her|their|a))?|to (?:the|my|our|his|her|their)) [\w']+)?"
    r"(?:"
    r"(?:'s| is| are)(?: (?:still|now|also))?(?: (?:written|stored|saved|kept|taped|stuck))?(?: down)?"  # where it is
    r" (?:on|in|under|behind|inside|with|at|near)(?: [\w']+){1,5}"
    r"|(?:'s| is| was| has| needs| must| should| will)?(?: (?:not|be|been|to be))?"  # what state it is in
    r" (?:expire[sd]?|wrong|weak|out of date|the same|changing|changed|reset|due|protected)"
    r"(?: (?:on|in|by|next|every|soon|tomorrow|today)(?: [\w']+){0,3})?"
    r"|(?: (?:on|by|before|after|every|next|this|tomorrow|today)(?: [\w']+){0,3})?"  # "change my password on Friday"
    r")", re.I,
)
_BEFORE_IT = re.compile(r"\S (?:is|was|as) (?:(?:my|the|our|his|her|their|a)\b)?(?: ?[\w']+){0,2} ?$", re.I)  # "monkey is my wifi password"


def looks_secret(text: str) -> bool:
    """A password, PIN, token or card number, as far as can be told. Errs
    towards refusing when a password or PIN is named."""
    if _KNOWN_TOKENS.search(text) or _PHRASE.search(text):
        return True
    digits = _with_digits(text)
    if any(_is_card(re.sub(r"\D", "", run)) for run in re.findall(r"\d(?:[ -]?\d){12,18}", digits)):
        return True
    if _may_give_password(text):
        return True
    if (found := _CODE.search(digits)) and _CODE_VALUE.search(found["rest"]):
        return True
    # A long run of mixed letters and digits is a key, unless it is part of a link or path.
    return any(
        re.fullmatch(r"[\w+=-]{20,}", word) and re.search(r"\d", word) and re.search(r"[a-z]", word) and re.search(r"[A-Z]", word)
        for word in text.split()
    )


def _may_give_password(text: str) -> bool:
    """True if a password is named, unless the text clearly says only where it
    is, what state it is in, or nothing about it at all."""
    text = re.sub(r"\bpass ?word managers?\b", "manager", " ".join(text.replace(",", " ").split()), flags=re.I).rstrip(" .!?")
    for found in _PASSWORD.finditer(text):
        after = text[found.end():]
        if not _MAY_FOLLOW.fullmatch(after) or _BEFORE_IT.search(text[: found.start()]):
            return True
        value = re.sub(r"^.*?(?:'s| is| are| was)\b", "", after, count=1, flags=re.I)
        if re.search(r"\b(?:is|it's|its|was)\b|\b(?=\w*\d)(?=\w*[a-z])\w{5,}", value, re.I):  # "on the fridge and it is hunter2"
            return True
    return False


def _with_digits(text: str) -> str:
    def digits(found: re.Match) -> str:
        tens, ones, single = found.groups()
        number = _NUMBER_WORDS[(tens or single).casefold()] + (_NUMBER_WORDS[ones.casefold()] if ones else 0)
        return str(number)

    text = _NUMBER.sub(digits, text)
    return re.sub(r"\b(double|triple) (\d)\b", lambda found: found[2] * (2 if found[1].casefold() == "double" else 3), text, flags=re.I)


def _is_card(number: str) -> bool:
    if not 13 <= len(number) <= 19:
        return False
    doubled = [int(digit) for digit in reversed(number)]
    total = sum(digit if index % 2 == 0 else sum(divmod(digit * 2, 10)) for index, digit in enumerate(doubled))
    return total % 10 == 0
