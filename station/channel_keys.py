"""MeshCore channel key selection; never log or return secret material."""
import hashlib


def select_channel_key(name: str, radio_payload: dict):
    """Keep existing keys or derive a public hashtag channel key.

    Never silently rekey existing channels or generate an unexportable private key.
    Returns (16-byte key, non-secret mode label).
    """
    data = radio_payload if isinstance(radio_payload, dict) else {}
    existing_name = str(data.get('channel_name') or data.get('name') or '').strip()
    raw = data.get('channel_secret', data.get('secret'))
    if isinstance(raw, str):
        try:
            raw = bytes.fromhex(raw)
        except ValueError:
            raw = None
    if isinstance(raw, bytearray):
        raw = bytes(raw)
    if isinstance(raw, bytes) and len(raw) == 16 and raw != bytes(16):
        return raw, 'preserved'
    if existing_name:
        raise ValueError('Existing channel key unavailable. Provide its shared key to avoid replacing it.')
    if name.startswith('#'):
        return hashlib.sha256(name.encode('utf-8')).digest()[:16], 'hashtag_derived'
    raise ValueError('New private channels require an explicit shared key; use #name for a key-free public hashtag channel')


# Official MeshCore companion protocol, default Public key.
# https://github.com/meshcore-dev/MeshCore/blob/main/docs/companion_protocol.md
PUBLIC_KEY = bytes.fromhex('8b3387e9c5cdea6ac9e5edbaa115cd72')


def explicit_channel_key(mode: str, name: str, supplied: bytes | None = None):
    """Explicit selection, independent of the old slot key."""
    if not name or len(name.encode('utf-8')) > 31 or '\x00' in name:
        raise ValueError('Channel name must be 1–31 UTF-8 bytes, without NUL')
    if mode == 'public':
        if name != 'Public' or supplied is not None:
            raise ValueError('Default Public requires name Public and no manual key')
        return PUBLIC_KEY, 'public'
    if mode == 'hashtag':
        if not name.startswith('#') or len(name) < 2 or supplied is not None:
            raise ValueError('Hashtag mode requires #name and no manual key')
        return hashlib.sha256(name.encode('utf-8')).digest()[:16], 'hashtag'
    if mode == 'private':
        if name.startswith('#') or name == 'Public':
            raise ValueError('Private mode requires a name other than Public or #name')
        if not isinstance(supplied, bytes) or len(supplied) != 16 or supplied == bytes(16):
            raise ValueError('Private mode requires a nonzero 16-byte shared key')
        if supplied == PUBLIC_KEY:
            raise ValueError('The default Public key is not private')
        return supplied, 'custom'
    raise ValueError('Unknown explicit channel mode')


def channel_key_kind(name: str, payload: dict) -> str:
    """Return only non-secret classification from actual radio readback."""
    if not name:
        return 'empty'
    raw = payload.get('channel_secret', payload.get('secret'))
    if isinstance(raw, str):
        try:
            raw = bytes.fromhex(raw)
        except ValueError:
            return 'unknown'
    if isinstance(raw, bytearray):
        raw = bytes(raw)
    if not isinstance(raw, bytes) or len(raw) != 16 or raw == bytes(16):
        return 'unknown'
    if raw == PUBLIC_KEY:
        return 'public' if name == 'Public' else 'public_key_other_name'
    if name.startswith('#') and raw == hashlib.sha256(name.encode('utf-8')).digest()[:16]:
        return 'hashtag'
    return 'custom'
