"""Raw HMC resource identities shared by validators and consumers."""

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
