"""Change the letter case of UUIDs between fake HMC replies."""

import re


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
