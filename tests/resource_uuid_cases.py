"""Raw HMC resource identities shared by validators and consumers."""

import re

MIXED = "aBCd0123-45ef-FedC-0Ba9-876543210ABC"
NIL = "00000000-0000-0000-0000-000000000000"
VALID_UUIDS = (
    MIXED,
    MIXED.lower(),
    MIXED.upper(),
    NIL,
    "ffffffff-ffff-ffff-ffff-ffffffffffff",
)
INVALID_UUIDS = (
    "",
    MIXED.replace("-", ""),
    f"{{{MIXED}}}",
    f"urn:uuid:{MIXED}",
    MIXED[:-1],
    MIXED + "0",
    "1234567-89012-3456-7890-123456789012",
    MIXED.replace("-", "_", 1),
    "g" + MIXED[1:],
    "０" + MIXED[1:],  # Fullwidth digit
    "١" + MIXED[1:],  # Arabic-Indic digit
    "Ａ" + MIXED[1:],  # Fullwidth letter
    " " + MIXED,
    MIXED + " ",
    MIXED + "\n",
    MIXED + "\r\n",
    "\t" + MIXED,
    MIXED + "\u00a0",
)
NON_STRING_UUIDS = (None, 0, True, MIXED.encode(), [], {})


class Respelled:
    """Give digit-only fixture UUIDs letters whose case differs by turn and resource."""

    digits = re.compile(r"\b(\d{6})(\d\d(?:-\d{4}){3}-\d{12})\b")
    letters = re.compile(r"\babcdef(\d\d(?:-\d{4}){3}-\d{12})\b", re.IGNORECASE)

    def __init__(self, cases=("abcdef", "ABCDEF", "aBcDeF")):
        self.cases, self.turn = cases, 0

    def reply(self, value):
        """Spell the UUIDs in one HMC reply for the current turn."""

        def spell(match):
            case = self.cases[(self.turn + int(match[2][-1])) % len(self.cases)]
            return case + match[2]

        return self._map(value, lambda text: self.digits.sub(spell, text))

    def request(self, value):
        """The fixture's own digits for a request in any letter case."""
        return self._map(
            value, lambda text: self.letters.sub(lambda m: m[1][0] * 6 + m[1], text)
        )

    def _map(self, value, change):
        if isinstance(value, str):
            return change(value)
        if isinstance(value, dict):
            return {k: self._map(v, change) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return type(value)(self._map(v, change) for v in value)
        return value
