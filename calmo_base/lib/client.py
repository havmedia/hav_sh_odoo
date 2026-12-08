import logging

import requests
from urllib3.exceptions import NewConnectionError

_logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = (10, 60)  # seconds: connect, read
MAX_PAGES = 1000


class CalmoApiError(Exception):
    """A request the platform refused or that could not be completed.

    ``unknown_outcome`` tells that the platform may have carried the request
    out although no usable answer arrived (lost answer, server error).
    """

    def __init__(self, message, status=None, errors=None, unknown_outcome=False):
        super().__init__(message)
        self.message = message
        self.status = status
        self.errors = errors or {}
        self.unknown_outcome = unknown_outcome

    @property
    def not_found(self):
        return self.status == 404

    def __str__(self):
        lines = [self.message]
        for messages in self.errors.values():
            for message in messages if isinstance(messages, list) else [messages]:
                if str(message) not in self.message:
                    lines.append(str(message))
        return '\n'.join(lines)


def _untranslated(source, *args):
    return source % args if args else source


def _not_sent(error):
    """Tell whether a transport error happened before the request left
    this machine: no connection (refused, unknown host, timeout), no TLS
    session or no proxy."""
    if isinstance(error, (requests.exceptions.ConnectTimeout, requests.exceptions.SSLError,
                          requests.exceptions.ProxyError)):
        return True
    reason = getattr(error.args[0], 'reason', None) if error.args else None
    return isinstance(error, requests.exceptions.ConnectionError) and isinstance(reason, NewConnectionError)


def _unknown_outcome(status):
    # 503 means the request was not carried out: maintenance mode, or the
    # platform refusing before it acts (rate limits)
    return status >= 500 and status != 503


def _send(translate, method, url, path, timeout, verify, **kwargs):
    """Send one request and return the response.

    :raise CalmoApiError: on any transport error and on a redirect
    """
    try:
        # Redirects are not followed: a redirected POST would be replayed as
        # a GET and its answer mistaken for the result of the POST.
        response = requests.request(
            method, url, timeout=timeout, verify=verify, allow_redirects=False, **kwargs,
        )
    except requests.exceptions.RequestException as error:
        if _not_sent(error):
            _logger.warning("Calmo API %s %s: no connection (%s)", method, path, type(error).__name__)
            raise CalmoApiError(translate("The platform could not be reached.")) from error
        _logger.warning("Calmo API %s %s: no answer (%s)", method, path, type(error).__name__)
        raise CalmoApiError(translate("The platform did not answer."), unknown_outcome=True) from error

    _logger.debug("Calmo API %s %s: %s", method, path, response.status_code)
    if 300 <= response.status_code < 400:
        raise CalmoApiError(
            translate("The API URL redirects to another address. Enter the final address as API URL."),
            status=response.status_code,
        )
    return response


class CalmoClient:
    """Minimal client of the calmo.cloud REST API.

    The client's own messages are translated in the language of ``env``,
    the Odoo environment it works for, when one is given.
    """

    def __init__(self, base_url, token, timeout=DEFAULT_TIMEOUT, verify=True, env=None, renew_token=None):
        self.base_url = base_url.rstrip('/')
        self.token = token
        self.timeout = timeout
        self.verify = verify
        self._ = env._ if env is not None else _untranslated
        # Called with an access token the platform refused; returns the token
        # to send the request again with. Called once more with
        # ``final=True`` when that one is refused too, and then raises.
        self.renew_token = renew_token

    def _request(self, method, path, params=None, json=None):
        """Send one request and return the decoded JSON body.

        :raise CalmoApiError: on any transport error and any answer that is
            not a JSON success
        """
        url = f"{self.base_url}/api/{path.lstrip('/')}"
        headers = {
            'Authorization': f'Bearer {self.token}',
            'Accept': 'application/json',
        }
        response = _send(self._, method, url, path, self.timeout, self.verify,
                         params=params, json=json, headers=headers)
        try:
            body = response.json() if response.content else {}
        except ValueError:
            body = None
        if response.status_code >= 400:
            body = body if isinstance(body, dict) else {}
            errors = body.get('errors')
            raise CalmoApiError(
                body.get('message') or self._("The platform answered with an error (HTTP %s).", response.status_code),
                status=response.status_code,
                errors=errors if isinstance(errors, dict) else None,
                unknown_outcome=_unknown_outcome(response.status_code),
            )
        if not isinstance(body, dict):
            raise CalmoApiError(
                self._("The platform sent an answer that could not be read."),
                status=response.status_code, unknown_outcome=True,
            )
        return body

    def _call(self, method, path, **kwargs):
        """Send one request; an access token the platform refuses (401) is
        renewed once through ``renew_token`` and the request sent again.
        A refused request was not carried out, so sending it again is safe."""
        try:
            return self._request(method, path, **kwargs)
        except CalmoApiError as error:
            if error.status != 401 or self.renew_token is None:
                raise
        self.token = self.renew_token(self.token)
        try:
            return self._request(method, path, **kwargs)
        except CalmoApiError as error:
            if error.status == 401:
                # refused although it was just issued: the access was revoked
                self.renew_token(self.token, final=True)
            raise

    def get(self, path, params=None):
        return self._call('GET', path, params=params)

    def post(self, path, json=None):
        return self._call('POST', path, json=json)

    def patch(self, path, json=None):
        return self._call('PATCH', path, json=json)

    def delete(self, path):
        return self._call('DELETE', path)

    def paginate(self, path, params=None):
        """Yield every item of a paginated resource collection."""
        for items in self.pages(path, params):
            yield from items

    def pages(self, path, params=None):
        """Yield the items of a paginated resource collection, one list per
        page, so that a caller can stop reading early."""
        params = dict(params or {})
        for page in range(1, MAX_PAGES + 1):
            body = self.get(path, params={**params, 'page': page})
            items = body.get('data') or []
            if items:
                yield items
            meta = body.get('meta') or {}
            if meta.get('last_page') is not None:
                has_next = (meta.get('current_page') or page) < meta['last_page']
            else:
                has_next = bool((body.get('links') or {}).get('next'))
            if not items or not has_next:
                return
        raise CalmoApiError(self._("The platform returned more pages than expected for %s.", path))


DEVICE_GRANT = 'urn:ietf:params:oauth:grant-type:device_code'
# the token endpoint is called while a row lock is held: keep it short
OAUTH_TIMEOUT = (10, 30)


class CalmoOAuthError(CalmoApiError):
    """An error answer of the platform's OAuth endpoints. ``error`` is the
    OAuth error code (RFC 6749 section 5.2, RFC 8628 section 3.5), e.g.
    ``invalid_grant`` or ``authorization_pending``, if the answer had one."""

    def __init__(self, message, error=None, **kwargs):
        super().__init__(message, **kwargs)
        self.error = error


class CalmoOAuthClient:
    """Client of the OAuth endpoints of calmo.cloud (Laravel Passport).

    They sit at the root of the platform's address, not under ``/api``:
    ``/oauth/register`` registers a public client for the device
    authorization grant, ``/oauth/device/code`` starts a sign-in and
    ``/oauth/token`` issues and renews the tokens.
    """

    def __init__(self, base_url, timeout=OAUTH_TIMEOUT, verify=True, env=None):
        self.base_url = base_url.rstrip('/')
        self.timeout = timeout
        self.verify = verify
        self._ = env._ if env is not None else _untranslated

    def _request(self, method, path, data=None, json=None):
        """Send one request and return the decoded JSON body.

        :raise CalmoOAuthError: on an error answer, with its OAuth code
        :raise CalmoApiError: on any transport error and an unreadable answer
        """
        response = _send(self._, method, f"{self.base_url}/{path}", path, self.timeout, self.verify,
                         data=data, json=json, headers={'Accept': 'application/json'})
        try:
            body = response.json() if response.content else {}
        except ValueError:
            body = None
        if response.status_code >= 400:
            body = body if isinstance(body, dict) else {}
            error = body.get('error')
            raise CalmoOAuthError(
                body.get('error_description') or body.get('message')
                or self._("The platform answered with an error (HTTP %s).", response.status_code),
                error=error if isinstance(error, str) else None,
                status=response.status_code,
                unknown_outcome=_unknown_outcome(response.status_code),
            )
        if not isinstance(body, dict):
            raise CalmoApiError(
                self._("The platform sent an answer that could not be read."),
                status=response.status_code, unknown_outcome=True,
            )
        return body

    def register(self, client_name):
        """Register a public client for the device flow and return its id."""
        body = self._request('POST', 'oauth/register', json={
            'client_name': client_name,
            'grant_types': [DEVICE_GRANT, 'refresh_token'],
        })
        if not body.get('client_id'):
            raise CalmoApiError(self._("The platform sent an answer that could not be read."), unknown_outcome=True)
        return str(body['client_id'])

    def device_code(self, client_id, scopes):
        """Start a sign-in: the answer holds ``device_code``, ``user_code``,
        ``verification_uri``, ``verification_uri_complete``, ``expires_in``
        and ``interval``."""
        return self._request('POST', 'oauth/device/code', data={
            'client_id': client_id,
            'scope': ' '.join(scopes),
        })

    def poll(self, client_id, device_code):
        """Ask once for the tokens of an approved sign-in."""
        return self._request('POST', 'oauth/token', data={
            'grant_type': DEVICE_GRANT,
            'client_id': client_id,
            'device_code': device_code,
        })

    def refresh(self, client_id, refresh_token):
        """Renew the tokens. The platform revokes the refresh token sent and
        the access token issued with it as soon as it answers."""
        return self._request('POST', 'oauth/token', data={
            'grant_type': 'refresh_token',
            'client_id': client_id,
            'refresh_token': refresh_token,
        })
