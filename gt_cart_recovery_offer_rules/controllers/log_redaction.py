"""Defense in depth; reverse proxies must also suppress credential URLs."""
import logging
import re


class RecoveryURLFilter(logging.Filter):
    _url = re.compile(r'(/shop/cart/recovery/(?:stop/)?)[A-Za-z0-9_-]{43}(?=[/?\s\"\']|$)')
    _cart_token = re.compile(r'([?&]access_token=)[^&\s\"\']+')

    def filter(self, record):
        def redact(message):
            return self._cart_token.sub(r'\1[REDACTED]', self._url.sub(r'\1[REDACTED]', message))

        message = record.getMessage()
        if '/shop/cart/recovery/' in message:
            record.msg = redact(message)
            record.args = ()
        # Odoo 20 formatters prefer this preformatted extra over record.msg.
        for name in ('colored_message', 'http_request_line'):
            value = getattr(record, name, None)
            if isinstance(value, str) and '/shop/cart/recovery/' in value:
                setattr(record, name, redact(value))
        return True


for name in ('werkzeug', 'odoo.http', 'odoo.http.server'):
    logger = logging.getLogger(name)
    if not any(isinstance(item, RecoveryURLFilter) for item in logger.filters):
        logger.addFilter(RecoveryURLFilter())
