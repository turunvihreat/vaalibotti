"""Candidate authority and registration, independent of Discord UI."""
import asyncio
import logging
import re
import time

from .calendar import Calendar, CalendarError, can_register


class UserError(Exception):
    pass


class Service:
    def __init__(self, store, calendar, candidate_check, member_check, registration_enabled=False, poll_seconds=60):
        self.store, self.calendar = store, calendar
        self.candidate_check, self.member_check = candidate_check, member_check
        self.registration_enabled = registration_enabled
        self.poll_seconds = poll_seconds
        # Serialises role changes, registration and periodic reconciliation.
        self.lock = asyncio.Lock()

    async def authorised(self, actor, candidate):
        if not await self.candidate_check(candidate) or not await self.member_check(actor):
            return False
        return actor == candidate or self.store.state(candidate, actor) == 'active'

    async def targets(self, actor):
        ids = set(self.store.targets(actor))
        ids.add(actor)
        return [candidate for candidate in sorted(ids) if await self.authorised(actor, candidate)]

    async def register(self, actor, candidate, event_id, desired):
        async with self.lock:
            if not self.registration_enabled or self.calendar is None:
                raise UserError('Kalenteri-ilmoittautuminen ei ole vielä käytössä.')
            if not await self.authorised(actor, candidate):
                raise UserError('Sinulla ei ole oikeutta toimia tämän ehdokkaan puolesta.')
            identity = self.store.identity(candidate)
            if not identity:
                raise UserError('Ehdokkaan kalenteritunniste puuttuu. Ota yhteyttä ylläpitoon.')
            # Never mix unresolved requests from another endpoint/scope with new writes.
            for outstanding in self.store.pending():
                self.calendar.check_operation(outstanding)
            op = self.store.pending(event_id, candidate)
            if op:
                state = await self.lookup(op)
                if state in {'confirmed', 'failed'}:
                    if state == 'confirmed' and bool(op['desired']) == desired:
                        return 'Ilmoittautuminen vahvistettu.' if desired else 'Ilmoittautuminen peruttu.'
                    op = None
                elif state == 'pending' or bool(op['desired']) != desired:
                    raise UserError('Aiemman pyynnön tulosta selvitetään. Yritä myöhemmin uudelleen.')
                # not_found + same desired: safely resend the same operation ID.
            if op is None:
                if desired:
                    event = await self.calendar.current_event(event_id)
                    if not can_register(event):
                        raise UserError('Tapahtuman ilmoittautuminen on suljettu.')
                if not identity.isascii() or not identity.isdigit():
                    raise UserError('Kalenteritunnisteen pitää olla numeerinen ehdokkaan solmutunniste.')
                op = self.store.begin(event_id, candidate, identity, actor, desired,
                                      self.calendar.payload(event_id, identity, desired), self.calendar.url)
                self.store.audit(actor, 'registration_requested', operation=op['id'], candidate=candidate, desired=desired)
            try:
                result = await self.calendar.submit(op)
                state = Calendar.result(op, result)
            except CalendarError as error:
                self.defer_error(op, error)
                raise
            self.record_result(op, result, state)
            if state in {'confirmed', 'failed'}:
                self.store.audit(actor, 'registration_' + state, operation=op['id'])
            if state == 'confirmed':
                return 'Ilmoittautuminen vahvistettu.' if desired else 'Ilmoittautuminen peruttu.'
            if state == 'failed':
                raise UserError('Kalenteri hylkäsi pyynnön. Ota yhteyttä järjestäjään.')
            raise UserError('Pyyntö odottaa kalenterin vahvistusta. Tarkista tilanne myöhemmin.')

    def defer_error(self, op, error):
        code = f'http_{error.status}' if error.status else 'transport_or_protocol'
        self.store.defer_operation(op, self.poll_seconds, code, error.blocked)

    def record_result(self, op, result, state):
        code = result.get('error')
        safe_code = code if isinstance(code, str) and re.fullmatch(r'[A-Za-z0-9_.-]{1,100}', code) else None
        self.store.defer_operation(op, self.poll_seconds, safe_code)
        if state in {'confirmed', 'failed'}:
            self.store.finish(op['id'], state)

    async def lookup(self, op):
        try:
            result = await self.calendar.operation(op)
            state = Calendar.result(op, result)
        except CalendarError as error:
            self.defer_error(op, error)
            raise
        self.record_result(op, result, state)
        return state

    async def reconcile_operations(self):
        for op in self.store.pending():
            # Legacy requests have no immutable payload/provenance and require operator recovery.
            if not op.get('payload') or (op.get('last_error') and op.get('next_poll') is None):
                continue
            if op.get('next_poll') is not None and op['next_poll'] > time.time():
                continue
            try:
                state = await self.lookup(op)
            except CalendarError:
                logging.getLogger('ev27').warning('Operation %s remains uncertain', op['id'])
                continue
            if state in {'confirmed', 'failed'}:
                self.store.audit(None, 'registration_reconciled', operation=op['id'], state=state)
