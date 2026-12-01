import logging, json
from datetime import datetime, timedelta
from io import StringIO
from unittest.mock import patch

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.core import mail
from django.test import TestCase, override_settings
from mixer.backend.django import mixer
from psycopg import errors

from organisation.management.commands.department_users_terminated_users_handling import Command
from organisation.management.commands.organisation_generate_dummy_data import DIVISION_NAMES, EMP_STATUS
from organisation.models import CostCentre, DepartmentUser, Location

# Disable non-critical logging output.
logging.disable(logging.CRITICAL)


class TerminatedUsersTestCase(TestCase):
    def setUp(self) -> None:
        # user is not terminated or staged
        self.user_not_terminated = create_test_user(
            [
                {
                    "term_date": (datetime.now(tz=settings.TZ).date() + timedelta(weeks=4)).strftime("%Y-%m-%d"),
                }
            ]
        )
        self.user_not_terminated.update_from_ascender_term_data(save_after=True)
        # user was terminated today but has not yet been staged
        self.user_terminated_but_not_staged = create_test_user(
            [
                {
                    "term_date": (datetime.now(tz=settings.TZ) - timedelta(days=1)).date().strftime("%Y-%m-%d"),
                }
            ]
        )
        self.user_terminated_but_not_staged.update_from_ascender_term_data(save_after=True)
        # user was terminated yesterday and staged yesterday
        self.user_terminated = create_test_user(
            [
                {
                    "term_date": (datetime.now(tz=settings.TZ) - timedelta(days=2)).date().strftime("%Y-%m-%d"),
                }
            ]
        )
        self.user_terminated.offboarding_staged_at = datetime.now(tz=settings.TZ) - timedelta(days=1)
        self.user_terminated.update_from_ascender_term_data(save_after=True)
        # user was terminated 4 weeks ago and staged 4 weeks ago.
        self.user_terminated_after_grace = create_test_user(
            [
                {
                    "term_date": (datetime.now(tz=settings.TZ).date() - timedelta(weeks=4)).strftime("%Y-%m-%d"),
                }
            ]
        )
        self.user_terminated_after_grace.offboarding_staged_at = datetime.now(tz=settings.TZ) - timedelta(weeks=4)
        self.user_terminated_after_grace.update_from_ascender_term_data(save_after=True)
        # user was terminated 4 weeks ago, staged 4 weeks ago, but has now been rehired
        self.user_terminated_then_rehired = create_test_user(
            [
                {
                    "term_date": (datetime.now(tz=settings.TZ).date() + timedelta(weeks=-4)).strftime("%Y-%m-%d"),
                },
                {
                    "term_date": None,
                },
            ]
        )
        self.user_terminated_then_rehired.offboarding_staged_at = datetime.now(tz=settings.TZ) - timedelta(weeks=4)
        self.user_terminated_then_rehired.update_from_ascender_term_data(save_after=True)

        self.cmd = Command()

    @patch("organisation.management.commands.department_users_terminated_users_handling.Command.create_offboarding_ticket")
    @patch("organisation.management.commands.department_users_terminated_users_handling.DepartmentUser.disable_entra_account")
    @patch("organisation.management.commands.department_users_terminated_users_handling.Command.report_exception")
    def test_stage_terminated_staff(self, mock_report, mock_disable, mock_ticket):
        """
        Validates that terminated unstaged users are accurately staged and disabled, and all other users are ignored.
        """
        # Validates accounts are in their default state prior to testing
        unstaged_staff = DepartmentUser.objects.filter(offboarding_staged_at__isnull=True)
        staged_staff = DepartmentUser.objects.filter(offboarding_staged_at__isnull=False)
        staged_today_staff = DepartmentUser.objects.filter(offboarding_staged_at__gte=(datetime.now(tz=settings.TZ) - timedelta(hours=1)))
        self.assertEqual(len(unstaged_staff),2)
        self.assertIn(self.user_terminated_but_not_staged, unstaged_staff)
        self.assertEqual(len(staged_staff),3)
        self.assertNotIn(self.user_terminated_but_not_staged, staged_staff)
        self.assertEqual(len(staged_today_staff),0)
        self.assertNotIn(self.user_terminated_but_not_staged, staged_today_staff)

        # stages staff
        self.cmd.stage_terminated_staff(termination_grace_period=14, ticketing=False, failure_emails=False, token={})

        # Validates that user_terminated_but_not_staged was marked as staged today, and no other changes were made.
        unstaged_staff = DepartmentUser.objects.filter(offboarding_staged_at__isnull=True)
        staged_staff = DepartmentUser.objects.filter(offboarding_staged_at__isnull=False)
        staged_today_staff = DepartmentUser.objects.filter(offboarding_staged_at__gte=(datetime.now(tz=settings.TZ) - timedelta(hours=1)))
        self.assertEqual(len(unstaged_staff),1)
        self.assertNotIn(self.user_terminated_but_not_staged, unstaged_staff)
        self.assertEqual(len(staged_staff),4)
        self.assertIn(self.user_terminated_but_not_staged, staged_staff)
        self.assertEqual(len(staged_today_staff),1)
        self.assertIn(self.user_terminated_but_not_staged, staged_today_staff)

        # Validates that only the staged user was disabled
        mock_disable.assert_called_once()
        # Validates there were no handled errors
        mock_report.assert_not_called()
        # Validates that a ticket was not created
        mock_ticket.assert_not_called()

    @patch("organisation.management.commands.department_users_terminated_users_handling.Command.add_public_note")
    @patch("organisation.management.commands.department_users_terminated_users_handling.Command.add_private_note")
    @patch("organisation.management.commands.department_users_terminated_users_handling.Command.create_offboarding_ticket")
    @patch("organisation.management.commands.department_users_terminated_users_handling.DepartmentUser.disable_entra_account")
    @patch("organisation.management.commands.department_users_terminated_users_handling.Command.report_exception")
    def test_stage_terminated_staff_ticketing(self, mock_report, mock_disable, mock_ticket,mock_privnote,mock_pubnote):
        """
        Asserts that stage_terminated_staff generates a ticket when a staff member is staged.
        """
        # Sets ticket id value when returning
        mock_ticket.return_value = "TICKET_ID"

        # stage users with ticketing enabled
        self.cmd.stage_terminated_staff(termination_grace_period=14, ticketing=True, failure_emails=False, token={})

        # Validate that the ticket_id was set
        self.user_terminated_but_not_staged = DepartmentUser.objects.get(pk=self.user_terminated_but_not_staged.pk)
        self.assertEqual(self.user_terminated_but_not_staged.offboarding_ticket_id, "TICKET_ID")

        # Assert no errors occured
        mock_report.assert_not_called()
        # Assert account was disabled and ticket was created only once
        mock_disable.assert_called_once()
        mock_ticket.assert_called_once()

    @patch("organisation.management.commands.department_users_terminated_users_handling.Command.report_exception")
    def test_unstage_returning_staff(self, mock_report):
        """
        Validates that unstage_returning_staff exclusively unstages non-terminated staged staff.
        """
        # Appends staging variables to validate they're reset after unstaging
        self.user_terminated_then_rehired.offboarding_exempt=True
        self.user_terminated_then_rehired.offboarding_ticket_id = "BLAHBLAHBLAH"
        self.user_terminated_then_rehired.save()
        # Validates accounts are in their default state prior to testing
        staged_staff = DepartmentUser.objects.filter(offboarding_staged_at__isnull=False)
        unstaged_staff = DepartmentUser.objects.filter(offboarding_staged_at__isnull=True)
        self.assertIn(self.user_terminated_then_rehired, staged_staff)
        self.assertEqual(len(staged_staff),3)
        self.assertNotIn(self.user_terminated_then_rehired, unstaged_staff)
        self.assertEqual(len(unstaged_staff),2)

        # Unstage staff
        self.cmd.unstage_returning_staff(termination_grace_period=24, ticketing=False, failure_emails=False)

        # Assert that only the returning user is unstaged
        staged_staff = DepartmentUser.objects.filter(offboarding_staged_at__isnull=False)
        unstaged_staff = DepartmentUser.objects.filter(offboarding_staged_at__isnull=True)
        self.assertNotIn(self.user_terminated_then_rehired, staged_staff)
        self.assertEqual(len(staged_staff),2)
        self.assertIn(self.user_terminated_then_rehired, unstaged_staff)
        self.assertEqual(len(unstaged_staff),3)

        # Asserts that staging variables are reset after unstaging
        self.user_terminated_then_rehired = DepartmentUser.objects.get(pk = self.user_terminated_then_rehired.pk)
        self.assertFalse(self.user_terminated_then_rehired.offboarding_exempt)
        self.assertEqual(self.user_terminated_then_rehired.offboarding_ticket_id,None)
        self.assertEqual(self.user_terminated_then_rehired.offboarding_staged_at,None)
        
        # Asserts no errors occured
        mock_report.assert_not_called()

    @patch("organisation.management.commands.department_users_terminated_users_handling.Command.resolve_offboarding_ticket")
    @patch("organisation.management.commands.department_users_terminated_users_handling.Command.add_public_note")
    @patch("organisation.management.commands.department_users_terminated_users_handling.Command.add_private_note")
    @patch("organisation.management.commands.department_users_terminated_users_handling.Command.create_offboarding_ticket")
    @patch("organisation.management.commands.department_users_terminated_users_handling.Command.report_exception")
    def test_unstage_returning_staff_ticketing_creation(self, mock_report, mock_create, mock_privnote, mock_pubnote, mock_close):
        """
        Validates that for staff without ticket IDs, unstage_returning_staff creates a ticket, appends notes, and then closes the ticket.
        """

        # Unstage staff
        self.cmd.unstage_returning_staff(termination_grace_period=24, ticketing=True, failure_emails=False)

        # assert no errors
        mock_report.assert_not_called()
        # assert ticket created, notes were appended, and ticket was closed
        mock_create.assert_called_once()
        self.assertEqual(mock_privnote.call_count,2)
        mock_pubnote.assert_called_once()
        mock_close.assert_called_once()

    @patch("organisation.management.commands.department_users_terminated_users_handling.Command.resolve_offboarding_ticket")
    @patch("organisation.management.commands.department_users_terminated_users_handling.Command.add_public_note")
    @patch("organisation.management.commands.department_users_terminated_users_handling.Command.add_private_note")
    @patch("organisation.management.commands.department_users_terminated_users_handling.Command.create_offboarding_ticket")
    @patch("organisation.management.commands.department_users_terminated_users_handling.Command.report_exception")
    def test_unstage_returning_staff_ticketing_appending(self, mock_report, mock_create, mock_privnote, mock_pubnote, mock_close):
        """
        Validates that for staff with ticket IDs, unstage_returning_staff does not create a ticket, but instead appends notes to the existing ticket then closes it.
        """
        self.user_terminated_then_rehired.offboarding_ticket_id = "EXAMPLE"
        self.user_terminated_then_rehired.save()

        # Unstage staff
        self.cmd.unstage_returning_staff(termination_grace_period=24, ticketing=True, failure_emails=False)

        # assert no errors
        mock_report.assert_not_called()
        # assert ticket was NOT created, notes were appended, and ticket was closed
        mock_create.assert_not_called()
        mock_privnote.assert_called_once()
        mock_pubnote.assert_called_once()
        mock_close.assert_called_once()


    @patch("organisation.management.commands.department_users_terminated_users_handling.DepartmentUser.delete_entra_account")
    def test_offboard_staged_staff(self, mock_delete):
        """
        Confirms that offboard_staged_staff deletes the entra account and DepartmentUser record exclusively of staged users over the grace period.
        """

        # Validates accounts are in their default state prior to testing
        total_staff = DepartmentUser.objects.all()
        staged_staff = DepartmentUser.objects.filter(offboarding_staged_at__isnull=False)
        unstaged_staff = DepartmentUser.objects.filter(offboarding_staged_at__isnull=True)
        self.assertEqual(len(total_staff),5)
        self.assertEqual(len(staged_staff),3)
        self.assertEqual(len(unstaged_staff),2)

        # Retrieves emails of terminated users staged past the grace period
        term_after_grace_email = self.user_terminated_after_grace.email
        term_then_rehired_email = self.user_terminated_then_rehired.email

        # Offboards staged users
        self.cmd.offboard_staged_staff(termination_grace_period=20, ticketing=False, failure_emails=False, token={})

        # Asserts that only user_terminated_after_grace was offboarded
        total_staff = DepartmentUser.objects.all()
        staged_staff = DepartmentUser.objects.filter(offboarding_staged_at__isnull=False)
        unstaged_staff = DepartmentUser.objects.filter(offboarding_staged_at__isnull=True)
        self.assertEqual(len(total_staff),4)
        self.assertEqual(len(staged_staff),2)
        self.assertEqual(len(unstaged_staff),2)
        self.assertFalse(total_staff.filter(email=term_after_grace_email).exists())
        self.assertTrue(total_staff.filter(email=term_then_rehired_email).exists())

        # Asserts that the entra delete was only called once
        mock_delete.assert_called_once()

    @patch("organisation.management.commands.department_users_terminated_users_handling.DepartmentUser.delete_entra_account")
    def test_offboard_staged_staff_exempt_from_deletion(self, mock_delete):
        """
        Tests that users marked as exempt from offboarding are not offboarded
        """
        # Sets user_terminated_after_grace to be exempt from deletion
        self.user_terminated_after_grace.offboarding_exempt = True
        self.user_terminated_after_grace.save()

        # Retrieves email for post-offboarding tests
        term_after_grace_email = self.user_terminated_after_grace.email

        # Validates accounts are in their default state prior to testing
        total_staff = DepartmentUser.objects.all()
        self.assertEqual(len(total_staff),5)

        # Offboards staged users
        self.cmd.offboard_staged_staff(termination_grace_period=20, ticketing=False, failure_emails=False, token={})

        # Asserts that no users were deleted
        total_staff = DepartmentUser.objects.all()
        self.assertEqual(len(total_staff),5)
        self.assertTrue(DepartmentUser.objects.filter(email=term_after_grace_email).exists())

        # Asserts that the entra delete was never called
        mock_delete.assert_not_called()


    @patch("organisation.management.commands.department_users_terminated_users_handling.Command.resolve_offboarding_ticket")
    @patch("organisation.management.commands.department_users_terminated_users_handling.Command.add_public_note")
    @patch("organisation.management.commands.department_users_terminated_users_handling.Command.add_private_note")
    @patch("organisation.management.commands.department_users_terminated_users_handling.Command.create_offboarding_ticket")
    @patch("organisation.management.commands.department_users_terminated_users_handling.Command.report_exception")
    def test_offboard_staged_staff_ticketing_creating(self, mock_report, mock_create, mock_privnote, mock_pubnote, mock_close):
        """
        Validates that for staff without ticket IDs, offboard_staged_staff creates a ticket, appends notes, and then closes the ticket.
        """
        # Offboards staged users
        self.cmd.offboard_staged_staff(termination_grace_period=20, ticketing=True, failure_emails=False, token={})   

        # assert no errors
        mock_report.assert_not_called()
        # assert ticket was created, notes were appended, and ticket was closed
        mock_create.assert_called_once()
        mock_privnote.assert_called_once()
        mock_pubnote.assert_called_once()
        mock_close.assert_called_once()    
        
    @patch("organisation.management.commands.department_users_terminated_users_handling.Command.resolve_offboarding_ticket")
    @patch("organisation.management.commands.department_users_terminated_users_handling.Command.add_public_note")
    @patch("organisation.management.commands.department_users_terminated_users_handling.Command.add_private_note")
    @patch("organisation.management.commands.department_users_terminated_users_handling.Command.create_offboarding_ticket")
    @patch("organisation.management.commands.department_users_terminated_users_handling.Command.report_exception")
    def test_offboard_staged_staff_ticketing_appending(self, mock_report, mock_create, mock_privnote, mock_pubnote, mock_close):
        """
        Validates that for staff with ticket IDs, offboard_staged_staff does not create a ticket, but instead appends notes to the existing ticket then closes it.
        """
        self.user_terminated_after_grace.offboarding_ticket_id = "BLAHBLAHBLAH"
        self.user_terminated_after_grace.save()

        # Offboards staged users
        self.cmd.offboard_staged_staff(termination_grace_period=20, ticketing=True, failure_emails=False, token={})   

        # assert no errors
        mock_report.assert_not_called()
        # assert ticket was NOT created, only a public note was added, and the ticket was closed
        mock_create.assert_not_called()
        mock_privnote.assert_not_called()
        mock_pubnote.assert_called_once()
        mock_close.assert_called_once()

    @patch("organisation.management.commands.department_users_terminated_users_handling.Command.report_failure_in_ticket")
    @patch("organisation.management.commands.department_users_terminated_users_handling.Command.send_failure_email")
    def test_report_exception_log_only(self, mock_send, mock_ticket):
        """Validates that log only exception reporting doesn't send an email or create a ticket"""
        self.cmd.report_exception(exc=Exception(), user=self.user_terminated_after_grace,stage="TESTING",ticketing=False,failure_emails=False,termination_grace_period=0)
        mock_send.assert_not_called()
        mock_ticket.assert_not_called()        
        
    @patch("organisation.management.commands.department_users_terminated_users_handling.Command.report_failure_in_ticket")
    @patch("organisation.management.commands.department_users_terminated_users_handling.Command.send_failure_email")
    def test_report_exception_ticketing_only(self, mock_send, mock_ticket):
        """Validates that ticketing only exception reporting doesn't send an email but does update the ticket"""
        self.cmd.report_exception(exc=Exception(), user=self.user_terminated_after_grace,stage="TESTING",ticketing=True,failure_emails=False,termination_grace_period=0)
        mock_send.assert_not_called()
        mock_ticket.assert_called_once()

    @patch("organisation.management.commands.department_users_terminated_users_handling.Command.report_failure_in_ticket")
    @patch("organisation.management.commands.department_users_terminated_users_handling.Command.send_failure_email")
    def test_report_exception_emailing_only(self, mock_send, mock_ticket):
        """Validates that emailing only exception reporting doesn't create a ticket but does send an email"""
        self.cmd.report_exception(exc=Exception(), user=self.user_terminated_after_grace,stage="TESTING",ticketing=False,failure_emails=True,termination_grace_period=0)
        mock_send.assert_called_once()
        mock_ticket.assert_not_called()

    @patch("organisation.management.commands.department_users_terminated_users_handling.Command.report_failure_in_ticket")
    @patch("organisation.management.commands.department_users_terminated_users_handling.Command.send_failure_email")
    def test_report_exception_ticketing_and_emailing(self, mock_send, mock_ticket):
        """Validates that emailing and ticketing exception reporting both sends an email and updates the ticket"""
        self.cmd.report_exception(exc=Exception(), user=self.user_terminated_after_grace,stage="TESTING",ticketing=True,failure_emails=True,termination_grace_period=0)
        mock_send.assert_called_once()
        mock_ticket.assert_called_once()


    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend") 
    def test_send_failure_email(self):
        """
        Validates that failure emails contain all relevant data
        """

        # Prep and send email
        example_stage = "TESTING_STAGE"
        example_message = "THIS_IS_AN_EXAMPLE_MESSAGE"
        user = self.user_terminated_after_grace
        self.cmd.send_failure_email(user=user, stage=example_stage,failure_message=example_message)
        subject = mail.outbox[0].subject
        body = mail.outbox[0].body

        # Validate that it contains the required info
        self.assertTrue(len(mail.outbox),1)
        self.assertIn(user.email,subject)
        self.assertIn(user.email,body)
        self.assertIn(f"Failure: '{example_message}'",body)
        self.assertIn(f"Stage: '{example_stage}'",body)
        self.assertIn(f"ongoing: {str(user.ongoing)}",body)
        self.assertIn(f"termination_date: {str(user.termination_date)}",body)
        self.assertIn(f"offboarding_staged_at: {str(user.offboarding_staged_at)}",body)
        self.assertIn(f"offboarding_exempt: {str(user.offboarding_exempt)}",body)
        self.assertIn(f"offboarding_ticket_id: {str(user.offboarding_ticket_id)}",body)
        self.assertIn(f"term_date_data: {str(user.term_date_data)}",body)

        

# Creates a DepartmentUser object for testing
def create_test_user(term_date_data) -> DepartmentUser:
    return mixer.blend(
        DepartmentUser,
        active=True,
        email=mixer.RANDOM,
        given_name=mixer.RANDOM,
        surname=mixer.RANDOM,
        employee_id=mixer.RANDOM,
        dir_sync_enabled=True,
        azure_guid=mixer.RANDOM,
        term_date_data=term_date_data,
        ongoing=False,
        termination_date=None,
        offboarding_staged_at=None,
        offboarding_ticket_id=None,
        account_type=2
    )


class GenerateDummyDataTestCase(TestCase):
    """Test the organisation_generate_dummy_data management command."""

    @override_settings(DEBUG=False)
    def test_command_refuses_when_not_debug(self):
        """Command raises CommandError and creates nothing when DEBUG=False."""
        with self.assertRaises(CommandError):
            call_command("organisation_generate_dummy_data")
        self.assertEqual(Location.objects.count(), 0)
        self.assertEqual(CostCentre.objects.count(), 0)
        self.assertEqual(DepartmentUser.objects.count(), 0)

    @override_settings(DEBUG=True)
    def test_generates_default_counts(self):
        """DEBUG=True with default options creates 5 locations, 5 cost centres, 20 users with valid data."""
        out = StringIO()
        call_command("organisation_generate_dummy_data", stdout=out)
        self.assertEqual(Location.objects.count(), 5)
        self.assertEqual(CostCentre.objects.count(), 5)
        self.assertEqual(DepartmentUser.objects.count(), 20)
        self.assertIn("Created 5 locations, 5 cost centres and 20 department users", out.getvalue())
        for u in DepartmentUser.objects.all():
            self.assertIsNotNone(u.cost_centre)
            self.assertIsNotNone(u.location)
            self.assertIsNotNone(u.account_type)
            self.assertTrue(u.ascender_data)
            self.assertIn(u.ascender_data["emp_status"], EMP_STATUS)
            self.assertIn(u.ascender_data["clevel2_desc"], DIVISION_NAMES)
            self.assertTrue(u.get_division())
        self.assertEqual(DepartmentUser.objects.values("email").distinct().count(), 20)
        self.assertEqual(DepartmentUser.objects.filter(manager__isnull=True).count(), 1)
        self.assertTrue(CostCentre.objects.filter(manager__isnull=False).exists())
        for loc in Location.objects.all():
            self.assertIsNotNone(loc.point)

    @override_settings(DEBUG=True)
    def test_generates_custom_counts(self):
        """DEBUG=True with custom --locations/--cost-centres/--department-users creates that many records."""
        call_command("organisation_generate_dummy_data", locations=2, cost_centres=3, department_users=7, stdout=StringIO())
        self.assertEqual(Location.objects.count(), 2)
        self.assertEqual(CostCentre.objects.count(), 3)
        self.assertEqual(DepartmentUser.objects.count(), 7)

    @override_settings(DEBUG=True)
    def test_rejects_negative_counts(self):
        """Command raises CommandError when given a negative count."""
        with self.assertRaises(CommandError):
            call_command("organisation_generate_dummy_data", department_users=-1)

    def test_no_module_level_mixer_import(self):
        """The command module must not have a module-level mixer import."""
        import organisation.management.commands.organisation_generate_dummy_data as cmd

        self.assertFalse(hasattr(cmd, "mixer"))


class CheckCostCentreManagersTestCase(TestCase):
    """Tests for the check_cost_centre_managers management command.

    The Ascender view is mocked: each record is a row where index 1 is the cost centre code and
    index 6 is the manager's employee ID.
    """

    def setUp(self):
        self.cost_centre = mixer.blend(CostCentre, code="123456", ascender_code="123456", manager=None)
        self.manager = mixer.blend(DepartmentUser, employee_id="100001")
        self.other_user = mixer.blend(DepartmentUser, employee_id="100002")

    @staticmethod
    def record(cc_code, employee_id):
        return ["", cc_code, "", "", "", "", employee_id]

    @patch("organisation.management.commands.check_cost_centre_managers.ascender_cc_manager_fetch")
    def test_updates_cost_centre_manager(self, mock_fetch):
        """The matching cost centre manager is updated from Ascender data."""
        mock_fetch.return_value = [self.record(self.cost_centre.ascender_code, self.manager.employee_id)]

        call_command("check_cost_centre_managers")

        self.cost_centre.refresh_from_db()
        self.assertEqual(self.cost_centre.manager, self.manager)

    @patch("organisation.management.commands.check_cost_centre_managers.ascender_cc_manager_fetch")
    def test_skips_unknown_cost_centre_or_employee(self, mock_fetch):
        """Records with an unmatched cost centre or employee ID are skipped without error."""
        mock_fetch.return_value = [
            self.record("999999", self.manager.employee_id),  # Unknown cost centre.
            self.record(self.cost_centre.ascender_code, "999999"),  # Unknown employee.
        ]

        call_command("check_cost_centre_managers")

        self.cost_centre.refresh_from_db()
        self.assertIsNone(self.cost_centre.manager)

    @patch("organisation.management.commands.check_cost_centre_managers.ascender_cc_manager_fetch")
    def test_ascender_unavailable_raises_command_error(self, mock_fetch):
        """A transient Ascender failure results in a CommandError, not an unhandled traceback."""
        mock_fetch.side_effect = errors.FdwUnableToEstablishConnection(
            'connection for foreign table "cc_manager_view" cannot be established\nDETAIL:  ORA-12541: TNS:no listener'
        )

        with self.assertRaises(CommandError) as context:
            call_command("check_cost_centre_managers")

        self.assertIn("Ascender database is unavailable", str(context.exception))
        self.cost_centre.refresh_from_db()
        self.assertIsNone(self.cost_centre.manager)
