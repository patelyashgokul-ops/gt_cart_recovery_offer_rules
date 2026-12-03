"""Defense in depth; reverse proxies must also suppress credential URLs."""
import logging
import re


class RecoveryURLFilter(logging.Filter):
    _url = re.compile(r'(/shop/cart/recovery/)[A-Za-z0-9_-]{43}(?=[/?\s\"\']|$)')
    _cart_token = re.compile(r'([?&]access_token=)[^&\s\"\']+')

    def filter(self, record):
        message = record.getMessage()
        if '/shop/cart/recovery/' in message:
            record.msg = self._cart_token.sub(r'\1[REDACTED]', self._url.sub(r'\1[REDACTED]', message))
            record.args = ()
        return True


for name in ('werkzeug', 'odoo.http', 'odoo.http.server'):
    logger = logging.getLogger(name)
    if not any(isinstance(item, RecoveryURLFilter) for item in logger.filters):
        logger.addFilter(RecoveryURLFilter())
