"""Six-character official binding code: two routing-tag characters and four random characters.

Crockford Base32 alphabet (no I, L, O or U). The routing tag is derived from
the serverId exactly like the mod-side OfficialBindingCode so automatic server
selection only validates servers whose tag matches the submitted code.
"""
import hashlib

ALPHABET = "".join(chr(c) for c in range(48, 58)) + "".join(chr(c) for c in range(65, 91) if chr(c) not in ("I", "L", "O", "U"))
LENGTH = 6
TAG_LENGTH = 2
TAG_SPACE = 32 * 32
_ALIASES = {"O": "0", "I": "1", "L": "1"}


def normalize(value):
    """Return the canonical uppercase code, or None when the input is invalid."""
    if not isinstance(value, str) or len(value) != LENGTH:
        return None
    result = []
    for char in value:
        if "a" <= char <= "z":
            char = chr(ord(char) - 32)
        char = _ALIASES.get(char, char)
        if char not in ALPHABET:
            return None
        result.append(char)
    return "".join(result)


def tag_for_server(server_id):
    """Deterministic two-character routing tag for a serverId."""
    if not isinstance(server_id, str):
        raise ValueError("server_id must be a string")
    digest = hashlib.sha256(server_id.lower().encode("utf-8")).digest()
    value = ((digest[0] << 8) | digest[1]) % TAG_SPACE
    return ALPHABET[value >> 5] + ALPHABET[value & 31]
