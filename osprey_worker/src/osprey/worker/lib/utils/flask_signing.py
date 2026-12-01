import base64
import hashlib
from typing import Dict, Union
from urllib.parse import urlparse

from Crypto.Hash import SHA256
from Crypto.PublicKey import ECC
from Crypto.Signature import DSS


def _dss_sig_scheme(key: ECC.EccKey) -> DSS.DssSigScheme:
    return DSS.new(key=key, mode='fips-186-3', encoding='der')


class Signer:
    def __init__(self, key_secret: str, key_id_header: str, signature_header: str):
        self._key_id_header = key_id_header
        self._signature_header = signature_header
        key = ECC.import_key(key_secret)
        self._key_id = _get_key_id(key)
        self._dss_sig_scheme = _dss_sig_scheme(key)

    def sign(self, message: bytes) -> Dict[str, Union[str, bytes]]:
        signature = base64.b64encode(self._dss_sig_scheme.sign(SHA256.new(data=message)))
        return {self._key_id_header: self._key_id, self._signature_header: signature}

    def sign_url(self, url: str, normalize: bool = True) -> Dict[str, Union[str, bytes]]:
        """
        `normalize` will normalize the URL to the path + querystring form (scheme, host, and port omitted).
        """
        if normalize:
            parsed = urlparse(url)
            normalized_url = f'{parsed.path}?{parsed.query}'
            return self.sign(normalized_url.encode())

        return self.sign(url.encode())


def get_public_key_id(public_key: str) -> str:
    key = ECC.import_key(public_key)
    return _get_key_id(key)


def _get_key_id(key: ECC.EccKey) -> str:
    der_key = key.public_key().export_key(format='DER')
    # Returns a different type depending on the format, stubs aren't smart enough to know these are bytes
    der_key_bytes = der_key
    digest = hashlib.sha256(der_key_bytes).digest()
    return base64.b64encode(digest).strip(b'\n=').decode()
