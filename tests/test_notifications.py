from unittest import TestCase
from unittest.mock import patch
from review import notifications
from review.jobs import Job, State


class NotificationTest(TestCase):
    def test_linux_notice_contains_only_the_number_and_outcome(self):
        job = Job(7, 0, {"instruction": "private"}, b"secret", False, False)
        job.state = State.APPLIED
        job.summary = "confidential"
        with patch("subprocess.run") as run:
            notifications.send(job.number, notifications.message(job))
        args = run.call_args.args[0]
        self.assertEqual(args[0], "notify-send")
        self.assertIn("#7", args[-2])
        self.assertIn("反映", args[-1])
        self.assertNotIn("private", str(args))
        self.assertNotIn("confidential", str(args))

    def test_no_premature_notifications(self):
        job = Job(1, 0, {}, b"", True, False)
        for state in (
            State.READY,
            State.QUEUED,
            State.RUNNING,
            State.WRITING,
            State.REVERTING,
            State.REAPPLYING,
        ):
            job.state = state
            self.assertIsNone(notifications.message(job))
        for state in (State.ANSWER, State.FAILED, State.INTERRUPTED, State.STALE):
            job.state = state
            self.assertTrue(notifications.message(job))

    def test_reapply_reports_failure_and_success_separately(self):
        job = Job(1, 0, {}, b"", False, False)
        job.state = State.REVERTED
        job.error = "private"
        self.assertIn("再反映できませんでした", notifications.message(job))
        self.assertNotIn(job.error, notifications.message(job))
        job.state = State.APPLIED
        job.error = ""
        job.undo_record = {"generation": 2}
        self.assertIn("再反映して保存", notifications.message(job))
