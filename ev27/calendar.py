"""Client for the calendar API; see BOT_INTEGRATION.md."""
from datetime import datetime, timezone
import json
from uuid import UUID
from urllib.parse import quote, urlparse
import aiohttp


class CalendarError(Exception):
    """Safe transport/protocol error, without response bodies or credentials."""
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status

    @property
    def blocked(self):
        return self.status in {400, 403, 409}


def instant(value):
    dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if dt.tzinfo is None:
        raise ValueError('Timezone required')
    return dt.astimezone(timezone.utc)


def event_identifier(value):
    """Preserve API UUIDs; also accept numeric node IDs for compatible servers."""
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError('Event ID must be a UUID or positive numeric node ID')
    value = str(value)
    if value.isascii() and value.isdigit() and len(value) <= 100 and int(value) > 0:
        return value
    try:
        if str(UUID(value)) == value.lower():
            return value
    except ValueError:
        pass
    raise ValueError('Event ID must be a UUID or positive numeric node ID')


def validate_event(value, district):
    if not isinstance(value, dict):
        raise ValueError('Event must be an object')
    value = dict(value)
    value['id'] = event_identifier(value.get('id'))
    for key in ('id', 'title', 'start', 'location', 'url', 'district', 'status'):
        if not isinstance(value.get(key), str) or not value[key].strip():
            raise ValueError(f'Missing event field: {key}')
    if len(value['id']) > 100 or len(value['title']) > 256 or len(value['location']) > 1000:
        raise ValueError('Event field exceeds length limit')
    if value['district'] != district:
        raise ValueError('Calendar returned event outside configured scope')
    if value['status'] not in {'scheduled', 'cancelled'}:
        raise ValueError('Unknown event status')
    if type(value.get('public')) is not bool or type(value.get('registration_open')) is not bool:
        raise ValueError('Audience and registration flags are required')
    if urlparse(value['url']).scheme != 'https' or not urlparse(value['url']).netloc:
        raise ValueError('Calendar event URL must use HTTPS')
    instant(value['start'])
    if value.get('registration_closes') is not None:
        if not isinstance(value['registration_closes'], str):
            raise ValueError('Registration deadline must be a timestamp or null')
        instant(value['registration_closes'])
    return dict(value)


def can_register(event, now=None):
    now = now or datetime.now(timezone.utc)
    return (event['public'] and event['status'] == 'scheduled'
            and event['registration_open'] and instant(event['start']) > now
            and (not event.get('registration_closes') or instant(event['registration_closes']) > now))


class Calendar:
    def __init__(self, session, url, key, district):
        self.session, self.url = session, url.rstrip('/')
        self.headers = {'api-key': key}
        self.district = district

    async def request(self, method, path, **kwargs):
        authenticated = path.startswith('/candidates/operations/')
        try:
            async with self.session.request(method, self.url + path,
                                            headers=self.headers if authenticated else {}, allow_redirects=False,
                                            timeout=aiohttp.ClientTimeout(total=15), **kwargs) as response:
                if response.status not in {200, 202}:
                    raise CalendarError(f'Calendar returned HTTP {response.status}', response.status)
                data = await response.json()
                if not isinstance(data, dict):
                    raise CalendarError('Calendar returned an invalid response')
                expected_status = 202 if authenticated and data.get('state') == 'pending' else 200
                if response.status != expected_status:
                    raise CalendarError('Calendar status does not match response state')
                return data
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            raise CalendarError('Calendar request failed; result may be uncertain') from exc

    async def events(self):
        result = await self.request('GET', '/events', params={'district': self.district})
        try:
            items = result['events']
            if not isinstance(items, list):
                raise ValueError('Expected events array')
            events = [validate_event(item, self.district) for item in items]
            if len({item['id'] for item in events}) != len(events):
                raise ValueError('Duplicate event IDs')
            return events
        except (ValueError, KeyError, TypeError) as exc:
            raise CalendarError('Calendar returned an invalid event snapshot') from exc

    async def current_event(self, event_id):
        try:
            event_id = event_identifier(event_id)
        except ValueError as error:
            raise CalendarError('Event ID must be a UUID or numeric node ID', 400) from error
        result = await self.request('GET', '/events/' + quote(event_id, safe=''),
                                    params={'district': self.district})
        try:
            event = validate_event(result['event'], self.district)
            if event['id'] != event_id:
                raise ValueError('Event ID mismatch')
            return event
        except (ValueError, KeyError, TypeError) as exc:
            raise CalendarError('Calendar returned invalid event details') from exc

    def payload(self, event_id, identity, desired):
        return dict(event_id=event_id, candidate_id=identity, registered=bool(desired),
                    district=self.district)

    def check_operation(self, op):
        if not op.get('payload') or op.get('api_base') != self.url:
            raise CalendarError('Operation belongs to a legacy or different calendar; operator action required', 409)
        try:
            payload = json.loads(op['payload'])
        except (ValueError, TypeError) as error:
            raise CalendarError('Invalid stored operation payload', 409) from error
        if (not isinstance(payload, dict) or type(payload.get('registered')) is not bool
                or payload != self.payload(op['event_id'], op['calendar_id'], op['desired'])):
            raise CalendarError('Operation payload or calendar scope has changed', 409)
        return payload

    async def submit(self, op):
        payload = self.check_operation(op)
        return await self.request('PUT', '/candidates/operations/' + quote(op['id'], safe=''), json=payload)

    async def operation(self, op):
        self.check_operation(op)
        return await self.request('GET', '/candidates/operations/' + quote(op['id'], safe=''))

    @staticmethod
    def result(op, result):
        # An unknown key has no stored payload yet; never treat this as success.
        if result.get('id') == op['id'] and result.get('state') == 'not_found':
            return 'not_found'
        # Bind confirmation to the exact request, including the desired state.
        if (result.get('id') != op['id'] or result.get('event_id') != op['event_id']
                or result.get('candidate_id') != op['calendar_id']
                or type(result.get('registered')) is not bool
                or result['registered'] != bool(op['desired'])
                or result.get('state') not in {'pending', 'confirmed', 'failed', 'not_found'}):
            raise CalendarError('Calendar operation response does not match request')
        if result['state'] == 'failed' and not isinstance(result.get('error'), str):
            raise CalendarError('Missing business error code')
        return result['state']
