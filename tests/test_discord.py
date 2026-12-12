from datetime import datetime, timedelta, timezone
from dataclasses import replace
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from ev27.bot import EVENT_PRETEXT, CandidatePicker, EV27Bot, EventView, InvitationView
from ev27.config import Config
from ev27.service import UserError
from test_core import event


class Role:
    def __init__(self, role_id, rank=1, privileged=False):
        self.id, self.rank = role_id, rank
        self.managed = False
        self.permissions = discord.Permissions(administrator=privileged)

    def is_default(self):
        return False

    def __ge__(self, other):
        return self.rank >= other.rank


class Member:
    def __init__(self, member_id, roles=(), admin=False):
        self.id, self.roles = member_id, list(roles)
        self.display_name = f'Member {member_id}'
        self.bot = False
        self.send = AsyncMock(return_value=SimpleNamespace(id=12345))
        self.guild_permissions = discord.Permissions(manage_guild=admin)
        self.add_roles = AsyncMock(side_effect=lambda role, **kw: self.roles.append(role))
        self.remove_roles = AsyncMock(side_effect=lambda role, **kw: self.roles.remove(role))


class DiscordTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        cfg = Config('test-token', 10, 20, 30, 40, 'district', ':memory:', '', '', True, True)
        self.bot = EV27Bot(cfg)
        self.candidate_role, self.manager_role = Role(20), Role(30)
        self.members = {1: Member(1, [self.candidate_role]), 2: Member(2, [self.candidate_role]),
                        3: Member(3), 4: Member(4)}
        self.channel = MagicMock(spec=discord.TextChannel)
        self.channel.send = AsyncMock(side_effect=(SimpleNamespace(id=i) for i in range(999, 1100)))
        self.partial = SimpleNamespace(edit=AsyncMock(), delete=AsyncMock())
        self.channel.get_partial_message.return_value = self.partial
        self.guild = SimpleNamespace(id=10, name='District server', me=SimpleNamespace(top_role=Role(100, 10),
                                     guild_permissions=discord.Permissions(manage_roles=True)),
                                     get_role=lambda rid: {20: self.candidate_role, 30: self.manager_role}.get(rid),
                                     get_channel=lambda cid: self.channel if cid == 40 else None)
        async def fetch(member_id):
            return self.members.get(member_id)
        self.bot.member = fetch
        self.guild_patch = patch.object(EV27Bot, 'guild', property(lambda bot: self.guild))
        self.guild_patch.start()
        self.bot.service.calendar = SimpleNamespace(events=AsyncMock(return_value=[event()]))

    async def asyncTearDown(self):
        self.guild_patch.stop()
        await self.bot.close()

    def activate(self, candidate, manager):
        self.bot.store.appoint(candidate, manager)
        self.bot.store.accept(candidate, manager)

    def command(self, name):
        return self.bot.tree.get_command('ek27', guild=discord.Object(id=10)).get_command(name).callback

    def interaction(self, actor=1, guild_id=10):
        return SimpleNamespace(user=self.members[actor], guild_id=guild_id,
                               response=SimpleNamespace(defer=AsyncMock(), send_message=AsyncMock(),
                                                        is_done=lambda: True),
                               followup=SimpleNamespace(send=AsyncMock()))

    async def test_role_retained_for_other_candidate_and_removed_after_last_revocation(self):
        self.activate(1, 3)
        self.activate(2, 3)
        await self.bot.sync_manager(3)
        self.assertIn(self.manager_role, self.members[3].roles)
        self.bot.store.revoke(1, 3)
        await self.bot.sync_manager(3)
        self.assertIn(self.manager_role, self.members[3].roles)
        self.bot.store.revoke(2, 3)
        await self.bot.sync_manager(3)
        self.assertNotIn(self.manager_role, self.members[3].roles)

    async def test_privileged_role_configuration_rejected(self):
        self.manager_role.permissions.administrator = True
        self.activate(1, 3)
        with self.assertRaises(UserError):
            await self.bot.sync_manager(3)
        self.members[3].add_roles.assert_not_awaited()

    def dm_interaction(self, actor=3, message_id=12345):
        interaction = self.interaction(actor, guild_id=None)
        interaction.message = SimpleNamespace(id=message_id, edit=AsyncMock())
        return interaction

    async def nominate(self):
        await self.command('kampanjapäällikkö')(self.interaction(), self.members[3])
        return self.bot.store.invitations()[0]['token']

    async def test_nomination_and_acceptance_commands(self):
        await self.command('kampanjapäällikkö')(self.interaction(), self.members[3])
        self.assertEqual(self.bot.store.state(1, 3), 'pending')
        self.assertNotIn(self.manager_role, self.members[3].roles)
        self.members[3].send.assert_awaited_once()
        token = self.bot.store.invitations()[0]['token']
        dm = self.dm_interaction()
        await self.bot.respond_to_invitation(dm, token, True)
        dm.message.edit.assert_awaited_once_with(view=None)
        self.assertEqual(self.bot.store.state(1, 3), 'active')
        self.assertIn(self.manager_role, self.members[3].roles)

    async def test_command_uses_native_member_picker_and_new_prefix(self):
        group = self.bot.tree.get_command('ek27', guild=discord.Object(id=10))
        command = group.get_command('kampanjapäällikkö')
        self.assertEqual(command.parameters[0].display_name, 'henkilö')
        self.assertEqual(command.parameters[0].type, discord.AppCommandOptionType.user)
        self.assertIsNone(group.get_command('hyvaksy'))
        self.assertIsNone(self.bot.tree.get_command('ev27', guild=discord.Object(id=10)))

    async def test_decline_does_not_grant_role(self):
        token = await self.nominate()
        await self.bot.respond_to_invitation(self.dm_interaction(), token, False)
        self.assertEqual(self.bot.store.state(1, 3), 'revoked')
        self.assertIsNone(self.bot.store.invitation(token))
        self.members[3].add_roles.assert_not_awaited()

    async def test_invitation_can_only_be_used_by_recipient_in_original_dm(self):
        token = await self.nominate()
        for interaction in [self.dm_interaction(4), self.dm_interaction(message_id=54321)]:
            await self.bot.respond_to_invitation(interaction, token, True)
            self.assertEqual(self.bot.store.state(1, 3), 'pending')
        guild_interaction = self.dm_interaction()
        guild_interaction.guild_id = 10
        await self.bot.respond_to_invitation(guild_interaction, token, True)
        self.assertEqual(self.bot.store.state(1, 3), 'pending')
        self.members[3].add_roles.assert_not_awaited()

    async def test_revoked_and_superseded_invitations_cannot_be_accepted(self):
        old = await self.nominate()
        new = await self.nominate()
        self.assertNotEqual(old, new)
        await self.bot.respond_to_invitation(self.dm_interaction(), old, True)
        self.assertEqual(self.bot.store.state(1, 3), 'pending')
        self.bot.store.revoke(1, 3)
        await self.bot.respond_to_invitation(self.dm_interaction(), new, True)
        self.assertEqual(self.bot.store.state(1, 3), 'revoked')
        self.members[3].add_roles.assert_not_awaited()

    async def test_live_candidate_verification_on_dm_acceptance(self):
        token = await self.nominate()
        self.members[1].roles = []
        await self.bot.respond_to_invitation(self.dm_interaction(), token, True)
        self.assertEqual(self.bot.store.state(1, 3), 'revoked')
        self.members[3].add_roles.assert_not_awaited()

    async def test_blocked_dms_are_actionable_and_do_not_activate_appointment(self):
        response = SimpleNamespace(status=403, reason='Forbidden')
        self.members[3].send.side_effect = discord.Forbidden(response, 'Cannot send messages to this user')
        with self.assertRaisesRegex(UserError, 'sallimaan yksityisviestit'):
            await self.command('kampanjapäällikkö')(self.interaction(), self.members[3])
        self.assertEqual(self.bot.store.state(1, 3), 'revoked')
        self.assertEqual(self.bot.store.invitations(), [])
        self.members[3].add_roles.assert_not_awaited()
        self.members[3].send.side_effect = None
        await self.nominate()
        self.assertEqual(self.bot.store.state(1, 3), 'pending')

    async def test_invitation_buttons_restored_with_stable_ids(self):
        token = await self.nominate()
        first = self.members[3].send.call_args.kwargs['view']
        self.assertTrue(first.is_persistent())
        with patch.object(self.bot, 'add_view') as add_view:
            self.bot.restore_views()
            restored = add_view.call_args.args[0]
            self.assertIsInstance(restored, InvitationView)
            self.assertEqual(add_view.call_args.kwargs['message_id'], 12345)
            self.assertEqual([b.custom_id for b in first.children], [b.custom_id for b in restored.children])
        await restored.children[0].callback(self.dm_interaction())
        self.assertEqual(self.bot.store.state(1, 3), 'active')
        self.assertIsNotNone(self.bot.store.invitation(token))

    async def test_repeated_nomination_of_active_manager_does_not_send_another_dm(self):
        self.activate(1, 3)
        await self.command('kampanjapäällikkö')(self.interaction(), self.members[3])
        self.members[3].send.assert_not_awaited()
        self.assertEqual(self.bot.store.state(1, 3), 'active')

    async def test_unverified_nomination_and_cross_server_commands_denied(self):
        with self.assertRaises(UserError):
            await self.command('kampanjapäällikkö')(self.interaction(3), self.members[4])
        with self.assertRaises(UserError):
            await self.command('kampanjapäällikkö')(self.interaction(guild_id=11), self.members[3])
        self.assertEqual(self.bot.store.appointments(), [])

    async def test_unrelated_actor_cannot_revoke(self):
        self.activate(1, 3)
        with self.assertRaises(UserError):
            await self.command('poista')(self.interaction(4), self.members[1], self.members[3])
        self.assertEqual(self.bot.store.state(1, 3), 'active')

    async def test_admin_invites_manager_for_selected_candidates_and_acceptance_grants_role(self):
        self.members[4].guild_permissions.manage_guild = True
        for candidate in (1, 2):
            interaction = self.interaction(4)
            await self.command('kampanjapäällikkö')(interaction, self.members[3], ehdokas=self.members[candidate])
            self.assertEqual(self.bot.store.state(candidate, 3), 'pending')
            self.assertFalse(await self.bot.service.authorised(3, candidate))
            message = interaction.followup.send.call_args.args[0]
            self.assertIn(f'<@{candidate}>', message)
            self.assertIn('<@3>', message)
            self.assertTrue(interaction.followup.send.call_args.kwargs['ephemeral'])
            embed = self.members[3].send.call_args.kwargs['embed']
            self.assertIn(f'<@{candidate}>', embed.description)
            self.assertIn('<@4>', embed.fields[-1].value)
        self.assertNotIn(self.manager_role, self.members[3].roles)
        self.members[3].add_roles.assert_not_awaited()
        self.assertEqual(self.members[3].send.await_count, 2)
        self.assertIsNone(self.bot.store.state(4, 3))
        for invitation in self.bot.store.invitations():
            await self.bot.respond_to_invitation(self.dm_interaction(), invitation['token'], True)
            self.assertEqual(self.bot.store.state(invitation['candidate'], 3), 'active')
            self.assertTrue(await self.bot.service.authorised(3, invitation['candidate']))
        self.assertIn(self.manager_role, self.members[3].roles)
        self.members[3].add_roles.assert_awaited_once()
        audit = self.bot.store.rows("SELECT * FROM audit WHERE action='manager_nominated'")
        self.assertEqual([row['actor'] for row in audit], [4, 4])
        self.assertEqual([json.loads(row['details']) for row in audit],
                         [dict(candidate=1, manager=3), dict(candidate=2, manager=3)])
        await self.command('poista')(self.interaction(4), self.members[1], self.members[3])
        self.assertIn(self.manager_role, self.members[3].roles)
        await self.command('poista')(self.interaction(4), self.members[2], self.members[3])
        self.assertNotIn(self.manager_role, self.members[3].roles)

    async def test_admin_appointment_requires_live_admin_permission_and_correct_server(self):
        for actor in (1, 3, 4):
            with self.subTest(actor=actor), self.assertRaises(UserError):
                await self.command('kampanjapäällikkö')(self.interaction(actor), self.members[3], ehdokas=self.members[1])
        self.members[4].guild_permissions.manage_guild = True
        with self.assertRaises(UserError):
            await self.command('kampanjapäällikkö')(self.interaction(4, guild_id=11), self.members[3], ehdokas=self.members[1])
        interaction = self.interaction(4)
        self.members[4].guild_permissions.manage_guild = False
        interaction.user = Member(4, admin=True)
        with self.assertRaises(UserError):
            await self.command('kampanjapäällikkö')(interaction, self.members[3], ehdokas=self.members[1])
        self.assertEqual(self.bot.store.appointments(), [])
        self.members[3].add_roles.assert_not_awaited()

    async def test_admin_appointment_rejects_invalid_candidate_and_manager(self):
        self.members[4].guild_permissions.manage_guild = True
        bot_member = Member(5, [self.candidate_role])
        bot_member.bot = True
        self.members[5] = bot_member
        invalid_pairs = [(self.members[3], self.members[1]),
                         (self.members[1], self.members[1]),
                         (self.members[1], bot_member),
                         (bot_member, self.members[3]),
                         (Member(99, [self.candidate_role]), self.members[3]),
                         (self.members[1], Member(99))]
        for candidate, manager in invalid_pairs:
            with self.subTest(candidate=candidate.id, manager=manager.id), self.assertRaises(UserError):
                await self.command('kampanjapäällikkö')(self.interaction(4), manager, ehdokas=candidate)
        self.assertEqual(self.bot.store.appointments(), [])
        self.members[3].add_roles.assert_not_awaited()

    async def test_admin_reinvites_pending_and_revoked_appointments_without_bypassing_acceptance(self):
        token = await self.nominate()
        self.members[4].guild_permissions.manage_guild = True
        await self.command('kampanjapäällikkö')(self.interaction(4), self.members[3], ehdokas=self.members[1])
        replacement = self.bot.store.invitations()[0]['token']
        self.assertNotEqual(token, replacement)
        await self.bot.respond_to_invitation(self.dm_interaction(), token, True)
        self.assertEqual(self.bot.store.state(1, 3), 'pending')
        self.members[3].add_roles.assert_not_awaited()
        await self.bot.respond_to_invitation(self.dm_interaction(), replacement, True)
        self.assertEqual(self.bot.store.state(1, 3), 'active')
        await self.command('kampanjapäällikkö')(self.interaction(4), self.members[3], ehdokas=self.members[1])
        self.assertEqual(self.members[3].send.await_count, 2)
        await self.command('poista')(self.interaction(4), self.members[1], self.members[3])
        await self.command('kampanjapäällikkö')(self.interaction(4), self.members[3], ehdokas=self.members[1])
        self.assertEqual(self.bot.store.state(1, 3), 'pending')
        self.assertNotIn(self.manager_role, self.members[3].roles)
        invitation = self.bot.store.invitations()[0]['token']
        await self.bot.respond_to_invitation(self.dm_interaction(), invitation, False)
        self.assertEqual(self.bot.store.state(1, 3), 'revoked')
        self.assertNotIn(self.manager_role, self.members[3].roles)
        self.assertEqual(self.bot.store.appointments(), [])

    async def test_admin_invitation_dm_failure_does_not_activate_and_records_admin(self):
        self.members[4].guild_permissions.manage_guild = True
        response = SimpleNamespace(status=403, reason='Forbidden')
        self.members[3].send.side_effect = discord.Forbidden(response, 'Cannot send messages to this user')
        with self.assertRaisesRegex(UserError, 'sallimaan yksityisviestit'):
            await self.command('kampanjapäällikkö')(self.interaction(4), self.members[3], ehdokas=self.members[1])
        self.assertEqual(self.bot.store.state(1, 3), 'revoked')
        self.assertEqual(self.bot.store.invitations(), [])
        self.members[3].add_roles.assert_not_awaited()
        failure = self.bot.store.rows("SELECT * FROM audit WHERE action='invitation_delivery_failed'")[0]
        self.assertEqual(failure['actor'], 4)
        self.assertEqual(json.loads(failure['details']), dict(candidate=1, manager=3))
        self.members[3].send.side_effect = None
        await self.command('kampanjapäällikkö')(self.interaction(4), self.members[3], ehdokas=self.members[1])
        self.assertEqual(self.bot.store.state(1, 3), 'pending')
        self.assertEqual(len(self.bot.store.appointments()), 1)

    async def test_nomination_command_has_optional_candidate_picker_without_admin_default(self):
        group = self.bot.tree.get_command('ek27', guild=discord.Object(id=10))
        command = group.get_command('kampanjapäällikkö')
        self.assertIsNone(command.default_permissions)
        self.assertIsNone(group.get_command('nimita'))
        self.assertEqual([parameter.display_name for parameter in command.parameters], ['henkilö', 'ehdokas'])
        self.assertEqual([parameter.required for parameter in command.parameters], [True, False])
        self.assertTrue(all(parameter.type == discord.AppCommandOptionType.user
                            for parameter in command.parameters))

    async def test_candidate_role_removal_and_restore_do_not_reactivate(self):
        self.activate(1, 3)
        await self.bot.sync_manager(3)
        before = SimpleNamespace(guild=self.guild, id=1, roles=[self.candidate_role])
        after = SimpleNamespace(guild=self.guild, id=1, roles=[])
        self.members[1].roles = []
        await self.bot.on_member_update(before, after)
        self.assertEqual(self.bot.store.state(1, 3), 'revoked')
        self.assertNotIn(self.manager_role, self.members[3].roles)
        self.members[1].roles = [self.candidate_role]
        await self.bot.on_member_update(after, before)
        self.assertEqual(self.bot.store.state(1, 3), 'revoked')

    async def test_departure_invalidates_all_appointments(self):
        self.activate(1, 3)
        self.activate(2, 3)
        await self.bot.sync_manager(3)
        leaving = self.members.pop(3)
        leaving.guild = self.guild
        await self.bot.on_member_remove(leaving)
        self.assertEqual(self.bot.store.targets(3), [])
        self.members[3] = Member(3)
        self.assertEqual(self.bot.store.targets(3), [])

    async def test_reconciliation_uses_complete_member_snapshot(self):
        self.activate(1, 3)
        self.activate(2, 4)
        del self.members[2]
        self.members[4].roles.append(self.manager_role)
        async def fetch_members(limit):
            for member in self.members.values():
                yield member
        self.guild.fetch_members = fetch_members
        await self.bot.reconcile_members()
        self.assertEqual(self.bot.store.state(2, 4), 'revoked')
        self.assertIn(self.manager_role, self.members[3].roles)
        self.assertNotIn(self.manager_role, self.members[4].roles)

    async def test_partial_member_fetch_failure_cannot_invalidate(self):
        self.activate(1, 3)
        async def fetch_members(limit):
            yield self.members[4]
            raise RuntimeError('network failure')
        self.guild.fetch_members = fetch_members
        with self.assertRaises(RuntimeError):
            await self.bot.reconcile_members()
        self.assertEqual(self.bot.store.state(1, 3), 'active')

    async def test_persistent_buttons_have_stable_ids_and_event_scope(self):
        first = EventView(self.bot, '332')
        second = EventView(self.bot, '332')
        different = EventView(self.bot, '333')
        self.assertTrue(first.is_persistent())
        self.assertEqual([b.custom_id for b in first.children], [b.custom_id for b in second.children])
        self.assertNotEqual(first.children[0].custom_id, different.children[0].custom_id)

    async def test_candidate_picker_paginates_more_than_25_candidates(self):
        options = [(number, str(number)) for number in range(30)]
        first = CandidatePicker(self.bot, 3, '332', True, options)
        second = CandidatePicker(self.bot, 3, '332', True, options, 1)
        self.assertEqual(len(first.children[0].options), 25)
        self.assertEqual(len(second.children[0].options), 5)
        self.assertFalse(await first.interaction_check(self.interaction(4)))

    async def test_event_card_published_once_then_updated_and_cancelled(self):
        await self.bot.sync_events()
        await self.bot.sync_events()
        self.channel.send.assert_awaited_once()
        self.assertEqual(self.bot.store.event('332')['message_id'], 999)
        self.bot.service.calendar.events.return_value = [event(status='cancelled')]
        await self.bot.sync_events()
        view = self.partial.edit.call_args.kwargs['view']
        self.assertTrue(all(button.disabled for button in view.children))

    async def test_restricted_event_removes_card(self):
        await self.bot.sync_events()
        self.bot.service.calendar.events.return_value = [event(public=False)]
        await self.bot.sync_events()
        self.partial.delete.assert_awaited_once()
        self.assertIsNone(self.bot.store.event('332')['message_id'])
        self.channel.send.assert_awaited_once()

    async def test_missing_event_disables_cached_card(self):
        await self.bot.sync_events()
        self.bot.service.calendar.events.return_value = []
        await self.bot.sync_events()
        self.assertTrue(json.loads(self.bot.store.event('332')['data'])['_unavailable'])
        self.assertTrue(all(button.disabled for button in self.partial.edit.call_args.kwargs['view'].children))

    async def test_reminders_deduplicated_and_missed_times_skipped(self):
        due_soon = (datetime.now(timezone.utc) + timedelta(days=7, seconds=-2)).isoformat()
        self.bot.service.calendar.events.return_value = [event(start=due_soon)]
        await self.bot.sync_events()
        await self.bot.sync_events()
        self.assertEqual(self.channel.send.await_count, 2)  # card and one reminder
        self.bot.service.calendar.events.return_value = [event(start=(datetime.now(timezone.utc) + timedelta(days=1, hours=-1)).isoformat())]
        await self.bot.sync_events()
        self.assertEqual(self.channel.send.await_count, 2)

    async def test_uncertain_discord_publication_not_duplicated(self):
        self.channel.send.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            await self.bot.sync_events()
        self.assertEqual(self.bot.store.event('332')['message_id'], -1)
        self.channel.send.side_effect = (SimpleNamespace(id=i) for i in range(999, 1100))
        await self.bot.sync_events()
        self.assertEqual(self.channel.send.await_count, 1)

    async def test_database_cannot_be_reused_for_another_guild(self):
        with self.assertRaises(ValueError):
            self.bot.store.bind_guild(999)

    async def test_admin_extra_reminder_preserves_card_and_scheduled_claims(self):
        await self.bot.sync_events()
        self.bot.cfg = replace(self.bot.cfg, registration_enabled=False)
        self.bot.store.claim_reminder('332', '7d')
        before = self.bot.store.event('332')
        self.bot.service.calendar.current_event = AsyncMock(return_value=event())
        self.members[4].guild_permissions.manage_guild = True
        interaction = self.interaction(4)
        await self.command('muistuta')(interaction, '332')
        self.assertEqual(self.channel.send.await_count, 2)
        self.assertIn('view', self.channel.send.call_args.kwargs)
        self.assertEqual(self.bot.store.event('332'), before)
        self.assertFalse(self.bot.store.claim_reminder('332', '7d'))
        self.assertIn('/10/40/1000', interaction.followup.send.call_args.args[0])
        self.assertEqual(self.bot.store.pending(), [])

    async def test_extra_reminder_permissions_validation_and_uncertain_send(self):
        self.bot.service.calendar.current_event = AsyncMock(return_value=event())
        with self.assertRaises(UserError):
            await self.command('muistuta')(self.interaction(3), '332')
        with self.assertRaises(UserError):
            await self.command('muistuta')(self.interaction(1, guild_id=11), '332')
        self.members[4].guild_permissions.manage_guild = True
        for changes in (dict(status='cancelled'), dict(public=False), dict(start='2020-01-01T10:00:00Z')):
            self.bot.service.calendar.current_event.return_value = event(**changes)
            with self.assertRaises(UserError):
                await self.command('muistuta')(self.interaction(4), '332')
        self.channel.send.assert_not_awaited()
        self.bot.service.calendar.current_event.return_value = event()
        self.channel.send.side_effect = TimeoutError()
        with self.assertRaisesRegex(UserError, 'Tarkista kanava'):
            await self.command('muistuta')(self.interaction(4), '332')
        self.channel.send.assert_awaited_once()
        self.assertEqual(self.bot.store.rows("SELECT action FROM audit")[-1]['action'], 'manual_reminder_uncertain')

    async def test_extra_reminder_unavailable_or_discovery_disabled(self):
        from ev27.calendar import CalendarError
        self.members[4].guild_permissions.manage_guild = True
        self.bot.service.calendar.current_event = AsyncMock(side_effect=CalendarError('Unavailable', 404))
        with self.assertRaises(CalendarError):
            await self.command('muistuta')(self.interaction(4), 'missing-event')
        self.bot.cfg = replace(self.bot.cfg, calendar_enabled=False)
        with self.assertRaisesRegex(UserError, 'Kalenterihaku'):
            await self.command('muistuta')(self.interaction(4), '332')
        self.channel.send.assert_not_awaited()

    async def test_separate_channel_receives_scheduled_and_manual_reminders(self):
        reminders = MagicMock(spec=discord.TextChannel)
        reminders.get_partial_message.return_value = self.partial
        reminders.send = AsyncMock(side_effect=(SimpleNamespace(id=i) for i in range(888, 900)))
        self.bot.cfg = replace(self.bot.cfg, reminder_channel_id=50)
        self.guild.get_channel = lambda cid: {40: self.channel, 50: reminders}.get(cid)
        due = (datetime.now(timezone.utc) + timedelta(days=7, seconds=-2)).isoformat()
        current = event(start=due)
        self.bot.service.calendar.events.return_value = [current]
        self.bot.service.calendar.current_event = AsyncMock(return_value=current)
        await self.bot.sync_events()
        self.channel.send.assert_awaited_once()
        self.assertIn('view', self.channel.send.call_args.kwargs)
        reminders.send.assert_awaited_once()
        self.assertEqual(reminders.send.call_args.args[0], EVENT_PRETEXT)
        self.members[4].guild_permissions.manage_guild = True
        interaction = self.interaction(4)
        await self.command('muistuta')(interaction, '332')
        self.assertEqual(reminders.send.await_count, 2)
        self.channel.send.assert_awaited_once()
        self.assertIn('/10/50/889', interaction.followup.send.call_args.args[0])
        await self.bot.sync_events()
        self.assertEqual(reminders.send.await_count, 2)
        self.assertEqual(self.bot.store.event('332')['message_id'], 999)

    async def test_missing_reminder_channel_does_not_consume_scheduled_claim(self):
        self.bot.cfg = replace(self.bot.cfg, reminder_channel_id=50)
        due = (datetime.now(timezone.utc) + timedelta(days=7, seconds=-2)).isoformat()
        self.bot.service.calendar.events.return_value = [event(start=due)]
        with self.assertRaisesRegex(UserError, 'Muistutuskanava'):
            await self.bot.sync_events()
        self.assertEqual(self.bot.store.rows('SELECT * FROM reminders'), [])
        self.channel.send.assert_awaited_once()  # Event card still uses its own channel.

    async def test_admin_reminder_uses_uuid_unchanged(self):
        identifier = 'e89d2c95-396e-4d8e-a0ea-b3dab7fe79c0'
        self.members[4].guild_permissions.manage_guild = True
        self.bot.service.calendar.current_event = AsyncMock(return_value=event(id=identifier))
        await self.command('muistuta')(self.interaction(4), identifier)
        self.bot.service.calendar.current_event.assert_awaited_once_with(identifier)
        self.assertIsNone(self.channel.send.call_args.kwargs['embed'].footer.text)
        self.channel.send.assert_awaited_once()

    async def test_reminder_buttons_are_bound_to_saved_message_and_survive_restore(self):
        self.bot.cfg = replace(self.bot.cfg, reminder_channel_id=50)
        self.bot.store.save_event(event())
        self.bot.store.add_event_message('332', 888, 50)
        self.activate(1, 3)
        with patch.object(self.bot, 'add_view') as add_view:
            self.bot.restore_views()
            self.assertTrue(any(call.kwargs.get('message_id') == 888 for call in add_view.call_args_list))
        self.bot.participate = AsyncMock()
        for message_id, channel_id, allowed in ((888, 50, True), (889, 50, False), (888, 40, False)):
            interaction = self.interaction(3)
            interaction.message = SimpleNamespace(id=message_id)
            interaction.channel_id = channel_id
            self.bot.participate.reset_mock()
            await self.bot.choose_candidate(interaction, '332', True)
            self.assertEqual(self.bot.participate.await_count, int(allowed))

    async def test_all_cards_share_pretext_and_reminder_buttons_update(self):
        current = event(start=(datetime.now(timezone.utc) + timedelta(days=7, seconds=-2)).isoformat())
        self.bot.service.calendar.events.return_value = [current]
        await self.bot.sync_events()
        self.assertEqual(self.channel.send.await_count, 2)
        for call in self.channel.send.call_args_list:
            self.assertEqual(call.args[0], EVENT_PRETEXT)
            self.assertEqual(len(call.kwargs['view'].children), 2)
            self.assertIsNone(call.kwargs['embed'].footer.text)
        self.assertEqual(self.bot.store.event_messages()[0]['message_id'], 1000)
        self.bot.service.calendar.events.return_value = [dict(current, status='cancelled')]
        await self.bot.sync_events()
        self.assertTrue(all(b.disabled for b in self.partial.edit.call_args.kwargs['view'].children))
        self.assertEqual(self.partial.edit.call_args.kwargs['content'], EVENT_PRETEXT)
