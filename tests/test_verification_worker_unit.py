"""Delivery failures reach the service log as a code, never the message or its recipient."""
import contextlib
import io
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from app import verification_worker as worker


MESSAGE = SimpleNamespace(recipient='driver@example.test', subject='Reset your Dispatra password',
    message_id='<verification-1@dispatra.com>', body_text='Your code is 123456', body_html='<p>123456</p>')


class DeliverTests(unittest.TestCase):
    def run_with(self, effect):
        output = io.StringIO()
        with patch.object(worker.smtp_transport, 'send', side_effect=effect), contextlib.redirect_stdout(output):
            result = worker.deliver(MESSAGE)
        return result, output.getvalue()

    def test_sent_logs_nothing(self):
        self.assertEqual(self.run_with(None), (('SENT', None), ''))

    def test_failures_log_status_and_code_only(self):
        cases = [(worker.smtp_transport.TemporaryFailure('SMTP_PRE_DATA'), 'PENDING'),
                 (worker.smtp_transport.PermanentFailure('SMTP_AUTHENTICATION'), 'FAILED'),
                 (worker.smtp_transport.UnknownAcceptance('SMTP_ACCEPTANCE_UNKNOWN'), 'UNKNOWN')]
        for error, status in cases:
            (result, failure), log = self.run_with(error)
            self.assertEqual((result, failure), (status, error.code))
            self.assertEqual(log, f'Verification delivery {status}: {error.code}\n')
            for private in ('driver@example.test', '123456', 'Reset your'):
                self.assertNotIn(private, log)


if __name__ == '__main__':
    unittest.main()
