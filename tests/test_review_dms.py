import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from forms import service as forms_service
from forms.service import FormsService


class WorkingLocationReviewTests(unittest.TestCase):
    """What the agent is told when a Working Location request is reviewed."""

    def review(self, action, status, form_type="working_location", reviewer=2):
        row = {"submission_id": "WL-1", "form_type": form_type, "form_subtype": None, "discord_user_id": 1,
               "employee_email": "agent@example.com", "status": "Pending"}
        service = FormsService.__new__(FormsService)
        service.bot = MagicMock(guild_id=10)
        service.repository = MagicMock()
        service.repository.get_by_review_message.return_value = row
        service.repository.get.return_value = row
        service.repository.review.return_value = {**row, "status": status}
        service._review_lock = asyncio.Lock()
        service.sync_one = AsyncMock()
        service._dm_requester = AsyncMock(return_value=True)
        service._notify_submitter = AsyncMock()
        interaction = MagicMock(guild_id=10)
        interaction.user.id = reviewer
        interaction.response = AsyncMock()
        interaction.followup = AsyncMock()
        interaction.message.edit = AsyncMock()
        with patch.object(forms_service, "audit"), patch.object(forms_service, "can_review", return_value=True), \
                patch.object(forms_service, "get_verified_user", return_value=None), \
                patch("forms.views.review_embed"), patch("forms.views.ReviewView"):
            asyncio.run(service.review(interaction, action))
        return service

    def test_approval_tells_the_agent(self):
        service = self.review("approve", "Approved")
        service._dm_requester.assert_awaited_once()
        self.assertEqual(service._dm_requester.await_args.args[1],
                         "The operations team has reviewed your working location submission. Thanks for letting us know!")

    def test_reject_and_need_info_do_not_send_the_approval(self):
        self.review("reject", "Rejected")._dm_requester.assert_not_awaited()
        service = self.review("need_info", "Needs Information")
        service._dm_requester.assert_not_awaited()
        service._notify_submitter.assert_awaited_once()

    def test_other_forms_are_unchanged(self):
        self.review("approve", "Approved", form_type="dispute")._dm_requester.assert_not_awaited()

    def test_own_submission_cannot_be_approved(self):
        service = self.review("approve", "Approved", reviewer=1)
        service.repository.review.assert_not_called()
        service._dm_requester.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
