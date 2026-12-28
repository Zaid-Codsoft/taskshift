from unittest import mock

from django.test import TestCase, override_settings


@override_settings(CELERY_TASK_ALWAYS_EAGER=True)
class CheckoutTests(TestCase):
    @mock.patch("orders.tasks.send_receipt.delay")
    def test_checkout(self, delay):
        pass
