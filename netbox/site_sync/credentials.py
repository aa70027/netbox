import hmac
from base64 import urlsafe_b64encode

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from django.conf import settings

from .models import Peer, SlaveSettings


def cipher():
    secrets = (settings.SECRET_KEY, *getattr(settings, 'SECRET_KEY_FALLBACKS', ()))
    return MultiFernet([
        Fernet(urlsafe_b64encode(hmac.digest(secret.encode(), b'sima-negar-site-sync/credential/v1', 'sha256')))
        for secret in secrets
    ])


def encrypt(token):
    return cipher().encrypt(token.encode()).decode('ascii')


def decrypt(value):
    try:
        return cipher().decrypt(value.encode('ascii')).decode()
    except (InvalidToken, ValueError):
        return ''


def master_key():
    value = SlaveSettings.objects.filter(pk=1).values_list('encrypted_key', flat=True).first()
    return decrypt(value) if value else getattr(settings, 'SITE_SYNC_MASTER_KEY', '')


def peer_key(identity):
    value = Peer.objects.filter(identity=identity).values_list('encrypted_key', flat=True).first()
    return decrypt(value) if value else getattr(settings, 'SITE_SYNC_PEER_KEYS', {}).get(str(identity), '')
